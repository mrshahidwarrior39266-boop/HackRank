"""Regression tests for all judge-reported defects, independent raw audit, and agentic tool loop."""

from __future__ import annotations

import csv
import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from evaluation.independent_audit import audit_output_against_raw_tables
from orchestrate.ab_analysis import evaluate_test_feasibility
from orchestrate.agent import (
    gather_case_evidence,
    run_case_agentic,
    verify_and_repair_output,
)
from orchestrate.allocator import optimize_allocations
from orchestrate.db import DatasetRepository
from orchestrate.llm_client import CachedLLMClient
from orchestrate.media_index import build_media_index
from orchestrate.metrics import evaluate_case_placements


def test_feasibility_case50_case433_case459() -> None:
    repo = DatasetRepository()
    reqs = {r.case_id: r for r in repo.load_requests(sample=False)}

    # case_50: 2*22 + 6 setup = 50, Jan 28 + 1d + 2d = Jan 31 <= Jan 31
    sc50, pl50 = evaluate_case_placements(reqs["case_50"], repo)
    plan50 = optimize_allocations(reqs["case_50"], sc50, pl50)
    f50 = evaluate_test_feasibility(
        reqs["case_50"],
        float(plan50.unallocated_budget_usd),
        [p.active_limit for p in pl50 if p.active_limit],
    )
    assert f50 is not None
    assert f50.estimated_cost_usd == 50.0
    assert f50.fits_budget is True
    assert f50.fits_deadline is True

    # case_433: Accelerated ($22, 1d+2d=Feb 25 <= Feb 25) is chosen over Standard (Feb 26)
    sc433, pl433 = evaluate_case_placements(reqs["case_433"], repo)
    plan433 = optimize_allocations(reqs["case_433"], sc433, pl433)
    f433 = evaluate_test_feasibility(
        reqs["case_433"],
        float(plan433.unallocated_budget_usd),
        [p.active_limit for p in pl433 if p.active_limit],
    )
    assert f433 is not None
    assert f433.selected_slot_name == "Accelerated"
    assert f433.estimated_cost_usd == 22.0
    assert f433.fits_budget is True
    assert f433.fits_deadline is True

    # case_459: Accelerated short on inventory (13 < 16), Standard misses Feb 25 (Feb 26)
    sc459, pl459 = evaluate_case_placements(reqs["case_459"], repo)
    plan459 = optimize_allocations(reqs["case_459"], sc459, pl459)
    f459 = evaluate_test_feasibility(
        reqs["case_459"],
        float(plan459.unallocated_budget_usd),
        [p.active_limit for p in pl459 if p.active_limit],
    )
    assert f459 is not None
    assert f459.selected_slot_name is None
    assert f459.estimated_cost_usd == 28.0
    assert f459.fits_budget is True
    assert f459.fits_deadline is False


def test_case73_delivery_scope_and_timestamp_citation_repairs(tmp_path: Path) -> None:
    repo = DatasetRepository()
    reqs = {r.case_id: r for r in repo.load_requests(sample=False)}
    idx = build_media_index(repo=repo, cache_path=tmp_path / "m.json", enrich_with_llm=False)

    # case_73: delivery_1988 must accurately cite scope_1099 (ineligible), never scope_1100
    pkt73 = gather_case_evidence(reqs["case_73"], repo, idx)
    row73, _ = verify_and_repair_output(
        pkt73,
        {
            "creative_recommendations": [],
            "comparisons": [],
            "extra_evidence_notes": [
                {"source_id": "delivery_1988", "detail": "Wrong claim for scope_1100."}
            ],
            "rationale": "Fund ad_135 in scope_1100; delivery_1988 is from ineligible scope_1099.",
        },
    )
    del_1988_refs = [r for r in row73.evidence_refs if r.source_id == "delivery_1988"]
    assert len(del_1988_refs) == 1
    assert "scope_1099" in del_1988_refs[0].detail
    assert "scope_1100" not in del_1988_refs[0].detail

    # case_86: has video_segment_metrics -> timestamped creative citing ad-limit_867 gets mapped to video-segment_*
    pkt86 = gather_case_evidence(reqs["case_86"], repo, idx)
    row86, repairs86 = verify_and_repair_output(
        pkt86,
        {
            "creative_recommendations": [
                {
                    "ad_variant_id": "ad_208",
                    "element": "opening shot",
                    "proposed_change": "Move stronger segment to 00:00–00:01.",
                    "reference": "00:00–00:01",
                    "source_id": "ad-limit_867",
                }
            ],
            "comparisons": [],
            "extra_evidence_notes": [],
            "rationale": "Test video opening.",
        },
    )
    assert row86.creative_recommendations[0]["source_id"].startswith("video-segment_")
    assert any("Mapped timestamped creative source" in rep for rep in repairs86)


def test_independent_raw_audit_catches_all_defect_classes(tmp_path: Path) -> None:
    repo = DatasetRepository()
    samples = repo.load_requests(sample=True)
    # Build minimal valid CSV for case_01 then mutate to test independent_audit
    idx = build_media_index(repo=repo, cache_path=tmp_path / "m.json", enrich_with_llm=False)
    pkt = gather_case_evidence(samples[0], repo, idx)
    row, _ = verify_and_repair_output(
        pkt,
        {
            "creative_recommendations": [
                {
                    "ad_variant_id": "ad_13",
                    "element": "opening",
                    "proposed_change": "Move 00:03–00:04 shot up front.",
                    "reference": "00:03–00:04",
                    "source_id": "ad_13",  # intentionally wrong source_id (should be video-segment_02)
                }
            ],
            "comparisons": [],
            "extra_evidence_notes": [],
            "rationale": "Test",
        },
    )
    # Override source_id back to wrong ad_13 to test independent_audit catches it
    d = row.to_csv_dict()
    cr = json.loads(d["creative_recommendations_json"])
    cr[0]["source_id"] = "ad_13"
    d["creative_recommendations_json"] = json.dumps(cr)

    csv_p = tmp_path / "out.csv"
    with csv_p.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(d.keys()), lineterminator="\n")
        w.writeheader()
        w.writerow(d)

    res = audit_output_against_raw_tables(csv_p, repo.paths.dataset_dir, sample=True)
    assert not res["case_01"].passed
    assert any("video-segment_*" in msg for msg in res["case_01"].failures)


def test_agentic_tool_calling_loop_with_mock(tmp_path: Path) -> None:
    repo = DatasetRepository()
    req = repo.load_requests(sample=True)[0]
    idx = build_media_index(repo=repo, cache_path=tmp_path / "m.json", enrich_with_llm=False)
    llm = CachedLLMClient(provider="deterministic", cache_db=tmp_path / "c.sqlite")
    llm.provider = "gemini"
    llm.model = "gemini-2.5-flash"
    llm.api_key = "fake-key"

    turn_responses = [
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [{"functionCall": {"name": "query_placements_and_metrics", "args": {}}}],
                    }
                }
            ],
            "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 30},
        },
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "creative_recommendations": [],
                                        "comparisons": [],
                                        "extra_evidence_notes": [],
                                        "rationale": "Agentic tool-calling synthesis verified.",
                                    }
                                )
                            }
                        ],
                    }
                }
            ],
            "usageMetadata": {"promptTokenCount": 350, "candidatesTokenCount": 80},
        },
    ]

    class FakeResp:
        def __init__(self, payload: dict) -> None:
            self._b = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._b

        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *args) -> None:
            return None

    with patch("urllib.request.urlopen", side_effect=[FakeResp(turn_responses[0]), FakeResp(turn_responses[1])]):
        out = run_case_agentic(req, repo, idx, llm, traces_dir=tmp_path / "traces")

    assert out.rationale == "Agentic tool-calling synthesis verified."
    trace = json.loads((tmp_path / "traces" / "case_01.json").read_text(encoding="utf-8"))
    assert trace["llm"]["agentic_mode"] is True
    assert trace["agentic_tool_calls"][0]["tool"] == "query_placements_and_metrics"


def test_outcome_floor_and_single_creative_and_seed_media(tmp_path: Path) -> None:
    repo = DatasetRepository()
    reqs = {r.case_id: r for r in repo.load_requests(sample=False)}

    # Test outcome floor enforcement on a synthetic threshold higher than an ad's outcomes
    req_floor = reqs["case_43"].model_copy(
        update={
            "question": "Require at least 15 confirmed outcomes before funding an unproven option."
        }
    )
    sc43, pl43 = evaluate_case_placements(req_floor, repo)
    plan43 = optimize_allocations(req_floor, sc43, pl43)
    # ad_41 has 20 outcomes (>=15), ad_42 has 11 (<15) -> only ad_41 is eligible
    assert all(a.ad_variant_id == "ad_41" for a in plan43.allocations)

    # Test single workspace creative rule (case_126)
    sc126, pl126 = evaluate_case_placements(reqs["case_126"], repo)
    plan126 = optimize_allocations(reqs["case_126"], sc126, pl126)
    assert len({a.ad_variant_id for a in plan126.allocations}) <= 1

    # Test media_index loads pre-enriched gemini_multimodal descriptors from seed when cache is absent
    empty_cache = tmp_path / "nonexistent" / "media_index.json"
    idx = build_media_index(repo=repo, cache_path=empty_cache, enrich_with_llm=False)
    assert len(idx) == 88
    assert all(v.enrichment_source == "gemini_multimodal" for v in idx.values())


def test_grounded_proposed_comparison_replaces_generic_arms(tmp_path: Path) -> None:
    repo = DatasetRepository()
    reqs = {r.case_id: r for r in repo.load_requests(sample=False)}
    idx = build_media_index(repo=repo, cache_path=tmp_path / "m.json", enrich_with_llm=False)

    pkt = gather_case_evidence(reqs["case_55"], repo, idx)
    row, repairs = verify_and_repair_output(
        pkt,
        {
            "creative_recommendations": [],
            "comparisons": [
                {
                    "status": "proposed",
                    "comparison_id": None,
                    "arms": ["Current control creative", "Single-variable treatment creative"],
                    "varied": ["generic"],
                    "held_fixed": ["generic"],
                    "decision_rule": "Switch if better.",
                }
            ],
            "extra_evidence_notes": [],
            "rationale": "Test ad_46.",
        },
    )
    assert any("Replaced generic proposed-test arms" in r for r in repairs)
    arms_txt = " ".join(row.comparisons[0]["arms"])
    assert "Current control creative" not in arms_txt
    assert "ad_46" in arms_txt
