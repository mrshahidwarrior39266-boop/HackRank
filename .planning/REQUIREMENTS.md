# Requirements: HackerRank Orchestrate · December 2026

**Defined:** 2026-12-12
**Core Value:** Every allocation, metric, creative recommendation, and test proposal in `output.csv` must be deterministically reconciled to eligible scopes, spend caps, secondary limits, and evidence settled by `as_of`, while running reliably within free-tier LLM API limits.

## v1 Requirements

Requirements for the initial submission. Each maps cleanly to a roadmap phase.

### Data & Metric Engine

- [x] **DATA-01**: System queries all 8 SQLite databases and 30 campaign briefs (`dataset/campaign_briefs/`) by `case_id` and `campaign_id`
- [x] **DATA-02**: System enforces `as_of` cutoff across `outcome_reports`, `secondary_reports`, `ab_tests`, `ad_limits`, and `video_segment_metrics`, marking unsettled rows (`settles_on > as_of` or `NULL` counts) as `pending` (`null`)
- [x] **DATA-03**: System computes exact primary metrics (`cost_per_outcome`, `net_value` using `outcome_value_usd`/`incentive_cost_usd`, `max_confirmed_outcomes`) and secondary metrics (`<=`, `>=`) with `meets_limit` boolean or `null`
- [x] **DATA-04**: System resolves placement eligibility (`case_scopes.eligible == 1`) and effective spend/fulfillment caps (`case_scopes.max_spend_usd`, `ad_limits.max_spend_usd`, `remaining_capacity`)

### Budget Optimization

- [x] **OPT-01**: System deterministically allocates `budget_usd` across eligible, limit-passing ad/scope pairs to optimize the client objective while strictly satisfying all spend/capacity caps and setting `unallocated_budget_usd` to `budget_usd - sum(allocations)`

### Creative & A/B Intelligence

- [x] **MEDIA-01**: System extracts and caches structured creative descriptors for all 88 media assets (60 `.jpg`, 28 `.mp4`) including visual elements, copy/on-screen text, audio cues, and video timestamps
- [x] **MEDIA-02**: System maps `video_segment_metrics.sqlite` millisecond windows to video descriptors and supports peer-ad creative/benchmark comparisons where goal, audience, and window are comparable
- [x] **AB-01**: System aggregates `ab_tests.sqlite` arms (including multi-delivery pooling), isolates `varied` vs `held_fixed`, and computes arm-level primary/secondary metrics
- [x] **AB-02**: System generates feasible future A/B test designs (`status: "proposed"`, `comparison_id: null`, `decision_rule`, plus `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, `fits_deadline` when requested)

### Agent & Output Contract

- [x] **AGENT-01**: Tool-using campaign agent (`code/main.py`) runs within free-tier LLM rate/token limits using pre-computed evidence packets, disk caching, and exponential backoff
- [x] **AGENT-02**: Agent outputs validate against Pydantic v2 schemas matching `dataset/output_json.md` (`null` vs `0`, required keys, compact JSON) with deterministic self-repair on constraint or schema violations
- [x] **AGENT-03**: Agent records per-`case_id` traces (tool calls, prompts, responses, token counts) and exact provider/model usage metadata
- [x] **OUT-01**: `code/main.py` generates root `output.csv` directly via API with exact 8-column header, 500 rows covering every `case_id` in `marketing_requests.csv`, UTF-8 encoding, and LF line endings
- [x] **OUT-02**: Agent passes calibration checks against all 37 sample requests and worked plans in `sample_marketing_requests.csv` / `sample_output.csv`

### Evaluation & Packaging

- [x] **EVAL-01**: Whole-agent evaluator (`code/evaluation/main.py`) audits all 500 cases across Evidence (`as_of`, scope, citations), Reasoning (metric math, creative grounding, test feasibility), and Decision (objective, eligibility, budget, secondary limit)
- [x] **EVAL-02**: Evaluator writes one structured verdict per scored `case_id` to `code/evaluation/evaluation.md`
- [x] **USAGE-01**: Token and cost reporter writes provider/model breakdown, call counts, input/output tokens, totals, and per-request averages for the final 500-case run to `code/evaluation/usage_report.md`
- [x] **PKG-01**: `code/README.md` documents setup, free-tier API config, one-command `output.csv` & evaluator reproduction, comparison logic, evaluator criteria, and nondeterminism notes
- [x] **PKG-02**: Clean `code.zip` contains runnable code, prompts, dependency manifest, `code/README.md`, scored agent traces, `evaluation/evaluation.md`, and `evaluation/usage_report.md` without `.venv`, caches, dataset, or API keys
- [x] **PKG-03**: `chat_transcript.zip` contains `log.txt` and `agent-trace.zip` at root, verified with `py -m zipfile -l` / Python `zipfile`

## v2 Requirements

Deferred / optional enhancements beyond submission requirements.

- **OPT-02**: Multi-period dynamic budget pacing simulator across overlapping campaign deadlines
- **UI-01**: Interactive local dashboard for browsing `evaluation.md` verdicts and case evidence

## Out of Scope

| Feature | Reason |
|---------|--------|
| Hand-editing `output.csv` | Explicitly prohibited by `SUBMISSION.md`; all fixes must rerun through `code/main.py` |
| Paid-only LLM models as hard requirement | User requires free-tier-capable execution |
| Modifying files under `dataset/` | Kickoff inputs must remain intact per `AGENTS.md` |

## Traceability

| Requirement | Phase | Status |
|-------------|-------|--------|
| DATA-01 | Phase 1 | Complete |
| DATA-02 | Phase 1 | Complete |
| DATA-03 | Phase 1 | Complete |
| DATA-04 | Phase 1 | Complete |
| OPT-01 | Phase 1 | Complete |
| MEDIA-01 | Phase 2 | Complete |
| MEDIA-02 | Phase 2 | Complete |
| AB-01 | Phase 2 | Complete |
| AB-02 | Phase 2 | Complete |
| AGENT-01 | Phase 3 | Complete |
| AGENT-02 | Phase 3 | Complete |
| AGENT-03 | Phase 3 | Complete |
| OUT-01 | Phase 3 | Complete |
| OUT-02 | Phase 3 | Complete |
| EVAL-01 | Phase 4 | Complete |
| EVAL-02 | Phase 4 | Complete |
| USAGE-01 | Phase 4 | Complete |
| PKG-01 | Phase 5 | Complete |
| PKG-02 | Phase 5 | Complete |
| PKG-03 | Phase 5 | Complete |

**Coverage:**
- v1 requirements: 20 total
- Mapped to phases: 20
- Unmapped: 0 ✓

---
*Requirements defined: 2026-12-12*
*Last updated: 2026-12-12 after initial definition*
