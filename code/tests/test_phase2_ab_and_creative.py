"""Phase 2 tests for A/B pooling, test feasibility, video segments, peer benchmarks, and media index."""

from __future__ import annotations

import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from orchestrate.ab_analysis import analyze_case_ab_tests, evaluate_test_feasibility
from orchestrate.allocator import optimize_allocations
from orchestrate.creative import (
    format_timestamp_range,
    get_case_video_segments,
    get_peer_benchmarks,
)
from orchestrate.db import DatasetRepository
from orchestrate.media_index import build_media_index
from orchestrate.metrics import evaluate_case_placements


def test_complete_block_projection_cases() -> None:
    repo = DatasetRepository()
    reqs = {r.case_id: r for r in repo.load_requests(sample=False)}

    s54, p54 = evaluate_case_placements(reqs["case_54"], repo)
    plan54 = optimize_allocations(reqs["case_54"], s54, p54)
    assert [(a.ad_variant_id, float(a.allocation_usd)) for a in plan54.allocations] == [
        ("ad_41", 150.0)
    ]
    assert float(plan54.unallocated_budget_usd) == 10.0

    ad41 = next(p for p in p54 if p.ad_variant_id == "ad_41")
    ad42 = next(p for p in p54 if p.ad_variant_id == "ad_42")
    assert ad41.projected_outcomes == 11
    assert ad42.projected_outcomes == 7


def test_ab_tests_sample_and_pooling_validity() -> None:
    repo = DatasetRepository()
    samples = {r.case_id: r for r in repo.load_requests(sample=True)}
    scored = {r.case_id: r for r in repo.load_requests(sample=False)}

    # case_01 -> ab-test_01
    scopes_01 = repo.get_case_scopes("case_01")
    dels_01 = repo.get_deliveries([s.scope_id for s in scopes_01], samples["case_01"].as_of)
    ab_01 = analyze_case_ab_tests(samples["case_01"], [d.delivery_id for d in dels_01], repo)
    assert len(ab_01) == 1
    assert ab_01[0].comparison_id == "ab-test_01"
    arm_map = {a.arm_id: a for a in ab_01[0].arms}
    assert arm_map["arm_01"].pooled_primary_value == 6.0
    assert arm_map["arm_01"].pooled_secondary_value == 12.0
    assert arm_map["arm_01"].pooled_meets_limit is False
    assert arm_map["arm_02"].pooled_primary_value == 9.0
    assert arm_map["arm_02"].pooled_secondary_value == 4.0
    assert arm_map["arm_02"].pooled_meets_limit is True

    # Multi-delivery valid pooling (ab-test_107) vs contaminated (ab-test_219)
    valid_cmp = None
    invalid_cmp = None
    for req in scored.values():
        sc = repo.get_case_scopes(req.case_id)
        dels = repo.get_deliveries([s.scope_id for s in sc], req.as_of)
        cmps = analyze_case_ab_tests(req, [d.delivery_id for d in dels], repo)
        for c in cmps:
            if c.comparison_id == "ab-test_107":
                valid_cmp = c
            elif c.comparison_id == "ab-test_219":
                invalid_cmp = c
    assert valid_cmp is not None
    assert any(a.pooling_valid and len(a.delivery_ids) > 1 for a in valid_cmp.arms)
    assert invalid_cmp is not None
    assert any((not a.pooling_valid) and len(a.delivery_ids) > 1 for a in invalid_cmp.arms)


def test_test_feasibility_budget_and_deadline() -> None:
    repo = DatasetRepository()
    samples = {r.case_id: r for r in repo.load_requests(sample=True)}
    scored = {r.case_id: r for r in repo.load_requests(sample=False)}

    # case_636 (fits_budget=True, 50 vs 60) and case_637 (fits_budget=False, 50 vs 30)
    for cid, expected_fits in [("case_636", True), ("case_637", False)]:
        req = samples[cid]
        sc, pl = evaluate_case_placements(req, repo)
        plan = optimize_allocations(req, sc, pl)
        limits = [p.active_limit for p in pl if p.active_limit is not None]
        feas = evaluate_test_feasibility(req, float(plan.unallocated_budget_usd), limits)
        assert feas is not None
        assert feas.estimated_cost_usd == 50.0
        assert feas.fits_budget is expected_fits

    # case_121 setup fee: 2 * 27 + 6 = 60
    req121 = scored["case_121"]
    sc121, pl121 = evaluate_case_placements(req121, repo)
    plan121 = optimize_allocations(req121, sc121, pl121)
    feas121 = evaluate_test_feasibility(
        req121, float(plan121.unallocated_budget_usd), [p.active_limit for p in pl121 if p.active_limit]
    )
    assert feas121 is not None
    assert feas121.setup_fee_usd == 6.0
    assert feas121.estimated_cost_usd == 60.0

    # case_138 deadline from ad-limit_22: 2*23=46, start 2026-12-10 + 1d + 2d = 2026-12-13 <= 2026-12-13
    req138 = scored["case_138"]
    sc138, pl138 = evaluate_case_placements(req138, repo)
    plan138 = optimize_allocations(req138, sc138, pl138)
    feas138 = evaluate_test_feasibility(
        req138, float(plan138.unallocated_budget_usd), [p.active_limit for p in pl138 if p.active_limit]
    )
    assert feas138 is not None
    assert feas138.estimated_cost_usd == 46.0
    assert feas138.delivery_days == 1
    assert feas138.review_days == 2
    assert feas138.estimated_result_date == "2026-12-13"
    assert feas138.fits_deadline is True


def test_video_segments_and_peer_benchmarks() -> None:
    assert format_timestamp_range(3000, 4000) == "00:03–00:04"
    assert format_timestamp_range(4000, 7800) == "00:04–00:07.8"

    repo = DatasetRepository()
    samples = {r.case_id: r for r in repo.load_requests(sample=True)}

    sc34 = repo.get_case_scopes("case_34")
    dels34 = repo.get_deliveries([s.scope_id for s in sc34], samples["case_34"].as_of)
    segs34 = get_case_video_segments(dels34, samples["case_34"].as_of, repo)
    assert any(s.timestamp_range == "00:04–00:07.8" and s.cta_clicks == 29 for s in segs34)

    sc01 = repo.get_case_scopes("case_01")
    peers01 = get_peer_benchmarks(samples["case_01"], sc01, repo)
    assert any(p.ad.ad_id == "ad_17" and p.ad.brand == "Dunkin’" for p in peers01)

    sc32 = repo.get_case_scopes("case_32")
    peers32 = get_peer_benchmarks(samples["case_32"], sc32, repo)
    assert not any(p.ad.ad_id == "ad_105" for p in peers32)  # delivery_date 2026-07-15 > as_of 2026-07-12

    scored = {r.case_id: r for r in repo.load_requests(sample=False)}
    sc59 = repo.get_case_scopes("case_59")
    peers59 = get_peer_benchmarks(scored["case_59"], sc59, repo)
    assert any(
        p.ad.ad_id == "ad_105" and any("Different country" in n for n in p.comparable_notes)
        for p in peers59
    )


def test_media_index_caches_all_88_assets(tmp_path: Path) -> None:
    cache_file = tmp_path / "media_index.json"
    idx = build_media_index(cache_path=cache_file, enrich_with_llm=False)
    assert len(idx) == 88
    images = [v for v in idx.values() if v.media_type == "image"]
    videos = [v for v in idx.values() if v.media_type == "video"]
    assert len(images) == 60
    assert len(videos) == 28
    assert all(img.width and img.height for img in images)
    assert all(vid.duration_sec and vid.duration_sec > 0 for vid in videos)

    # Second run hits cache cleanly
    idx2 = build_media_index(cache_path=cache_file, enrich_with_llm=False)
    assert len(idx2) == 88
