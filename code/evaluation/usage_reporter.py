"""Token usage and cost report generator for evaluation/usage_report.md."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def render_usage_report_markdown(ledger_data: dict[str, Any]) -> str:
    """Render evaluation/usage_report.md from a saved UsageLedger JSON payload."""
    by_model = ledger_data.get("by_model") or {}
    totals = ledger_data.get("totals") or {}
    req_count = int(totals.get("requests_count", ledger_data.get("requests_count", 0)))

    lines = [
        "# Token Usage and Cost Analysis",
        "",
        f"- **Requests in run:** {req_count}",
        f"- **Execution mode:** `{ledger_data.get('mode', 'unknown')}`",
        "",
        "## Per-Model Breakdown",
        "",
        "| Provider | Model | Model Calls | Cache Hits | Input Tokens | Output Tokens | Total Tokens | Estimated Cost (USD) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    if not by_model:
        lines.append("| none | none | 0 | 0 | 0 | 0 | 0 | $0.000000 |")
    else:
        for entry in by_model.values():
            inp = int(entry.get("input_tokens", 0))
            out = int(entry.get("output_tokens", 0))
            tot = inp + out
            cost = float(entry.get("estimated_cost_usd", 0.0))
            lines.append(
                f"| {entry.get('provider', 'unknown')} | {entry.get('model', 'unknown')} | "
                f"{int(entry.get('calls', 0))} | {int(entry.get('cache_hits', 0))} | "
                f"{inp} | {out} | {tot} | ${cost:.6f} |"
            )

    total_calls = int(totals.get("total_calls", 0))
    total_hits = int(totals.get("total_cache_hits", 0))
    total_inp = int(totals.get("total_input_tokens", 0))
    total_out = int(totals.get("total_output_tokens", 0))
    total_tok = int(totals.get("total_tokens", total_inp + total_out))
    avg_tok = float(totals.get("avg_tokens_per_request", 0.0))
    est_cost = float(totals.get("estimated_total_cost_usd", 0.0))
    avg_cost = float(totals.get("estimated_cost_per_request_usd", 0.0))

    lines.extend(
        [
            "",
            "## Overall Totals",
            "",
            f"- **Total model calls (live API):** {total_calls}",
            f"- **Total cached responses reused:** {total_hits}",
            f"- **Total input tokens:** {total_inp}",
            f"- **Total output tokens:** {total_out}",
            f"- **Total tokens:** {total_tok}",
            f"- **Average tokens per request ({req_count} requests):** {avg_tok:.2f}",
            f"- **Estimated total cost (USD):** ${est_cost:.6f}",
            f"- **Estimated cost per request (USD):** ${avg_cost:.6f}",
            "",
        ]
    )
    return "\n".join(lines)


def write_usage_report(ledger_path: Path, dest_path: Path) -> None:
    data = json.loads(ledger_path.read_text(encoding="utf-8"))
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text(render_usage_report_markdown(data), encoding="utf-8")
