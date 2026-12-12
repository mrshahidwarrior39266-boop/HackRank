# HackerRank Orchestrate · December 2026 Solution

Hybrid neuro-symbolic campaign allocation agent and whole-agent evaluator for **Are the Campaigns Working?** (`code/`).

## Architecture Overview

1. **Deterministic Data, Cutoff & Budget Engine (`orchestrate/db.py`, `orchestrate/metrics.py`, `orchestrate/allocator.py`):**
   - Queries all 8 SQLite databases (`case_scopes`, `ad_limits`, `ads`, `delivery_report`, `outcome_reports`, `secondary_reports`, `ab_tests`, `video_segment_metrics`) and 30 markdown campaign briefs read-only.
   - Enforces strict `as_of` cutoffs (`delivery_date <= as_of`, `reported_on <= as_of`, `effective_on <= as_of`) and `settles_on` pending status (`null` vs `0`).
   - Computes exact primary (`cost_per_outcome`, `net_value` including signed reservation terms and per-ad effective contributions, `max_confirmed_outcomes` including indivisible complete-block projections) and secondary metrics (`<=`, `>=`).
   - Optimizes allocations across eligible (`eligible == 1`), secondary-limit-passing placements while respecting scope caps, ad caps, and `remaining_capacity`, and reconciling `unallocated_budget_usd`.
2. **A/B Analysis & Creative Index (`orchestrate/ab_analysis.py`, `orchestrate/creative.py`, `orchestrate/media_index.py`):**
   - Aggregates `ab_tests.sqlite` deliveries per arm, detects pooling validity vs. audience/session contamination, and isolates `varied` vs. `held_fixed`.
   - Computes `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, and `fits_deadline` for proposed tests when pricing or schedule constraints exist.
   - Indexes all 88 creative assets (`60 .jpg`, `28 .mp4`) once into a SHA256-cached descriptor store (with pure-Python JPEG/MP4 header parsing and optional Gemini multimodal enrichment) and aligns `video_segment_metrics.sqlite` windows (`MM:SS–MM:SS`).
3. **Tool-Using Agent & Post-Verifier (`orchestrate/agent.py`, `orchestrate/llm_client.py`, `orchestrate/prompts.py`):**
   - Batches requests (`--batch-size 10` supported; `--batch-size 5` default) with SQLite response caching, sub-batch JSON recovery, and `429` backoff for free-tier APIs (Google Gemini, Groq, OpenRouter, OpenAI-compatible) plus deterministic fallback, and also supports multi-turn Gemini function calling (`--agentic` via `run_case_agentic`).
   - Runs `verify_and_repair_output` to enforce Pydantic v2 schemas, ground timestamped creative citations in `video-segment_*` (or media scenes), verify `delivery_*` scope accuracy, and lock allocations/metrics to deterministic ground truth.
   - Writes per-`case_id` traces under `code/traces/` and exact token/cost usage to `code/evaluation/usage_ledger.json`.
4. **Whole-Agent & Independent Raw-SQLite Evaluator (`evaluation/evaluator.py`, `evaluation/independent_audit.py`, `evaluation/usage_reporter.py`, `evaluation/main.py`):**
   - Audits every scored case across **Evidence** (trace tool coverage, brief path, `as_of` cutoff, valid `source_id`s), **Reasoning** (SQLite metric parity, timestamp grounding, A/B visibility, test feasibility), and **Decision** (eligibility, secondary limit, caps, budget conservation, optimality).
   - Runs `independent_audit.py` with **zero imports from `orchestrate.*`**, independently querying raw SQLite tables and request CSVs to verify budget, eligibility, caps, secondary limits, raw metric recomputation, `delivery_*` scope citations, `video-segment_*` timestamp citations, and test cost/deadline quotes.
   - Emits per-case verdicts to `evaluation/evaluation.md` and token/cost analysis to `evaluation/usage_report.md`.

## Setup

```bash
python -m venv .venv
# Activate .venv, then:
pip install -r code/requirements.txt
```

Optionally copy `code/.env.example` to `.env` at the repository root and set a free-tier API key (`GEMINI_API_KEY`, `GROQ_API_KEY`, or `OPENROUTER_API_KEY`). If no API key is set, `code/main.py` runs cleanly in deterministic synthesis mode.

## Reproduce `output.csv` and Evaluator Reports

Run from the repository root (`d:\hackerrank-orchestrate-december26`):

```bash
# 1. Generate root output.csv (500 scored requests) and per-case traces
python code/main.py

# Optional: enrich all 88 media assets once with Gemini multimodal before running
python code/main.py --enrich-media

# Optional: run multi-turn Gemini function-calling tool loop per case
python code/main.py --agentic

# 2. Run whole-agent + independent raw-SQLite evaluator -> code/evaluation/evaluation.md & code/evaluation/usage_report.md
python code/evaluation/main.py

# 3. Run unit, calibration, and judge-defect regression test suite (23 tests)
pytest code/tests -v
```

## How Comparisons Are Used

- **Completed comparisons (`status: "analyzed"`):** `ab_analysis.py` loads `ab_tests` rows with `reported_on <= as_of`, joins `delivery_report`, `outcome_reports`, and `secondary_reports`, checks `assignment_method` for contamination (e.g., audience expansion, repeat shoppers, session-keyed rows), and reports arm-level outcomes, secondary limit pass/fail, and pooling notes.
- **Proposed comparisons (`status: "proposed"`):** Constructed when a question asks for a follow-up test or creative edit, holding audience/placement/offer/spend fixed and specifying the exact switching rule (`decision_rule`), plus `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, and `fits_deadline` when specified.

## How the Evaluator Reviews Decisions

`evaluation/main.py` independently recomputes ground truth from `dataset/` for each `case_id` at its `as_of` cutoff and checks the generated `output.csv` row + `code/traces/<case_id>.json` across three gates:
1. **Evidence:** Brief retrieval, `as_of` cutoff consistency, non-empty `evidence_refs_json`, and zero unverified/post-cutoff `source_id`s.
2. **Reasoning:** Exact primary/secondary metric parity on eligible scopes, valid video timestamp citations, valid A/B visibility, and exact test feasibility math.
3. **Decision:** Eligible scopes only, secondary limit satisfied (`meets_limit == true`), ad/scope caps respected, zero budget discrepancy, and parity with the deterministic optimal plan.

## Reproducibility & Nondeterminism

- All numeric allocations, `unallocated_budget_usd`, `decision_metrics_json`, and test feasibility figures are **100% deterministic**.
- When a live LLM key is used (`temperature=0.1`), natural-language `rationale`, `finding`, and `creative_recommendations_json` wording can vary across runs, though `code/.cache/llm_cache.sqlite` caches responses by prompt hash and `verify_and_repair_output` deterministically repairs any schema or citation drift.
- API keys in `.env` and local caches (`code/.cache/`, `.venv/`) are excluded from `code.zip` via `code/package_submission.py`.
