"""Whole-agent evaluator checking Evidence, Reasoning, and Decision invariants."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from evaluation.independent_audit import audit_output_against_raw_tables
from orchestrate.ab_analysis import analyze_case_ab_tests, evaluate_test_feasibility
from orchestrate.allocator import optimize_allocations
from orchestrate.creative import get_case_video_segments, get_peer_benchmarks
from orchestrate.db import DatasetRepository
from orchestrate.metrics import evaluate_case_placements
from orchestrate.models import MarketingRequest

VerdictStatus = Literal["PASS", "FAIL"]


@dataclass
class CaseEvalResult:
    case_id: str
    campaign_id: str
    as_of: str
    verdict: VerdictStatus
    evidence_pass: bool
    reasoning_pass: bool
    decision_pass: bool
    steps_checked: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _check_evidence(
    req: MarketingRequest,
    row: dict[str, str],
    trace: dict[str, Any] | None,
    repo: DatasetRepository,
    allowed_ids: set[str],
    expected_brief_path: str,
) -> tuple[bool, list[str], list[str]]:
    failures: list[str] = []
    steps: list[str] = []

    if trace is None:
        failures.append("Missing agent trace file for case.")
        return False, steps, failures

    tool_calls = trace.get("tool_calls") or []
    tool_names = [t.get("tool") for t in tool_calls]
    if "get_campaign_brief" not in tool_names:
        failures.append("Trace missing campaign brief retrieval.")
    else:
        brief_call = next(t for t in tool_calls if t.get("tool") == "get_campaign_brief")
        if brief_call.get("result") != expected_brief_path:
            failures.append(
                f"Brief path mismatch: got {brief_call.get('result')}, expected {expected_brief_path}."
            )
    if "query_placements_and_metrics" not in tool_names:
        failures.append("Trace missing placement & metric retrieval.")
    else:
        pm_call = next(t for t in tool_calls if t.get("tool") == "query_placements_and_metrics")
        if (pm_call.get("args") or {}).get("as_of") != req.as_of:
            failures.append(
                f"Cutoff mismatch in trace: {(pm_call.get('args') or {}).get('as_of')} != {req.as_of}."
            )

    try:
        refs = json.loads(row["evidence_refs_json"])
    except Exception as exc:  # noqa: BLE001
        failures.append(f"Invalid evidence_refs_json: {exc}")
        return False, steps, failures

    if not isinstance(refs, list) or not refs:
        failures.append("evidence_refs_json is empty.")
    else:
        for ref in refs:
            sid = ref.get("source_id")
            if not sid or sid not in allowed_ids:
                failures.append(f"Cited source_id '{sid}' is not valid/visible at as_of={req.as_of}.")

    steps.append(f"brief={expected_brief_path}")
    steps.append(f"cutoff={req.as_of}")
    steps.append(f"refs={len(refs) if isinstance(refs, list) else 0}")
    return not failures, steps, failures


def _check_reasoning(
    req: MarketingRequest,
    row: dict[str, str],
    placements: list[Any],
    ab_cmps: list[Any],
    video_segs: list[Any],
    feasibility: Any,
) -> tuple[bool, list[str], list[str]]:
    failures: list[str] = []
    steps: list[str] = []

    try:
        dm_list = json.loads(row["decision_metrics_json"])
        cr_list = json.loads(row["creative_recommendations_json"])
        cmp_list = json.loads(row["comparisons_json"])
    except Exception as exc:  # noqa: BLE001
        failures.append(f"Invalid JSON in reasoning columns: {exc}")
        return False, steps, failures

    if not isinstance(dm_list, list) or not isinstance(cr_list, list) or not isinstance(cmp_list, list):
        failures.append("Reasoning JSON columns must be arrays.")
        return False, steps, failures

    # Verify metrics match deterministic SQLite calculations
    expected_by_pair = {(p.ad_variant_id, p.scope_id): p for p in placements if p.eligible}
    got_pairs: set[tuple[str, str]] = set()
    for dm in dm_list:
        pair = (dm.get("ad_variant_id"), (dm.get("scope") or {}).get("scope_id"))
        got_pairs.add(pair)
        if pair not in expected_by_pair:
            failures.append(f"decision_metrics_json includes ineligible/unknown pair {pair}.")
            continue
        exp_p = expected_by_pair[pair]
        p_obj = dm.get("primary") or {}
        s_obj = dm.get("secondary") or {}
        if p_obj.get("status") != exp_p.primary.status or p_obj.get("value") != exp_p.primary.value:
            failures.append(
                f"Primary metric mismatch for {pair}: got {p_obj}, expected status={exp_p.primary.status} value={exp_p.primary.value}."
            )
        if (
            s_obj.get("status") != exp_p.secondary.status
            or s_obj.get("value") != exp_p.secondary.value
            or s_obj.get("meets_limit") != exp_p.secondary.meets_limit
        ):
            failures.append(
                f"Secondary metric mismatch for {pair}: got {s_obj}, expected status={exp_p.secondary.status} value={exp_p.secondary.value} meets={exp_p.secondary.meets_limit}."
            )

    missing_pairs = set(expected_by_pair.keys()) - got_pairs
    if missing_pairs:
        failures.append(f"decision_metrics_json missing eligible pairs: {sorted(missing_pairs)}.")

    # Verify creative recommendations reference valid timestamp/segment or creative
    valid_ranges = {s.timestamp_range for s in video_segs}
    for cr in cr_list:
        ref_txt = cr.get("reference")
        src = cr.get("source_id")
        if src and src.startswith("video-segment_") and ref_txt and valid_ranges:
            if ref_txt not in valid_ranges:
                failures.append(
                    f"Creative recommendation timestamp '{ref_txt}' not in measured segments {sorted(valid_ranges)}."
                )

    # Verify A/B comparisons & test feasibility
    expected_cmp_ids = {c.comparison_id for c in ab_cmps}
    seen_cmp_ids = set()
    for comp in cmp_list:
        st = comp.get("status")
        if st == "analyzed":
            cid = comp.get("comparison_id")
            if cid not in expected_cmp_ids:
                failures.append(f"Analyzed comparison '{cid}' not visible at as_of={req.as_of}.")
            else:
                seen_cmp_ids.add(cid)
        elif st == "proposed":
            if comp.get("comparison_id") is not None:
                failures.append("Proposed comparison must have comparison_id=null.")
            if not comp.get("decision_rule"):
                failures.append("Proposed comparison missing decision_rule.")
            if feasibility is not None and feasibility.estimated_cost_usd is not None:
                if comp.get("estimated_cost_usd") != (
                    int(round(feasibility.estimated_cost_usd))
                    if abs(feasibility.estimated_cost_usd - round(feasibility.estimated_cost_usd)) < 1e-9
                    else round(feasibility.estimated_cost_usd, 2)
                ):
                    failures.append(
                        f"Proposed test estimated_cost_usd mismatch: got {comp.get('estimated_cost_usd')}, expected {feasibility.estimated_cost_usd}."
                    )
                if comp.get("fits_budget") != feasibility.fits_budget:
                    failures.append(
                        f"Proposed test fits_budget mismatch: got {comp.get('fits_budget')}, expected {feasibility.fits_budget}."
                    )
            if feasibility is not None and feasibility.fits_deadline is not None:
                if comp.get("fits_deadline") != feasibility.fits_deadline:
                    failures.append(
                        f"Proposed test fits_deadline mismatch: got {comp.get('fits_deadline')}, expected {feasibility.fits_deadline}."
                    )

    if not (row.get("rationale") or "").strip():
        failures.append("Empty rationale.")

    steps.append(f"metrics_checked={len(dm_list)}")
    steps.append(f"ab_tests={len(seen_cmp_ids)}/{len(expected_cmp_ids)}")
    steps.append(f"creative_recs={len(cr_list)}")
    return not failures, steps, failures


def _check_decision(
    req: MarketingRequest,
    row: dict[str, str],
    scopes: list[Any],
    placements: list[Any],
    expected_plan: Any,
) -> tuple[bool, list[str], list[str]]:
    failures: list[str] = []
    steps: list[str] = []

    try:
        allocs = json.loads(row["allocations_json"])
        unalloc = float(row["unallocated_budget_usd"])
    except Exception as exc:  # noqa: BLE001
        failures.append(f"Invalid allocations_json or unallocated_budget_usd: {exc}")
        return False, steps, failures

    if not isinstance(allocs, list):
        failures.append("allocations_json must be a JSON array.")
        return False, steps, failures

    scope_map = {s.scope_id: s for s in scopes}
    placement_map = {(p.ad_variant_id, p.scope_id): p for p in placements}
    scope_spend: dict[str, float] = {}
    total_alloc = 0.0

    for a in allocs:
        ad_id = a.get("ad_variant_id")
        sid = (a.get("scope") or {}).get("scope_id")
        amt = float(a.get("allocation_usd", 0.0))
        total_alloc += amt
        if amt <= 0:
            failures.append(f"Non-positive allocation {amt} for {(ad_id, sid)}.")
        sc = scope_map.get(sid)
        if sc is None or sc.eligible != 1:
            failures.append(f"Allocation targets ineligible or unknown scope '{sid}'.")
        pl = placement_map.get((ad_id, sid))
        if pl is None:
            failures.append(f"Allocation targets unknown placement {(ad_id, sid)}.")
            continue
        if pl.secondary.status != "confirmed" or pl.secondary.meets_limit is not True:
            failures.append(
                f"Allocation {(ad_id, sid)} violates or lacks confirmed secondary limit ({pl.secondary.status}, meets={pl.secondary.meets_limit})."
            )
        if pl.primary.status not in ("confirmed", "projected"):
            failures.append(
                f"Allocation {(ad_id, sid)} uses unsettled primary status '{pl.primary.status}'."
            )
        if pl.ad_max_spend_usd is not None and amt > pl.ad_max_spend_usd + 1e-6:
            failures.append(
                f"Allocation {(ad_id, sid)} ${amt} exceeds ad cap ${pl.ad_max_spend_usd}."
            )
        scope_spend[sid] = scope_spend.get(sid, 0.0) + amt

    for sid, sp in scope_spend.items():
        sc = scope_map.get(sid)
        if sc and sc.max_spend_usd is not None and sp > sc.max_spend_usd + 1e-6:
            failures.append(f"Scope '{sid}' total spend ${sp} exceeds cap ${sc.max_spend_usd}.")

    if abs(total_alloc + unalloc - req.budget_usd) > 1e-5:
        failures.append(
            f"Budget reconciliation mismatch: alloc=${total_alloc} + unalloc=${unalloc} != budget=${req.budget_usd}."
        )
    if unalloc < -1e-6:
        failures.append(f"Negative unallocated_budget_usd: {unalloc}.")

    # Objective-optimality parity check against deterministic optimizer
    got_alloc_map = {
        (a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id")): float(a.get("allocation_usd", 0.0))
        for a in allocs
    }
    exp_alloc_map = {
        (a.ad_variant_id, a.scope.scope_id): float(a.allocation_usd)
        for a in expected_plan.allocations
    }
    if got_alloc_map != exp_alloc_map:
        failures.append(
            f"Allocation differs from optimal deterministic plan: got={got_alloc_map}, expected={exp_alloc_map}."
        )

    steps.append(f"alloc=${total_alloc:g}/${req.budget_usd:g}")
    steps.append(f"unalloc=${unalloc:g}")
    return not failures, steps, failures


def evaluate_run(
    output_csv: Path,
    traces_dir: Path,
    repo: DatasetRepository | None = None,
    sample: bool = False,
) -> list[CaseEvalResult]:
    """Evaluate every case in output_csv against dataset ground truth, traces, and independent raw SQL audit."""
    repo = repo or DatasetRepository()
    requests = repo.load_requests(sample=sample)
    raw_audit = audit_output_against_raw_tables(
        output_csv=output_csv,
        dataset_dir=repo.paths.dataset_dir,
        sample=sample,
    )

    with output_csv.open("r", encoding="utf-8", newline="") as f:
        rows_by_id = {r["case_id"]: r for r in csv.DictReader(f)}

    results: list[CaseEvalResult] = []
    for req in requests:
        row = rows_by_id.get(req.case_id)
        if row is None:
            results.append(
                CaseEvalResult(
                    case_id=req.case_id,
                    campaign_id=req.campaign_id,
                    as_of=req.as_of,
                    verdict="FAIL",
                    evidence_pass=False,
                    reasoning_pass=False,
                    decision_pass=False,
                    failures=["Missing case_id row in output CSV."],
                )
            )
            continue

        trace_path = traces_dir / f"{req.case_id}.json"
        trace = (
            json.loads(trace_path.read_text(encoding="utf-8"))
            if trace_path.exists()
            else None
        )

        brief = repo.get_brief(req.campaign_id)
        scopes, placements = evaluate_case_placements(req, repo)
        plan = optimize_allocations(req, scopes, placements)
        scope_ids = [s.scope_id for s in scopes]
        deliveries = repo.get_deliveries(scope_ids, req.as_of)
        del_ids = [d.delivery_id for d in deliveries]
        ab_cmps = analyze_case_ab_tests(req, del_ids, repo)
        video_segs = get_case_video_segments(deliveries, req.as_of, repo)
        active_limits = [p.active_limit for p in placements if p.active_limit is not None]
        feasibility = evaluate_test_feasibility(
            req, float(plan.unallocated_budget_usd), active_limits
        )
        ads_by_id = repo.get_ads_for_campaign(req.campaign_id)

        allowed_ids: set[str] = {req.case_id}
        allowed_ids.update(scope_ids)
        allowed_ids.update(del_ids)
        allowed_ids.update(ads_by_id.keys())
        for p in placements:
            if p.active_limit:
                allowed_ids.add(p.active_limit.limit_id)
            allowed_ids.update(p.outcome_report_ids)
            allowed_ids.update(p.secondary_report_ids)
        for c in ab_cmps:
            allowed_ids.add(c.comparison_id)
            for arm in c.arms:
                allowed_ids.update(arm.delivery_ids)
                for d in arm.deliveries:
                    if d.outcome_report_id:
                        allowed_ids.add(d.outcome_report_id)
                    if d.secondary_report_id:
                        allowed_ids.add(d.secondary_report_id)
        for seg in video_segs:
            allowed_ids.add(seg.segment_report_id)
        for pb in get_peer_benchmarks(req, scopes, repo):
            allowed_ids.add(pb.ad.ad_id)
            allowed_ids.add(pb.scope.scope_id)
            allowed_ids.add(pb.delivery.delivery_id)
            if pb.outcome_report_id:
                allowed_ids.add(pb.outcome_report_id)
            if pb.secondary_report_id:
                allowed_ids.add(pb.secondary_report_id)

        ev_ok, ev_steps, ev_fail = _check_evidence(
            req, row, trace, repo, allowed_ids, brief.file_path
        )
        re_ok, re_steps, re_fail = _check_reasoning(
            req, row, placements, ab_cmps, video_segs, feasibility
        )
        de_ok, de_steps, de_fail = _check_decision(req, row, scopes, placements, plan)
        raw_res = raw_audit.get(req.case_id)
        raw_ok = raw_res.passed if raw_res else False
        raw_fails = raw_res.failures if raw_res else ["Missing independent raw audit result."]

        all_ok = ev_ok and re_ok and de_ok and raw_ok
        results.append(
            CaseEvalResult(
                case_id=req.case_id,
                campaign_id=req.campaign_id,
                as_of=req.as_of,
                verdict="PASS" if all_ok else "FAIL",
                evidence_pass=ev_ok and raw_ok,
                reasoning_pass=re_ok and raw_ok,
                decision_pass=de_ok and raw_ok,
                steps_checked=ev_steps + re_steps + de_steps + [f"raw_audit={'PASS' if raw_ok else 'FAIL'}"],
                failures=ev_fail + re_fail + de_fail + raw_fails,
            )
        )

    return results


def render_evaluation_markdown(results: list[CaseEvalResult]) -> str:
    """Render evaluation/evaluation.md with summary and one verdict per case_id."""
    total = len(results)
    passed = sum(1 for r in results if r.verdict == "PASS")
    failed = total - passed
    ev_pass = sum(1 for r in results if r.evidence_pass)
    re_pass = sum(1 for r in results if r.reasoning_pass)
    de_pass = sum(1 for r in results if r.decision_pass)

    lines = [
        "# Whole-Agent Evaluation Report",
        "",
        "## Summary",
        "",
        f"- **Cases evaluated:** {total}",
        f"- **Overall PASS:** {passed} / {total}",
        f"- **Overall FAIL:** {failed} / {total}",
        f"- **Evidence checks passed:** {ev_pass} / {total}",
        f"- **Reasoning checks passed:** {re_pass} / {total}",
        f"- **Decision checks passed:** {de_pass} / {total}",
        "",
        "## Per-Case Verdicts",
        "",
        "| case_id | campaign_id | as_of | verdict | evidence | reasoning | decision | reason_and_steps |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        ev_s = "PASS" if r.evidence_pass else "FAIL"
        re_s = "PASS" if r.reasoning_pass else "FAIL"
        de_s = "PASS" if r.decision_pass else "FAIL"
        detail = (
            "; ".join(r.failures)
            if r.failures
            else "All evidence, reasoning, and decision checks passed (" + ", ".join(r.steps_checked) + ")"
        )
        detail = detail.replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| {r.case_id} | {r.campaign_id} | {r.as_of} | {r.verdict} | {ev_s} | {re_s} | {de_s} | {detail} |"
        )
    lines.append("")
    return "\n".join(lines)
