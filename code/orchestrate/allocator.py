"""Deterministic cap-aware budget optimizer."""

from __future__ import annotations

import re

from orchestrate.models import (
    AllocationItem,
    AllocationPlan,
    CaseScope,
    MarketingRequest,
    PlacementEvaluation,
    ScopeRef,
)

_MIN_OUTCOMES_RE = re.compile(r"Require\s+at\s+least\s+(\d+)\s+confirmed\s+outcomes\b", re.I)
_SINGLE_CREATIVE_RE = re.compile(r"must\s+reserve\s+one\s+workspace\s+creative\b", re.I)


def _parse_min_confirmed_outcomes(question: str) -> int | None:
    m = _MIN_OUTCOMES_RE.search(question)
    return int(m.group(1)) if m else None


def _clean_num(val: float) -> float | int:
    rounded = round(val, 2)
    if abs(rounded - round(rounded)) < 1e-9:
        return int(round(rounded))
    return rounded


def _candidate_sort_key(
    p: PlacementEvaluation, req: MarketingRequest
) -> tuple[float, str, str]:
    if req.objective == "cost_per_outcome":
        val = float(p.primary.value) if p.primary.value is not None else float("inf")
        return (val, p.scope_id, p.ad_variant_id)
    if req.objective == "max_confirmed_outcomes":
        # Prefer higher outcome density (outcomes per dollar), tie-break by count
        rate = (p.qualifying_outcomes or 0) / p.spend_usd if p.spend_usd > 0 else 0.0
        return (-rate, p.scope_id, p.ad_variant_id)
    if req.objective == "net_value":
        if p.is_reservation_alternative:
            val = float(p.projected_net_value or -1e9)
            return (-val, p.scope_id, p.ad_variant_id)
        # Prefer higher net value per historical dollar spent
        roi = float(p.primary.value or 0.0) / p.spend_usd if p.spend_usd > 0 else 0.0
        return (-roi, p.scope_id, p.ad_variant_id)
    return (0.0, p.scope_id, p.ad_variant_id)


def optimize_allocations(
    req: MarketingRequest,
    scopes: list[CaseScope],
    placements: list[PlacementEvaluation],
) -> AllocationPlan:
    """Compute optimal deterministic budget allocations respecting all constraints."""
    reservation_mode = any(p.is_reservation_alternative for p in placements)
    if reservation_mode:
        eligible_res = [
            p
            for p in placements
            if p.eligible
            and p.is_reservation_alternative
            and p.secondary.status == "confirmed"
            and p.secondary.meets_limit is True
            and (p.projected_net_value or 0.0) > 0.0
            and (p.effective_cap_usd or 0.0) > 0.0
        ]
        eligible_res.sort(key=lambda p: _candidate_sort_key(p, req))
        if not eligible_res:
            return AllocationPlan(
                case_id=req.case_id,
                allocations=[],
                unallocated_budget_usd=_clean_num(req.budget_usd),
                placements=placements,
            )
        winner = eligible_res[0]
        alloc_amt = min(req.budget_usd, winner.effective_cap_usd or req.budget_usd)
        return AllocationPlan(
            case_id=req.case_id,
            allocations=[
                AllocationItem(
                    ad_variant_id=winner.ad_variant_id,
                    scope=ScopeRef(scope_id=winner.scope_id),
                    allocation_usd=_clean_num(alloc_amt),
                )
            ],
            unallocated_budget_usd=_clean_num(req.budget_usd - alloc_amt),
            placements=placements,
        )

    block_mode = any(p.is_complete_block_alternative for p in placements)
    if block_mode:
        eligible_blocks = [
            p
            for p in placements
            if p.eligible
            and p.is_complete_block_alternative
            and p.secondary.status == "confirmed"
            and p.secondary.meets_limit is True
            and (p.projected_outcomes or 0) > 0
            and p.ad_max_spend_usd is not None
            and 0.0 < p.ad_max_spend_usd <= req.budget_usd
            and (p.scope_max_spend_usd is None or p.ad_max_spend_usd <= p.scope_max_spend_usd)
        ]
        eligible_blocks.sort(
            key=lambda p: (-(p.projected_outcomes or 0), p.ad_max_spend_usd or 0.0, p.scope_id, p.ad_variant_id)
        )
        if not eligible_blocks:
            return AllocationPlan(
                case_id=req.case_id,
                allocations=[],
                unallocated_budget_usd=_clean_num(req.budget_usd),
                placements=placements,
            )
        winner = eligible_blocks[0]
        alloc_amt = float(winner.ad_max_spend_usd or 0.0)
        return AllocationPlan(
            case_id=req.case_id,
            allocations=[
                AllocationItem(
                    ad_variant_id=winner.ad_variant_id,
                    scope=ScopeRef(scope_id=winner.scope_id),
                    allocation_usd=_clean_num(alloc_amt),
                )
            ],
            unallocated_budget_usd=_clean_num(req.budget_usd - alloc_amt),
            placements=placements,
        )

    # Standard multi-placement allocation
    min_outcomes = _parse_min_confirmed_outcomes(req.question)
    single_creative_only = bool(_SINGLE_CREATIVE_RE.search(req.question))

    valid = [
        p
        for p in placements
        if p.eligible
        and p.primary.status == "confirmed"
        and p.primary.value is not None
        and p.secondary.status == "confirmed"
        and p.secondary.meets_limit is True
        and (p.effective_cap_usd is None or p.effective_cap_usd > 0.0)
        and (min_outcomes is None or (p.qualifying_outcomes or 0) >= min_outcomes)
    ]
    if req.objective == "net_value":
        valid = [p for p in valid if float(p.primary.value or 0.0) > 0.0]

    valid.sort(key=lambda p: _candidate_sort_key(p, req))
    if single_creative_only and len(valid) > 1:
        # Reserve at most one ad creative (keep top-ranked ad across eligible scopes)
        top_ad = valid[0].ad_variant_id
        valid = [p for p in valid if p.ad_variant_id == top_ad]

    remaining_budget = float(req.budget_usd)
    scope_remaining: dict[str, float] = {
        s.scope_id: float(s.max_spend_usd)
        for s in scopes
        if s.eligible == 1 and s.max_spend_usd is not None
    }

    allocations: list[AllocationItem] = []
    for p in valid:
        if remaining_budget <= 1e-9:
            break
        s_rem = scope_remaining.get(p.scope_id, remaining_budget)
        ad_cap = p.ad_max_spend_usd if p.ad_max_spend_usd is not None else remaining_budget
        amt = min(remaining_budget, s_rem, ad_cap)
        if amt <= 1e-9:
            continue
        allocations.append(
            AllocationItem(
                ad_variant_id=p.ad_variant_id,
                scope=ScopeRef(scope_id=p.scope_id),
                allocation_usd=_clean_num(amt),
            )
        )
        remaining_budget = round(remaining_budget - amt, 6)
        if p.scope_id in scope_remaining:
            scope_remaining[p.scope_id] = round(scope_remaining[p.scope_id] - amt, 6)

    total_allocated = sum(float(a.allocation_usd) for a in allocations)
    unallocated = round(req.budget_usd - total_allocated, 2)
    return AllocationPlan(
        case_id=req.case_id,
        allocations=allocations,
        unallocated_budget_usd=_clean_num(unallocated),
        placements=placements,
    )
