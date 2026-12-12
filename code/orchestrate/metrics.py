"""Deterministic metric calculation with strict as_of settlement handling."""

from __future__ import annotations

import math
import re
from collections import defaultdict

from orchestrate.db import DatasetRepository
from orchestrate.models import (
    AdLimit,
    CaseScope,
    DeliveryRow,
    MarketingRequest,
    OutcomeSnapshot,
    PlacementEvaluation,
    PrimaryMetricResult,
    SecondaryMetricResult,
    SecondarySnapshot,
)

_CONTRIB_RE = re.compile(
    r"Contribution is \$([0-9]+(?:\.[0-9]+)?) per qualifying order", re.IGNORECASE
)
_FULL_PRICE_RE = re.compile(
    r"full \$([0-9]+(?:\.[0-9]+)?) booking", re.IGNORECASE
)
_QUESTION_EFFECTIVE_RE = re.compile(
    r"published and effective on (\d{4}-\d{2}-\d{2}) are (.+?)(?:\.|$)",
    re.IGNORECASE,
)
_AD_VALUE_RE = re.compile(r"\$([0-9]+(?:\.[0-9]+)?)\s+(?:per qualifying unit\s+)?for\s+(ad_\d+)")


def _parse_question_ad_contributions(question: str, as_of: str) -> dict[str, float]:
    """Extract per-ad signed contribution terms from question text if effective by as_of."""
    m = _QUESTION_EFFECTIVE_RE.search(question)
    if not m:
        return {}
    eff_date, clause = m.group(1), m.group(2)
    if eff_date > as_of:
        return {}
    return {ad_id: float(val) for val, ad_id in _AD_VALUE_RE.findall(clause)}


def _check_operator(value: float, operator: str, limit: float) -> bool:
    if operator == "<=":
        return value <= limit
    if operator == ">=":
        return value >= limit
    raise ValueError(f"Unsupported secondary operator: {operator}")


def _effective_ad_cap(limit: AdLimit | None) -> float | None:
    if limit is None:
        return None
    if limit.remaining_capacity is not None and limit.remaining_capacity == 0:
        return 0.0
    return limit.max_spend_usd


def _parse_signed_contribution(limit: AdLimit | None) -> tuple[float | None, float | None]:
    if limit is None:
        return None, None
    cm = _CONTRIB_RE.search(limit.reason)
    pm = _FULL_PRICE_RE.search(limit.reason)
    contrib = float(cm.group(1)) if cm else None
    price = float(pm.group(1)) if pm else limit.max_spend_usd
    return contrib, price


def evaluate_case_placements(
    req: MarketingRequest,
    repo: DatasetRepository,
) -> tuple[list[CaseScope], list[PlacementEvaluation]]:
    """Compute pooled placement evaluations for all (ad_id, scope_id) pairs in a case."""
    scopes = repo.get_case_scopes(req.case_id)
    scope_by_id = {s.scope_id: s for s in scopes}
    scope_ids = [s.scope_id for s in scopes]

    deliveries = repo.get_deliveries(scope_ids, req.as_of)
    delivery_ids = [d.delivery_id for d in deliveries]

    outcomes_by_delivery = repo.get_all_outcomes_for_deliveries(delivery_ids, req.as_of)
    secondary_by_delivery = repo.get_latest_secondary(
        delivery_ids, req.secondary_metric, req.as_of
    )
    limits_by_pair = repo.get_active_ad_limits(scope_ids, req.as_of)

    grouped_deliveries: dict[tuple[str, str], list[DeliveryRow]] = defaultdict(list)
    for d in deliveries:
        grouped_deliveries[(d.scope_id, d.ad_id)].append(d)

    is_reservation_question = (
        "full-budget alternatives" in req.question.lower()
        or "signed contribution" in req.question.lower()
    )
    is_complete_block_question = "book at most one complete block" in req.question.lower()
    question_ad_contribs = _parse_question_ad_contributions(req.question, req.as_of)

    evaluations: list[PlacementEvaluation] = []
    for (scope_id, ad_id), pair_deliveries in sorted(grouped_deliveries.items()):
        scope = scope_by_id[scope_id]
        eligible = bool(scope.eligible == 1)
        limit = limits_by_pair.get((scope_id, ad_id))

        spend_usd = round(sum(d.spend_usd for d in pair_deliveries), 2)

        # Aggregate funnel and success_event outcomes across deliveries
        funnel_events: dict[str, int] = defaultdict(int)
        outcome_snaps: list[OutcomeSnapshot] = []
        outcome_report_ids: list[str] = []
        any_outcome_pending = False
        any_outcome_missing = False

        for d in pair_deliveries:
            snaps = outcomes_by_delivery.get(d.delivery_id, [])
            matched_success: OutcomeSnapshot | None = None
            for snap in snaps:
                if snap.stage == "funnel" and snap.count is not None:
                    funnel_events[snap.event] += snap.count
                if snap.event == req.success_event:
                    matched_success = snap
            if matched_success is None:
                any_outcome_missing = True
            else:
                outcome_report_ids.append(matched_success.report_id)
                if (
                    matched_success.count is None
                    or matched_success.settles_on is not None
                ):
                    any_outcome_pending = True
                else:
                    outcome_snaps.append(matched_success)

        if any_outcome_pending:
            outcome_status = "pending"
            qualifying_outcomes: int | None = None
        elif any_outcome_missing or not outcome_snaps:
            outcome_status = "unavailable"
            qualifying_outcomes = None
        else:
            outcome_status = "confirmed"
            qualifying_outcomes = sum(s.count or 0 for s in outcome_snaps)

        # Aggregate secondary metric across deliveries
        sec_snaps: list[SecondarySnapshot] = []
        sec_report_ids: list[str] = []
        any_sec_pending = False
        any_sec_missing = False
        latest_settles_on: str | None = None

        for d in pair_deliveries:
            sec = secondary_by_delivery.get(d.delivery_id)
            if sec is None:
                any_sec_missing = True
            else:
                sec_report_ids.append(sec.report_id)
                if sec.numerator is None or sec.settles_on is not None:
                    any_sec_pending = True
                    if sec.settles_on and (
                        latest_settles_on is None or sec.settles_on > latest_settles_on
                    ):
                        latest_settles_on = sec.settles_on
                else:
                    sec_snaps.append(sec)

        if any_sec_pending:
            secondary_res = SecondaryMetricResult(
                name=req.secondary_metric,
                unit="percent",
                value=None,
                status="pending",
                limit=req.secondary_limit_pct,
                operator=req.secondary_operator,
                meets_limit=None,
                settles_on=latest_settles_on,
            )
        elif any_sec_missing or not sec_snaps:
            secondary_res = SecondaryMetricResult(
                name=req.secondary_metric,
                unit="percent",
                value=None,
                status="unavailable",
                limit=req.secondary_limit_pct,
                operator=req.secondary_operator,
                meets_limit=None,
            )
        else:
            total_num = sum(s.numerator or 0 for s in sec_snaps)
            total_den = sum(s.denominator or 0 for s in sec_snaps)
            if total_den <= 0:
                secondary_res = SecondaryMetricResult(
                    name=req.secondary_metric,
                    unit="percent",
                    value=None,
                    status="unavailable",
                    limit=req.secondary_limit_pct,
                    operator=req.secondary_operator,
                    meets_limit=None,
                    numerator=total_num,
                    denominator=total_den,
                )
            else:
                exact_pct = 100.0 * total_num / total_den
                rounded_pct = round(exact_pct, 2)
                meets = _check_operator(
                    exact_pct, req.secondary_operator, req.secondary_limit_pct
                )
                secondary_res = SecondaryMetricResult(
                    name=req.secondary_metric,
                    unit="percent",
                    value=rounded_pct,
                    status="confirmed",
                    limit=req.secondary_limit_pct,
                    operator=req.secondary_operator,
                    meets_limit=meets,
                    numerator=total_num,
                    denominator=total_den,
                )

        # Compute primary metric & optional reservation / block projection
        signed_contrib, reservation_price = _parse_signed_contribution(limit)
        is_res_alt = bool(
            is_reservation_question
            and req.objective == "net_value"
            and signed_contrib is not None
        )
        is_block_alt = bool(
            is_complete_block_question
            and req.objective == "max_confirmed_outcomes"
            and limit is not None
            and limit.max_spend_usd is not None
            and "indivisible booking" in limit.reason.lower()
        )
        projected_outcomes: int | None = None
        projected_net_val: float | None = None

        if req.objective == "cost_per_outcome":
            if outcome_status != "confirmed":
                primary_res = PrimaryMetricResult(
                    name="cost_per_outcome", unit="USD", value=None, status=outcome_status  # type: ignore[arg-type]
                )
            elif not qualifying_outcomes or qualifying_outcomes <= 0:
                primary_res = PrimaryMetricResult(
                    name="cost_per_outcome", unit="USD", value=None, status="unavailable"
                )
            else:
                primary_res = PrimaryMetricResult(
                    name="cost_per_outcome",
                    unit="USD",
                    value=round(spend_usd / qualifying_outcomes, 2),
                    status="confirmed",
                )
        elif req.objective == "max_confirmed_outcomes":
            if outcome_status != "confirmed":
                primary_res = PrimaryMetricResult(
                    name="max_confirmed_outcomes",
                    unit="count",
                    value=None,
                    status=outcome_status,  # type: ignore[arg-type]
                )
            elif is_block_alt and limit is not None and limit.max_spend_usd is not None and spend_usd > 0:
                projected_outcomes = math.floor(
                    (limit.max_spend_usd / spend_usd) * (qualifying_outcomes or 0)
                )
                primary_res = PrimaryMetricResult(
                    name="max_confirmed_outcomes",
                    unit="count",
                    value=projected_outcomes,
                    status="projected",
                )
            else:
                primary_res = PrimaryMetricResult(
                    name="max_confirmed_outcomes",
                    unit="count",
                    value=int(qualifying_outcomes or 0),
                    status="confirmed",
                )
        elif req.objective == "net_value":
            if outcome_status != "confirmed":
                primary_res = PrimaryMetricResult(
                    name="net_value", unit="USD", value=None, status=outcome_status  # type: ignore[arg-type]
                )
            elif req.outcome_value_usd is not None:
                net_val = round(
                    (qualifying_outcomes or 0) * req.outcome_value_usd - spend_usd, 2
                )
                primary_res = PrimaryMetricResult(
                    name="net_value", unit="USD", value=net_val, status="confirmed"
                )
            elif ad_id in question_ad_contribs:
                net_val = round(
                    (qualifying_outcomes or 0) * question_ad_contribs[ad_id] - spend_usd,
                    2,
                )
                primary_res = PrimaryMetricResult(
                    name="net_value", unit="USD", value=net_val, status="confirmed"
                )
            elif is_res_alt and signed_contrib is not None and reservation_price is not None and spend_usd > 0:
                projected_outcomes = math.floor(
                    reservation_price * ((qualifying_outcomes or 0) / spend_usd)
                )
                per_order_net = signed_contrib - (req.incentive_cost_usd or 0.0)
                projected_net_val = round(
                    projected_outcomes * per_order_net - reservation_price, 2
                )
                primary_res = PrimaryMetricResult(
                    name="net_value",
                    unit="USD",
                    value=projected_net_val,
                    status="projected",
                )
            else:
                primary_res = PrimaryMetricResult(
                    name="net_value", unit="USD", value=None, status="unavailable"
                )
        else:
            raise ValueError(f"Unsupported objective: {req.objective}")

        ad_cap = _effective_ad_cap(limit)
        cap_candidates = [
            c for c in (scope.max_spend_usd, ad_cap, req.budget_usd) if c is not None
        ]
        effective_cap = min(cap_candidates) if eligible and cap_candidates else (0.0 if not eligible else None)

        evaluations.append(
            PlacementEvaluation(
                ad_variant_id=ad_id,
                scope_id=scope_id,
                eligible=eligible,
                scope_max_spend_usd=scope.max_spend_usd,
                ad_max_spend_usd=ad_cap,
                effective_cap_usd=effective_cap,
                remaining_capacity=limit.remaining_capacity if limit else None,
                delivery_ids=[d.delivery_id for d in pair_deliveries],
                spend_usd=spend_usd,
                qualifying_outcomes=qualifying_outcomes,
                funnel_events=dict(funnel_events),
                primary=primary_res,
                secondary=secondary_res,
                active_limit=limit,
                outcome_report_ids=outcome_report_ids,
                secondary_report_ids=sec_report_ids,
                is_reservation_alternative=is_res_alt,
                is_complete_block_alternative=is_block_alt,
                signed_contribution_per_order=signed_contrib,
                projected_outcomes=projected_outcomes,
                projected_net_value=projected_net_val,
            )
        )

    return scopes, evaluations
