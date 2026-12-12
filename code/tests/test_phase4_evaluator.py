"""Phase 4 tests for whole-agent evaluator, regression catching, and usage reporting."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

import evaluation.main as eval_main
import main as cli_main
from evaluation.evaluator import evaluate_run
from evaluation.usage_reporter import render_usage_report_markdown
from orchestrate.llm_client import UsageLedger


def test_sample_end_to_end_evaluation_and_usage_report(tmp_path: Path) -> None:
    out_csv = tmp_path / "sample_out.csv"
    traces_dir = tmp_path / "traces"
    ledger_path = tmp_path / "usage_ledger.json"
    eval_md = tmp_path / "evaluation.md"
    usage_md = tmp_path / "usage_report.md"

    rc_agent = cli_main.main(
        [
            "--sample",
            "--provider",
            "deterministic",
            "--output",
            str(out_csv),
            "--traces-dir",
            str(traces_dir),
            "--usage-ledger",
            str(ledger_path),
        ]
    )
    assert rc_agent == 0

    rc_eval = eval_main.main(
        [
            "--sample",
            "--output-csv",
            str(out_csv),
            "--traces-dir",
            str(traces_dir),
            "--ledger",
            str(ledger_path),
            "--eval-md",
            str(eval_md),
            "--usage-md",
            str(usage_md),
        ]
    )
    assert rc_eval == 0
    assert eval_md.exists()
    assert usage_md.exists()

    eval_text = eval_md.read_text(encoding="utf-8")
    assert "Overall PASS:** 37 / 37" in eval_text
    assert "| case_01 |" in eval_text
    assert "| case_637 |" in eval_text

    usage_text = usage_md.read_text(encoding="utf-8")
    assert "Requests in run:** 37" in usage_text
    assert "deterministic-engine" in usage_text


def test_evaluator_catches_injected_regressions(tmp_path: Path) -> None:
    out_csv = tmp_path / "sample_out.csv"
    traces_dir = tmp_path / "traces"
    ledger_path = tmp_path / "usage_ledger.json"

    assert (
        cli_main.main(
            [
                "--sample",
                "--provider",
                "deterministic",
                "--output",
                str(out_csv),
                "--traces-dir",
                str(traces_dir),
                "--usage-ledger",
                str(ledger_path),
            ]
        )
        == 0
    )

    with out_csv.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
        fieldnames = list(rows[0].keys())

    by_id = {r["case_id"]: r for r in rows}

    # 1. Evidence failure: hallucinated/post-cutoff citation in case_01
    refs_01 = json.loads(by_id["case_01"]["evidence_refs_json"])
    refs_01.append({"source_id": "outcome-report_99999", "detail": "Leaked report"})
    by_id["case_01"]["evidence_refs_json"] = json.dumps(refs_01)

    # 2. Decision failure: budget mismatch in case_02
    by_id["case_02"]["unallocated_budget_usd"] = "999"

    # 3. Decision failure: secondary limit violation in case_03 (ad_08 fails 6% limit)
    by_id["case_03"]["allocations_json"] = json.dumps(
        [{"ad_variant_id": "ad_08", "scope": {"scope_id": "scope_76"}, "allocation_usd": 73}]
    )

    # 4. Decision failure: ineligible scope in case_04 (scope_fake)
    by_id["case_04"]["allocations_json"] = json.dumps(
        [{"ad_variant_id": "ad_16", "scope": {"scope_id": "scope_fake"}, "allocation_usd": 81}]
    )

    # 5. Reasoning failure: fabricated video timestamp in case_34
    cr_34 = json.loads(by_id["case_34"]["creative_recommendations_json"])
    cr_34[0]["reference"] = "00:99–01:10"
    by_id["case_34"]["creative_recommendations_json"] = json.dumps(cr_34)

    # 6. Reasoning failure: wrong fits_budget on proposed test in case_636
    cmp_636 = json.loads(by_id["case_636"]["comparisons_json"])
    cmp_636[0]["fits_budget"] = False
    by_id["case_636"]["comparisons_json"] = json.dumps(cmp_636)

    mutated_csv = tmp_path / "mutated.csv"
    with mutated_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow(r)

    results = {r.case_id: r for r in evaluate_run(mutated_csv, traces_dir, sample=True)}

    assert results["case_01"].verdict == "FAIL" and not results["case_01"].evidence_pass
    assert results["case_02"].verdict == "FAIL" and not results["case_02"].decision_pass
    assert results["case_03"].verdict == "FAIL" and not results["case_03"].decision_pass
    assert results["case_04"].verdict == "FAIL" and not results["case_04"].decision_pass
    assert results["case_34"].verdict == "FAIL" and not results["case_34"].reasoning_pass
    assert results["case_636"].verdict == "FAIL" and not results["case_636"].reasoning_pass
    # Unmodified case still passes
    assert results["case_05"].verdict == "PASS"


def test_multi_model_usage_report_markdown() -> None:
    ledger = UsageLedger(requests_count=500, mode="gemini")
    ledger.record("gemini", "gemini-2.5-flash", 200_000, 50_000, cached=False)
    ledger.record("gemini", "gemini-2.5-pro", 40_000, 10_000, cached=False)
    payload = {
        "requests_count": 500,
        "mode": "gemini",
        "by_model": {k: vars(v) for k, v in ledger.by_model.items()},
        "totals": ledger.totals(),
    }
    md = render_usage_report_markdown(payload)
    assert "gemini-2.5-flash" in md
    assert "gemini-2.5-pro" in md
    assert "Total tokens:** 300000" in md
    assert "Average tokens per request (500 requests):** 600.00" in md
