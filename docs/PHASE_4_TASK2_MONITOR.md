# Phase 4 — Task 2: Model Performance & Health Monitor

Status: implemented, not committed, not deployed. Read-only and advisory only.
Capture remains **disabled by default** (`TRADE_OUTCOME_CAPTURE_ENABLED=false`),
the production database was not migrated or written, and `.env` was not
modified. Task 1 (A1, A2, A3 + follow-up corrections) is preserved unchanged.

## What changed

| File | Change |
| --- | --- |
| `trading/monitor.py` | **new**: read-only monitor. Reuses the Phase 2 normalizers, pure metrics engine and broker money aggregate; adds loss rate, duration, outcome-compliance accounting, health assessment, model comparison, history/rolling series, Model 2 diagnostics and data-quality disclosure. |
| `trading/performance.py` | `ClosedTrade` gains ignored-by-metrics metadata: `duration_minutes`, `record_source`, `path_status`, `path_reason` (additive, validated, defaults keep all existing callers unchanged). |
| `trading/intelligence.py` | normalizers stamp `record_source` (`outcome`/`legacy`/`backtest`), `path_status`/`path_reason` from the outcome row, and a duration where the timestamps support one. |
| `trading/aggregation.py` | public `money_metrics(...)` alias over the existing broker money aggregate. |
| `app/api.py` | read-only admin endpoint `GET /api/performance/monitor` (same NY date parsing, `Cache-Control: no-store`, 400 for invalid model/environment/date, 503 on DB failure). |
| `app/templates/performance.html` | additive sections only: Model health assessment, Model comparison, Performance history, Model 2 diagnostics, Data quality & confidence, Methodology & thresholds. Existing sections/IDs preserved. |
| `app/static/js/performance.js` | loads `/api/performance/monitor` in the same explicit-Apply/Reset `Promise.all` load (4th request, abortable, monitor failure does not break the Phase 2 tables); renders the new sections from the payload verbatim. |
| `tests/test_phase4_task2_monitor.py` | **new**: 34 focused tests. |
| `docs/PHASE_4_TASK2_MONITOR.md` | this document. |

No strategy, scanner, executor, risk, reconciliation-writer, session, asset,
Model 2 Q03/Q11 hold or Phase 3 code was changed. Nothing in the monitor can
enable/disable a model, change sessions/assets, or alter any trading setting.

## Architecture and integration

The monitor is a presentation/assessment layer over the existing Phase 2
pipeline:

```
TradeOutcome rows (Phase 4, finalized = preferred)
Trade / Signal / BrokerObservation rows (Phase 2 legacy fallback)
        │
        ▼  trading.intelligence.paper_closed_trades / broker_closed_trades /
           backtest_closed_trades  (unchanged gates, duplicate rules, exclusions)
        │  ClosedTrade records (+ duration / source / path metadata)
        ▼  trading.performance.compute_metrics  (unchanged metric definitions)
           trading.aggregation.money_metrics   (unchanged broker money rules)
        │
        ▼  trading.monitor.build_monitor_report  → report_to_dict
        │
        ▼  GET /api/performance/monitor → performance.js → performance.html
```

* **One eligibility source.** Whether a trade counts is decided only by the
  Phase 2 normalizers. The monitor never re-implements inclusion gates, so a
  result on `/api/performance*` and the same model/source slice of
  `/api/performance/monitor` always agree on trade counts (pinned by tests).
* **Environments never merge.** Paper (simulated fills), broker (verified
  closed positions) and backtest (historical simulation) are separate rows,
  sessions, assets, histories and comparisons. Backtest health is never a live
  label and backtest results are explicitly labelled as simulations.
* **No duplicate counting.** The unique `trade_id` index, the normalizers'
  duplicate-fingerprint / duplicate-claim rules, and the per-trade outcome
  lookup all remain in force. A settled attempt appears once.
* **Incomplete/ambiguous evidence is excluded and disclosed.** Excluded
  attempts stay in the exclusion categories; OPEN outcomes held for ambiguous
  broker claims or an unverified offset are counted in the inventory but are
  not results; high exclusion rates block a health label.
* **No fabricated values.** Missing model attribution stays `""` (reported as
  "Unattributed", never folded into a model); missing R/timestamps/duration/
  money remain `None`; unavailable renders as "—".

## Metrics and definitions

Reused verbatim from Phase 2 (`trading/performance.py`): total closed trades
(n), wins, losses, breakevens, win rate = wins/n (breakevens in denominator),
gross profit R, gross loss R, net/total R, average win R, average loss R,
expectancy R = total R/n, profit factor = gross profit/|gross loss| (`None`
with no losses), max drawdown R (standard peak-to-trough from a 0.0 origin),
longest win/loss streak (breakeven resets both), equity curve, Phase 2 sample
tiers (0 No data; 1–9 Insufficient; 10–29 Limited; 30–49 Developing; 50+
Stronger).

Added by Task 2:

| Metric | Definition / inclusion rule |
| --- | --- |
| `loss_rate` | losses / n, breakevens in the denominator; `None` when n = 0. |
| duration | minutes between two reliable timestamps: paper = signal entry → settlement bar; broker = verified entry fill → verified exit fill only (never the signal time; unverified closures have no duration); backtest = its own entry → exit. `samples` = records with a duration; mean/median/min/max over those only. |
| `record_sources` / `outcome_source_ratio` | how many counted records came from a finalized `TradeOutcome` (`outcome`) versus the Phase 2 fallback (`legacy`) or backtest; ratio = outcome-sourced / all counted (`None` with none). |
| `outcome_inventory` | stored `TradeOutcome` rows per source/model: closed vs open, closed paths COMPLETE/INCOMPLETE, ambiguous-claim holds, unverified-offset holds, missing model attribution, path-reason counts. Inventory of stored rows, not a second eligibility decision. |
| `coverage` | first/last entry time and first/last exit time among counted records (UTC). |
| completeness ratio | environment-wide: `eligible / (eligible + incomplete + ambiguous exclusions)`, from unfiltered Phase 2 exclusion accounting. Still-open, not-settled, duplicate and attribution-only exclusions are disclosed separately and excluded from this denominator. `None` when the denominator is 0. |
| history | daily / weekly / monthly buckets on the New York calendar (ISO week; month) and a rolling 20-trade series, over realized closed verified trades only in the metrics engine's deterministic order. Pending, incomplete and ambiguous outcomes are never included or estimated. Records without a realization time are counted as `undated_records`. Rolling points exist from 20 trades onward; a point with `index = end` is the metrics engine computed over ordered trades `end-20 .. end-1` and is dated by that window's last trade's realization time. |

All floats are rounded to 4 decimal places (Phase 2 convention). `None` means
undefined for the input; measured zeroes are `0.0`.

## Health classification methodology

Thresholds are module constants and travel in the payload under
`methodology`:

| Constant | Value | Basis |
| --- | --- | --- |
| `MIN_CLOSED_TRADES` | 30 | approved Phase 2 "Developing evidence" floor |
| `MIN_COMPLETENESS` | 0.8 | at least 4 of 5 settled candidates in the source countable |
| `RECENT_WINDOW_TRADES` | 20 | recent window = last 20 closed trades in engine order |
| `EXTENDED_LOSS_STREAK` | 5 | attention flag: ~3% run at a coin-flip win rate |
| full giveback | `max_drawdown_r >= gross_profit_r` | curve fell by at least everything it made |
| recent negative | last 20 closed trades expectancy < 0 | recent deterioration flag |
| `STRENGTH_MIN_TRADES` | 10 | Phase 2 "Limited sample" floor for session/asset labels |

Classification, in order:

1. **backtest** source → `simulation_not_assessed` (never a live label).
2. Gate not met (fewer than 30 closed verified trades, or environment
   completeness `None` / below 0.8) → `insufficient_evidence`. No healthy or
   unhealthy label is given; the explanation states the numbers and says
   performance cannot yet be assessed.
3. `expectancy_r < 0` → `unhealthy`.
4. `expectancy_r == 0`, or any risk flag (`drawdown_full_giveback`,
   `extended_loss_streak`, `recent_negative_expectancy`) → `caution`.
5. Otherwise → `healthy`.

Every assessment carries `evidence` (n, sample tier, completeness, expectancy,
profit factor, drawdown, gross profit, net R, longest loss streak, recent
window figures) and plain-language `explanation` lines. Health is advisory
measurement: nothing reads it to enable, disable or change a model.

### Breakdown strength labels

Session and asset rows are `stronger` (n >= 10, positive expectancy), `weaker`
(n >= 10, negative expectancy), `neutral` (n >= 10, zero expectancy),
`insufficient_evidence` (1–9 trades) or `no_data` (0 trades). Sessions use the
stored `session_key` exactly as Phase 2 provides it (never re-derived from
timestamps); the five core sessions (Asian, London, NY AM, Lunch, NY PM) are
always listed for each source/model. Assets are listed per traded symbol with
loss concentration (top-loss asset's share of gross loss R) and an
`insufficiently_sampled_assets` list. Nothing is removed or disabled.

## Model comparison

Per environment (never across environments): one row per known model with the
same date range, outcome definition, cost treatment (R-based; broker money
reported separately with its coverage) and inclusion rules. A model is
ranked only when it meets the evidence gate; models below the gate are shown
but excluded from the ranking. Ranking (by expectancy R, then total R)
requires at least two eligible models, and the notes state that different
sample sizes do not establish a meaningful difference.

## Model 2 diagnostic attention

`model2_diagnostics` reports, per environment: holds
(`execution_blockers()` = `unresolved_Q03`, `unresolved_Q11`,
`trade_management_not_integrated`), unresolved entry rules, trade count and
sample tier, completeness ratio, outcome-source ratio, expectancy, profit
factor, drawdown, win/loss rate, longest and current losing streak, duration
stats, session and asset breakdowns, loss concentration, outcome inventory,
money coverage (broker), MFE/MAE over COMPLETE closed paths only, and plain
statements. When evidence is insufficient the statement says so explicitly
rather than explaining underperformance. When sufficient it reports what the
statistics show and states that they do **not** establish a cause. Q03/Q11
holds, purge/CISD/FVG/entry/SL/TP/risk/session rules are untouched.

## Data availability (rechecked 2026-12-16)

Local `data/trading.db` is the stale pre-Phase-1 dev database (1 signal
`MODEL_1`, 1 unexecuted trade, 42 legacy backtests with no model tag, 358
legacy backtest trades; no `trade_outcomes` table, no Phase 4 columns). With
the monitor's rules it yields **zero** eligible closed forward trades for
Model 1/2/3 (paper or broker) and only unattributed legacy backtests (not a
live result). The monitor therefore reports `insufficient_evidence` / "no
data" for every model and source on this database, with the reason stated —
no sample performance is manufactured. No production deployment database was
accessed.

## API

`GET /api/performance/monitor` (admin only, `Cache-Control: no-store`):

* query: `date_from`, `date_to` (NY dates, same parser/bounds as
  `/api/performance*`, half-open on entry time), optional `model`
  (`MODEL_1|MODEL_2|MODEL_3`), optional `environment`
  (`paper|broker|backtest`). Invalid values → 400 with `reason`
  (`invalid_model`, `invalid_environment`, `invalid_date_from`,
  `invalid_date_to`, `invalid_range`). DB failure → 503
  `monitor_unavailable`.
* response: `{available: true, filters: {...}, report: {...}}` where `report`
  holds `generated_at_utc`, `model_performance`, `session_performance`,
  `asset_performance`, `loss_concentration`, `comparisons`,
  `model2_diagnostics`, `data_quality`, `methodology`. Datetimes are naive UTC
  serialized with a trailing `Z`.

The dashboard Performance page (`/console/performance`) adds the monitor
sections and loads this endpoint with the same filters as the three Phase 2
endpoints; the browser performs no calculations.

## Tests

`tests/test_phase4_task2_monitor.py` (34 tests): hand-checked metric formulas
and reuse equality; wins/losses/breakeven; drawdown/streak boundaries;
zero-trade models; insufficient samples (29 trades); completeness lockout;
incomplete/ambiguous/duplicate exclusion and disclosure; ambiguous OPEN hold;
missing model attribution; session performance and core session listing;
asset performance, loss concentration and insufficient sampling; comparison
consistency and non-ranking of insufficient models; no cross-environment
merging; health healthy/unhealthy/caution (streak, giveback, recent negative);
documented thresholds; NY calendar bucketing; rolling window boundaries and
engine equality; undated handling; broker duration only from verified fills;
Model 2 diagnostics (holds, breakdowns, statements, insufficient case);
half-open date filter and validation; view filters; data-quality disclosure;
outcome provenance inventory; determinism and JSON serialization; API
admin gate, shape, filters, 400s, empty-DB honesty; page sections and script
wiring without auto-fetch.
