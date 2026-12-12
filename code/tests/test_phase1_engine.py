"""Phase 1 verification and calibration tests against the 37 worked sample cases."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from orchestrate.allocator import optimize_allocations
from orchestrate.config import DatasetPaths
from orchestrate.db import DatasetRepository
from orchestrate.metrics import evaluate_case_placements


def _load_sample_expected() -> dict[str, dict]:
    paths = DatasetPaths()
    with paths.sample_output_csv.open("r", encoding="utf-8", newline="") as f:
        return {row["case_id"]: row for row in csv.DictReader(f)}


def test_sample_requests_count_and_briefs() -> None:
    repo = DatasetRepository()
    samples = repo.load_requests(sample=True)
    assert len(samples) == 37
    briefs = repo.load_briefs()
    assert len(briefs) == 30
    for req in samples:
        assert repo.get_brief(req.campaign_id).campaign_id == req.campaign_id


def test_all_37_samples_allocations_and_metrics_match_ground_truth() -> None:
    repo = DatasetRepository()
    samples = repo.load_requests(sample=True)
    expected_map = _load_sample_expected()

    mismatches: list[str] = []
    for req in samples:
        scopes, placements = evaluate_case_placements(req, repo)
        plan = optimize_allocations(req, scopes, placements)

        exp = expected_map[req.case_id]
        exp_allocs = {
            (a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"])
            for a in json.loads(exp["allocations_json"])
        }
        got_allocs = {
            (a.ad_variant_id, a.scope.scope_id): float(a.allocation_usd)
            for a in plan.allocations
        }
        if got_allocs != exp_allocs:
            mismatches.append(
                f"{req.case_id} alloc mismatch: got={got_allocs}, exp={exp_allocs}"
            )

        exp_unalloc = float(exp["unallocated_budget_usd"])
        if abs(float(plan.unallocated_budget_usd) - exp_unalloc) > 1e-6:
            mismatches.append(
                f"{req.case_id} unalloc mismatch: got={plan.unallocated_budget_usd}, exp={exp_unalloc}"
            )

        # Verify every metric in expected decision_metrics_json matches our computed values
        got_by_pair = {(p.ad_variant_id, p.scope_id): p for p in placements}
        for em in json.loads(exp["decision_metrics_json"]):
            key = (em["ad_variant_id"], em["scope"]["scope_id"])
            if key not in got_by_pair:
                mismatches.append(f"{req.case_id} missing metric pair {key}")
                continue
            gp = got_by_pair[key]
            if gp.primary.status != em["primary"]["status"]:
                mismatches.append(
                    f"{req.case_id} {key} primary status got={gp.primary.status}, exp={em['primary']['status']}"
                )
            elif gp.primary.value != em["primary"]["value"]:
                mismatches.append(
                    f"{req.case_id} {key} primary value got={gp.primary.value}, exp={em['primary']['value']}"
                )
            if gp.secondary.status != em["secondary"]["status"]:
                mismatches.append(
                    f"{req.case_id} {key} secondary status got={gp.secondary.status}, exp={em['secondary']['status']}"
                )
            elif gp.secondary.value != em["secondary"]["value"]:
                mismatches.append(
                    f"{req.case_id} {key} secondary value got={gp.secondary.value}, exp={em['secondary']['value']}"
                )
            if gp.secondary.meets_limit != em["secondary"]["meets_limit"]:
                mismatches.append(
                    f"{req.case_id} {key} meets_limit got={gp.secondary.meets_limit}, exp={em['secondary']['meets_limit']}"
                )

    assert not mismatches, "\n".join(mismatches)


def test_500_scored_requests_all_compute_cleanly() -> None:
    repo = DatasetRepository()
    reqs = repo.load_requests(sample=False)
    assert len(reqs) == 500
    for req in reqs:
        scopes, placements = evaluate_case_placements(req, repo)
        plan = optimize_allocations(req, scopes, placements)
        total_alloc = sum(float(a.allocation_usd) for a in plan.allocations)
        assert abs(total_alloc + float(plan.unallocated_budget_usd) - req.budget_usd) < 1e-6
        assert float(plan.unallocated_budget_usd) >= -1e-6
        assert len(placements) > 0, f"{req.case_id} has no placements"


def test_per_ad_question_contributions_and_reservations() -> None:
    repo = DatasetRepository()
    reqs = {r.case_id: r for r in repo.load_requests(sample=False)}

    # case_36 ($22 ad_09 vs $25 ad_11) -> ad_09 wins; case_532 ($18 ad_09 vs $25 ad_11) -> ad_11 wins
    for cid, expected_ad in [("case_36", "ad_09"), ("case_532", "ad_11")]:
        scopes, placements = evaluate_case_placements(reqs[cid], repo)
        plan = optimize_allocations(reqs[cid], scopes, placements)
        assert len(plan.allocations) == 1
        assert plan.allocations[0].ad_variant_id == expected_ad
        assert float(plan.allocations[0].allocation_usd) == 125.0

    # case_59 selects positive reservation alternative ad_101; case_470 leaves all $135 unallocated
    s59, p59 = evaluate_case_placements(reqs["case_59"], repo)
    plan59 = optimize_allocations(reqs["case_59"], s59, p59)
    assert [(a.ad_variant_id, float(a.allocation_usd)) for a in plan59.allocations] == [("ad_101", 135.0)]
    assert float(plan59.unallocated_budget_usd) == 0.0

    s470, p470 = evaluate_case_placements(reqs["case_470"], repo)
    plan470 = optimize_allocations(reqs["case_470"], s470, p470)
    assert plan470.allocations == []
    assert float(plan470.unallocated_budget_usd) == 135.0


def test_multi_delivery_pooling_and_as_of_cutoff() -> None:
    repo = DatasetRepository()
    reqs = {r.case_id: r for r in repo.load_requests(sample=False)}

    # case_412 has scope_135 with two deliveries for ad_146 (delivery_536 & delivery_537)
    _, p412 = evaluate_case_placements(reqs["case_412"], repo)
    ad146 = next(p for p in p412 if p.ad_variant_id == "ad_146" and p.scope_id == "scope_135")
    assert set(ad146.delivery_ids) == {"delivery_536", "delivery_537"}
    assert ad146.spend_usd == 880.16
    assert ad146.qualifying_outcomes == 192
    assert ad146.primary.value == 4.58
    assert ad146.secondary.numerator == 64
    assert ad146.secondary.denominator == 720
    assert ad146.secondary.value == 8.89

    # case_59 has ad-limit_738 reported 2026-07-25 (> as_of 2026-07-24) -> must NOT be selected
    _, p59 = evaluate_case_placements(reqs["case_59"], repo)
    ad101 = next(p for p in p59 if p.ad_variant_id == "ad_101" and p.scope_id == "scope_340")
    assert ad101.active_limit is not None
    assert ad101.active_limit.limit_id == "ad-limit_737"
    assert ad101.signed_contribution_per_order == 9.2

