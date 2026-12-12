# Roadmap: HackerRank Orchestrate · December 2026

## Overview

Build a free-tier-efficient, deterministically grounded campaign decision agent and whole-agent evaluator in `code/` across five balanced phases: deterministic data/metric/optimization core, cached multimodal creative and A/B indexing, tool-using structured agent and CSV generation, full-run evaluation and token/cost reporting, and clean submission packaging.

## Phases

**Phase Numbering:**
- Integer phases (1, 2, 3, 4, 5): Planned milestone work
- Decimal phases (e.g., 2.1): Urgent insertions (marked with INSERTED)

- [x] **Phase 1: Deterministic Data, Cutoff & Budget Engine** - Query all 8 SQLite DBs + 30 briefs with strict `as_of` gating, metric math, cap resolution, and deterministic budget allocation verified on the 37 sample cases
- [x] **Phase 2: Multimodal Creative Cache & A/B Analysis Engine** - Index all 88 `.jpg`/`.mp4` assets once into a cached creative store, align video segment windows, and implement A/B arm aggregation + test feasibility calculations
- [x] **Phase 3: Campaign Decision Agent & Output Contract** - Implement `code/main.py` with free-tier LLM adapter, Pydantic v2 structured output, deterministic self-repair, trace logging, and 37-sample + 500-case CSV writer
- [x] **Phase 4: Whole-Agent Evaluator & Usage Reporting** - Implement `code/evaluation/main.py` to audit Evidence, Reasoning, and Decision across all 500 cases and write `evaluation/evaluation.md` and `evaluation/usage_report.md`
- [x] **Phase 5: Full Scored Run, Verification & Submission Packaging** - Execute final 500-case run, write `code/README.md`, validate all `SUBMISSION.md` checks, and package `code.zip` and `chat_transcript.zip`

## Phase Details

### Phase 1: Deterministic Data, Cutoff & Budget Engine
**Goal**: Build the deterministic SQLite + brief retrieval layer, `as_of` temporal cutoff filter, primary/secondary metric calculators, eligibility/cap resolver, and budget allocator, verified with `pytest` against the 37 sample ground-truth rows.
**Depends on**: Nothing (first phase)
**Requirements**: [DATA-01, DATA-02, DATA-03, DATA-04, OPT-01]
**Success Criteria** (what must be TRUE):
  1. Given any `case_id` and `as_of`, the engine retrieves only eligible scopes (`eligible == 1` for funding, while surfacing ineligible/peer context separately) and excludes unsettled post-cutoff outcomes/limits from active spend justification.
  2. Primary metrics (`cost_per_outcome`, `net_value`, `max_confirmed_outcomes`) and secondary metrics (`<=`, `>=`) match `sample_output.csv` calculations across all 37 sample cases.
  3. Deterministic budget allocation respects `budget_usd`, `case_scopes.max_spend_usd`, and `ad_limits` caps, with `unallocated_budget_usd` exactly equal to `budget_usd - sum(allocations)`.
**Plans**: TBD

### Phase 2: Multimodal Creative Cache & A/B Analysis Engine
**Goal**: Build a one-time disk-cached creative indexer for all 88 media files (60 `.jpg`, 28 `.mp4`) plus `ab_tests.sqlite` arm pooling and test cost/deadline feasibility logic.
**Depends on**: Phase 1
**Requirements**: [MEDIA-01, MEDIA-02, AB-01, AB-02]
**Success Criteria** (what must be TRUE):
  1. All 88 assets in `dataset/media/` have cached structured descriptors (scene/timestamp cues, visual details, copy/CTA) without needing per-request media re-uploads.
  2. `video_segment_metrics.sqlite` windows map cleanly to video timestamps (`MM:SS–MM:SS`) for opening-shot and segment engagement recommendations.
  3. Completed `ab_tests.sqlite` comparisons accurately aggregate multi-delivery arms and isolate `varied` vs `held_fixed`; proposed A/B tests compute exact `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, and `fits_deadline` when specified.
**Plans**: TBD

### Phase 3: Campaign Decision Agent & Output Contract
**Goal**: Implement the tool-using campaign decision agent in `code/main.py` using a free-tier-capable LLM client, Pydantic v2 structured schemas, deterministic verification/self-repair, trace recording, and compact UTF-8/LF CSV output.
**Depends on**: Phase 1, Phase 2
**Requirements**: [AGENT-01, AGENT-02, AGENT-03, OUT-01, OUT-02]
**Success Criteria** (what must be TRUE):
  1. Running `code/main.py` on `sample_marketing_requests.csv` produces valid compact JSON rows matching `dataset/output_json.md` and scoring accurately against `sample_output.csv`.
  2. Deterministic post-checks catch and repair any budget mismatch, ineligible allocation, invalid `source_id`, or `null`/`0` violation before writing CSV rows.
  3. Per-case agent traces and exact token/call usage logs are saved cleanly under `code/` for evaluator consumption and `code.zip` inclusion.
**Plans**: TBD

### Phase 4: Whole-Agent Evaluator & Usage Reporting
**Goal**: Build and run `code/evaluation/main.py` to evaluate all 500 scored requests across Evidence, Reasoning, and Decision dimensions and emit `code/evaluation/evaluation.md` and `code/evaluation/usage_report.md`.
**Depends on**: Phase 3
**Requirements**: [EVAL-01, EVAL-02, USAGE-01]
**Success Criteria** (what must be TRUE):
  1. `code/evaluation/evaluation.md` contains one unambiguous verdict and reasoning summary for every `case_id` in `marketing_requests.csv` (500/500).
  2. `code/evaluation/usage_report.md` reports exact provider, model name(s), call counts, input/output tokens, total tokens, average tokens/request, and estimated total & per-request cost for the final run.
  3. Evaluator catches injected synthetic regressions (e.g., `as_of` leak, budget overrun, secondary limit violation) in unit tests.
**Plans**: TBD

### Phase 5: Full Scored Run, Verification & Submission Packaging
**Goal**: Run the full 500-case production pipeline to generate root `output.csv`, verify all `problem_statement.md` and `SUBMISSION.md` invariants, write `code/README.md`, and stage/verify `code.zip` and `chat_transcript.zip`.
**Depends on**: Phase 4
**Requirements**: [PKG-01, PKG-02, PKG-03]
**Success Criteria** (what must be TRUE):
  1. Root `output.csv` has the exact 8-column header, 500 data rows covering 100% of `marketing_requests.csv` `case_id`s, UTF-8 encoding, LF line endings, and zero manual edits.
  2. `code/README.md` documents setup, free-tier configuration, one-command reproduction of `output.csv` and evaluator reports, comparison logic, evaluator checks, and nondeterminism notes.
  3. Cleanly staged `code.zip` and `chat_transcript.zip` pass `zipfile -t` integrity checks with no secrets, `.venv`, caches, or dataset files leaked into `code.zip`.
**Plans**: TBD

## Progress

**Execution Order:**
Phases execute in numeric order: 1 → 2 → 3 → 4 → 5

| Phase | Plans Complete | Status | Completed |
|-------|----------------|--------|-----------|
| 1. Deterministic Data, Cutoff & Budget Engine | 1/1 | Complete | 2026-12-12 |
| 2. Multimodal Creative Cache & A/B Analysis Engine | 1/1 | Complete | 2026-12-12 |
| 3. Campaign Decision Agent & Output Contract | 1/1 | Complete | 2026-12-12 |
| 4. Whole-Agent Evaluator & Usage Reporting | 1/1 | Complete | 2026-12-12 |
| 5. Full Scored Run, Verification & Submission Packaging | 1/1 | Complete | 2026-12-12 |
