"""A/B test aggregation, pooling validity detection, and test feasibility calculator."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta

from orchestrate.db import DatasetRepository
from orchestrate.metrics import _check_operator
from orchestrate.models import (
    ABArmDeliverySummary,
    ABArmSummary,
    ABComparisonSummary,
    ABTestRow,
    AdLimit,
    MarketingRequest,
    MetricStatus,
    TestFeasibility,
)

_CONTAMINATION_PATTERNS = (
    "audience expansion",
    "repeat shoppers",
    "unlinked roster",
    "returning practice",
    "keys completion rows to browser sessions",
    "already exposed",
    "do not share",
    "still open at the booking cutoff",
)

_CLEAN_POOLING_PATTERNS = (
    "one eligible assignment per subject",
    "disjoint subjects",
    "passed deduplication",
    "distinct eligible keys",
)

_PER_ARM_PATTERNS = [
    re.compile(r"\$([0-9]+(?:\.[0-9]+)?)\s*(?:of\s+media\s+)?(?:for\s+each|per)\s+arm", re.I),
    re.compile(r"\$([0-9]+(?:\.[0-9]+)?)-per-arm", re.I),
    re.compile(r"Media\s+is\s+\$([0-9]+(?:\.[0-9]+)?)\s+per\s+arm", re.I),
]
_SETUP_FEE_RE = re.compile(
    r"(?:one-time\s+\$([0-9]+(?:\.[0-9]+)?)\s+setup\s+(?:fee|charge)|setup\s+(?:fee|charge)\s+of\s+\$([0-9]+(?:\.[0-9]+)?))",
    re.I,
)
_NO_SETUP_RE = re.compile(r"no\s+setup\s+(?:fee|charge)", re.I)
_BEGINS_DATE_RE = re.compile(r"begins\s+(\d{4}-\d{2}-\d{2})", re.I)
_TAKES_UNIQUE_RE = re.compile(r"takes\s+(\d+)\s+unique\s+eligible\b", re.I)
_DAILY_CAP_RE = re.compile(r"assign\s+(\d+)\s+per\s+arm\s+(?:each\s+)?day", re.I)
_REVIEW_DAYS_RE = re.compile(r"Allow\s+(\w+)\s+days?\s+after\s+delivery", re.I)
_TARGET_MONTH_DAY_RE = re.compile(
    r"\b(?:by|before)\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})\b",
    re.I,
)
_TARGET_ISO_RE = re.compile(r"\b(?:by|before)\s+(\d{4}-\d{2}-\d{2})\b", re.I)

_WORD_NUMBERS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "fourteen": 14,
}


def _assess_pooling_validity(
    delivery_ids: list[str], assignment_methods: list[str]
) -> tuple[bool, str]:
    if len(delivery_ids) <= 1:
        return True, "Single delivery arm."
    joined = " ".join(assignment_methods).lower()
    hits = [p for p in _CONTAMINATION_PATTERNS if p in joined]
    if hits:
        return (
            False,
            f"Do not pool blindly across deliveries ({'; '.join(hits)}); inspect per-delivery counts.",
        )
    clean_hits = [p for p in _CLEAN_POOLING_PATTERNS if p in joined]
    if clean_hits:
        return (
            True,
            f"Pooling supported by assignment audit ({'; '.join(clean_hits)}).",
        )
    return True, "Multiple deliveries share assignment design; verify deduplication before pooling."


def _compute_primary_from_totals(
    req: MarketingRequest, spend_usd: float, outcomes: int | None, status: MetricStatus
) -> tuple[float | int | None, MetricStatus]:
    if status != "confirmed" or outcomes is None:
        return None, status
    if req.objective == "cost_per_outcome":
        if outcomes <= 0:
            return None, "unavailable"
        return round(spend_usd / outcomes, 2), "confirmed"
    if req.objective == "max_confirmed_outcomes":
        return int(outcomes), "confirmed"
    if req.objective == "net_value":
        if req.outcome_value_usd is not None:
            return round(outcomes * req.outcome_value_usd - spend_usd, 2), "confirmed"
        return int(outcomes), "confirmed"
    return None, "unavailable"


def analyze_case_ab_tests(
    req: MarketingRequest,
    case_delivery_ids: list[str],
    repo: DatasetRepository,
) -> list[ABComparisonSummary]:
    """Summarize all completed A/B comparisons visible for a case by as_of."""
    rows = repo.get_ab_tests_for_deliveries(case_delivery_ids, req.as_of)
    if not rows:
        return []

    all_ab_dids = sorted({r.delivery_id for r in rows})
    del_map = repo.get_deliveries_by_ids(all_ab_dids, req.as_of)
    out_map = repo.get_latest_outcomes(all_ab_dids, req.as_of)
    sec_map = repo.get_latest_secondary(all_ab_dids, req.secondary_metric, req.as_of)

    by_cmp: dict[str, list[ABTestRow]] = defaultdict(list)
    for r in rows:
        by_cmp[r.comparison_id].append(r)

    summaries: list[ABComparisonSummary] = []
    for cmp_id, cmp_rows in sorted(by_cmp.items()):
        by_arm: dict[str, list[ABTestRow]] = defaultdict(list)
        for r in cmp_rows:
            by_arm[r.arm_id].append(r)

        arm_summaries: list[ABArmSummary] = []
        for arm_id, arm_rows in sorted(by_arm.items()):
            arm_dids = [r.delivery_id for r in arm_rows]
            arm_del_summaries: list[ABArmDeliverySummary] = []
            for did in arm_dids:
                drow = del_map.get(did)
                if drow is None:
                    continue
                osnap = out_map.get((did, req.success_event))
                ssnap = sec_map.get(did)

                if osnap is None:
                    o_status: MetricStatus = "unavailable"
                    o_cnt: int | None = None
                elif osnap.count is None or osnap.settles_on is not None:
                    o_status = "pending"
                    o_cnt = None
                else:
                    o_status = "confirmed"
                    o_cnt = osnap.count

                p_val, p_status = _compute_primary_from_totals(
                    req, drow.spend_usd, o_cnt, o_status
                )

                settles_on: str | None = None
                if ssnap is None:
                    s_status: MetricStatus = "unavailable"
                    s_val: float | None = None
                    s_num: int | None = None
                    s_den: int | None = None
                    meets: bool | None = None
                elif ssnap.numerator is None or ssnap.settles_on is not None:
                    s_status = "pending"
                    s_val = None
                    s_num = None
                    s_den = ssnap.denominator
                    meets = None
                    settles_on = ssnap.settles_on
                elif not ssnap.denominator or ssnap.denominator <= 0:
                    s_status = "unavailable"
                    s_val = None
                    s_num = ssnap.numerator
                    s_den = ssnap.denominator
                    meets = None
                else:
                    s_status = "confirmed"
                    s_num = ssnap.numerator
                    s_den = ssnap.denominator
                    exact = 100.0 * s_num / s_den
                    s_val = round(exact, 2)
                    meets = _check_operator(
                        exact, req.secondary_operator, req.secondary_limit_pct
                    )

                arm_del_summaries.append(
                    ABArmDeliverySummary(
                        delivery_id=did,
                        ad_id=drow.ad_id,
                        scope_id=drow.scope_id,
                        spend_usd=round(drow.spend_usd, 2),
                        qualifying_outcomes=o_cnt,
                        primary_value=p_val,
                        primary_status=p_status,
                        secondary_value=s_val,
                        secondary_numerator=s_num,
                        secondary_denominator=s_den,
                        secondary_status=s_status,
                        meets_limit=meets,
                        outcome_report_id=osnap.report_id if osnap else None,
                        secondary_report_id=ssnap.report_id if ssnap else None,
                        settles_on=settles_on,
                    )
                )

            methods = [r.assignment_method for r in arm_rows]
            pooling_valid, pooling_note = _assess_pooling_validity(arm_dids, methods)
            pooled_spend = round(sum(d.spend_usd for d in arm_del_summaries), 2)

            if any(d.primary_status == "pending" for d in arm_del_summaries):
                po_status: MetricStatus = "pending"
                po_cnt: int | None = None
            elif not arm_del_summaries or any(
                d.qualifying_outcomes is None for d in arm_del_summaries
            ):
                po_status = "unavailable"
                po_cnt = None
            else:
                po_status = "confirmed"
                po_cnt = sum(d.qualifying_outcomes or 0 for d in arm_del_summaries)

            pp_val, pp_status = _compute_primary_from_totals(
                req, pooled_spend, po_cnt, po_status
            )

            if any(d.secondary_status == "pending" for d in arm_del_summaries):
                ps_status: MetricStatus = "pending"
                ps_val: float | None = None
                ps_num: int | None = None
                ps_den: int | None = None
                ps_meets: bool | None = None
            elif not arm_del_summaries or any(
                d.secondary_status == "unavailable" for d in arm_del_summaries
            ):
                ps_status = "unavailable"
                ps_val = None
                ps_num = None
                ps_den = None
                ps_meets = None
            else:
                ps_num = sum(d.secondary_numerator or 0 for d in arm_del_summaries)
                ps_den = sum(d.secondary_denominator or 0 for d in arm_del_summaries)
                if ps_den <= 0:
                    ps_status = "unavailable"
                    ps_val = None
                    ps_meets = None
                else:
                    ps_status = "confirmed"
                    exact = 100.0 * ps_num / ps_den
                    ps_val = round(exact, 2)
                    ps_meets = _check_operator(
                        exact, req.secondary_operator, req.secondary_limit_pct
                    )

            arm_summaries.append(
                ABArmSummary(
                    arm_id=arm_id,
                    delivery_ids=arm_dids,
                    ad_ids=sorted({d.ad_id for d in arm_del_summaries}),
                    scope_ids=sorted({d.scope_id for d in arm_del_summaries}),
                    assignment_methods=methods,
                    changed_element=arm_rows[0].changed_element,
                    held_fixed=arm_rows[0].held_fixed,
                    pooling_valid=pooling_valid,
                    pooling_note=pooling_note,
                    deliveries=arm_del_summaries,
                    pooled_spend_usd=pooled_spend,
                    pooled_qualifying_outcomes=po_cnt,
                    pooled_primary_value=pp_val,
                    pooled_primary_status=pp_status,
                    pooled_secondary_value=ps_val,
                    pooled_secondary_numerator=ps_num,
                    pooled_secondary_denominator=ps_den,
                    pooled_secondary_status=ps_status,
                    pooled_meets_limit=ps_meets,
                )
            )

        summaries.append(
            ABComparisonSummary(
                comparison_id=cmp_id,
                reported_on=max(r.reported_on for r in cmp_rows),
                arms=arm_summaries,
            )
        )

    return summaries


def _parse_word_or_int(token: str) -> int | None:
    low = token.strip().lower()
    if low.isdigit():
        return int(low)
    return _WORD_NUMBERS.get(low)


def _parse_target_date(question: str, as_of: str) -> str | None:
    m_iso = _TARGET_ISO_RE.search(question)
    if m_iso:
        return m_iso.group(1)
    m_md = _TARGET_MONTH_DAY_RE.search(question)
    if m_md:
        year = int(as_of[:4])
        dt = datetime.strptime(f"{m_md.group(1)} {m_md.group(2)} {year}", "%B %d %Y").date()
        return dt.isoformat()
    return None


def evaluate_test_feasibility(
    req: MarketingRequest,
    unallocated_budget_usd: float,
    active_limits: list[AdLimit],
) -> TestFeasibility | None:
    """Compute budget & schedule feasibility for proposed A/B tests when pricing/timing exists."""
    sources: list[tuple[str | None, str]] = [(None, req.question)] + [
        (lim.limit_id, lim.reason) for lim in active_limits
    ]

    arm_cost: float | None = None
    setup_fee: float = 0.0
    start_date_str: str | None = None
    required_per_arm: int | None = None
    daily_cap_per_arm: int | None = None
    review_days: int | None = None
    source_limit_id: str | None = None
    notes: list[str] = []

    for lim_id, text in sources:
        if arm_cost is None:
            for pat in _PER_ARM_PATTERNS:
                m = pat.search(text)
                if m:
                    arm_cost = float(m.group(1))
                    if lim_id:
                        source_limit_id = lim_id
                    break
        m_fee = _SETUP_FEE_RE.search(text)
        if m_fee:
            fee_str = m_fee.group(1) or m_fee.group(2)
            setup_fee = float(fee_str)
            if lim_id:
                source_limit_id = lim_id
        elif _NO_SETUP_RE.search(text):
            setup_fee = 0.0

        m_beg = _BEGINS_DATE_RE.search(text)
        if m_beg and start_date_str is None:
            start_date_str = m_beg.group(1)
            if lim_id:
                source_limit_id = lim_id
        m_req = _TAKES_UNIQUE_RE.search(text)
        if m_req and required_per_arm is None:
            required_per_arm = int(m_req.group(1))
        m_cap = _DAILY_CAP_RE.search(text)
        if m_cap and daily_cap_per_arm is None:
            daily_cap_per_arm = int(m_cap.group(1))
        m_rev = _REVIEW_DAYS_RE.search(text)
        if m_rev and review_days is None:
            review_days = _parse_word_or_int(m_rev.group(1))

    target_deadline = _parse_target_date(req.question, req.as_of)

    if arm_cost is None and required_per_arm is None and target_deadline is None:
        return None

    est_cost: float | None = None
    fits_budget: bool | None = None
    if arm_cost is not None:
        est_cost = round(2.0 * arm_cost + setup_fee, 2)
        fits_budget = unallocated_budget_usd + 1e-9 >= est_cost
        notes.append(
            f"Two arms at ${arm_cost:g} each + ${setup_fee:g} setup = ${est_cost:g} vs ${unallocated_budget_usd:g} remaining."
        )

    delivery_days: int | None = None
    estimated_result_date: str | None = None
    fits_deadline: bool | None = None
    if required_per_arm is not None and daily_cap_per_arm is not None and daily_cap_per_arm > 0:
        delivery_days = math.ceil(required_per_arm / daily_cap_per_arm)
        base_start = date.fromisoformat(start_date_str or req.as_of)
        total_days = delivery_days + (review_days or 0)
        res_date = base_start + timedelta(days=total_days)
        estimated_result_date = res_date.isoformat()
        if target_deadline is not None:
            fits_deadline = estimated_result_date <= target_deadline
            notes.append(
                f"Start {base_start.isoformat()} + {delivery_days}d delivery + {review_days or 0}d review = {estimated_result_date} (target {target_deadline})."
            )

    return TestFeasibility(
        arm_cost_usd=arm_cost,
        setup_fee_usd=setup_fee,
        estimated_cost_usd=est_cost,
        available_for_test_usd=round(unallocated_budget_usd, 2),
        fits_budget=fits_budget,
        start_date=start_date_str,
        required_per_arm=required_per_arm,
        daily_capacity_per_arm=daily_cap_per_arm,
        delivery_days=delivery_days,
        review_days=review_days,
        estimated_result_date=estimated_result_date,
        target_deadline=target_deadline,
        fits_deadline=fits_deadline,
        source_limit_id=source_limit_id,
        notes=notes,
    )
