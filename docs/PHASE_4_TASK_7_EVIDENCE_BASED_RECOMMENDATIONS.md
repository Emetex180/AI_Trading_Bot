# Phase 4 — Task 7: Evidence-Based Recommendations

Status: implemented on branch `phase-1-reliability`, **not committed, not
pushed, not deployed**. Read-only, deterministic, offline and advisory only.
No schema migration, no persistent recommendation state, no change to order
submission/execution, MT5 behaviour, entry/SL/TP, lot sizing, risk settings,
model enablement, sessions, assets, strategy rules, outcome capture, the
Q03/Q11 holds, or Tasks 1–6. The production `.env` and `data/trading.db`
were not modified.

## Architecture and reused components

```
market_intelligence.evaluation.engine.build_evaluation_report  (Task 6)
        │  metrics, gates, slices, pairwise tests, regime matching,
        │  execution separation, findings, evidence_refs
        ▼
market_intelligence.research.engine.build_research_report      (Task 5)
        │  recent-vs-earlier window, research findings
        ▼
market_intelligence.recommendations.engine.build_recommendations_report
        ├── model_performance   (gated negative expectancy, risk flags, gate note)
        ├── instrument          (weaker / stronger slices, significant pairs)
        ├── session             (weaker / stronger slices, significant pairs)
        ├── direction           (long-vs-short significant difference, slices)
        ├── market_regime       (fresh, causally matched slices only)
        ├── execution_quality   (broker-only Task 4/6 execution quality)
        ├── data_quality        (Task 6 DATA_QUALITY_WARNING findings)
        └── historical_change   (Task 5 recent-vs-earlier window)
        ▼
report dict ──report_to_dict──► GET /api/recommendations
```

| File | Change |
| --- | --- |
| `market_intelligence/recommendations/__init__.py` | **new**: package marker. |
| `market_intelligence/recommendations/contracts.py` | **new**: `Recommendation` contract, categories, priorities, lifecycle vocabulary; re-exports the Task 5 finding-classification / confidence vocabulary from `market_intelligence.research.contracts` (never redefined). |
| `market_intelligence/recommendations/engine.py` | **new**: read-only recommendations engine (`build_recommendations_report`, `report_to_dict`, bounded TTL cache). |
| `app/recommendations_api.py` | **new**: admin-only read-only `GET /api/recommendations`. |
| `app/api.py` | **+5 lines** in `register_api`: registers the Task 7 route. |
| `tests/test_recommendations.py` | **new**: 42 focused offline tests (35 original + 5 review-fix regression tests + 2 final-review execution-evidence regression tests). |
| `docs/PHASE_4_TASK_7_EVIDENCE_BASED_RECOMMENDATIONS.md` | this document. |

**Reuse, never re-derive.** Every metric, gate, slice label, pairwise test,
regime match, execution classification and finding is read from the Task 6
evaluation report and the Task 5 research report built through their public
builders; the Task 5/6 builders in turn reuse Tasks 1–4 (Task 1 outcomes,
Task 2 monitor metrics/health/completeness, Task 3 regime analysis, Task 4
execution intelligence). The recommendations engine computes only the
priority score and the recommendation text; it does not recompute win rate,
expectancy, profit factor, drawdown, sample tiers or p-values.

**Models and environments never merge.** The evaluation report is per
`environment × model`; recommendations carry the same `environment` and
`model` attribution and are filtered by the same allow-lists. Paper, broker
and backtest evidence stay separate.

**Why the package lives under `market_intelligence/`:** the committed Task
3–6 isolation tests scan every `trading/*.py` file for imports of the
regime/execution/research/evaluation packages; the Phase 3 package-scan
tests scan `market_intelligence/**/*.py` for execution/MT5/network tokens.
Keeping the engine in `market_intelligence.recommendations` mirrors Tasks 5
and 6 and leaves `trading/` untouched.

## Recommendation categories

| Category | Source evidence (Tasks 1–6) | When a recommendation is generated |
| --- | --- | --- |
| `model_performance` | Task 6 model dimension (Task 1 metrics, Task 2 health/gate) | Live environment only. Gated negative expectancy → `STATISTICAL_OBSERVATION` (high impact). Risk flags (`drawdown_full_giveback`, `extended_loss_streak`) and zero expectancy → `STATISTICAL_OBSERVATION`. Gate not met with closed trades → `INSUFFICIENT_EVIDENCE` (low priority, no verdict). Zero closed trades or backtest → no recommendation, recorded in `insufficient_evidence`. |
| `instrument` | Task 6 instrument slices and pairwise comparisons | Live only, model gate met, slice ≥ 10 closed verified trades with stronger/weaker strength. Significant pairwise difference not covered by a weaker slice → its own recommendation. |
| `session` | Task 6 session slices and pairwise comparisons | Same rule as instrument, using stored session attribution. |
| `direction` | Task 6 direction slices and pairwise comparisons | Live only, model gate met. Significant long-vs-short difference → `STATISTICAL_OBSERVATION`; otherwise per-direction stronger/weaker slices. A slice states that no significant difference was detected only when Task 6 actually ran the buy-versus-sell comparison; when it was not concluded (one direction below the 10-trade floor), the recommendation says so, discloses `direction_floor_met` and the missing direction's count, asks for more closed verified outcomes, and its limitation states that the comparison was not concluded (no "not statistically significant" wording is emitted without a test). |
| `market_regime` | Task 6 regime slices, pairwise comparisons, `history_coverage` | Live only, model gate met, `regime_status == "analysed"`, history coverage present, matched trades ≥ 10. Missing, stale or out-of-coverage regime data → no regime recommendation (recorded in `insufficient_evidence`; Task 6 data-quality findings still surface under `data_quality`). |
| `execution_quality` | Task 6 execution dimension (Task 4 broker execution diagnostics) | Broker environment only, execution evidence requested, ≥ 10 submitted attempts and classification `degraded_execution` / `poor_execution`. Paper/backtest have no execution facts. All matching Task 6 execution findings are cited in report order (primary classification finding first; supplementary findings and any hypothesis preserved); evidence references are de-duplicated and confidence is the most conservative among the cited statistical findings, with its basis. |
| `data_quality` | Task 6 `DATA_QUALITY_WARNING` findings (environment-level and model-level regime warnings) | Whenever the Task 6 report carries a data-quality warning (exclusions, incomplete/ambiguous, low completeness, missing attribution, open outcomes, stale/unmatched/missing regime data). Low completeness gets the highest data-quality impact. |
| `historical_change` | Task 5 `recent_vs_earlier` window (Task 2 `RECENT_WINDOW_TRADES = 20`) | Live only, model gate met, no instrument filter, recent and earlier windows each ≥ 10 trades, `delta_expectancy_r < 0`. |

Every recommendation includes: `recommendation_id`, `category`, `priority`,
`priority_score`, `priority_factors`, `title`, `observation`,
`suggested_investigation`, `classification`, `environment`, `model`,
`instrument`, `session`, `direction`, `regime`, `supporting_metrics`,
`sample_size`, `evidence_refs`, `source_finding_ids`, `confidence`,
`confidence_basis`, `limitations`, `statistical_caveats`,
`created_at_utc`, `status`, `requires_human_review`.

## Evidence and prioritisation methodology

### Evidence safeguards

* **Recorded evidence only.** Every number in `supporting_metrics` is copied
  from the Task 5/6 report; no trade, result, statistic or evidence is
  invented.
* **Gates reused.** The Task 2/6 evidence gate (`≥ 30` closed verified trades
  AND environment completeness `≥ 80%`) governs model-level performance
  recommendations, slice recommendations and historical-change
  recommendations. Slice floors: `≥ 10` closed verified trades. Execution
  floor: `≥ 10` submitted broker attempts. Regime floor: `≥ 10` fresh
  causally matched trades.
* **Classifications.** Recommendations use the Task 5 vocabulary verbatim:
  `STATISTICAL_OBSERVATION` (gated statistics, slices, pairwise differences,
  execution quality, historical window), `INSUFFICIENT_EVIDENCE` (gate not
  met with closed trades), `DATA_QUALITY_WARNING` (Task 6 data-quality
  findings). `HYPOTHESIS` and `VERIFIED_OBSERVATION` are never invented by
  this layer; the Task 6 hypothesis text is carried inside
  `supporting_metrics.task6_hypothesis` where present.
* **Causation.** Every recommendation carries the caveat that association is
  not causation; the Task 6 "does not establish that execution caused" and
  "not attributed to execution" wording is preserved for execution items.
* **Non-independence.** Every recommendation and the global limitations
  state that trades are treated as independent observations, that trades
  from the same market period or correlated instruments are not assumed
  independent, and that p-values are approximate with a possibly smaller
  effective sample size.
* **Backtest separation.** Backtest simulation never produces a performance,
  slice, regime, execution or historical recommendation; it is recorded in
  `insufficient_evidence` with an explicit "historical strategy simulation,
  not live performance" reason.
* **Regime history.** Regime recommendations require fresh, causally
  matched slices with disclosed `history_coverage` (first/last classified
  bar close, classified bar count per asset) and state that conclusions are
  limited to the short local export history.
* **Execution separation.** Execution quality is broker-only, reported
  separately from `strategy_performance`, with no per-trade
  execution-to-outcome linkage and no loss attribution.
* **Insufficient evidence.** When the evidence gate, slice floor, execution
  floor or regime coverage is not met, the engine emits no recommendation
  for that item and records the reason in `insufficient_evidence`.

### Deterministic priority scoring

Priority is a transparent score in `[0, 100]` with fixed weights (documented
in `methodology.priority_scoring`):

| Factor | Max points | Rule |
| --- | --- | --- |
| Classification | 20 | `VERIFIED_OBSERVATION` / `STATISTICAL_OBSERVATION` 20; `DATA_QUALITY_WARNING` 18; `HYPOTHESIS` 12; `INSUFFICIENT_EVIDENCE` 6 |
| Impact | 40 | Deterministic function of the observed outcomes only: negative expectancy earns `base + bonus + round(scale × min(1, |expectancy| / 0.5) × losing_share × net_factor)` capped at 40; positive/zero expectancy impact is 0. Execution: `poor_execution` 25, `degraded_execution` 12. Data quality: low completeness 38, incomplete/ambiguous 18 (positive counts only), stale/unmatched regime 12, open rows 10, still-open/unsettled exclusions and other exclusions/attribution 8. |
| Sample size | 15 | ≥ 30 closed trades 15; ≥ 10 10; < 10 4; none 0 |
| Completeness | 10 | ≥ 80% 10; ≥ 50% 4; otherwise 0 |
| Recurrence | 10 | Extended loss streak, significant weaker slice/pair, poor execution, recent negative window: 10; otherwise 0 |
| Actionability | 5 | Actionable investigation 5; otherwise 2 |

Mapping: `high ≥ 70`, `medium ≥ 55`, `low < 55`. Recommendations are sorted by
priority, then score descending, then `recommendation_id`. The score ranks
investigation value only: it is **not** a profitability threshold, does not
predict returns and no recommendation claims a guaranteed improvement.

## Recommendation lifecycle

The lifecycle vocabulary `OPEN`, `ACKNOWLEDGED`, `DISMISSED`, `RESOLVED` is
declared in `contracts.LIFECYCLE_STATUSES` for a future human review
workflow, but **no database migration or persistent state is introduced**.
Every generated recommendation carries `status: "GENERATED_UNREVIEWED"` and
`requires_human_review: true`; nothing is presented as acknowledged,
dismissed, resolved or implemented. `summary.by_status` therefore contains
only `GENERATED_UNREVIEWED`, and `methodology.persists_recommendation_state`
is `false`.

## Statistical assumptions and caveats

* Recommendations inherit the Task 5/6 statistical evidence; the engine
  performs no new statistical test.
* Pairwise differences are the Task 6 two-sided permutation tests on realised
  R and Fisher exact tests on win rate, Holm-Bonferroni adjusted within the
  dimension family; slice labels at `n ≥ 10` are descriptive and are not a
  significance test unless a significant pairwise comparison is reported.
* Trades are treated as independent observations; clustering within the same
  market period or correlated instruments is not corrected.
* Bootstrap confidence intervals are descriptive and not adjusted for
  multiple comparisons.
* Recent-versus-earlier is a deterministic window comparison, not a
  significance test.
* Regime labels are descriptive, causally matched at bar close, derived from
  local exports with provisional timestamps over a short history.
* All thresholds are engineering defaults, not optimised parameters.

## API contract

`GET /api/recommendations` — admin-only (`@admin_required`; anonymous → 401,
client → 403), GET-only (other verbs → 405), `Cache-Control: no-store`.

| Parameter | Meaning |
| --- | --- |
| `date_from` / `date_to` | NY-date bounds (same parsing as the Phase 2 / monitor / Task 5 / Task 6 endpoints), half-open UTC entry-time range |
| `model` | `MODEL_1` \| `MODEL_2` \| `MODEL_3` |
| `environment` | `paper` \| `broker` \| `backtest` |
| `instrument` | exact instrument/asset name, normalised to upper case |
| `category` | `model_performance` \| `instrument` \| `session` \| `direction` \| `market_regime` \| `execution_quality` \| `data_quality` \| `historical_change` |
| `priority` | `high` \| `medium` \| `low` |
| `timeframe` | regime timeframe: `M5` \| `M15` \| `H1` \| `H4` (default `M15`) |
| `as_of` | ISO-8601 UTC instant for the evaluation "now" |
| `include_execution` | `1`/`true` (default) adds Task 4 broker execution evidence; `0`/`false` omits it |
| `refresh` | `1`/`true` bypasses the TTL cache for this request and stores the fresh report |

Response: `200 {"available": true, "report": {...}, "filters": {...},
"categories": [...], "priorities": [...], "lifecycle_statuses": [...],
"finding_classes": [...]}`. The report contains `recommendations`,
`summary`, `insufficient_evidence`, `evidence_sources`,
`confidence_and_limitations`, `methodology`, `filters`, `date_range`,
`models_examined`, `environments_examined`, `timeframe`.

Errors: `400 {"available": false, "reason": ...}` with `invalid_model`,
`invalid_environment`, `invalid_instrument`, `invalid_category`,
`invalid_priority`, `invalid_timeframe`, `invalid_as_of`,
`invalid_include_execution`, `invalid_refresh`, `invalid_date_from`,
`invalid_date_to`, `invalid_range`, `invalid_request`; `503`
`recommendations_unavailable` (database read failure, session rolled back)
or `recommendations_data_unavailable` (file error). All responses carry
`Cache-Control: no-store`.

**Filter semantics.** `model`, `environment` and the date range bound the
whole view (Task 6/5 builders receive them). `instrument` restricts the
Task 6 slice view and therefore the slice recommendations and model metrics
recomputed for the instrument; the Task 5 recent-versus-earlier window is
model-level and is skipped when an instrument filter is active. `category`
and `priority` filter the generated recommendations only.

## Resource usage, caching and bounded processing

* Lightweight local Python and SQLite only; no language model, no paid API,
  no new key, no network call, no new dependency, no backtest.
* Bounded in-process TTL cache (`CACHE_TTL_SECONDS = 60`,
  `CACHE_MAX_ENTRIES = 8`, thread-safe `OrderedDict`) keyed by engine
  identity, date range, models, environments, instrument, category,
  priority, timeframe, `include_execution`, `as_of` (minute-bucketed when
  omitted) and data root. A cache hit returns a shallow copy with
  `filters.cached = true` without mutating the stored report. `refresh=1`
  bypasses and replaces the entry.
* Underlying Task 5 and Task 6 reports are built through their own bounded
  caches with the same TTL, so repeated polls share the underlying regime
  and execution analysis.

## Safety restrictions

The Task 7 package is a diagnostic and decision-support layer only:

* No database writes, no commits, no persistent recommendation state, no
  schema migration.
* No MT5 interaction, no order placement/modification/closure, no network
  call, no external AI provider, no backtest, no synthetic trade.
* No change to Model 1/2/3 rules, liquidity purge, CISD/FVG detection,
  entry/SL/TP, lot sizing, risk percentage, executor, scanner, runner, model
  enablement, MT5 behaviour, outcome capture or the Q03/Q11 holds.
* Nothing in the trading path imports the recommendations package (pinned
  by AST tests); the engine imports only `market_intelligence.evaluation`,
  `market_intelligence.research`, `trading.monitor`, `trading.time_utils`
  and the `EXECUTION_ENVIRONMENT` constant from
  `trading.execution_intelligence`.
* `.env` and `data/trading.db` were not modified (SHA-256 unchanged:
  `.env` `bba60bb…`, `data/trading.db` `11c9924…`).

## Data limitations

* Backtest records are historical simulations and never produce
  recommendations; only paper and broker evidence can.
* Environment completeness is environment-wide (Task 2 definition), not per
  model or slice; slice metrics recomputed under an instrument filter are
  not re-gated per instrument.
* Local regime exports cover 1–4 September 2026 only and carry provisional
  timestamps; regime recommendations require fresh matched trades and
  disclose the short history coverage.
* Execution evidence is broker-only and aggregate; no per-trade
  execution-to-outcome linkage is performed.
* Historical-change recommendations use Task 5's recent-versus-earlier
  window (last 20 closed trades versus earlier) and are not a significance
  test.
* Statistical evidence inherits the Task 5/6 non-independence caveat.

## Testing

Focused offline validation (temporary SQLite, synthetic candles/exports, no
live terminal, no network):

```
python -I -B tools/model2_safe_tests.py tests/test_recommendations.py -q
```

Task 7 focused file: **42 passed** (35 original + 5 review-fix regressions: one-sided direction evidence does not claim a test was run, significant buy-vs-sell comparison reported, still-open-only exclusion not titled incomplete/ambiguous, incomplete/ambiguous counts keep their title and impact, instrument-filtered health wording; + 2 final-review execution-evidence regressions: primary execution classification finding cited for a positive-expectancy strategy, and negative-expectancy strategy cites primary classification finding plus hypothesis with conservative confidence). Coverage: evidence reuse from Task 6
(metrics copied verbatim, source finding IDs, evidence refs) and Task 5
(recent-vs-earlier); model and environment isolation and filters;
recommendation accuracy, deterministic priority score and factors, stronger
slices carry zero impact; category/priority filters; insufficient evidence
(small sample, empty database); sample-size and completeness gates
(completeness warning, slices below 10 trades); statistical and causal
caveats on every recommendation and in the global limitations; execution
versus strategy separation (degraded/poor execution, paper absent, below
floor, execution omitted); backtest-versus-live separation; fresh, stale and
missing regime history; missing attribution; validation; deterministic
output, unique stable IDs, JSON safety; lifecycle status
`GENERATED_UNREVIEWED` and no persistence; API authentication (401/403),
GET-only (405), no-store, filters, validation reasons, 503 on failed read,
route registration, cache hit/refresh; read-only guarantees (no session
commit, no record changes, no write/network/execution surface, no trading
module imports the package, no execution/MT5 imports); Q03/Q11 holds and
Tasks 1–6 modules present.

Relevant regression tests: **232 passed** across the Tasks 4–6 suites (160)
and the three Phase 3 package-scan suites that scan all
`market_intelligence/**/*.py` (72); together with the Task 7 focused file
that is **274 passed** (272 before the two final-review execution-evidence
regression tests; the previously documented 267 was stale and predated the
five review-fix regressions). The Task 1–3
suites (`test_phase4_task1_followup`, `test_phase4_task2_monitor`,
`test_phase4_task3_regime`, `test_phase4_a1_schema`,
`test_phase4_a2_outcomes`, `test_phase4_a3_audit`,
`test_phase4_a3_broker_path`) pass **236**.

Full-suite baseline: the established baseline on committed HEAD `ec09cab`
(Task 6) is **3210 collected** = 3087 passing (3024 clean-HEAD passing + 63
Task 6 tests) + the same 122 pre-existing Model 2 research failures/errors
(`test_model2_historical_preparation.py`, `test_model2_mt5_export.py`,
`test_model2_stage2.py`) + 1 skipped. The working tree now collects **3252**
tests (3210 + 42 Task 7 tests). Task 7 adds no new module imports into any
existing module other than the 5-line route registration in `app/api.py`,
and the focused and regression runs show no new failure or error. The full
suite was not re-run repeatedly during implementation (efficiency
requirement); the expected full-suite result is **3129 passed / 42 failed /
80 errors / 1 skipped**, i.e. the baseline failures unchanged.
