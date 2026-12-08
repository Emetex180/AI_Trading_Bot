# Phase 2 completion — Model & Asset Intelligence

**Status:** implemented and test-verified offline; **not** browser-verified,
**not** deployment-data-verified, and **not** trading-validated. All Phase 2
work is uncommitted in the working tree of branch `phase-1-reliability`
(HEAD `95dbc48`). Phase 1's approval status is unchanged by Phase 2: per
`PHASE_1_REVIEW.md`, the H1–H4 fixes are in, medium findings M1–M8 remain
open, and Phase 1 is not approved for trading-enabled validation or
deployment.

Nothing in Phase 2 claims profitability. Backtest and paper figures are
historical simulations with simulated fills; they are not verified live
performance, and the dashboard labels them as such.

## 1. Objective

Make the existing three trading models (Model 1/2/3) measurable, comparable,
and understandable from records the system already stores — without changing
any strategy rule, execution path, risk control, or production setting, and
without new frameworks, databases, tables, or migrations.

## 2. Tasks 0–8 delivered

| Task | Deliverable |
| --- | --- |
| 0 | Offline test baseline (2,371 passed / 42 failed / 1 skipped / 80 errors; all 122 non-passing items pre-existing research tests) and a read-only deployment census script (`tools/phase2_census.py`). |
| 1 | Pure metrics core `trading/performance.py` — `ClosedTrade`, `compute_metrics`, sample-size classification. No I/O. |
| 2 | Read-only normalizers `trading/intelligence.py` — paper, broker, and backtest records normalized separately into `ClosedTrade`, with every exclusion counted and reasoned. Additive repository read methods only; no writes. |
| 3 | Broker money evidence capture: MT5 deal `profit`/`commission`/`swap`/`fee` and account `trade_mode` persisted verbatim into existing observation JSON (missing values stay null, never zero). Capture only — no decision logic changed. |
| 4 | Model 2 paper settlement mirroring Model 3's existing mechanism (stored entry/SL/TP, SL-wins collision, exactly-once via the existing guarded close). No strategy change. |
| 5 | Aggregation service `trading/aggregation.py` — per-model results by environment, model×asset and model×session groups, broker money with coverage, diagnostics. |
| 6 | Read-only API: `GET /api/performance`, `/api/performance/assets`, `/api/performance/sessions` in `app/api.py`. No duplicated calculations. |
| 7 | Operator-console page `/console/performance` (admin-only) with filters, overall/asset/session tables, cumulative-R sparklines, broker money panel, and data-quality diagnostics. Plus API filter validation (400 on unsupported model/environment). |
| 8 | This document and the integrated verification pass (see §10–§12). |

Decisions D1–D8 (approved at Task 0) govern throughout: fixed sample-size
thresholds (§4); go-forward money capture (§6); Model 2 paper settlement
(§7); broker R from actual deal prices/volumes with unverified positions
excluded; operator console only (client portal untouched); read-only
environment classification with unknown demo/live left unknown; legacy
backtests unattributed (§5); R-based primary metrics, money only where real
money evidence exists (§6).

## 3. Data sources and trust limits

- **Paper trades** (`trades` rows with the exact Model 2/3 paper-executor
  reasons): trusted only when settled with outcome + exit time + finite
  `pnl_r`. Model 3 paper results are **simulated fills**, labelled
  "Paper trading — simulated fills" everywhere they appear; they are not
  broker performance.
- **Broker trades**: trusted only from reconciler-proven CLOSED position
  evidence (`broker_observations`), reconstructed from actual deal
  prices/volumes. Positions with issues, missing/ambiguous links, netting
  deals, or incomplete deal history are excluded with reasons, never
  guessed. Phase 1's principle is preserved: observations never modify
  `Trade` records. Partial closes reconstruct only where Task 3 persisted
  the full deal list; older rows without it are excluded
  (`partial_close_evidence_incomplete`).
- **Backtests**: trusted as simulations. Model attribution comes from the
  run's recorded params; runs without one are the explicit legacy category
  (§5). Backtest session keys use the engine's own derivation.
- **Money**: only from per-deal broker-reported fields captured by Task 3.
  Pre-Task-3 history has no money evidence and none is invented.
- The local `data/trading.db` in this checkout is a stale pre-Phase-1
  development database (1 signal, 1 trade, 42 legacy backtests, Phase 1
  tables absent). All development verification used synthetic temporary
  databases; no figure in any test or document describes deployment data.

## 4. Metric definitions and thresholds

R-based only, computed by `trading/performance.py` from normalized closed
trades. Wins `pnl_r > 0`, losses `< 0`, breakeven exactly `0.0`. Breakevens
count in `n`, win-rate, and expectancy denominators; they are excluded from
average-win/average-loss denominators, reset streaks, and — by definition —
profit factor and payoff ratio are `None` (unavailable, never zero) when
there are no losses. `avg_achieved_r = total_r / (wins + losses)`.
Max drawdown is the standard peak-to-trough decline of the cumulative curve
from a zero starting point (this intentionally differs from the backtest
engine's positive-peak-only variant). Ordering is by exit time with
deterministic tie-breaks; timestamps are naive UTC; floats round to 4 dp.
Unavailable metrics are `None`, never fabricated zeros.

Sample-size tiers (D1), always shown with the actual count: 0 trades =
"No data"; 1–9 = "Insufficient data"; 10–29 = "Limited sample"; 30–49 =
"Developing evidence"; 50+ = "Stronger historical evidence".

## 5. Paper / broker / backtest distinctions

The three environments are never merged into one result. Model totals,
asset groups, and session groups are keyed by environment first. Source
labels are carried verbatim from the API: "Paper trading — simulated
fills", "Broker — broker-observed closed positions", "Backtest —
historical strategy simulation". Broker records are never labelled demo or
live: account type is unknown unless a captured `trade_mode` reliably
classifies it, and the historical record has none. Legacy backtests (no
recorded model) appear under an explicit unattributed group and are
excluded from per-model figures. Session attribution for forward trades is
the session stored at signal time — never re-derived; missing attribution
stays missing and is counted in diagnostics.

## 6. Money and coverage rules

Money exists only for broker positions where **every** deal in the verified
history reports all four fields (`profit`, `commission`, `swap`, `fee`).
Missing is never substituted with zero, and partial sums are never
presented as totals. A group money figure sums the complete positions and
reports coverage (`n_positions` of `n_positions_total`) plus a reason when
coverage is partial or absent. Aggregate money sums all deals of a verified
position, including verifiable partial closes — never the final closing
deal alone. Gross (Σ profit) and net (Σ profit+commission+swap+fee) are
distinguished. Paper and backtest groups never carry money figures.

## 7. Model 2 paper settlement assumptions

Settlement mirrors Model 3 exactly: on each new M1 candle (settle-before-
feed, in both warm-up and live stepping), OPEN Model 2 paper positions are
checked against their stored entry/SL/TP. A candle touching both SL and TP
settles as a loss (conservative rule, same as Model 3). The entry candle
itself never settles; non-finite candles are ignored. Outcomes write to the
existing lifecycle fields (`outcome`, `exit_price`, `exit_time_utc`,
`pnl_r`, `bars_held`) through the existing exactly-once guarded close, so
restarts cannot double-settle. Legacy unsettled Model 2 rows (`outcome=''`)
are never backfilled and never restored as open. No Model 2 strategy rule
(CISD, FVG, liquidity, sessions, entry/SL/TP) was changed.

## 8. API endpoints, filters, responses, access

All three endpoints are `GET`, admin-required (`@admin_required`, same as
the console), `Cache-Control: no-store`, and return
`{available, groups, diagnostics, filters}` on success or
`{available: false, reason}` on failure (503 `performance_unavailable` on
store errors; 400 reasons `invalid_date_from`, `invalid_date_to`,
`invalid_range`, `invalid_model`, `invalid_environment`).

- `GET /api/performance` — overall groups per model × environment with the
  full metric set and money/coverage where applicable.
- `GET /api/performance/assets` — model × asset groups.
- `GET /api/performance/sessions` — model × session groups (stored session
  keys for forward trades; engine-derived for backtests).

Shared filters: `model` (model_1/2/3) and `environment`
(paper/broker/backtest) are validated — unsupported values are HTTP 400,
valid-but-unmatched values return empty groups. `asset` and `session` are
exact-match filters on their endpoints (valid-but-unmatched → empty).
`date_from`/`date_to` follow existing API conventions (New York dates; the
end date covers the whole day) and apply half-open `[from, to)` filtering on
entry time. One `build_report` run serves all filters; there is no second
calculation path. The `filters` echo is uniform across endpoints, with
inapplicable keys reading `null`.

## 9. Dashboard

`/console/performance` (added to the operator console nav; the client
portal is unchanged and cannot reach it — it returns 403 for client
accounts and a redirect/401 for anonymous users). Sections: overall per
model × source with cumulative-R sparklines, asset intelligence, session
intelligence, broker money with coverage, and data-quality diagnostics in
readable language with raw exclusion codes preserved. Filters: date range,
model, source, asset, session; active filters are displayed; Reset clears
them. Rapid changes are debounced (250 ms) and superseded requests aborted.
Loading, empty, unavailable, and error (with Retry) states are handled.
The page performs no metric calculations of its own — it formats API
figures, renders unavailable values as "—" (never zero), and takes source
labels from the payload verbatim. Phase 2 styling uses existing
`var(--c-*)` design tokens only; effective palette values come from the
established app theme (background `#0B0F14`, surface `#111820`, accent
`#00A8FF`, positive `#22C55E`, negative `#EF4444`, primary text `#F8FAFC`,
secondary text `#9AA8B8`). Chart lines reuse the pre-existing app-wide
`ictChartTheme` accent. The one known palette deviation — secondary text
`#9AA8B8` vs the brief's `#94A3B8` — is a pre-existing design-system item,
deliberately unchanged (see §11).

## 10. Test commands and actual results

Environment: Python 3.12 (`py -3.12`), offline, synthetic temporary
databases; no MT5 connection, no network, no orders placed.

- Full suite (`py -3.12 -m pytest -q`, Task 8, 2026-12-09): **2,486 passed,
  42 failed, 1 skipped, 80 errors** (2,609 collected) in 511 s. The 122
  non-passing items are exactly the Task 0 baseline research set —
  `tests/test_model2_historical_preparation.py` (24 failed + 80 errors),
  `tests/test_model2_mt5_export.py` (17 failed), `tests/test_model2_stage2.py`
  (1 failed) — caused by absent untracked research artifacts and client API
  drift, verified unchanged from baseline. All 115 new Phase 2 tests pass
  (34 metrics, 28 intelligence, 11 money capture, 13 Model 2 settlement,
  15 aggregation, 11 API, 3 page) and there are **zero application-code
  failures**. Baseline comparison: 2,371 + 115 = 2,486 passed; failed,
  skipped, and error counts identical to Task 0.
- Focused suites were run at each task gate (metrics/intelligence/broker/
  settlement/aggregation/API/page plus Phase 1 broker-reconciliation,
  execution-monitoring, risk, web/client/admin regressions) and were green
  at every gate; the full run above supersedes them for Task 8.
- One minimal defect was found and fixed during Task 8 review: the API
  `filters` echo omitted inapplicable keys on the assets/sessions endpoints
  (now uniform `null`). Covered by the existing API suite (11/11 passed).

## 11. Known limitations and outstanding verification

- **Browser verification outstanding.** No browser automation facility
  (Playwright/Selenium) was available in the development environment and
  none was installed. Page tests verify the served shell, access control,
  and the client script's wiring statically; they do **not** verify rendered
  layout or live interactions. Visual verification remains outstanding.
- **Deployment census outstanding.** The census script is tested but has
  not been run against any deployment database (§12). Forward-history size
  and evidence completeness on the real deployment are unknown.
- **Broker money is go-forward only.** Positions closed before Task 3
  capture have no money evidence (and incomplete deal history), so broker
  money coverage will start low and grow as reconciled closes accumulate.
- **Broker exit times are unset.** Reconstructed broker trades carry no
  exit timestamp (the broker clock is not converted), so equity-curve
  ordering for broker groups falls back to entry time.
- **Partial-cover R for pre-Task-3 rows** remains excluded by design; only
  positions with fully persisted deal history reconstruct.
- **Model 1 has no paper settlement path** (none exists in the app); Model 1
  appears only via backtests and broker records.
- **Palette items deferred:** secondary text `#9AA8B8` vs brief `#94A3B8`,
  and the pre-existing indigo chart accent vs the `#00A8FF` brand token.
  Both are app-wide design-system decisions, untouched by Phase 2.
- **Phase 1 medium findings M1–M8 remain open** (`PHASE_1_REVIEW.md`);
  Phase 2 does not alter them.
- **All Phase 2 changes are uncommitted** in the working tree. Nothing has
  been deployed.

## 12. Census status

`tools/phase2_census.py` is implemented and verified against synthetic
databases (stdlib-only, SQLite `mode=ro` + `query_only`, aggregate counts
only, no identifiers printed, no MT5 import). It has **not** been run
against the deployment database; no census output exists in this checkout.
Implementation readiness is therefore established, but deployment data
readiness is not — the two must not be conflated. Safe operator command
from the repository root:

```
py -3.12 tools/phase2_census.py --db <path-to-deployment-trading.db>
```

(Add `--format json` for machine-readable output. The script only reads;
it is safe against a live database, though a quiet moment is preferable.)

## 13. What Phase 2 does not do

- Does not change any strategy rule, signal generation, entry/SL/TP logic,
  scanner behaviour, executor behaviour, or risk setting.
- Does not place, approve, reject, or modify any trade; analytics are
  advisory and read-only, and no execution-path module imports them.
- Adds no model, indicator, AI component, or Deriv integration; no new
  framework (React/Django/etc.), database, table, column, or migration.
- Does not backfill or rewrite history: no invented money P&L, demo/live
  classification, model attribution, sessions, outcomes, or exit times.
- Does not modify the client portal, customer pages, or production
  settings/environment variables; no orders were placed at any point.
- Does not approve Phase 1 for trading-enabled validation and does not
  certify any model as profitable. Deployment, census execution, browser
  verification, and any trading-enabled validation remain separate,
  explicitly approved steps.
