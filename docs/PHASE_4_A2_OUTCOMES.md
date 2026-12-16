# Phase 4 — Component A2: forward outcome capture and MFE/MAE tracking

Status: implemented, not committed, not deployed, capture **disabled by
default**. A1 was reviewed and accepted; A1's structures are unchanged except
for additive columns and the lifecycle now written into them.

> A3 note (supersedes the path-boundary statements below): broker entry and
> exit fill instants are now converted to UTC when — and only when — the
> server offset is verified, and a broker path can be `COMPLETE` under verified
> boundaries. See `docs/PHASE_4_A3_RECONCILIATION.md`.

## What changed

| File | Change |
| --- | --- |
| `database/models.py` | `TradeOutcome` gains the A2 capture columns (state, trade link, broker scope/fill clocks, money, MFE/MAE, path checkpoints, finalization) |
| `database/repository.py` | additive column/index declarations, unique-index support, outcome read/write helpers, optional `asset` filter on `execution_attempts_by_reason` |
| `trading/outcomes.py` | **new**: excursion measurement, paper/broker sync, finalization, passive tracker, failure-isolated `OutcomeCapture` facade |
| `trading/intelligence.py` | broker evidence extracted into shared `broker_position_evidence`/`BrokerFillEvidence`; paper and broker normalizers prefer finalized outcomes with legacy fallback |
| `trading/model2_paper.py`, `trading/model3_paper.py` | passive capture hooks in `warm`/`step`/`_on_signal`/settlement (no-ops when disabled) |
| `runner.py` | passive `OutcomeCapture`: broker sync after each reconciliation pass, paper sync + candle observation before scanners are fed |
| `config.py`, `.env.example` | `TRADE_OUTCOME_CAPTURE_ENABLED`, default `false` |
| `backtesting/engine.py` | `simulate` measures MFE/MAE and a per-bar path over the same bars it consumes; `BacktestTrade.as_db_dict` persists them |
| `tests/test_phase4_a2_outcomes.py` | **new**: 31 deterministic tests |

No strategy, liquidity-purge, CISD, FVG, SL/TP, executor, risk or reconciliation
code was changed. Model 2's Q03/Q11 holds are untouched.

## Lifecycle

`trade_outcomes.state`:

* `OPEN` — a **confirmed** open attempt. Paper: the Model 2/3 paper executor
  created an `OPEN` `trades` row. Broker: the Phase 1 reconciler currently
  reports the position, links it to exactly one trade, the observation has no
  issues, and the persisted opening deals prove an exact volume-weighted entry.
* `CLOSED` — finalized. Paper: `close_paper_trade` settled WIN/LOSS and the
  scanner's capture hook ran. Broker: the position observation is `CLOSED`,
  issue-free, uniquely linked, and passes the Phase 2 validator (complete
  volume accounting, consistent symbols/directions, closing deal present).

`ACCEPTED is not CONFIRMED.` An order or submission observation — even
`FILLED` — creates nothing on its own. Only a position observation proves a
position. A broker rejection (`REJECTED`) therefore never yields an outcome,
and a filled-but-never-mirrored position leaves no row.

One row per execution attempt: `trade_outcomes.trade_id` is unique (database
index `ix_trade_outcomes_trade_id`), and every write is keyed by it. A second
capture pass, a restart, or a duplicate position claim cannot create a second
row or finalize twice.

## Broker evidence rules

* Opening VWAP: `Σ(price × volume) / Σ(volume)` in `Decimal` over the
  persisted `entry == 0` deals; partial fills are included exactly. Netting
  entries (`entry` 2/3), symbol/direction mismatches, non-positive volumes or
  prices, and an open volume that does not reconcile with the reported position
  volume all refuse the outcome — no estimate replaces missing evidence.
* Closing VWAP and P&L use the same validator the Phase 2 read layer uses
  (`trading.intelligence._finish_broker`), now returning the fill evidence it
  already computed. `pnl_r = sign × (exit_vwap − entry_vwap) / |trade.entry −
  trade.sl|`, byte-identical to the legacy record.
* Money (`profit`/`commission`/`swap`/`fee`) is summed verbatim, and only when
  every deal reported all four fields.
* Ambiguous evidence — a position with issues, an unlinked or multi-linked
  position, a partial close whose closing volume does not match, or two
  consistent positions claiming one trade — leaves any existing outcome
  `OPEN`. It never fabricates a close.

## MFE/MAE methodology

Only closed M1 candles are used, and only bars strictly after the signal entry
time (the rule paper settlement and the backtest engine already use).

| | MFE price | MAE price | `mfe_r` | `mae_r` |
| --- | --- | --- | --- | --- |
| BUY | highest high | lowest low | (MFE − entry) / risk | (entry − MAE) / risk |
| SELL | lowest low | highest high | (entry − MFE) / risk | (MAE − entry) / risk |

R values are non-negative magnitudes; the two directions are computed
independently. `risk = |entry − sl|` is stored on the row (`risk_points`); if it
is missing or non-positive the prices are still recorded and the R values stay
NULL. `bars_to_mfe`/`bars_to_mae` are minutes from entry.

Path status:

* `OPEN` — tracking, nothing missing so far.
* `COMPLETE` — finalized, every eligible closed bar from entry through the
  known exit bar was seen (`path_gap_bars == 0` and the last tracked bar is the
  exit bar). Only paper outcomes can reach this.
* `INCOMPLETE` — a missing minute was detected, capture started late, or the
  exit bar is unknown. **Every broker outcome is INCOMPLETE**: broker closure
  time is never converted to UTC (Phase 1 keeps broker clocks raw), so its
  MFE/MAE are lower bounds over the bars observed up to detection.

Duplicate and out-of-order bars are no-ops (`t <= path_last_bar_utc`). Missing
minutes increment `path_gap_bars`. Invalid price evidence (non-finite or
inverted high/low) does not advance the checkpoint.

## Restart and checkpoints

Checkpoints live on the row (`path_last_bar_utc`, `path_bars`,
`path_gap_bars`), committed with each observation batch. A restarted process
resumes from the last committed bar; minutes it was offline are counted as a
gap the next time a bar arrives. `sync_paper_outcomes` also recovers attempts
that settled while capture was off or the process was down (recording them
`CLOSED` with `path_status=INCOMPLETE` — history that was not observed is never
re-measured). `sync_broker_outcomes` re-reads the reconciler's persisted
observations on every pass, so a missed capture cycle is repaired on the next.

## Failure isolation

`OutcomeCapture` returns immediately when `TRADE_OUTCOME_CAPTURE_ENABLED` is
false. When enabled, every operation runs on its **own session** built from the
same engine: an exception is rolled back there, recorded as a `WARN`
`system_events` row (`source="trade_outcomes"`), and swallowed. A capture
failure cannot roll back a settlement commit, abort a signal, block an order or
stop the scanner. Tests assert both the swallowed failure and that paper
settlement still completes with a broken capture hook.

## Phase 2 normalizer integration

`paper_closed_trades` and `broker_closed_trades` still use their existing
evidence gates to decide what is countable. For an included trade that has a
finalized outcome, the record's fields (R, times, asset, session, direction,
model, money) come from the outcome row; otherwise the legacy derivation runs
unchanged. `considered`, exclusions, ordering and duplicate rules are
unchanged; parity is pinned by tests (same `considered`, same exclusion
counters, same `pnl_r` with and without an outcome).

## Backtest excursions

`backtesting.engine.simulate` now measures the same excursions over the bars it
actually consumed (`following[:held]`, exit bar included) and stores
`mfe_price`, `mae_price`, `mfe_r`, `mae_r`, `bars_to_mfe`, `bars_to_mae`, and a
per-bar `path_json` (`[minutes_from_entry, favourable_distance,
adverse_distance]` in price units). `BacktestTrade.as_db_dict` carries them, so
new runs — which always record their model tag — persist excursion evidence.
Older rows keep NULL.

## Verification (2026-12-16)

* `tests/test_phase4_a2_outcomes.py`: 31 passed — long/short excursions, entry
  eligibility, duplicate/out-of-order bars, missing bars, metadata preservation,
  partial-fill VWAP, rejected/accepted-but-unconfirmed orders, confirmed open,
  verified close, incomplete/contradictory evidence, duplicate claims,
  overlapping same-asset trades, restart resume, paper replay and duplicate
  prevention, all three models, backtest excursions, capture failure isolation,
  normalizer preference and parity, and the A1→A2 schema upgrade.
* Focused regression set (intelligence, aggregation, database, backtesting,
  runner, Model 2/3 paper, A1 schema): 275 passed.
* Full suite: see the task report; failures remain the known pre-existing
  research-scenario set.

## Rollback

Code rollback alone is sufficient and safe: with the flag false (the default)
the new hooks never run, and the extra columns and table are ignored by the
previous build. Data captured while enabled stays readable evidence.
For a full schema rollback, drop the A2 indexes/columns and the table as
described in `docs/PHASE_4_A1_SCHEMA.md`, extending it with the A2 column list
in `database/repository._ADDED_COLUMNS`. Never run destructive DDL against
production from this branch without approval.

## Remaining risks and limitations

* Broker closure time is unknown in UTC, so broker paths are lower bounds and
  never `COMPLETE`; `bars_held` is not claimed for broker outcomes.
* Broker tracking uses the signal entry time as its eligibility bound; a fill
  that occurred materially later than the signal would include pre-fill bars.
  The fill clock is retained raw (`entry_fill_msc`) so the limitation is
  inspectable.
* Path tracking observes bars presented by the running scanners. A symbol the
  process does not poll, or history truncated at the broker, yields
  `INCOMPLETE` rather than a fabricated complete path.
* Capture adds per-poll database work (paper sync, candle observation, broker
  sync per reconciliation pass). It is off by default and bounded by open
  outcomes; it was not benchmarked under a full production symbol set.
* A1-era `trade_outcomes` rows keep `state=''`; they are not retroactively
  attributed, sized or tracked.
