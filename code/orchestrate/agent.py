"""Tool-using Campaign Decision Agent with deterministic verification and trace capture."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from orchestrate.ab_analysis import analyze_case_ab_tests, evaluate_test_feasibility
from orchestrate.allocator import optimize_allocations
from orchestrate.config import CODE_DIR
from orchestrate.creative import get_case_video_segments, get_peer_benchmarks
from orchestrate.db import DatasetRepository
from orchestrate.llm_client import CachedLLMClient
from orchestrate.media_index import build_media_index
from orchestrate.metrics import evaluate_case_placements
from orchestrate.models import (
    ABComparisonSummary,
    AllocationItem,
    AllocationPlan,
    CampaignBrief,
    CaseScope,
    DeliveryRow,
    MarketingRequest,
    MediaAssetDescriptor,
    PeerDeliveryBenchmark,
    PlacementEvaluation,
    TestFeasibility,
    VideoSegmentMetric,
)
from orchestrate.prompts import SYSTEM_PROMPT

DEFAULT_TRACES_DIR = CODE_DIR / "traces"

_DELIVERY_ID_RE = re.compile(r"\bdelivery_\d+\b")
_AD_ID_RE = re.compile(r"\bad_\d+\b")
_SCOPE_ID_RE = re.compile(r"\bscope_\d+\b")
_TS_RANGE_RE = re.compile(r"(\d{2}):(\d{2}(?:\.\d+)?)\s*[–-]\s*(\d{2}):(\d{2}(?:\.\d+)?)")


def _parse_ts_bounds_ms(text: str) -> tuple[int, int] | None:
    m = _TS_RANGE_RE.search(text)
    if not m:
        return None
    s_ms = int(round((int(m.group(1)) * 60 + float(m.group(2))) * 1000))
    e_ms = int(round((int(m.group(3)) * 60 + float(m.group(4))) * 1000))
    return (s_ms, e_ms)


def _overlap_ms(a: tuple[int, int], b: tuple[int, int]) -> int:
    return max(0, min(a[1], b[1]) - max(a[0], b[0]))


class CreativeRecOut(BaseModel):
    ad_variant_id: str | None = None
    element: str
    proposed_change: str
    reference: str | None = None
    reason: str | None = None
    source_id: str | None = None


class EvidenceRefOut(BaseModel):
    source_id: str
    detail: str


class CaseOutputRow(BaseModel):
    case_id: str
    allocations: list[AllocationItem]
    unallocated_budget_usd: float | int
    decision_metrics: list[dict[str, Any]]
    creative_recommendations: list[dict[str, Any]] = Field(default_factory=list)
    comparisons: list[dict[str, Any]] = Field(default_factory=list)
    evidence_refs: list[EvidenceRefOut] = Field(default_factory=list)
    rationale: str

    def to_csv_dict(self) -> dict[str, str]:
        return {
            "case_id": self.case_id,
            "allocations_json": _compact_json([a.model_dump() for a in self.allocations]),
            "unallocated_budget_usd": _fmt_num(self.unallocated_budget_usd),
            "decision_metrics_json": _compact_json(self.decision_metrics),
            "creative_recommendations_json": _compact_json(self.creative_recommendations),
            "comparisons_json": _compact_json(self.comparisons),
            "evidence_refs_json": _compact_json([e.model_dump() for e in self.evidence_refs]),
            "rationale": " ".join(self.rationale.split()),
        }


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _fmt_num(val: float | int) -> str:
    if isinstance(val, int):
        return str(val)
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return str(round(val, 2))


@dataclass
class CaseEvidencePacket:
    request: MarketingRequest
    brief: CampaignBrief
    scopes: list[CaseScope]
    deliveries: list[DeliveryRow]
    placements: list[PlacementEvaluation]
    plan: AllocationPlan
    ab_comparisons: list[ABComparisonSummary]
    video_segments: list[VideoSegmentMetric]
    peer_benchmarks: list[PeerDeliveryBenchmark]
    test_feasibility: TestFeasibility | None
    ads_by_id: dict[str, Any]
    media_descriptors: dict[str, MediaAssetDescriptor]
    allowed_source_ids: set[str]
    tool_trace: list[dict[str, Any]] = field(default_factory=list)


def gather_case_evidence(
    req: MarketingRequest,
    repo: DatasetRepository,
    media_index: dict[str, MediaAssetDescriptor],
) -> CaseEvidencePacket:
    """Execute deterministic evidence tools and record tool trace for a case."""
    tool_trace: list[dict[str, Any]] = []

    brief = repo.get_brief(req.campaign_id)
    tool_trace.append(
        {"tool": "get_campaign_brief", "args": {"campaign_id": req.campaign_id}, "result": brief.file_path}
    )

    scopes, placements = evaluate_case_placements(req, repo)
    plan = optimize_allocations(req, scopes, placements)
    scope_ids = [s.scope_id for s in scopes]
    deliveries = repo.get_deliveries(scope_ids, req.as_of)
    tool_trace.append(
        {
            "tool": "query_placements_and_metrics",
            "args": {"case_id": req.case_id, "as_of": req.as_of},
            "result": {
                "scopes": len(scopes),
                "placements": len(placements),
                "allocations": [a.model_dump() for a in plan.allocations],
                "unallocated_budget_usd": plan.unallocated_budget_usd,
            },
        }
    )

    del_ids = [d.delivery_id for d in deliveries]
    ab_comparisons = analyze_case_ab_tests(req, del_ids, repo)
    tool_trace.append(
        {
            "tool": "query_ab_comparisons",
            "args": {"case_id": req.case_id, "as_of": req.as_of},
            "result": [c.comparison_id for c in ab_comparisons],
        }
    )

    video_segments = get_case_video_segments(deliveries, req.as_of, repo)
    tool_trace.append(
        {
            "tool": "query_video_segments",
            "args": {"deliveries": len(del_ids), "as_of": req.as_of},
            "result": [s.segment_report_id for s in video_segments],
        }
    )

    ads_by_id = repo.get_ads_for_campaign(req.campaign_id)
    relevant_media: dict[str, MediaAssetDescriptor] = {}
    for ad in ads_by_id.values():
        mpath = ad.media_path.replace("\\", "/")
        if mpath and mpath in media_index:
            relevant_media[ad.ad_id] = media_index[mpath]
    tool_trace.append(
        {
            "tool": "inspect_creative_assets",
            "args": {"campaign_id": req.campaign_id},
            "result": sorted(relevant_media.keys()),
        }
    )

    peer_benchmarks = get_peer_benchmarks(req, scopes, repo)
    tool_trace.append(
        {
            "tool": "query_peer_benchmarks",
            "args": {"campaign_id": req.campaign_id, "as_of": req.as_of},
            "result": [p.ad.ad_id for p in peer_benchmarks],
        }
    )

    active_limits = [p.active_limit for p in placements if p.active_limit is not None]
    feasibility = evaluate_test_feasibility(
        req, float(plan.unallocated_budget_usd), active_limits
    )
    tool_trace.append(
        {
            "tool": "evaluate_test_feasibility",
            "args": {"unallocated_budget_usd": plan.unallocated_budget_usd},
            "result": feasibility.model_dump() if feasibility else None,
        }
    )

    allowed_ids: set[str] = {req.case_id}
    allowed_ids.update(s.scope_id for s in scopes)
    allowed_ids.update(d.delivery_id for d in deliveries)
    allowed_ids.update(ads_by_id.keys())
    for p in placements:
        if p.active_limit:
            allowed_ids.add(p.active_limit.limit_id)
        allowed_ids.update(p.outcome_report_ids)
        allowed_ids.update(p.secondary_report_ids)
    for cmp in ab_comparisons:
        allowed_ids.add(cmp.comparison_id)
        for arm in cmp.arms:
            allowed_ids.update(arm.delivery_ids)
            for d in arm.deliveries:
                if d.outcome_report_id:
                    allowed_ids.add(d.outcome_report_id)
                if d.secondary_report_id:
                    allowed_ids.add(d.secondary_report_id)
    for seg in video_segments:
        allowed_ids.add(seg.segment_report_id)
    for pb in peer_benchmarks:
        allowed_ids.add(pb.ad.ad_id)
        allowed_ids.add(pb.scope.scope_id)
        allowed_ids.add(pb.delivery.delivery_id)
        if pb.outcome_report_id:
            allowed_ids.add(pb.outcome_report_id)
        if pb.secondary_report_id:
            allowed_ids.add(pb.secondary_report_id)

    return CaseEvidencePacket(
        request=req,
        brief=brief,
        scopes=scopes,
        deliveries=deliveries,
        placements=placements,
        plan=plan,
        ab_comparisons=ab_comparisons,
        video_segments=video_segments,
        peer_benchmarks=peer_benchmarks,
        test_feasibility=feasibility,
        ads_by_id=ads_by_id,
        media_descriptors=relevant_media,
        allowed_source_ids=allowed_ids,
        tool_trace=tool_trace,
    )


def _build_decision_metrics_json(pkt: CaseEvidencePacket) -> list[dict[str, Any]]:
    """Build exact decision_metrics_json list for all eligible scopes."""
    rows: list[dict[str, Any]] = []
    for p in pkt.placements:
        if not p.eligible:
            continue
        sec_dict: dict[str, Any] = {
            "name": p.secondary.name,
            "unit": p.secondary.unit,
            "value": p.secondary.value,
            "status": p.secondary.status,
            "limit": p.secondary.limit,
            "operator": p.secondary.operator,
            "meets_limit": p.secondary.meets_limit,
        }
        if p.secondary.numerator is not None and p.secondary.denominator is not None:
            sec_dict["numerator"] = p.secondary.numerator
            sec_dict["denominator"] = p.secondary.denominator

        rows.append(
            {
                "ad_variant_id": p.ad_variant_id,
                "scope": {"scope_id": p.scope_id},
                "spend_usd": p.spend_usd,
                "qualifying_outcomes": p.qualifying_outcomes,
                "primary": p.primary.model_dump(),
                "secondary": sec_dict,
            }
        )
    return rows


def _build_deterministic_evidence_refs(pkt: CaseEvidencePacket) -> list[EvidenceRefOut]:
    refs: list[EvidenceRefOut] = []
    seen: set[str] = set()

    def add_ref(sid: str, detail: str) -> None:
        if sid in pkt.allowed_source_ids and sid not in seen:
            seen.add(sid)
            refs.append(EvidenceRefOut(source_id=sid, detail=detail))

    req = pkt.request
    add_ref(
        req.case_id,
        f"Objective {req.objective}, budget ${req.budget_usd:g}, cutoff {req.as_of}, limit {req.secondary_metric} {req.secondary_operator} {req.secondary_limit_pct:g}%.",
    )

    for s in pkt.scopes:
        loc = s.region or s.country
        if s.eligible == 1:
            cap_txt = f"spend cap ${s.max_spend_usd:g}" if s.max_spend_usd is not None else "no scope cap"
            add_ref(s.scope_id, f"Eligible placement in {loc} ({s.platform}/{s.channel}); {cap_txt}.")
        else:
            add_ref(s.scope_id, f"Ineligible scope in {loc} ({s.audience}).")

    for p in pkt.placements:
        if not p.eligible:
            continue
        if p.active_limit:
            add_ref(p.active_limit.limit_id, p.active_limit.reason[:180])
        for oid in p.outcome_report_ids:
            add_ref(
                oid,
                f"Outcome report for {p.ad_variant_id} in {p.scope_id}: {p.qualifying_outcomes} qualifying outcomes (status {p.primary.status}).",
            )
        for sid in p.secondary_report_ids:
            if p.secondary.status == "pending":
                add_ref(sid, f"{p.secondary.name} pending (settles {p.secondary.settles_on}).")
            else:
                add_ref(
                    sid,
                    f"{p.secondary.name}: {p.secondary.numerator} of {p.secondary.denominator} ({p.secondary.value}%).",
                )
        for did in p.delivery_ids[:2]:
            d = next((x for x in pkt.deliveries if x.delivery_id == did), None)
            if d:
                add_ref(
                    did,
                    f"{d.ad_id} ran in {d.scope_id} on {d.delivery_date}: ${d.spend_usd:g} spend, {d.impressions} impressions, {d.clicks} clicks.",
                )

    for cmp in pkt.ab_comparisons:
        add_ref(cmp.comparison_id, f"Completed A/B comparison across {len(cmp.arms)} arms (reported {cmp.reported_on}).")

    for seg in pkt.video_segments[:4]:
        add_ref(
            seg.segment_report_id,
            f"{seg.ad_id} segment {seg.timestamp_range}: {seg.playbacks_at_start} starts, {seg.cta_clicks or 0} CTA clicks.",
        )

    # Always emit verified facts for any delivery_XX explicitly referenced in the question
    scope_by_id = {s.scope_id: s for s in pkt.scopes}
    del_by_id = {d.delivery_id: d for d in pkt.deliveries}
    peer_by_did = {pb.delivery.delivery_id: pb for pb in pkt.peer_benchmarks}
    for did in _DELIVERY_ID_RE.findall(req.question):
        if did in del_by_id:
            d = del_by_id[did]
            sc = scope_by_id.get(d.scope_id)
            elig_lbl = "eligible" if (sc and sc.eligible == 1) else "ineligible"
            loc = (sc.region or sc.country) if sc else d.scope_id
            add_ref(
                did,
                f"Reference delivery {did}: {d.ad_id} ran in {d.scope_id} ({elig_lbl} {loc}) on {d.delivery_date}, ${d.spend_usd:g} spend, {d.impressions} impressions, {d.clicks} clicks.",
            )
        elif did in peer_by_did:
            pb = peer_by_did[did]
            add_ref(
                did,
                f"Peer delivery {did}: {pb.ad.ad_id} ({pb.ad.brand}) in {pb.scope.scope_id} ({pb.scope.region or pb.scope.country}) on {pb.delivery.delivery_date}, ${pb.delivery.spend_usd:g} spend.",
            )

    return refs


def _wants_proposed_test(question: str) -> bool:
    q = question.lower()
    return any(
        k in q
        for k in (
            "propose",
            "recommend a follow-up",
            "follow-up",
            "design a",
            "controlled test",
            "what to test next",
            "future test",
            "creative test",
            "a/b test",
            "experiment",
            "test that",
            "compare cta clicks",
            "opening edit",
            "opening-shot test",
        )
    )


def _wants_creative_rec(question: str) -> bool:
    q = question.lower()
    return any(
        k in q
        for k in (
            "creative",
            "opening",
            "timestamp",
            "copy",
            "sentence",
            "video",
            "image",
            "still",
            "brief",
            "edit",
            "peer",
            "cta",
            "wording",
        )
    )


def _build_grounded_proposed_comparison(
    pkt: CaseEvidencePacket,
    creative_recs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build an evidence-grounded proposed A/B comparison referencing real ads, scenes, copy, and scopes."""
    req = pkt.request
    q_ads = _AD_ID_RE.findall(req.question)
    cr_list = creative_recs or []
    target_ad = (
        next((a for a in q_ads if a in pkt.ads_by_id), None)
        or (cr_list[0].get("ad_variant_id") if cr_list else None)
        or (pkt.plan.allocations[0].ad_variant_id if pkt.plan.allocations else None)
        or next((p.ad_variant_id for p in pkt.placements if p.eligible), None)
        or next(iter(pkt.ads_by_id.keys()), "ad_variant")
    )
    ad = pkt.ads_by_id.get(target_ad)
    media = pkt.media_descriptors.get(target_ad)

    target_scope_id = (
        pkt.plan.allocations[0].scope.scope_id
        if pkt.plan.allocations
        else next((s.scope_id for s in pkt.scopes if s.eligible == 1), None)
    )
    scope = next((s for s in pkt.scopes if s.scope_id == target_scope_id), None)
    loc = (scope.region or scope.country) if scope else "target market"
    plat = f"{scope.platform}/{scope.channel}" if scope else "placement"
    aud = scope.audience if scope else "eligible audience"
    cta_lbl = ad.cta if (ad and ad.cta) else "CTA"

    copy_raw = (ad.ad_copy or "").strip() if ad else ""
    copy_snippet = (copy_raw.split(".")[0][:65].strip() if copy_raw else "")
    ad_segs = [s for s in pkt.video_segments if s.ad_id == target_ad] or list(pkt.video_segments)
    best_seg = max(
        ad_segs,
        key=lambda s: (s.cta_clicks_per_100_starts or 0.0, -s.segment_start_ms),
        default=None,
    )

    cr0 = next((c for c in cr_list if c.get("proposed_change")), None)
    if cr0 is not None:
        ref_txt = cr0.get("reference") or copy_snippet or cr0.get("element", "baseline")
        arm_a = f"A: Current {target_ad} ({str(ref_txt)[:65]})"
        arm_b = f"B: {target_ad} edit ({str(cr0['proposed_change'])[:85]})"
        varied = [f"{cr0.get('element', 'creative element')} ({cr0.get('reference') or 'isolated edit'})"]
    elif best_seg is not None:
        arm_a = f"A: Current {target_ad} opening"
        arm_b = (
            f"B: {target_ad} opening leading with {best_seg.timestamp_range} "
            f"({best_seg.cta_clicks_per_100_starts or 0:.2f} CTA clicks/100 starts)"
        )
        varied = [f"video opening segment ({best_seg.timestamp_range} moved to 00:00)"]
    elif pkt.peer_benchmarks:
        pb = pkt.peer_benchmarks[0]
        arm_a = f"A: Current {target_ad} ('{copy_snippet or target_ad}')"
        arm_b = f"B: {target_ad} testing single angle inspired by {pb.ad.brand} ({pb.ad.ad_id})"
        varied = [f"single creative message adapted from {pb.ad.brand} ({pb.ad.ad_id})"]
    elif pkt.ab_comparisons:
        last_cmp = pkt.ab_comparisons[-1]
        chg = last_cmp.arms[-1].changed_element[:70] if last_cmp.arms else "isolated creative element"
        arm_a = f"A: Control {target_ad} ('{copy_snippet or target_ad}')"
        arm_b = f"B: {target_ad} isolating single variable from {last_cmp.comparison_id}"
        varied = [f"isolated single element ({chg})"]
    else:
        scene_hint = (
            media.key_scenes[0]["timestamp"]
            if (media and media.key_scenes)
            else (media.visual_summary[:55] if media else "opening element")
        )
        is_vid = bool(media and media.media_type == "video")
        arm_a = f"A: Current {target_ad} ('{copy_snippet or scene_hint}')"
        arm_b = (
            f"B: {target_ad} testing revised {'opening scene (' + scene_hint + ')' if is_vid else 'opening copy line'}"
        )
        varied = [f"{target_ad} {'opening scene' if is_vid else 'opening copy line'}"]

    held_fixed = [
        f"audience ({aud})",
        f"placement ({loc} {plat})",
        f"CTA ({cta_lbl})",
        "offer and equal arm spend",
    ]
    prop: dict[str, Any] = {
        "status": "proposed",
        "comparison_id": None,
        "arms": [arm_a, arm_b],
        "varied": varied,
        "held_fixed": held_fixed,
        "decision_rule": (
            f"Switch to B on {target_ad} only if it improves {req.objective} and "
            f"{req.secondary_metric} stays {req.secondary_operator} {req.secondary_limit_pct:g}% after both arms settle."
        ),
    }
    if pkt.test_feasibility is not None:
        if pkt.test_feasibility.estimated_cost_usd is not None:
            prop["estimated_cost_usd"] = _clean_or_float(pkt.test_feasibility.estimated_cost_usd)
            prop["available_for_test_usd"] = _clean_or_float(pkt.test_feasibility.available_for_test_usd)
            prop["fits_budget"] = pkt.test_feasibility.fits_budget
        if pkt.test_feasibility.fits_deadline is not None:
            prop["fits_deadline"] = pkt.test_feasibility.fits_deadline
    return prop


def _synthesize_deterministic(pkt: CaseEvidencePacket) -> dict[str, Any]:
    """Deterministic fallback synthesis for comparisons, creative recs, and rationale."""
    req = pkt.request
    comparisons: list[dict[str, Any]] = []
    creative_recs: list[dict[str, Any]] = []

    for cmp in pkt.ab_comparisons:
        arm_ids = [a.arm_id for a in cmp.arms]
        varied = [cmp.arms[0].changed_element] if cmp.arms else []
        held_fixed = [cmp.arms[0].held_fixed] if cmp.arms else []
        arm_notes = []
        for a in cmp.arms:
            p_str = f"{a.pooled_primary_value}" if a.pooled_primary_value is not None else a.pooled_primary_status
            s_str = (
                f"{a.pooled_secondary_value}% ({'passes' if a.pooled_meets_limit else 'fails'} {req.secondary_limit_pct:g}%)"
                if a.pooled_secondary_value is not None
                else a.pooled_secondary_status
            )
            pool_tag = "" if a.pooling_valid else " [pooling invalid across deliveries]"
            arm_notes.append(
                f"{a.arm_id} ({','.join(a.ad_ids)}): spend ${a.pooled_spend_usd:g}, outcomes {a.pooled_qualifying_outcomes}, primary={p_str}, secondary={s_str}{pool_tag}"
            )
        comparisons.append(
            {
                "status": "analyzed",
                "comparison_id": cmp.comparison_id,
                "arms": arm_ids,
                "varied": varied,
                "held_fixed": held_fixed,
                "finding": "; ".join(arm_notes),
            }
        )

    best_seg = max(
        pkt.video_segments,
        key=lambda s: (s.cta_clicks_per_100_starts or 0.0, -(s.segment_start_ms)),
        default=None,
    )

    if _wants_creative_rec(req.question):
        winner_ad = pkt.plan.allocations[0].ad_variant_id if pkt.plan.allocations else None
        if best_seg is not None:
            creative_recs.append(
                {
                    "ad_variant_id": best_seg.ad_id,
                    "element": "video opening",
                    "reference": best_seg.timestamp_range,
                    "proposed_change": (
                        f"Test moving the {best_seg.timestamp_range} segment to the opening frame "
                        f"({best_seg.cta_clicks or 0} CTA clicks across {best_seg.playbacks_at_start} starts, "
                        f"{best_seg.cta_clicks_per_100_starts or 0:.2f} per 100 starts)."
                    ),
                    "source_id": best_seg.segment_report_id,
                }
            )
        elif winner_ad and winner_ad in pkt.ads_by_id:
            ad = pkt.ads_by_id[winner_ad]
            creative_recs.append(
                {
                    "ad_variant_id": winner_ad,
                    "element": "ad copy / visual",
                    "reference": (ad.ad_copy or "")[:120] or None,
                    "proposed_change": f"Test a focused single-variable variation on {winner_ad} keeping audience, offer, and CTA fixed.",
                    "source_id": winner_ad,
                }
            )

    if _wants_proposed_test(req.question) or pkt.test_feasibility is not None:
        comparisons.append(_build_grounded_proposed_comparison(pkt, creative_recs))

    # Concise rationale
    if pkt.plan.allocations:
        alloc_desc = ", ".join(
            f"{a.ad_variant_id} in {a.scope.scope_id} (${a.allocation_usd})"
            for a in pkt.plan.allocations
        )
        rat_parts = [f"Allocate {alloc_desc}; ${pkt.plan.unallocated_budget_usd} remains unallocated."]
    else:
        rat_parts = [f"Leave the full ${req.budget_usd:g} budget unallocated because no eligible placement meets {req.objective} and {req.secondary_metric} {req.secondary_operator} {req.secondary_limit_pct:g}% by {req.as_of}."]

    pending_cnt = sum(
        1 for p in pkt.placements if p.eligible and (p.primary.status == "pending" or p.secondary.status == "pending")
    )
    if pending_cnt:
        rat_parts.append(f"{pending_cnt} placement(s) remain pending at cutoff {req.as_of} and cannot justify spend today.")
    if pkt.test_feasibility and pkt.test_feasibility.notes:
        rat_parts.extend(pkt.test_feasibility.notes)

    return {
        "creative_recommendations": creative_recs,
        "comparisons": comparisons,
        "extra_evidence_notes": [],
        "rationale": " ".join(rat_parts),
    }


def _clean_or_float(v: float) -> float | int:
    if abs(v - round(v)) < 1e-9:
        return int(round(v))
    return round(v, 2)


def _compact_evidence_for_llm(pkt: CaseEvidencePacket) -> str:
    """Serialize a token-lean JSON evidence packet for the LLM."""
    import math

    relevant_ad_ids = {p.ad_variant_id for p in pkt.placements}
    for pb in pkt.peer_benchmarks:
        relevant_ad_ids.add(pb.ad.ad_id)
    for cmp in pkt.ab_comparisons:
        for arm in cmp.arms:
            relevant_ad_ids.update(arm.ad_ids)

    placement_dicts = []
    for p in pkt.placements:
        outcomes_per_100 = (
            round(100.0 * p.qualifying_outcomes / p.spend_usd, 2)
            if p.qualifying_outcomes is not None and p.spend_usd > 0
            else None
        )
        max_tol = (
            math.floor(p.secondary.denominator * p.secondary.limit / 100.0)
            if p.secondary.denominator is not None and p.secondary.operator == "<="
            else None
        )
        placement_dicts.append(
            {
                "ad_variant_id": p.ad_variant_id,
                "scope_id": p.scope_id,
                "eligible": p.eligible,
                "effective_cap_usd": p.effective_cap_usd,
                "spend_usd": p.spend_usd,
                "qualifying_outcomes": p.qualifying_outcomes,
                "outcomes_per_100_usd": outcomes_per_100,
                "max_tolerated_secondary_count": max_tol,
                "primary": p.primary.model_dump(),
                "secondary": p.secondary.model_dump(),
                "active_limit": p.active_limit.model_dump() if p.active_limit else None,
                "projected_outcomes": p.projected_outcomes,
                "projected_net_value": p.projected_net_value,
            }
        )

    mentioned_dids = _DELIVERY_ID_RE.findall(pkt.request.question)
    del_by_id = {d.delivery_id: d for d in pkt.deliveries}
    scope_by_id = {s.scope_id: s for s in pkt.scopes}
    placement_by_pair = {(p.ad_variant_id, p.scope_id): p for p in pkt.placements}
    referenced_deliveries = []
    peer_by_did = {pb.delivery.delivery_id: pb for pb in pkt.peer_benchmarks}
    for did in mentioned_dids:
        if did in del_by_id:
            d = del_by_id[did]
            sc = scope_by_id.get(d.scope_id)
            pl = placement_by_pair.get((d.ad_id, d.scope_id))
            referenced_deliveries.append(
                {
                    "delivery_id": did,
                    "ad_id": d.ad_id,
                    "scope_id": d.scope_id,
                    "eligible": bool(sc and sc.eligible == 1),
                    "region": sc.region if sc else None,
                    "audience": sc.audience if sc else None,
                    "spend_usd": d.spend_usd,
                    "qualifying_outcomes": pl.qualifying_outcomes if pl else None,
                    "primary": pl.primary.model_dump() if pl else None,
                    "secondary": pl.secondary.model_dump() if pl else None,
                }
            )
        elif did in peer_by_did:
            pb = peer_by_did[did]
            referenced_deliveries.append(
                {
                    "delivery_id": did,
                    "ad_id": pb.ad.ad_id,
                    "ad_source": "peer",
                    "brand": pb.ad.brand,
                    "scope_id": pb.scope.scope_id,
                    "eligible": False,
                    "region": pb.scope.region,
                    "country": pb.scope.country,
                    "outcome_event": pb.outcome_event,
                    "cost_per_outcome": pb.cost_per_outcome,
                    "secondary_value": pb.secondary_value,
                }
            )

    payload = {
        "request": pkt.request.model_dump(),
        "brief_summary": pkt.brief.markdown[:500],
        "referenced_deliveries": referenced_deliveries,
        "scopes": [
            {
                "scope_id": s.scope_id,
                "country": s.country,
                "region": s.region,
                "audience": s.audience,
                "platform": s.platform,
                "channel": s.channel,
                "language": s.language,
                "eligible": s.eligible,
                "max_spend_usd": s.max_spend_usd,
            }
            for s in pkt.scopes
        ],
        "verified_allocations": [a.model_dump() for a in pkt.plan.allocations],
        "unallocated_budget_usd": pkt.plan.unallocated_budget_usd,
        "placements": placement_dicts,
        "ads": {
            aid: {
                "ad_source": ad.ad_source,
                "brand": ad.brand,
                "ad_copy": ad.ad_copy,
                "cta": ad.cta,
                "media_summary": pkt.media_descriptors[aid].visual_summary
                if aid in pkt.media_descriptors
                else None,
                "on_screen_text": pkt.media_descriptors[aid].on_screen_text
                if aid in pkt.media_descriptors
                else [],
                "audio_summary": pkt.media_descriptors[aid].audio_summary
                if aid in pkt.media_descriptors
                else "",
                "key_scenes": pkt.media_descriptors[aid].key_scenes
                if aid in pkt.media_descriptors
                else [],
            }
            for aid, ad in pkt.ads_by_id.items()
            if aid in relevant_ad_ids
        },
        "ab_comparisons": [c.model_dump() for c in pkt.ab_comparisons],
        "video_segments": [s.model_dump() for s in pkt.video_segments],
        "peer_benchmarks": [
            {
                "ad_id": pb.ad.ad_id,
                "brand": pb.ad.brand,
                "ad_copy": pb.ad.ad_copy,
                "country": pb.scope.country,
                "region": pb.scope.region,
                "audience": pb.scope.audience,
                "outcome_event": pb.outcome_event,
                "cost_per_outcome": pb.cost_per_outcome,
                "secondary_value": pb.secondary_value,
                "comparable_notes": pb.comparable_notes,
            }
            for pb in pkt.peer_benchmarks
        ],
        "test_feasibility": pkt.test_feasibility.model_dump() if pkt.test_feasibility else None,
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def verify_and_repair_output(
    pkt: CaseEvidencePacket,
    raw_synthesis: dict[str, Any],
) -> tuple[CaseOutputRow, list[str]]:
    """Enforce deterministic contracts, filter invalid citations, and repair feasibility fields."""
    repairs: list[str] = []

    decision_metrics = _build_decision_metrics_json(pkt)
    refs = _build_deterministic_evidence_refs(pkt)
    seen_refs = {r.source_id for r in refs}

    del_true_scope: dict[str, str] = {d.delivery_id: d.scope_id for d in pkt.deliveries}
    for pb in pkt.peer_benchmarks:
        del_true_scope[pb.delivery.delivery_id] = pb.scope.scope_id

    for extra in raw_synthesis.get("extra_evidence_notes") or []:
        sid = str(extra.get("source_id", "")).strip()
        detail = str(extra.get("detail", "")).strip()
        if sid in pkt.allowed_source_ids and detail and sid not in seen_refs:
            if sid.startswith("delivery_") and sid in del_true_scope:
                true_sc = del_true_scope[sid]
                mentioned_scopes = _SCOPE_ID_RE.findall(detail)
                if mentioned_scopes and true_sc not in mentioned_scopes:
                    repairs.append(
                        f"Dropped delivery ref '{sid}' citing wrong scope {mentioned_scopes} (true {true_sc})."
                    )
                    continue
            seen_refs.add(sid)
            refs.append(EvidenceRefOut(source_id=sid, detail=detail))
        elif sid and sid not in pkt.allowed_source_ids:
            repairs.append(f"Dropped unverified source_id '{sid}'.")

    # Sanitize creative recommendations and ground timestamped citations in video-segment_* or media scenes
    seg_by_id = {s.segment_report_id: s for s in pkt.video_segments}
    creative_recs: list[dict[str, Any]] = []
    for item in raw_synthesis.get("creative_recommendations") or []:
        if not isinstance(item, dict):
            continue
        ad_id = item.get("ad_variant_id")
        if ad_id is not None and ad_id not in pkt.ads_by_id:
            repairs.append(f"Nullified unknown creative ad_variant_id '{ad_id}'.")
            ad_id = None
        src = item.get("source_id")
        if src is not None and src not in pkt.allowed_source_ids:
            repairs.append(f"Removed unknown creative source_id '{src}'.")
            src = None

        ref_val = str(item.get("reference")).strip() if item.get("reference") else None
        proposed_txt = str(item.get("proposed_change") or "")
        ts_bounds = _parse_ts_bounds_ms(ref_val or "") or _parse_ts_bounds_ms(proposed_txt)

        if src and src in seg_by_id:
            exact_range = seg_by_id[src].timestamp_range
            if ref_val != exact_range:
                repairs.append(
                    f"Aligned video segment reference '{ref_val}' to '{exact_range}' for {src}."
                )
                ref_val = exact_range
        elif ts_bounds is not None:
            # Timestamp cited without a video-segment_* source_id
            ad_segs = [s for s in pkt.video_segments if ad_id is None or s.ad_id == ad_id]
            if not ad_segs and pkt.video_segments:
                ad_segs = list(pkt.video_segments)
            if ad_segs:
                best_seg = max(
                    ad_segs,
                    key=lambda s: (
                        _overlap_ms(ts_bounds, (s.segment_start_ms, s.segment_end_ms)),
                        s.cta_clicks_per_100_starts or 0.0,
                    ),
                )
                repairs.append(
                    f"Mapped timestamped creative source '{src}' ({ref_val}) to {best_seg.segment_report_id} ({best_seg.timestamp_range})."
                )
                src = best_seg.segment_report_id
                ref_val = best_seg.timestamp_range
                if ad_id is None:
                    ad_id = best_seg.ad_id
            else:
                # No video_segment_metrics rows exist for this ad/case; ground in ad_XX media scenes
                if ad_id and ad_id in pkt.media_descriptors:
                    scenes = pkt.media_descriptors[ad_id].key_scenes
                    if src != ad_id:
                        repairs.append(f"Aligned creative source '{src}' to media asset '{ad_id}'.")
                        src = ad_id
                    valid_scene_ts = [sc.get("timestamp", "") for sc in scenes if sc.get("timestamp")]
                    if ref_val and ref_val not in valid_scene_ts and valid_scene_ts:
                        best_sc = max(
                            valid_scene_ts,
                            key=lambda ts: _overlap_ms(
                                ts_bounds, _parse_ts_bounds_ms(ts) or (0, 0)
                            ),
                        )
                        repairs.append(
                            f"Aligned media timestamp '{ref_val}' to observed scene '{best_sc}' on {ad_id}."
                        )
                        ref_val = best_sc
                    elif not valid_scene_ts and ref_val and _TS_RANGE_RE.search(ref_val):
                        repairs.append(f"Removed ungrounded timestamp '{ref_val}' (no segment evidence).")
                        ref_val = None
                elif ref_val and _TS_RANGE_RE.search(ref_val):
                    repairs.append(f"Removed ungrounded timestamp '{ref_val}' (no segment evidence).")
                    ref_val = None

        cleaned = {
            "ad_variant_id": ad_id,
            "element": str(item.get("element") or "creative"),
            "proposed_change": proposed_txt,
        }
        if ref_val:
            cleaned["reference"] = ref_val
        if item.get("reason"):
            cleaned["reason"] = str(item["reason"])
        if src:
            cleaned["source_id"] = src
        if cleaned["proposed_change"]:
            creative_recs.append(cleaned)

    # Sanitize comparisons and enforce deterministic feasibility fields
    comparisons: list[dict[str, Any]] = []
    valid_cmp_ids = {c.comparison_id for c in pkt.ab_comparisons}
    for comp in raw_synthesis.get("comparisons") or []:
        if not isinstance(comp, dict):
            continue
        status = comp.get("status")
        if status not in ("analyzed", "proposed"):
            continue
        cmp_id = comp.get("comparison_id")
        if status == "analyzed" and cmp_id not in valid_cmp_ids:
            repairs.append(f"Dropped unverified analyzed comparison_id '{cmp_id}'.")
            continue
        if status == "proposed":
            cmp_id = None

        entry: dict[str, Any] = {
            "status": status,
            "comparison_id": cmp_id,
            "arms": [str(x) for x in (comp.get("arms") or [])],
            "varied": [str(x) for x in (comp.get("varied") or [])],
            "held_fixed": [str(x) for x in (comp.get("held_fixed") or [])],
        }
        if status == "analyzed":
            entry["finding"] = str(comp.get("finding") or "")
        else:
            arms_str = " ".join(entry["arms"]).lower()
            if (
                not entry["arms"]
                or "current control creative" in arms_str
                or "single-variable treatment creative" in arms_str
            ):
                grounded = _build_grounded_proposed_comparison(pkt, creative_recs)
                entry["arms"] = grounded["arms"]
                entry["varied"] = grounded["varied"]
                entry["held_fixed"] = grounded["held_fixed"]
                repairs.append("Replaced generic proposed-test arms with grounded creative/scope details.")
            entry["decision_rule"] = str(
                comp.get("decision_rule")
                or f"Switch if primary objective improves and {pkt.request.secondary_metric} remains {pkt.request.secondary_operator} {pkt.request.secondary_limit_pct:g}%."
            )
            if pkt.test_feasibility is not None:
                if pkt.test_feasibility.estimated_cost_usd is not None:
                    entry["estimated_cost_usd"] = _clean_or_float(pkt.test_feasibility.estimated_cost_usd)
                    entry["available_for_test_usd"] = _clean_or_float(pkt.test_feasibility.available_for_test_usd)
                    entry["fits_budget"] = pkt.test_feasibility.fits_budget
                if pkt.test_feasibility.fits_deadline is not None:
                    entry["fits_deadline"] = pkt.test_feasibility.fits_deadline
        comparisons.append(entry)

    # Ensure every visible analyzed A/B test is represented and proposed test is present when requested
    represented_cmps = {c.get("comparison_id") for c in comparisons if c.get("status") == "analyzed"}
    for cmp in pkt.ab_comparisons:
        if cmp.comparison_id not in represented_cmps:
            repairs.append(f"Inserted missing analyzed comparison {cmp.comparison_id}.")
            det = _synthesize_deterministic(pkt)
            for dc in det["comparisons"]:
                if dc.get("comparison_id") == cmp.comparison_id:
                    comparisons.insert(0, dc)

    if (_wants_proposed_test(pkt.request.question) or pkt.test_feasibility is not None) and not any(
        c.get("status") == "proposed" for c in comparisons
    ):
        repairs.append("Inserted grounded proposed comparison from evidence packet.")
        comparisons.append(_build_grounded_proposed_comparison(pkt, creative_recs))

    rationale = str(raw_synthesis.get("rationale") or "").strip()
    if not rationale:
        rationale = _synthesize_deterministic(pkt)["rationale"]
        repairs.append("Fallback rationale applied.")
    else:
        for m_del in list(_DELIVERY_ID_RE.finditer(rationale)):
            did_tok = m_del.group(1) if m_del.lastindex else m_del.group(0)
            if did_tok in del_true_scope:
                true_sc = del_true_scope[did_tok]
                win_start = max(0, m_del.start() - 40)
                win_end = min(len(rationale), m_del.end() + 60)
                window_txt = rationale[win_start:win_end]
                bad_scopes = [sc for sc in _SCOPE_ID_RE.findall(window_txt) if sc != true_sc]
                if bad_scopes:
                    # Replace mismatched "delivery_X in scope_Y" reference cleanly
                    fixed_win = window_txt
                    for bsc in bad_scopes:
                        fixed_win = fixed_win.replace(f"{did_tok} in {bsc}", f"{bsc}")
                    if fixed_win == window_txt:
                        fixed_win = window_txt.replace(did_tok, f"{did_tok} ({true_sc})")
                    rationale = rationale[:win_start] + fixed_win + rationale[win_end:]
                    repairs.append(
                        f"Fixed rationale delivery-scope mismatch for {did_tok} (true {true_sc}, removed {bad_scopes})."
                    )

    row = CaseOutputRow(
        case_id=pkt.request.case_id,
        allocations=pkt.plan.allocations,
        unallocated_budget_usd=pkt.plan.unallocated_budget_usd,
        decision_metrics=decision_metrics,
        creative_recommendations=creative_recs,
        comparisons=comparisons,
        evidence_refs=refs,
        rationale=rationale,
    )
    return row, repairs


def run_case(
    req: MarketingRequest,
    repo: DatasetRepository,
    media_index: dict[str, MediaAssetDescriptor],
    llm: CachedLLMClient,
    traces_dir: Path | None = DEFAULT_TRACES_DIR,
) -> CaseOutputRow:
    """Run full agent pipeline for a single MarketingRequest and persist trace."""
    pkt = gather_case_evidence(req, repo, media_index)
    llm_meta: dict[str, Any] = {"provider": llm.provider, "model": llm.model, "used_live_llm": False}

    if llm.is_live_llm:
        user_prompt = f"EVIDENCE_PACKET:\n{_compact_evidence_for_llm(pkt)}"
        try:
            res = llm.generate_json(SYSTEM_PROMPT, user_prompt)
            raw_synthesis = json.loads(res.text)
            llm_meta.update(
                {
                    "used_live_llm": True,
                    "input_tokens": res.input_tokens,
                    "output_tokens": res.output_tokens,
                    "cached": res.cached,
                }
            )
        except Exception as exc:  # noqa: BLE001
            raw_synthesis = _synthesize_deterministic(pkt)
            llm_meta["fallback_error"] = str(exc)
    else:
        raw_synthesis = _synthesize_deterministic(pkt)
        llm.ledger.record("deterministic", "deterministic-engine", 0, 0, cached=False)

    row, repairs = verify_and_repair_output(pkt, raw_synthesis)

    if traces_dir is not None:
        traces_dir.mkdir(parents=True, exist_ok=True)
        trace_payload = {
            "case_id": req.case_id,
            "campaign_id": req.campaign_id,
            "as_of": req.as_of,
            "tool_calls": pkt.tool_trace,
            "llm": llm_meta,
            "repairs": repairs,
            "output": row.to_csv_dict(),
        }
        (traces_dir / f"{req.case_id}.json").write_text(
            json.dumps(trace_payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    return row


def run_cases_batch(
    requests: list[MarketingRequest],
    repo: DatasetRepository,
    media_index: dict[str, MediaAssetDescriptor],
    llm: CachedLLMClient,
    batch_size: int = 5,
    traces_dir: Path | None = DEFAULT_TRACES_DIR,
) -> list[CaseOutputRow]:
    """Process requests in batches (for token & RPM efficiency) with per-case fallback."""
    if not llm.is_live_llm or batch_size <= 1:
        return [
            run_case(req=r, repo=repo, media_index=media_index, llm=llm, traces_dir=traces_dir)
            for r in requests
        ]

    results: list[CaseOutputRow] = []
    for i in range(0, len(requests), batch_size):
        chunk = requests[i : i + batch_size]
        packets = [gather_case_evidence(r, repo, media_index) for r in chunk]
        batch_items = [
            f"CASE {pkt.request.case_id}:\n{_compact_evidence_for_llm(pkt)}"
            for pkt in packets
        ]
        batch_prompt = (
            "Process EACH case below independently using only its own EVIDENCE_PACKET. "
            "Return ONLY a JSON object mapping each case_id to its structured response object "
            "(matching the schema with keys creative_recommendations, comparisons, extra_evidence_notes, rationale).\n\n"
            + "\n\n".join(batch_items)
        )

        parsed_map: dict[str, dict[str, Any]] = {}
        batch_meta: dict[str, Any] = {
            "provider": llm.provider,
            "model": llm.model,
            "batch_size": len(chunk),
        }
        try:
            res = llm.generate_json(SYSTEM_PROMPT, batch_prompt)
            raw_obj = json.loads(res.text)
            if isinstance(raw_obj, dict):
                parsed_map = {str(k): v for k, v in raw_obj.items() if isinstance(v, dict)}
            batch_meta.update(
                {
                    "used_live_llm": True,
                    "batch_input_tokens": res.input_tokens,
                    "batch_output_tokens": res.output_tokens,
                    "cached": res.cached,
                }
            )
        except Exception as exc:  # noqa: BLE001
            batch_meta["batch_error"] = str(exc)

        # If a batch failed to parse, retry in smaller 2-case sub-batches so valid JSON succeeds
        if "batch_error" in batch_meta and len(packets) > 2:
            sub_parsed: dict[str, dict[str, Any]] = {}
            for s_idx in range(0, len(packets), 2):
                sub_pkts = packets[s_idx : s_idx + 2]
                sub_prompt = (
                    "Process EACH case below independently using only its own EVIDENCE_PACKET. "
                    "Return ONLY a JSON object mapping each case_id to its structured response object.\n\n"
                    + "\n\n".join(
                        f"CASE {sp.request.case_id}:\n{_compact_evidence_for_llm(sp)}"
                        for sp in sub_pkts
                    )
                )
                try:
                    sres = llm.generate_json(SYSTEM_PROMPT, sub_prompt)
                    sobj = json.loads(sres.text)
                    if isinstance(sobj, dict):
                        for k, v in sobj.items():
                            if isinstance(v, dict):
                                sub_parsed[str(k)] = v
                except Exception:  # noqa: BLE001
                    pass
            if sub_parsed:
                parsed_map.update(sub_parsed)

        for pkt in packets:
            cid = pkt.request.case_id
            case_llm_meta = dict(batch_meta)
            raw_syn = parsed_map.get(cid)
            if raw_syn is not None and "batch_error" in case_llm_meta:
                case_llm_meta["used_live_llm"] = True
                case_llm_meta["recovered_via_subbatch"] = True
            if raw_syn is None:
                try:
                    res1 = llm.generate_json(
                        SYSTEM_PROMPT, f"EVIDENCE_PACKET:\n{_compact_evidence_for_llm(pkt)}"
                    )
                    raw_syn = json.loads(res1.text)
                    case_llm_meta = {
                        "provider": llm.provider,
                        "model": llm.model,
                        "used_live_llm": True,
                        "input_tokens": res1.input_tokens,
                        "output_tokens": res1.output_tokens,
                        "cached": res1.cached,
                    }
                except Exception as exc1:  # noqa: BLE001
                    raw_syn = _synthesize_deterministic(pkt)
                    case_llm_meta["used_live_llm"] = False
                    case_llm_meta["fallback_error"] = str(exc1)

            row, repairs = verify_and_repair_output(pkt, raw_syn)
            if traces_dir is not None:
                traces_dir.mkdir(parents=True, exist_ok=True)
                trace_payload = {
                    "case_id": cid,
                    "campaign_id": pkt.request.campaign_id,
                    "as_of": pkt.request.as_of,
                    "tool_calls": pkt.tool_trace,
                    "llm": case_llm_meta,
                    "repairs": repairs,
                    "output": row.to_csv_dict(),
                }
                (traces_dir / f"{cid}.json").write_text(
                    json.dumps(trace_payload, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            results.append(row)
            if len(results) % 50 == 0 or len(results) == len(requests):
                print(f"[agent] Processed {len(results)}/{len(requests)} cases", flush=True)
    return results


def _agentic_tool_declarations() -> list[dict[str, Any]]:
    """Gemini function-calling declarations for autonomous evidence retrieval."""
    return [
        {
            "name": "get_campaign_brief",
            "description": "Retrieve the client campaign brief markdown.",
            "parameters": {"type": "OBJECT", "properties": {}, "required": []},
        },
        {
            "name": "query_placements_and_metrics",
            "description": "Query scopes, deliveries, cutoff-filtered outcomes/secondary rates, caps, and optimal allocations.",
            "parameters": {"type": "OBJECT", "properties": {}, "required": []},
        },
        {
            "name": "query_ab_comparisons",
            "description": "Retrieve completed A/B comparisons visible by as_of with pooling validity checks.",
            "parameters": {"type": "OBJECT", "properties": {}, "required": []},
        },
        {
            "name": "query_video_segments",
            "description": "Retrieve video_segment_metrics playback & CTA engagement windows visible by as_of.",
            "parameters": {"type": "OBJECT", "properties": {}, "required": []},
        },
        {
            "name": "inspect_creative_assets",
            "description": "Inspect ad copy, CTAs, and multimodal visual/audio/scene descriptors.",
            "parameters": {"type": "OBJECT", "properties": {}, "required": []},
        },
        {
            "name": "evaluate_test_feasibility",
            "description": "Compute test budget, slot inventory, and deadline feasibility.",
            "parameters": {"type": "OBJECT", "properties": {}, "required": []},
        },
    ]


def run_case_agentic(
    req: MarketingRequest,
    repo: DatasetRepository,
    media_index: dict[str, MediaAssetDescriptor],
    llm: CachedLLMClient,
    traces_dir: Path | None = DEFAULT_TRACES_DIR,
    max_turns: int = 5,
) -> CaseOutputRow:
    """Multi-turn Gemini function-calling agent loop with deterministic verification."""
    if llm.provider != "gemini" or not llm.is_live_llm:
        return run_case(req=req, repo=repo, media_index=media_index, llm=llm, traces_dir=traces_dir)

    import urllib.request

    pkt = gather_case_evidence(req, repo, media_index)
    tool_outputs = {
        "get_campaign_brief": pkt.brief.markdown[:800],
        "query_placements_and_metrics": {
            "allocations": [a.model_dump() for a in pkt.plan.allocations],
            "unallocated_budget_usd": pkt.plan.unallocated_budget_usd,
            "placements": [p.model_dump() for p in pkt.placements],
        },
        "query_ab_comparisons": [c.model_dump() for c in pkt.ab_comparisons],
        "query_video_segments": [s.model_dump() for s in pkt.video_segments],
        "inspect_creative_assets": {
            aid: {
                "ad_copy": ad.ad_copy,
                "cta": ad.cta,
                "media": pkt.media_descriptors[aid].model_dump()
                if aid in pkt.media_descriptors
                else None,
            }
            for aid, ad in pkt.ads_by_id.items()
        },
        "evaluate_test_feasibility": pkt.test_feasibility.model_dump()
        if pkt.test_feasibility
        else None,
    }

    contents: list[dict[str, Any]] = [
        {
            "role": "user",
            "parts": [
                {
                    "text": (
                        f"Solve {req.case_id} ({req.campaign_id}, as_of={req.as_of}, budget=${req.budget_usd:g}, "
                        f"objective={req.objective}, secondary={req.secondary_metric} {req.secondary_operator} {req.secondary_limit_pct:g}%).\n"
                        f"Question: {req.question}\n"
                        "Call the relevant tools first, then return the final JSON object."
                    )
                }
            ],
        }
    ]
    executed_tools: list[dict[str, Any]] = []
    total_in = 0
    total_out = 0
    raw_synthesis: dict[str, Any] | None = None
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{llm.model}:generateContent?key={llm.api_key}"
    )

    try:
        for _ in range(max_turns):
            body = json.dumps(
                {
                    "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                    "contents": contents,
                    "tools": [{"functionDeclarations": _agentic_tool_declarations()}],
                    "generationConfig": {"temperature": 0.1},
                }
            ).encode("utf-8")
            http_req = urllib.request.Request(
                url, data=body, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(http_req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            um = data.get("usageMetadata", {})
            inp = int(um.get("promptTokenCount", 0))
            out = int(um.get("candidatesTokenCount", 0))
            total_in += inp
            total_out += out
            llm.ledger.record("gemini", llm.model, inp, out, cached=False)

            cand_content = data["candidates"][0]["content"]
            contents.append(cand_content)
            parts = cand_content.get("parts") or []
            fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if fn_calls:
                fn_responses = []
                for fc in fn_calls:
                    fname = fc["name"]
                    fresult = tool_outputs.get(fname, {"error": f"Unknown tool {fname}"})
                    executed_tools.append({"tool": fname, "args": fc.get("args", {}), "result": "ok"})
                    fn_responses.append(
                        {
                            "functionResponse": {
                                "name": fname,
                                "response": {"content": fresult},
                            }
                        }
                    )
                contents.append({"role": "user", "parts": fn_responses})
                continue

            text = "".join(p.get("text", "") for p in parts).strip()
            if text.startswith("```"):
                text = text.strip("`").lstrip("json").strip()
            raw_synthesis = json.loads(text)
            break
    except Exception as exc:  # noqa: BLE001
        raw_synthesis = _synthesize_deterministic(pkt)
        executed_tools.append({"tool": "fallback_error", "error": str(exc)})

    if raw_synthesis is None:
        raw_synthesis = _synthesize_deterministic(pkt)

    row, repairs = verify_and_repair_output(pkt, raw_synthesis)
    if traces_dir is not None:
        traces_dir.mkdir(parents=True, exist_ok=True)
        trace_payload = {
            "case_id": req.case_id,
            "campaign_id": req.campaign_id,
            "as_of": req.as_of,
            "tool_calls": pkt.tool_trace,
            "agentic_tool_calls": executed_tools,
            "llm": {
                "provider": llm.provider,
                "model": llm.model,
                "used_live_llm": True,
                "agentic_mode": True,
                "input_tokens": total_in,
                "output_tokens": total_out,
            },
            "repairs": repairs,
            "output": row.to_csv_dict(),
        }
        (traces_dir / f"{req.case_id}.json").write_text(
            json.dumps(trace_payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    return row
