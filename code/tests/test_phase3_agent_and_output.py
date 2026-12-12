"""Phase 3 tests for agent pipeline, self-repair verifier, usage ledger, traces, and CSV contract."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

import main as cli_main
from orchestrate.agent import gather_case_evidence, verify_and_repair_output
from orchestrate.config import DatasetPaths
from orchestrate.db import DatasetRepository
from orchestrate.llm_client import UsageLedger
from orchestrate.media_index import build_media_index


def test_sample_cli_generates_contract_compliant_csv_and_traces(tmp_path: Path) -> None:
    out_csv = tmp_path / "sample_out.csv"
    traces_dir = tmp_path / "traces"

    rc = cli_main.main(
        [
            "--sample",
            "--provider",
            "deterministic",
            "--output",
            str(out_csv),
            "--traces-dir",
            str(traces_dir),
            "--usage-ledger",
            str(tmp_path / "usage_ledger.json"),
        ]
    )
    assert rc == 0
    assert out_csv.exists()

    raw_bytes = out_csv.read_bytes()
    assert b"\r\n" not in raw_bytes, "CSV must use LF line endings, not CRLF"

    expected_header = DatasetPaths().dataset_dir / "output.csv"
    exp_cols = expected_header.read_text(encoding="utf-8").strip().split(",")

    with out_csv.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == exp_cols
        rows = list(reader)

    assert len(rows) == 37

    with DatasetPaths().sample_output_csv.open("r", encoding="utf-8", newline="") as f:
        gt = {r["case_id"]: r for r in csv.DictReader(f)}

    json_cols = [
        "allocations_json",
        "decision_metrics_json",
        "creative_recommendations_json",
        "comparisons_json",
        "evidence_refs_json",
    ]
    for r in rows:
        cid = r["case_id"]
        assert cid in gt
        for col in json_cols:
            assert "\n" not in r[col]
            parsed = json.loads(r[col])
            assert isinstance(parsed, list)

        # Allocations & unallocated budget must match sample ground truth
        got_allocs = {
            (a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"])
            for a in json.loads(r["allocations_json"])
        }
        exp_allocs = {
            (a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"])
            for a in json.loads(gt[cid]["allocations_json"])
        }
        assert got_allocs == exp_allocs
        assert float(r["unallocated_budget_usd"]) == float(gt[cid]["unallocated_budget_usd"])
        assert len(json.loads(r["evidence_refs_json"])) > 0
        assert len(r["rationale"]) > 10

        trace_file = traces_dir / f"{cid}.json"
        assert trace_file.exists()
        trace = json.loads(trace_file.read_text(encoding="utf-8"))
        assert len(trace["tool_calls"]) >= 6


def test_verifier_repairs_hallucinated_ids_and_enforces_feasibility(tmp_path: Path) -> None:
    repo = DatasetRepository()
    samples = {r.case_id: r for r in repo.load_requests(sample=True)}
    media_idx = build_media_index(repo=repo, cache_path=tmp_path / "m.json", enrich_with_llm=False)

    pkt = gather_case_evidence(samples["case_636"], repo, media_idx)
    bad_llm_output = {
        "creative_recommendations": [
            {
                "ad_variant_id": "ad_999",
                "element": "second sentence",
                "proposed_change": "Clarify expected output comparison.",
                "source_id": "fake-source_404",
            }
        ],
        "comparisons": [
            {
                "status": "analyzed",
                "comparison_id": "ab-test_999",
                "arms": ["A", "B"],
                "varied": ["x"],
                "held_fixed": ["y"],
                "finding": "Hallucinated test",
            },
            {
                "status": "proposed",
                "comparison_id": "should-be-null",
                "arms": ["A", "B"],
                "varied": ["verification wording"],
                "held_fixed": ["audience", "CTA"],
                "decision_rule": "Switch if cost per verified workflow drops and failures <= 6%.",
            },
        ],
        "extra_evidence_notes": [
            {"source_id": "hallucinated_id", "detail": "Not real"},
            {"source_id": "ad_139", "detail": "Original copy wording."},
        ],
        "rationale": "Keep ad_139 and run the $50 test out of $60 remaining.",
    }

    repaired, repairs = verify_and_repair_output(pkt, bad_llm_output)
    assert any("fake-source_404" in x for x in repairs)
    assert any("ad_999" in x for x in repairs)
    assert any("ab-test_999" in x for x in repairs)
    assert any("hallucinated_id" in x for x in repairs)

    # Creative rec survived with ad_variant_id nullified & fake source_id removed
    assert repaired.creative_recommendations[0]["ad_variant_id"] is None
    assert "source_id" not in repaired.creative_recommendations[0]

    # Hallucinated analyzed comparison dropped; proposed test got deterministic feasibility
    assert len(repaired.comparisons) == 1
    prop = repaired.comparisons[0]
    assert prop["status"] == "proposed"
    assert prop["comparison_id"] is None
    assert prop["estimated_cost_usd"] == 50
    assert prop["available_for_test_usd"] == 60
    assert prop["fits_budget"] is True

    # Real extra evidence kept, fake dropped
    ref_ids = {r.source_id for r in repaired.evidence_refs}
    assert "ad_139" in ref_ids
    assert "hallucinated_id" not in ref_ids


def test_usage_ledger_accounting(tmp_path: Path) -> None:
    ledger = UsageLedger(requests_count=2, mode="gemini")
    ledger.record("gemini", "gemini-2.5-flash", 1000, 500, cached=False)
    ledger.record("gemini", "gemini-2.5-flash", 800, 400, cached=True)
    totals = ledger.totals()
    assert totals["total_calls"] == 1
    assert totals["total_cache_hits"] == 1
    assert totals["total_tokens"] == 2700
    assert totals["avg_tokens_per_request"] == 1350.0
    out_p = tmp_path / "ledger.json"
    ledger.save(out_p)
    assert json.loads(out_p.read_text(encoding="utf-8"))["totals"]["total_calls"] == 1
