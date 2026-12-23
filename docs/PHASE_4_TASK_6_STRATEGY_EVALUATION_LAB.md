# Phase 4 — Task 6: Strategy Evaluation Lab

Status: implemented on branch `phase-1-reliability`, **not committed, not
pushed, not deployed**. Read-only, deterministic, offline and advisory only.
No schema migration, no change to order submission/execution, MT5 behaviour,
entry/SL/TP, lot sizing, risk settings, model enablement, sessions, assets,
strategy rules, outcome capture, the Q03/Q11 holds, or Tasks 1–5. The
production `.env` and `data/trading.db` were not modified.

## What changed

| File | Change |
| --- | --- |
| `market_intelligence/evaluation/__init__.py` | **new**: package marker. |
| `market_intelligence/evaluation/contracts.py` | **new**: `EvaluationFinding` contract and the Task 5 finding-classification / confidence vocabulary (re-exported from `market_intelligence.research.contracts`, never redefined). |
| `market_intelligence/evaluation/stats.py` | **new**: pure statistical helpers (seeded bootstrap percentile CI, exact / seeded Monte Carlo permutation test, two-sided Fisher exact test, Holm-Bonferroni adjustment). NumPy is an existing project dependency; no SciPy, no new dependency. |
| `market_intelligence/evaluation/engine.py` | **new**: read-only evaluation engine (`build_evaluation_report`, `compare_periods`, `report_to_dict`, bounded TTL cache). |
| `app/strategy_evaluation_api.py` | **new**: admin-only read-only `GET /api/strategy-evaluation` (Flask conventions, `Cache-Control: no-store`, 400/503). |
| `app/api.py` | **+5 lines** in `register_api`: registers the evaluation route. |
| `tests/test_strategy_evaluation.py` | **new**: 63 focused offline tests (56 original + 7 review-fix regressions). |
| `docs/PHASE_4_TASK_6_STRATEGY_EVALUATION_LAB.md` | this document. |

No existing trading, scanner, executor, risk, reconciliation, outcome-capture,
monitor, regime, research or Phase 3 module was modified.

**Why the package lives under `market_intelligence/`:** the committed Task
3/4/5 regression tests scan every `trading/*.py` file and fail if any trading
module mentions `market_intelligence.regime`, `execution_intelligence` or
`market_intelligence.research`. A `trading/strategy_evaluation.py` engine that
reuses Tasks 3–5 (as this task requires) would break those tests. Keeping the
engine in `market_intelligence.evaluation` mirrors Task 5's
`market_intelligence.research` and leaves `trading/` untouched.

## Architecture and reused modules

```
trading.intelligence normalizers ─────────────┐  closed verified records per environment
  (paper / broker / backtest, never merged)   │  (Task 1 outcomes preferred, legacy fallback)
trading.monitor.build_monitor_report ─────────┤  metrics, health, evidence gate, completeness,
                                               │  exclusion accounting (Task 2)
market_intelligence.research.engine            │  Task 5 causal regime matcher over
  (_regime_research / _RegimeTimeline)         │  Task 3's no-lookahead regime history
trading.execution_intelligence                 │  broker execution diagnostics (Task 4)
  .build_execution_intelligence_report         │
market_intelligence.research.contracts ────────┘  finding classification vocabulary (Task 5)
                                               ▼
          market_intelligence.evaluation.engine.build_evaluation_report
            ├── _Collector: deterministic finding IDs + Task 5 vocabulary
            ├── environment-wide data-quality findings
            ├── per environment x model: model / instrument / session /
            │   direction / regime / execution evaluations
            ├── per environment: pairwise model comparisons (never merged)
            ├── evidence sources, sample sizes, data quality
            └── confidence, limitations, methodology
                                               ▼
          report dict ──report_to_dict──► GET /api/strategy-evaluation
                                               │
          compare_periods(period A vs period B) ──► same endpoint with
                                                    compare_from/compare_to
```

* **Reuse, never re-derive.** Closed-record inclusion, duplicate rules and
  exclusion accounting come from the Phase 2/4 Task 1–2 normalizers; metrics
  from `trading.performance.compute_metrics` (Task 1); health, the evidence
  gate, completeness, session labels and breakdown strength from
  `trading.monitor` (Task 2); regime history and the causal bar-close matcher
  from `market_intelligence.research.engine` (Task 5 over Task 3); broker
  execution metrics and quality classes from
  `trading.execution_intelligence.build_execution_intelligence_report`
  (Task 4); finding classifications and confidence levels from
  `market_intelligence.research.contracts` (Task 5).
* **Models never merge.** Models 1, 2 and 3 are evaluated in separate
  `evaluations[environment][model]` blocks. Cross-model comparison exists
  only as an explicit pairwise comparison within one environment, and only
  when both models pass the evidence gate.
* **Environments never merge.** Paper, broker and backtest are separate
  blocks; no metric is computed across environments.
* **Pure read layer.** Only repository read methods are reached through the
  reused Task 2/3/4/5 builders. No ORM writes, no commits, no MT5, no
  network, no AI provider, no backtest is run and no synthetic trade is
  generated.
* **Nothing in the trading path imports this package** (pinned by AST tests).

## Evaluation capabilities

| Dimension | What the lab does |
| --- | --- |
| **A. Model** | Per environment × model: total signals/attempts considered, verified closed trades, wins/losses/breakevens, win rate, average win/loss R, expectancy R, total R, profit factor (undefined when there are no losing trades), maximum observed losing streak, max drawdown R, outcome completeness (environment-wide), evidence quality (health status/flags, outcome source ratio, record sources, outcome inventory) and available sample size with the Phase 2 sample tier. The Task 2 evidence gate (≥ 30 closed verified trades and ≥ 80% completeness) decides whether a performance verdict is drawn at all. |
| **B. Instrument** | Per instrument slice: metrics, stronger/weaker/neutral label at ≥ 10 trades, `INSUFFICIENT_EVIDENCE` below 10, bootstrap CI at ≥ 30, and pairwise tests (realised R and win rate) when both slices have ≥ 10 trades and the model evidence gate is met. Instruments are never declared profitable/unprofitable from an inadequate sample. |
| **C. Session** | Uses the stored session attribution (`session_primary`, never re-derived; backtests use the existing normalizer helper) and the existing NY-clock session definitions in `trading.sessions` (Model 2's own key namespace `m2_*` maps to the same shared windows). No boundary is invented or modified. Missing attribution is disclosed. |
| **D. Direction** | Long (buy) versus Short (sell) using stored direction attribution. Compared only when each direction has ≥ 10 closed verified trades and the model evidence gate is met. |
| **E. Market regime** | Reuses Task 3's deterministic, no-lookahead regime history via Task 5's causal matcher. A trade entry is matched to the latest classified bar whose **close is at or before** the entry time; a match older than 3 bar durations is refused as stale. Stale, missing, out-of-coverage and unclassified data are disclosed and never used as valid evidence. Slices: trending (and trending up / trending down directional splits), ranging, high/low volatility, expansion, contraction, unclear. |
| **F. Execution-adjusted** | Reuses Task 4's broker execution diagnostics (broker environment only). Two questions stay separate: (1) strategy performance from closed verified outcomes; (2) broker execution quality from the execution journal and broker observations. No causation is claimed; trading losses are never attributed to execution without supporting evidence (a `HYPOTHESIS` only when gated strategy expectancy is negative **and** execution quality is degraded/poor, with limitations). Paper/backtest report `applicable: false` with no execution facts. |
| **G. Historical comparison** | `compare_periods(period A, period B)`: each period is filtered and normalised independently with the same filters and inclusion rules; supports overall model comparison and instrument, session, direction and regime slice comparisons. Period A and period B must not overlap (half-open ranges), so no trade enters both groups. A comparison is concluded only when both periods (or both slices) meet the evidence gate / slice floor; otherwise `INSUFFICIENT_EVIDENCE`. Exposed via the API with `compare_from`/`compare_to`. |
| **H. Findings** | Every finding uses the Task 5 vocabulary and carries `finding_id`, `classification`, `dimension`, `environment`, `model`, `observation`, `supporting_metrics`, `sample_size`, `evidence_refs`, `limitations`, `confidence` and `confidence_basis`. Findings are stored once in `findings` and indexed by `findings_by_classification`. |

### Additional outputs

* `evidence_sources` — each source with `status` (`used` / `partial` /
  `not_used` / `unavailable`), `read_only: true` and record count.
* `sample_sizes[environment][model]` — closed verified trades, sample tier,
  wins/losses/breakevens, considered/excluded counts, completeness ratio,
  outcome source ratio, record sources, regime matched/unmatched counts and
  broker execution submitted attempts.
* `data_quality[environment]` — the Task 2 environment data-quality block.
* `model_comparisons[environment]` — per-model gated status and pairwise
  permutation/Fisher comparisons with Holm-Bonferroni adjustment.
* `confidence_and_limitations` — descriptive level (`not_assessable` / `low`
  / `moderate`), basis and global limitations.
* `methodology` — the full methodology and threshold block.

## Metrics and formulas

All metric definitions are the Phase 2/4 Task 1–2 definitions, reused
verbatim (`trading.performance.compute_metrics`). Let `n` be the number of
closed verified records, `wins` the count with `pnl_r > 0`, `losses` with
`pnl_r < 0`, `breakevens` with `pnl_r == 0`.

| Metric | Formula / rule |
| --- | --- |
| `n_trades` | number of closed verified records (breakevens included) |
| `win_rate` | `wins / n` (breakevens stay in the denominator) |
| `gross_profit_r` / `gross_loss_r` | sum of positive / negative `pnl_r` |
| `total_r` | `gross_profit_r + gross_loss_r` |
| `expectancy_r` | `total_r / n` (mean realised R per closed trade) |
| `profit_factor` | `gross_profit_r / |gross_loss_r|`; `None` when there are no losing trades (never infinity) |
| `avg_win_r` / `avg_loss_r` | mean R over wins / losses (`None` when that side is empty) |
| `avg_achieved_r` | `total_r / (wins + losses)` |
| `payoff_ratio` | `avg_win_r / |avg_loss_r|` |
| `max_drawdown_r` | peak-to-trough decline of the cumulative-R curve from a 0.0 origin |
| `longest_loss_streak` | longest consecutive run of losses (a breakeven resets both streaks) |
| `completeness_ratio` | environment-wide `eligible / (eligible + incomplete + ambiguous exclusions)` from the Task 2 monitor |
| `expectancy_ci` | seeded bootstrap percentile 95% CI of the mean realised R; computed only when the slice has ≥ 30 closed verified trades |
| `strength` | Task 2 label: `stronger` (≥ 10 trades, positive expectancy), `weaker` (≥ 10, negative), `neutral` (≥ 10, zero), `insufficient_evidence` (1–9), `no_data` (0) |

Evidence gate (Task 2 `mon._evidence_gate`): `n_trades >= 30` **and**
`completeness_ratio >= 0.8`. It is applied per environment × model to decide
whether a performance verdict, pairwise comparisons and execution attribution
are concluded. Slice comparisons additionally require ≥ 10 closed verified
trades in each compared slice (`MIN_INFERENCE_TRADES`).

## Statistical methods and assumptions

All statistics are computed by `market_intelligence.evaluation.stats`. No
SciPy; NumPy is an existing requirement. Every random procedure is seeded
deterministically from the test's identity (`crc32` of the slice keys), so
reports are reproducible.

| Method | Use | Assumptions / notes |
| --- | --- | --- |
| **Seeded bootstrap percentile CI** (`bootstrap_mean_ci`, 95%, 1,000 resamples) | Mean realised R per gated slice (≥ 30 trades). | Closed trades in one slice are an exchangeable (roughly i.i.d.) sample; no normality assumption. Descriptive only, not adjusted for multiple comparisons. Trades from the same market period or correlated instruments are not assumed independent (effective sample size may be smaller than n). |
| **Two-sided permutation test** (`permutation_test_mean_diff`) | Difference in mean realised R between two slices / models / periods. | Under the null the two groups' labels are exchangeable (same distribution); no normality assumption. Exact enumeration when `C(n, n1) <= 5000`; otherwise seeded Monte Carlo with `(extreme + 1) / (iterations + 1)` (2,000 iterations). Trades are treated as independent observations; clustering (several trades in the same market period or instrument) is not corrected, so p-values are approximate. |
| **Two-sided Fisher exact test** (`fisher_exact_two_sided`) | Difference in win proportion (wins vs non-wins). | Independent trades, fixed margins; exact for small counts; no asymptotic approximation; clustering within the same market period is not corrected. |
| **Holm-Bonferroni** (`holm_bonferroni`) | Multiple-comparison adjustment within each dimension family (all pairwise comparisons in one dimension for one environment × model; period comparisons across models/slices in one family). | Controls the family-wise error rate; p-values are adjusted and reported both raw and Holm-adjusted. |

Decision rule: a difference is described as statistically significant when
the Holm-adjusted permutation p-value is below `ALPHA = 0.05`; a non-significant
difference is explicitly reported as "consistent with chance at the 5%
level", never as evidence of equality. No arbitrary threshold labels a model
profitable: profitability/underperformance language is avoided; the model
finding reports the exact distribution, the Task 2 health status and the CI,
and negative gated expectancy raises a `HYPOTHESIS` only.

## Finding classifications and evidence requirements

The vocabulary is Task 5's, imported not redefined:

| Classification | When the lab uses it |
| --- | --- |
| `VERIFIED_OBSERVATION` | Exact stored-evidence facts: the closed-outcome distribution of a model; each period's exact distribution in a period comparison. |
| `STATISTICAL_OBSERVATION` | Descriptive statistics/associations: gated model statistics and health status, slice stronger/weaker labels, pairwise/period differences, regime associations, execution quality. |
| `HYPOTHESIS` | Possible explanation requiring investigation: negative gated expectancy; degraded/poor broker execution alongside gated negative strategy expectancy (never causation). Always `confidence: low`. |
| `INSUFFICIENT_EVIDENCE` | Sample below the floor/gate, no closed trades, no matched regime data, no broker execution attempts, fewer than two eligible slices/models, stale-only regime data, comparison not concluded. |
| `DATA_QUALITY_WARNING` | Excluded attempts, incomplete/ambiguous exclusions, low completeness, missing attribution, open outcomes, stale/missing/out-of-coverage regime data, missing regime assets. |

Every finding's `evidence_refs` are stable locators into the report's own
sections: `evaluations:<env>:<model>:<dimension>`,
`sample_sizes:<env>:<model>`, `data_quality:<env>`,
`model_comparisons:<env>`, `evidence_sources:<name>` and, for period
comparisons, `comparison:<env>:<model>[:<dimension>:<key>]`. Confidence is
descriptive only (`not_assessable`, `low`, `moderate`; `moderate` is the
ceiling for observational evidence) with a `confidence_basis` sentence.

## API endpoints and filters

`GET /api/strategy-evaluation` — registered from `app.api.register_api` via
`app.strategy_evaluation_api.register_strategy_evaluation_api`, protected by
`@admin_required` (anonymous → 401, client → 403), read-only (other verbs →
405), `Cache-Control: no-store`.

| Parameter | Meaning |
| --- | --- |
| `date_from` / `date_to` | NY-date bounds (same parsing as the Phase 2 / monitor / research endpoints), half-open UTC entry-time range |
| `model` | `MODEL_1` \| `MODEL_2` \| `MODEL_3` |
| `environment` | `paper` \| `broker` \| `backtest` |
| `instrument` | exact instrument/asset name (e.g. `EURUSD`), normalised to upper case |
| `session` | an existing session key: shared `asian_range`, `london_open`, `ny_am`, `ny_lunch`, `ny_pm`; Model 2 `m2_asian`, `m2_london`, `m2_ny_am`, `m2_lunch`, `m2_ny_pm` (mapped to the same shared windows); `outside` |
| `direction` | `buy` (long) \| `sell` (short) |
| `regime` | `trending` \| `trending_up` \| `trending_down` \| `ranging` \| `high_volatility` \| `low_volatility` \| `volatility_expansion` \| `volatility_contraction` \| `unclear` |
| `timeframe` | regime timeframe: `M5` \| `M15` \| `H1` \| `H4` (default `M15`) |
| `as_of` | ISO-8601 UTC instant for the regime evaluation "now" (default real now) |
| `include_execution` | `1`/`true` (default) adds the Task 4 broker execution diagnostics; `0`/`false` omits them |
| `refresh` | `1`/`true` bypasses the TTL cache for this request and stores the freshly built report |
| `compare_from` / `compare_to` | when both are supplied, period A is `date_from`..`date_to` (both required) and period B is `compare_from`..`compare_to`; returns `{"available": true, "comparison": {...}, ...}` instead of a single evaluation |

Responses: `{"available": true, "report": {...}, "filters": {...},
"finding_classes": [...]}` (or `"comparison"`). 400 with an explicit `reason`
for invalid parameters (`invalid_model`, `invalid_environment`,
`invalid_instrument`, `invalid_session`, `invalid_direction`,
`invalid_regime`, `invalid_timeframe`, `invalid_as_of`,
`invalid_include_execution`, `invalid_refresh`, `invalid_date_from`,
`invalid_date_to`, `invalid_date_range`, `invalid_compare_period`,
`missing_period_a`, `invalid_compare_from`, `invalid_compare_to`,
`invalid_compare_range`, `overlapping_compare_periods`, `invalid_request`); 503
`{"available": false, "reason": "evaluation_unavailable"}` on a database read
failure or `evaluation_data_unavailable` on a file error.

**Filter semantics.** `model`, `environment` and `date_from`/`date_to` bound
the whole view. `instrument`, `session`, `direction` and `regime` are slice
filters: the closed records are filtered before metrics are computed (using
the same Task 1 engine) and the regime filter keeps only causally matched
trades in the selected regime(s) (`trending` includes `trending_up` and
`trending_down`). Task 2's health status, outcome inventory and
environment-wide completeness still describe the unfiltered
environment/model view and this is disclosed in the limitations. Task 4's
execution view accepts instrument and direction filters; a session filter is
applied through Task 4's per-session breakdown row; a regime filter does not
filter execution diagnostics (disclosed). An instrument filter matches the
stored asset attribution case-insensitively by upper-casing the query.

## Resource usage, caching and bounded processing

* Lightweight local Python and SQLite only; no language model, no paid API,
  no new key, no network call, no new dependency, no backtest.
* In-process TTL cache (`CACHE_TTL_SECONDS = 60`, `CACHE_MAX_ENTRIES = 8`,
  thread-safe `OrderedDict`) keyed by engine identity, date range, models,
  environments, instrument, session, direction, regime, timeframe,
  `include_execution`, `as_of` and data root. When `as_of` is omitted the key
  is bucketed to the current minute. `refresh=1` bypasses the cache and
  replaces the cached entry. `compare_periods` is not cached.
* Regime analysis is bounded to at most `MAX_REGIME_ASSETS = 12` instruments
  per request (the most-traded instruments in scope); instruments beyond the
  limit are reported as `regime_asset_limit_reached` and excluded from regime
  matching rather than guessed.
* Pairwise comparisons are `O(k^2)` over eligible slices with a fixed 2,000
  Monte Carlo iterations (exact enumeration capped at 5,000 assignments) and
  a 1,000-resample bootstrap; bounded and deterministic.
* Typical build on synthetic data: well under a second; cached repeat:
  instant.

## Data-quality limitations

* Local regime exports cover 1–4 September 2026 only and carry provisional
  timestamps; current-condition context at the real present time is honestly
  `stale`. Regime matching is at bar close; sub-bar regime transitions are
  not detected. The regime dimension reports `history_coverage` (first and
  last classified bar close, classified bar count per asset) and states that
  regime conclusions are limited to that short local history.
* Execution evidence is broker-only; per-trade execution-to-outcome linkage
  is not performed, so execution findings are aggregate and never attribute
  losses to execution.
* Environment completeness is environment-wide, not per model or slice.
* Session attribution is the stored value; where a stored attribution or a
  timestamp conversion is unverified, that limitation applies to the slice.
* Backtest records are historical simulations and are never treated as live
  performance.
* Statistical tests assume exchangeable trades within a slice and are
  adjusted within a dimension family only; they do not adjust across
  dimensions and are not a substitute for pre-registered hypotheses. Trades
  are treated as independent observations: trades taken in the same market
  period or in correlated instruments are not assumed independent, so
  p-values are approximate and the effective sample size may be smaller than
  the trade count.
* Thresholds are engineering defaults, not optimised parameters; no parameter
  is optimised against the evaluation data.

## What the lab can and cannot conclude

**Can:** report exact closed-outcome distributions and R-multiples per
environment × model; apply the Task 2 evidence gate and health status;
identify stronger/weaker instrument, session, direction and regime slices with
their sample sizes and bootstrap intervals; test for statistically detectable
differences in realised R and win rate with Holm-adjusted permutation and
Fisher exact tests; report broker execution quality separately; compare two
historical periods with independent evidence; classify every statement and
cite its evidence.

**Cannot:** establish causation from correlation; declare a model or
instrument profitable or unprofitable below the evidence gate; treat
open/skipped/rejected/unverified attempts as outcomes; merge paper, broker
and backtest evidence; merge Models 1, 2 and 3 into one performance
conclusion; use stale, missing or out-of-coverage regime data as evidence;
attribute trading losses to execution without sufficient supporting
evidence; run a backtest or generate synthetic trades; or change any
strategy, risk, execution, setting or model.

## Safety confirmation

The lab **cannot modify trading behaviour**: it performs no database writes,
no MT5 interaction, no order placement/modification/closure, no
strategy/risk/lot/session/asset change, no backtest, no synthetic trade, no
automatic optimisation or application of recommendations, and preserves the
Q03 and Q11 holds (`model2_q03_q11_holds_preserved: true`). Tasks 1–5 remain
intact. The production `.env` and `data/trading.db` were not modified (SHA-256
unchanged: `.env` `bba60bb…`, `data/trading.db` `11c9924…`).

## Testing

Focused offline validation (temporary SQLite, synthetic candles/exports, no
live terminal, no network):

```
python -I -B tools/model2_safe_tests.py tests/test_strategy_evaluation.py -q
```

Task 6 focused file: **63 passed** (56 original + 7 review-fix regression tests: overlapping period refusal engine/API, comparison JSON serialisation, cache-hit `cached` flag without mutating the stored report, regime `history_coverage` + short-history limitation, non-independence methodology disclosure, naive-UTC date-bound validation). Coverage: model 1/2/3 separation and
environment separation; outcome calculation correctness and reuse equality
with Task 2; open/skipped/incomplete exclusion; instrument comparisons and
small-sample non-significance; session comparisons and Model 2 key mapping;
long vs short comparison and one-sided small-sample refusal; causal
no-lookahead regime matching, directional trending slices, stale and missing
regime data, regime filter, regime asset limit; execution separation
(broker-only, insufficient below floor, omitted when not requested, no
causation); historical period comparisons (significant, insufficient,
validation, API); small-sample and completeness gate handling; statistical
helper correctness (bootstrap CI, exact and Monte Carlo permutation, Fisher
exact known values, Holm-Bonferroni); determinism and JSON safety; evidence
traceability and classification vocabulary; hypothesis never verified;
validation of invalid filters; API authentication, GET-only, no-store, 503;
route registration; read-only guarantees (no session commit, no new
records, no write/network/execution surface, no trading module imports the
package, no execution/MT5 imports, Q03/Q11 holds preserved, Tasks 1–5
present); cache correctness (hit, refresh, filter separation, bounded size,
TTL expiry); empty database handling; missing attribution and incomplete
data disclosure.

Relevant regression tests (Tasks 1–5 and related Phase 2/execution suites):
**491 passed**.

Full suite: **3080 passed / 42 failed / 80 errors / 1 skipped** (collected
3203). Clean-HEAD collection is 3147 tests (3024 passing + the same 122
pre-existing Model 2 research failures/errors in
`test_model2_historical_preparation`, `test_model2_mt5_export` and
`test_model2_stage2`), and Task 6 adds exactly 56 tests — 3024 + 56 = 3080
passed, with the failing/erroring set unchanged. No new failure or error is
introduced by Task 6. (The recorded baseline of 3021 passed predates the three
Task 5 review-fix regression tests; the comparison above is against the
current clean HEAD.)
