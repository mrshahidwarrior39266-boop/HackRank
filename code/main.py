"""CLI entrypoint to generate output.csv from marketing_requests.csv."""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from orchestrate.agent import DEFAULT_TRACES_DIR, CaseOutputRow, run_case_agentic, run_cases_batch
from orchestrate.config import REPO_ROOT
from orchestrate.db import DatasetRepository
from orchestrate.llm_client import DEFAULT_USAGE_LEDGER_PATH, CachedLLMClient
from orchestrate.media_index import build_media_index

OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def write_output_csv(rows: list[CaseOutputRow], dest_path: Path) -> None:
    """Write strictly formatted UTF-8 / LF CSV matching dataset/output.csv header."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with dest_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=OUTPUT_COLUMNS,
            lineterminator="\n",
        )
        writer.writeheader()
        for row in rows:
            writer.writerow(row.to_csv_dict())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the HackerRank Orchestrate campaign allocation agent."
    )
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Run on the 37 sample requests instead of the 500 scored requests.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output CSV path (defaults to repo-root output.csv for full run, code/sample_output_run.csv for --sample).",
    )
    parser.add_argument(
        "--provider",
        default="auto",
        choices=["auto", "gemini", "groq", "openrouter", "openai", "deterministic"],
        help="LLM provider to use (auto picks available free-tier key or falls back to deterministic).",
    )
    parser.add_argument("--model", default=None, help="Optional model override.")
    parser.add_argument(
        "--enrich-media",
        action="store_true",
        help="Run optional multimodal LLM enrichment over uncached media files.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional cap on number of requests (for quick smoke tests).",
    )
    parser.add_argument(
        "--traces-dir",
        type=Path,
        default=DEFAULT_TRACES_DIR,
        help="Directory to write per-case JSON traces.",
    )
    parser.add_argument(
        "--usage-ledger",
        type=Path,
        default=DEFAULT_USAGE_LEDGER_PATH,
        help="Path to write JSON usage ledger.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=5,
        help="Cases per LLM batch call when a live API key is configured (default: 5).",
    )
    parser.add_argument(
        "--min-interval",
        type=float,
        default=None,
        help="Minimum seconds between live API calls (defaults to 4.2s for Gemini free tier).",
    )
    parser.add_argument(
        "--agentic",
        action="store_true",
        help="Use multi-turn Gemini function-calling tool loop per case (higher call count).",
    )
    args = parser.parse_args(argv)

    repo = DatasetRepository()
    requests = repo.load_requests(sample=args.sample)
    if args.limit is not None:
        requests = requests[: args.limit]

    llm = CachedLLMClient(
        provider=args.provider, model=args.model, min_interval_sec=args.min_interval
    )
    llm.ledger.requests_count = len(requests)
    media_index = build_media_index(
        repo=repo,
        enrich_with_llm=args.enrich_media,
        ledger=llm.ledger,
    )

    if args.agentic:
        results = [
            run_case_agentic(
                req=r,
                repo=repo,
                media_index=media_index,
                llm=llm,
                traces_dir=args.traces_dir,
            )
            for r in requests
        ]
    else:
        results = run_cases_batch(
            requests=requests,
            repo=repo,
            media_index=media_index,
            llm=llm,
            batch_size=args.batch_size,
            traces_dir=args.traces_dir,
        )

    out_path = args.output
    if out_path is None:
        out_path = (
            CODE_DIR / "sample_output_run.csv"
            if args.sample
            else REPO_ROOT / "output.csv"
        )

    write_output_csv(results, out_path)
    llm.ledger.save(args.usage_ledger)
    print(
        f"Generated {len(results)} rows -> {out_path} "
        f"(provider={llm.provider}, model={llm.model})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
