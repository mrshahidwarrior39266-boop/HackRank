# HackerRank Orchestrate · December 2026: Are the Campaigns Working?

## What This Is

An autonomous marketing budget-allocation agent and whole-agent evaluator built in `code/` for the HackerRank Orchestrate December 2026 challenge. Given 30 client campaign briefs, 8 SQLite databases, 88 creative media assets (60 `.jpg`, 28 `.mp4`), and 500 scored marketing requests, the agent recommends ad/scope spend allocations, creative edits/briefs, A/B comparison findings or future test proposals, and evidence-backed rationales while respecting strict `as_of` temporal cutoffs and secondary metric limits.

## Core Value

Every allocation, metric, creative recommendation, and test proposal in `output.csv` must be deterministically reconciled to eligible scopes, spend caps, secondary limits, and evidence settled by `as_of`, while running reliably within free-tier LLM API limits.

## Requirements

### Validated

(None yet — ship to validate)

### Active

- [ ] **DATA-01**: Query all 8 SQLite databases and 30 campaign briefs with strict `as_of` cutoff and `settles_on` pending-report handling
- [ ] **DATA-02**: Compute exact primary (`cost_per_outcome`, `net_value`, `max_confirmed_outcomes`) and secondary metrics (`<=`, `>=`) with `confirmed`/`pending`/`unavailable`/`partial_window`/`projected` status
- [ ] **DATA-03**: Enforce `case_scopes` eligibility (`eligible == 1`), scope `max_spend_usd` caps, and `ad_limits` spend/fulfillment capacity caps
- [ ] **OPT-01**: Deterministically optimize budget splits across eligible placements and reconcile `unallocated_budget_usd`
- [ ] **MEDIA-01**: Index all 88 creative assets (60 `.jpg`, 28 `.mp4`) once into a disk cache with visual, copy, audio, and timestamp descriptors
- [ ] **AB-01**: Aggregate `ab_tests` arm deliveries, isolate `varied` vs `held_fixed`, and design budget/deadline-feasible future A/B tests
- [ ] **AGENT-01**: Build a free-tier-capable tool-using agent (`code/main.py`) with Pydantic v2 schema validation, self-repair checks, and full per-case trace logging
- [ ] **OUT-01**: Generate 500-row UTF-8/LF `output.csv` at repo root matching `problem_statement.md` and `dataset/output_json.md`
- [ ] **EVAL-01**: Build and run whole-agent evaluator (`code/evaluation/main.py`) producing `code/evaluation/evaluation.md` (500 verdicts) and `code/evaluation/usage_report.md`
- [ ] **PKG-01**: Package reproducible `code.zip`, `output.csv`, and `chat_transcript.zip` (`log.txt` + `agent-trace.zip`) per `SUBMISSION.md`

### Out of Scope

- Hand-editing or post-processing `output.csv` rows outside the agent API — prohibited by `SUBMISSION.md`
- Modifying participant kickoff inputs under `dataset/` — prohibited by `AGENTS.md`
- Committing `log.txt`, `output.csv`, `code.zip`, `agent-trace/`, or API keys to git — prohibited by `AGENTS.md` and `SUBMISSION.md`

## Context

- Repository root: `d:\hackerrank-orchestrate-december26` (branch `main`).
- Existing `code/` contains 0-byte starter stubs (`code/main.py`, `code/evaluation/main.py`, `code/evaluation/evaluation.md`, `code/evaluation/usage_report.md`).
- Local runtime: Python 3.13.14 (`D:\ai agent\.venv\Scripts\python.exe`), `sqlite3.exe`, `D:\Program Files\node.exe`. No `ffmpeg` on PATH.
- No LLM API keys are currently exported in environment variables; free-tier provider support (e.g., Google Gemini AI Studio free tier, Groq/OpenRouter free tier, or local fallback) is a primary constraint.

## Constraints

- **Cost / API Tier**: Must run end-to-end on free-tier LLM APIs — requires aggressive deterministic pre-computation, 88-asset media pre-caching, rate-limit backoff, and minimal per-request token footprint.
- **Temporal & Mathematical Integrity**: Never leak post-`as_of` outcomes/limits or violate `budget_usd`, `max_spend_usd`, `remaining_capacity`, or `secondary_limit_pct`.
- **Output Contract**: Exact 8-column CSV header, compact single-line JSON arrays, `null` for pending vs `0` for measured zero, UTF-8 with LF line endings.
- **Submission Hygiene**: Keep `log.txt`, traces, API keys, and generated archives out of git; document one-command reproduction in `code/README.md`.

## Key Decisions

| Decision | Rationale | Outcome |
|----------|-----------|---------|
| Hybrid deterministic Python + LLM architecture | Eliminates arithmetic, `as_of` cutoff, and cap hallucinations while slashing tokens for free-tier execution | — Pending |
| Pre-index 88 media files once into disk cache | Avoids sending `.mp4`/`.jpg` files 500 times; essential for free-tier RPM/RPD budgets | — Pending |
| Free-tier-first provider adapter (Google Gemini free tier default + OpenAI-compatible free endpoint support) | Native `.mp4`/`.jpg` + structured JSON without needing local `ffmpeg`, while staying flexible on free keys | — Pending |
| Track `.planning/` in git (`commit_docs: true`) | User selected git tracking for planning docs; excluded from `code.zip` at staging | — Pending |

## Evolution

This document evolves at phase transitions and milestone boundaries.

**After each phase transition** (via `/gsd-transition`):
1. Requirements invalidated? → Move to Out of Scope with reason
2. Requirements validated? → Move to Validated with phase reference
3. New requirements emerged? → Add to Active
4. Decisions to log? → Add to Key Decisions
5. "What This Is" still accurate? → Update if drifted

**After each milestone** (via `/gsd-complete-milestone`):
1. Full review of all sections
2. Core Value check — still the right priority?
3. Audit Out of Scope — reasons still valid?
4. Update Context with current state

---
*Last updated: 2026-12-12 after initialization*
