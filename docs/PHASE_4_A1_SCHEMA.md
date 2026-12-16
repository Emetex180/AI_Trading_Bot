# Phase 4 — Component A1: schema drill and outcome data structures

Status: implemented, not committed, not deployed. Stop point before A2.
Production database: **not migrated** (verified only against temporary copies).

A1 is additive schema plus write-time attribution validation. It deliberately
implements no capture path, no MFE/MAE measurement, and no change to any
strategy, scanner, executor, reconciliation or risk behaviour. Model 2's
Q03/Q11 entry holds are untouched.

## What changed

| File | Change |
| --- | --- |
| `database/models.py` | `Backtest.model` (nullable), seven path-metadata columns on `BacktestTrade`, new `TradeOutcome` table and `OUTCOME_ENV_*` constants |
| `database/repository.py` | additive `_ADDED_COLUMNS` / `_ENSURED_INDEXES` declarations; `save_backtest` validates and records the declared model |
| `backtesting/attribution.py` | new: accepted backtest model tags, write-time validation, read-time resolver (column → `params_json` → unattributed) |
| `tests/test_phase4_a1_schema.py` | new: upgrade, idempotency, preservation, schema parity, attribution tests |
| `docs/PHASE_4_A1_SCHEMA.md` | this document |

No other module was modified. `trading/intelligence.py`, `runner.py`,
`scanner.py`, the executor, reconciler and risk modules are unchanged.

## Schema before → after

### `backtests`

Before (pre-A1 production copy):

```
id, name, asset, symbol, start_utc, end_utc, params_json, summary_json,
created_at, batch_id
```

After:

```
... same columns ... + model VARCHAR(16) NULL      -- no default, ever
index: ix_backtests_model (model)
```

`model` is NULL on every pre-existing row. The migration does not copy
`params_json.model` into it: params stays the legacy source of truth, and the
Phase 2 read layer (unchanged) still uses it. New runs write the column from
the tag the run itself declared. Nothing infers `MODEL_1`.

### `backtest_trades`

Seven nullable columns appended, all NULL until a later component measures
excursions:

```
mfe_price FLOAT, mae_price FLOAT, mfe_r FLOAT, mae_r FLOAT,
bars_to_mfe INTEGER, bars_to_mae INTEGER, path_json TEXT
```

NULL means "not measured". A default of `0` would assert that price never moved
in the trade's favour, which is a different claim.

### `trade_outcomes` (new table)

One row per recorded outcome, carrying the setup's own provenance:

* identity: `fingerprint` (original signal fingerprint), `setup_id`, optional
  `signal_id`, `backtest_id`, `backtest_trade_id` links (NULL = not linked);
* attribution: `asset`, `direction`, `model`, `strategy_version`,
  `session_key`, `session_keys`, `model_meta` (the signal's raw payload,
  verbatim);
* liquidity purge: `liquidity_type`, `liquidity_price`, `purge_grade`,
  `purge_candle_time_ny`, `purge_candle_open/high/low`;
* M5 CISD: `cisd_tf`, `cisd_confirm_time_ny`;
* M1 FVG: `fvg_direction`, `fvg_lower`, `fvg_upper`, `fvg_formation_time_ny`;
* result: `entry`, `sl`, `tp`, `rr`, `entry_time_utc`, `exit_price`,
  `exit_time_utc`, `outcome`, `pnl_r`, `bars_held`, `environment`,
  `created_at`.

Indexes: `environment`, `fingerprint`, `asset`, `model`, `signal_id`,
`backtest_id`, `backtest_trade_id`, `entry_time_utc` — the same names
`create_all` produces, so the upgraded and fresh schemas agree.

`environment` uses the Phase 2 vocabulary: `backtest`, `paper`, `broker`.

**Nothing writes this table yet.** A test asserts that saving a backtest creates
zero `trade_outcomes` rows.

## Migration mechanics

All upgrade work goes through the existing `ensure_schema` path: `create_all`
builds the new table on an existing database, then `_ADDED_COLUMNS` ALTERs the
two existing tables and `_ENSURED_INDEXES` re-asserts the indexes with
`IF NOT EXISTS` (understood by SQLite and PostgreSQL). Only additions — no
drop, rename, retype or backfill.

## Attribution rules (`backtesting.attribution`)

* Accepted tags: `MODEL_1`, `MODEL_2`, `MODEL_3` (mirrored from
  `trading.intelligence.KNOWN_MODELS`, asserted by a test) and
  `MODEL_2_SIMPLE` (the bar-only research harness, which persists that tag).
* `Repository.save_backtest(model=..., params=...)` stores the explicit tag, or
  the tag in `params["model"]`; both must agree when both are present. An
  unknown tag, a non-string tag, or a contradiction raises `AttributionError`
  before anything is written.
* No declaration → NULL. There is no default and no fallback to Model 1.
* `resolve_backtest_model(row)` returns `(tag, source)` with source
  `column`, `params`, `unattributed` or `invalid`; it never writes back and
  never repairs a bad stored value.

## Verification evidence (2026-12-15)

Drill against a temporary `sqlite3` backup copy of `data/trading.db`
(31.8 MB, 16 tables, 176,316 rows; the production file was opened read-only and
never migrated):

* `trade_outcomes` absent before, present after; `backtests.model` absent
  before, present after.
* `ensure_schema` run twice: schema and every row digest identical after the
  second run (idempotent).
* Every pre-existing table's rows, values and identifiers unchanged (per-row
  digest over the pre-A1 column list).
* All 42 existing `backtests` rows have `model IS NULL`.
* Upgraded schema equals a freshly created schema for `backtests`,
  `backtest_trades` and `trade_outcomes` (columns, types, nullability,
  defaults, primary keys, indexes). Column *position* differs only where SQLite
  ALTER appends: `backtests.model`.
* The upgrade also applied previously-declared additive migrations that this
  particular database copy had not received yet (`trades` paper-outcome
  columns, `engine_state.operator_snapshot`) — expected, and covered by the
  existing suite.

Focused tests: `tests/test_phase4_a1_schema.py` — 28 passed. Focused database
and backtest modules (`test_database`, `test_backtesting`, `test_runner`,
`test_web`, `test_intelligence`, `test_model2_simple`, `test_compare`) — 253
passed. Full suite: see the task report; failures are the 122 known
pre-existing research-scenario failures.

## Rollback procedure

The previous build ignores both the new columns and the new table, so **code
rollback alone is safe at any time** and loses no production data.

Schema rollback, only if the structures must be removed (run on a verified
backup first; never blind on production):

```sql
-- 1. The table A1 created. Empty until a capture component exists.
DROP TABLE IF EXISTS trade_outcomes;

-- 2. The index that came with backtests.model (drop before the column:
--    SQLite refuses to drop an indexed column).
DROP INDEX IF EXISTS ix_backtests_model;

-- 3. The added columns. SQLite >= 3.35:
ALTER TABLE backtests DROP COLUMN model;
ALTER TABLE backtest_trades DROP COLUMN mfe_price;
ALTER TABLE backtest_trades DROP COLUMN mae_price;
ALTER TABLE backtest_trades DROP COLUMN mfe_r;
ALTER TABLE backtest_trades DROP COLUMN mae_r;
ALTER TABLE backtest_trades DROP COLUMN bars_to_mfe;
ALTER TABLE backtest_trades DROP COLUMN bars_to_mae;
ALTER TABLE backtest_trades DROP COLUMN path_json;

-- PostgreSQL equivalent: ALTER TABLE <table> DROP COLUMN <column>;
```

Then compare row counts and digests against the pre-migration backup. Do not
run a rollback migration against the production file from this branch without
explicit approval.
