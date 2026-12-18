# Phase 4 — Task 3: Market Intelligence & Regime Analysis

Status: implemented on branch `phase-1-reliability`, not committed, not pushed,
not deployed. **Read-only, descriptive, advisory only.** No strategy, scanner,
executor, risk, session, asset-permission, Model 2 Q03/Q11 or Phase 3 code was
changed. No database schema change, no migration, no new dependency, no paid
provider or API key, no MT5 access from the analysis layer.

Task 3 gives 3rader a deterministic, explainable description of observable
market conditions (market regimes) per instrument and per timeframe, with
explicit data-quality statuses and a no-lookahead historical view. It is an
intelligence foundation, **not** a trading strategy: nothing in it is a BUY or
SELL signal, nothing approves or rejects a setup, and it makes no profitability
or model-suitability claim.

## Files

| File | Change |
| --- | --- |
| `market_intelligence/regime/__init__.py` | **new** package marker. |
| `market_intelligence/regime/contracts.py` | **new** frozen vocabularies and records (statuses, regimes, `SourceInfo`, `SpreadSummary`, `SessionSummary`, `TimeframeContext`, `HistoryPoint`, `RegimeSegment`, `RegimeTransition`, `RegimeDurationStats`, `RegimeHistory`, `StoredSnapshotContext`, `AssetContext`, `RegimeReport`). |
| `market_intelligence/regime/data.py` | **new** `LocalHistoryStore` (discovers and validates the local hash-pinned exports) and `summarize_spread`. |
| `market_intelligence/regime/analysis.py` | **new** pure causal analysis: M1 validation, complete-bucket aggregation, gap detection, session attribution, per-bar features, regime classification, observations, session summaries, one timeframe context. |
| `market_intelligence/regime/history.py` | **new** historical aggregates: segments, transitions (incl. trend-direction flips), durations, volatility distribution, session regime counts, unavailable reasons. |
| `market_intelligence/regime/service.py` | **new** `build_regime_report`, `report_to_dict`, `methodology`, read-only stored-snapshot context. |
| `market_intelligence/regime_api.py` | **new** `GET /api/intelligence/regime` (admin-only, read-only). |
| `app/api.py` | registered the regime API from the single `register_api` route set (5 additive lines + comment). |
| `tests/test_phase4_task3_regime.py` | **new** 88 focused offline tests. |
| `docs/PHASE_4_TASK_3_MARKET_INTELLIGENCE.md` | this document. |

## Objective

Describe, reproducibly and transparently, which market condition an instrument
is in on each timeframe, from observable data only:

1. Trending
2. Ranging / consolidating
3. High volatility
4. Low volatility
5. Volatility expansion
6. Volatility contraction
7. Unclear / mixed

and expose the evidence behind each classification, the data's quality status,
session-specific behaviour, and how conditions changed over history.

## Architecture

```
data/history/ (hash-pinned MetaQuotes-Demo exports)
        │  regime.data.LocalHistoryStore   (read-only, validated, no MT5/network)
        ▼
  LoadedM1 candles + spreads + SourceInfo
        │  regime.analysis.validate_m1     (clean_candles: sort, dedupe, invalid, forming)
        │  regime.analysis.aggregate_complete (M5/M15/H1/H4 from complete M1 buckets only)
        │  regime.analysis.analyze_timeframe  (per-timeframe context, causal features)
        │  regime.history.build_history       (segments / transitions / durations)
        ▼
  regime.service.build_regime_report -> RegimeReport (dataclasses)
        │  report_to_dict (JSON-safe)
        ▼
  GET /api/intelligence/regime   (admin-only, read-only, Cache-Control: no-store)
```

Responsibilities are separated exactly as the task asks: data retrieval and
source validation (`data.py`), data validation and regime calculations
(`analysis.py`), historical analysis (`history.py`), integration and
serialization (`service.py`, `regime_api.py`). The analysis layer is pure
functions over candles (no I/O) and is never imported by `trading/`, the
scanner, risk or execution code (pinned by tests).

### Reused existing calculations (not duplicated)

| Need | Reused from |
| --- | --- |
| True Range / ATR(14) | `market_intelligence.volatility.atr_series` → `trading.indicators.atr` |
| Volatility bands | `market_intelligence.volatility.classify` (Phase 3 provisional bands) |
| Clean/validate candles (sort, dedupe, forming exclusion, invalid OHLC) | `market_intelligence.volatility.clean_candles` |
| Swing highs/lows (confirmed pivots, no lookahead) | `trading.liquidity.find_swings` |
| UTC bucket keys | `trading.bars.epoch_minute`, `trading.bars.make_candle` |
| Session definitions | `trading.sessions.CORE_SESSIONS` (unchanged) |
| NY clock and trading calendar | `trading.time_utils.utc_to_ny`, `minute_of_day`, `trading.sessions.is_trading_day`, `primary_session` |
| Asset registry | `trading.asset_manager.AssetManager.list_assets` (read-only) |
| Stored Phase 3 snapshot | `database.repository.Repository.latest_conditions_by_asset` (read-only) |

## Data sources

### Available local historical data (inspected before implementation)

The only persisted market-data history in the repository is under
`data/history/` (the DB holds no candle archive):

| Dataset | Contents | Timestamps |
| --- | --- | --- |
| `metaquotes-demo-xauusd-2026-09-01_2026-09-05` | dedicated `XAUUSD_M1.csv` (5,160 rows, 2026-09-01 → 2026-09-04 19:59 UTC), hash in `dataset_manifest.json`, spreads per row, `point=0.01` | UTC-normalised with a documented +3h server offset; `PROVISIONAL_UNRESOLVED` |
| `model2-multisymbol-raw-…` | raw M1 exports for 18 symbols + `timestamp_views/OFFSET_ADJUSTED_PROVISIONAL/<SYMBOL>/<SYMBOL>_M1.csv` (spread source in the raw M1 file) | offset-adjusted provisional views, `PROVISIONAL_UNRESOLVED` |
| `model2-multisymbol-bars-supplement-…` | additional timestamp package views for `AMD`, `DAX`, `INTC`, `MSFT`, `NVDA` | provisional |

Configured assets (`assets.json`, 17 names) and what the store can resolve:

* **XAUUSD** — dedicated manifest dataset (hash-pinned).
* **USTEC, US500, US30, JP225→JPN225, XAGUSD, EURUSD, GBPUSD, AUDUSD, NZDUSD,
  USDCAD, USDCHF, USDJPY, EURJPY, GBPJPY** — adjusted provisional views where
  the export symbol matches (only alias: `JP225` → `JPN225`, whose contract
  metadata describes the Nikkei 225).
* **GER40** — **no local export** (`no_local_export`): the supplemental `DAX`
  export is a "Global X DAX Germany ETF", not the configured GER40 index
  contract, so it is deliberately not aliased.
* **UK100** — **export blocked** (`RAW_EXPORT_BLOCKED` in `failure.json`).

Every asset is reported independently; an instrument without data is reported
as `missing` with an explicit reason (never silently omitted or substituted).
No instruments or permissions were added or changed.

### Current / recent data

There is no live candle stream owned by this module (it never opens MT5 and is
never called from a scanner thread). Two read-only sources of "now" exist:

* the latest closed bars of the local exports, and
* the stored Phase 3 `market_condition_snapshots` row per asset (the live
  publisher records one only while the engine runs with intelligence enabled),
  surfaced as `stored_snapshot` context only — absent rows are reported as
  absent, never invented.

Because the local exports cover 1–4 September 2026, a report built at the real
current time honestly reports every timeframe as **`stale`** (no current
classification). The historical view over the same bars remains usable and is
labelled by its last bar close time. Passing `as_of` evaluates the same data
as if at that instant.

### Historical data characteristics (measured)

* XAUUSD: 5,160 closed M1 rows; 3 gaps of 120 minutes at 20:00–21:59 UTC
  (16:00–17:59 NY), 60 min inside `ny_pm` + 60 min outside session; spreads
  `usable` (median 16 points, point 0.01); H1 86 buckets.
* JP225: 5,398 rows; 3 gaps around 21:00–22:00 UTC (17:00–18:00 NY, outside
  sessions); spreads `usable`.
* EURUSD and the other FX views: 5,580 rows, 0 gaps, spreads `limited`
  (most rows carry a recorded 0 = "not reported"; a recorded zero is never
  treated as evidence and never replaced with an estimate).
* H1 has 86–93 complete buckets; **H4 has only 20–23 complete buckets, below
  the 33 required**, so H4 is reported `insufficient_data` for the September
  window. No synthetic or interpolated bars are created to fill the gap.
* XAUUSD has 180 missing minutes inside sessions; USTEC/US30/US500 have
  small within-session gaps (1, 2 and 8 minutes respectively); JP225's gaps
  are all outside sessions but produce incomplete H1 buckets. Those timeframes
  are reported `incomplete` with the limitation disclosed (the classification
  uses the bars actually present).

Timestamps are consistent within each source because the loader verifies every
row against its raw epoch and the declared offset; mismatching rows are
rejected and counted, not silently kept. Cross-instrument comparison is safe
only as *descriptive* ratios (ratios are scale-free); absolute prices are
never compared across instruments and each is classified separately.

## Data-quality requirements and handling

Each timeframe observation carries one status, from:

`valid`, `incomplete`, `stale`, `missing`, `invalid`, `insufficient_data`.

Precedence (first match wins), evaluated in `analyze_timeframe`:

1. **missing** — no closed M1 bars for the asset (no export, or all rows
   forming at the evaluation instant).
2. **invalid** — the source file failed validation (hash mismatch, row-count
   mismatch, unreadable, contract/source error), or every row was rejected as
   invalid price/timestamp.
3. **insufficient_data** — fewer than `MIN_BARS` (33) closed bars for the
   timeframe (also explicit for H4 on the September window).
4. **stale** — the last closed bar ended more than `STALE_AFTER_BARS` (3)
   bars before the evaluation instant.
5. **incomplete** — classification is produced but the data has disclosed
   issues: duplicate timestamps dropped, invalid rows dropped, rows dropped at
   parse time, missing M1 minutes inside trading sessions, incomplete
   higher-timeframe buckets excluded.
6. **valid** — none of the above.

Never fabricated: missing values stay `None`; missing minutes/buckets are
excluded and counted, never interpolated; zero spreads are not evidence;
`missing_values_filled` is always `false`. A classification from incomplete
data carries a `Data quality: incomplete (…)` observation and a `limitations`
list. If classification is not possible, `classification_available=false`,
`regime=null` and an explicit `unavailable_reason` are returned instead of a
guessed regime. No numeric confidence score is produced.

Per-timeframe `data_quality` records: source rows, valid M1 bars, invalid rows
dropped, duplicates dropped, rows dropped at parse time, forming bars
excluded, gaps and missing minutes (within-session vs outside-session), max
gap, complete/incomplete/forming buckets, issue list, limitations and the
unavailable reason. `freshness` records `as_of_utc`, `last_bar_close_utc`,
`age_minutes`, `stale_after_minutes`, `stale_after_bars`, `is_stale`.

Source validation also checks: sha256 against the manifest/metadata hash,
declared row count, every `time` row against `time_epoch_*` minus the declared
offset, finite OHLC, positive contract identity on metadata where available
(notes record `timestamp_provisional_unresolved`,
`contract_identity_unverified`, etc.). An invalid source is reported as
`invalid` with the reason (`hash_mismatch`, `row_count_mismatch`, …).

## Regime definitions

Vocabulary in `contracts.REGIMES`; labels in `REGIME_LABELS`. A regime is one
label per timeframe observation, chosen by the first matching rule:

| Precedence | Regime | Condition (evaluated at the close of the bar) |
| --- | --- | --- |
| 1 | `volatility_expansion` | `ATR(14)_i / ATR(14)_{i-10} >= 1.25` |
| 2 | `volatility_contraction` | `ATR(14)_i / ATR(14)_{i-10} <= 0.80` |
| 3 | `trending` | 20-bar efficiency ratio `>= 0.45` **and** `|close_i - close_{i-20}| / ATR(14)_i >= 1.5` (direction `up`/`down` by the sign of the net change) |
| 4 | `high_volatility` | relative ATR `> 1.3` (and not expanding/contracting) |
| 5 | `low_volatility` | relative ATR `< 0.7` (and not expanding/contracting) |
| 6 | `ranging` | efficiency ratio `<= 0.30` **and** `|displacement| < 1.0 ATR` |
| 7 | `unclear` | none of the above |

Notes:

* Trending outranks the volatility-level labels so a directional market with
  elevated relative ATR is described as **Trending** with its volatility level
  reported alongside (the task's own example). Expansion/contraction still take
  precedence as the dominant observable event.
* Other descriptive fields travel on every classification regardless of the
  regime label: `volatility_level` (`low`/`normal`/`high`), the Phase 3
  `volatility_label` (`suppressed`/`normal`/`elevated`/`abnormal`),
  `efficiency_ratio`, `displacement_atr`, `atr_change_ratio`, `trend_state`
  (`trending`/`ranging`/`unclear`), `consolidation_range_atr`,
  `recent_high`/`recent_low`, and swing `structure`.

## Calculation methods

* **ATR(14)** — `trading.indicators.atr` via `volatility.atr_series` at every
  bar (plain mean of true ranges over the 14-bar window, the existing
  project calculation).
* **Relative ATR** — `ATR(14)_i / median(ATR(14)_{i-19..i})`; requires at least
  `MIN_REFERENCE_POINTS` (20) trailing ATR values (the window holds up to
  `REFERENCE_POINTS` (100) values; the September window's 20-point minimum is
  what binds `MIN_BARS`).
* **Volatility level** — relative ATR `< 0.70` → low; `> 1.30` → high;
  otherwise normal. The Phase 3 label (`volatility.classify`) is retained
  verbatim; `elevated`/`abnormal` map to `high`, `suppressed` to `low`.
* **ATR change** — `ATR(14)_i / ATR(14)_{i-10}` (`VOLATILITY_CHANGE_BARS=10`):
  `>= 1.25` expansion, `<= 0.80` contraction, else stable.
* **Efficiency ratio** — `|close_i − close_{i−20}| / Σ|close_k − close_{k−1}|`
  over the 20-bar lookback; `0` when the path is 0.
* **Displacement** — `(close_i − close_{i−20}) / ATR(14)_i`.
* **Consolidation range** — `(max high − min low over 20 bars) / ATR(14)_i`.
* **Swing structure** — `find_swings(lookback=3)` over the timeframe bars;
  only confirmed pivots (with `SWING_LOOKBACK` closed bars on the right) count.
  The last/previous confirmed swing high and low are compared for
  higher-high/higher-low, lower-high/lower-low, mixed, or
  `insufficient_swings`, over a bounded `STRUCTURE_WINDOW_BARS=120` window
  ending at the classified bar.
* **Spread summary** — computed from the M1 rows actually used: bars with a
  record, positive, zero, missing; positive coverage ratio; latest recorded
  (non-zero) points; median/mean/min/max positive points; median spread in
  price units when a point size is known; status `usable` (>= 50% positive
  coverage), `limited`, or `unavailable`.

## Thresholds and their limitations

All thresholds live at the top of `analysis.py` and travel with every report
in `methodology()`; they are **engineering defaults, not optimised trading
parameters** and were not fitted to any outcome:

| Constant | Value | Meaning / units | Limitation |
| --- | --- | --- | --- |
| `ATR_PERIOD` | 14 | bars | reused Phase 3 value |
| `MIN_REFERENCE_POINTS` | 20 | trailing ATR values | shorter reference than Phase 3's 100; a compromise so the September window yields M15/H1 classifications |
| `VOLATILITY_CHANGE_BARS` | 10 | bars | expansion/contraction is a 10-bar comparison, not an event detector |
| `EXPANSION_RATIO` | 1.25 | ATR ratio | |
| `CONTRACTION_RATIO` | 0.80 | ATR ratio | |
| `VOLATILITY_HIGH_ABOVE` / `VOLATILITY_LOW_BELOW` | 1.3 / 0.7 | relative ATR | Phase 3 provisional band boundaries |
| `TREND_LOOKBACK_BARS` | 20 | bars | |
| `TREND_ER_THRESHOLD` / `TREND_DISPLACEMENT_ATR` | 0.45 / 1.5 | ratio / ATR units | |
| `RANGE_ER_THRESHOLD` / `RANGE_DISPLACEMENT_ATR` | 0.30 / 1.0 | ratio / ATR units | |
| `SWING_LOOKBACK` | 3 | bars each side | |
| `STRUCTURE_WINDOW_BARS` | 120 | bars | bounded window so the statement does not depend on loaded history length |
| `MIN_BARS` | 33 | bars | max(ATR(14), 14+20−1, 20+1) |
| `STALE_AFTER_BARS` | 3 | bars | a bar is stale once its close is more than 3 bar durations before `as_of` |
| `SESSION_MIN_BARS` | 10 | bars per session | fewer → session summary `insufficient_data` |
| `SPREAD_MIN_POSITIVE_COVERAGE` | 0.5 | ratio | below → spread summary `limited` |

Limitations:

* The expansion/contraction windows will sometimes outrank trending/ranging,
  by design (precedence documented above).
* `high_volatility` / `low_volatility` require relative ATR outside the bands
  while the 10-bar change is stable; a volatility shock is reported as
  expansion/contraction instead.
* All classifications are scale-free ratios, so they behave consistently
  across instruments with very different price levels; absolute ranges are
  reported in price units and are not comparable across instruments.
* Session behaviour is only aggregated where a bar lies wholly inside a
  whole-hour NY session (`M1`, `M5`, `M15`, `H1`); H4 bars are reported
  `not_applicable` (they cannot be attributed to a session by open time).
* The +3h timestamp offset is provisional and bounded to the September 2026
  export interval — every source notes `timestamp_provisional_unresolved`.

## Timeframe handling

`TIMEFRAMES = ("M1","M5","M15","H1","H4")`. Each timeframe is built
**independently** from the validated M1 source and classified from its own
bars only:

* M1 is the validated closed M1 series itself.
* M5/M15/H1/H4 are aggregated by `aggregate_complete`: a bucket is emitted only
  when every one of its `tf_minutes` M1 bars is present **and** the bucket has
  closed by `as_of_utc`. Buckets with missing minutes are counted as
  `incomplete_buckets` and excluded; buckets still forming at `as_of` are
  counted separately as `forming_buckets_excluded`. Nothing is interpolated.
* No timeframe confirms, constrains or borrows from another: a lower timeframe
  never "confirms" a higher one; each has its own status, metrics, structure,
  sessions and (optionally) history. A timeframe without enough data reports
  `insufficient_data` explicitly.

## Session handling

Sessions come unchanged from `trading.sessions.CORE_SESSIONS` (Asian
20:00–24:00, London 01:00–06:00, NY AM 07:00–11:00, Lunch 11:00–13:00,
NY PM 13:00–17:00, New York wall clock) and are evaluated on the New York
clock via `trading.time_utils.utc_to_ny` (DST-aware; no fixed offset). A bar is
attributed to a session only when it lies wholly inside a session hour and
falls on a trading day (`is_trading_day`, Mon–Fri) via `primary_session`; bars
outside all five are counted as `outside_session` / `outside_session_bars`.
No session definition, entry permission or schedule was changed.

`session_summaries` reports per session (when at least `SESSION_MIN_BARS=10`
bars exist, else `insufficient_data`): bars, mean/median range, mean range in
ATR units, range ratio vs the timeframe's overall mean range, up-bar fraction,
body-to-range ratio. Session boundaries are exclusive at the end (11:00 NY
starts Lunch; 10:59 NY is still NY AM).

## Historical analysis

`build_history` consumes the causal per-bar feature series and produces:

* `points` — one `HistoryPoint` per bar (time, regime, direction, volatility
  label, relative ATR, ATR change ratio, efficiency ratio, displacement,
  unavailable reason); long lists are truncated to the last `history_limit`
  points with `points_total` / `points_truncated` kept alongside full-window
  aggregates.
* `segments` — consecutive bars with the same regime **and** (for trending) the
  same direction; `duration_minutes = bars × timeframe`.
* `transitions` — changes between segments. A trending up → trending down
  switch is recorded as `from_regime=trending, to_regime=trending` with
  `from_direction`/`to_direction` and keyed `trending_up->trending_down` in
  `transition_counts`. Unclassified bars break a run and are not a segment.
* `durations` — per regime: observations, share of classified bars, segment
  count, total/mean/median/max duration.
* `volatility` — relative-ATR distribution (count/min/p10/median/mean/p90/max),
  Phase 3 label counts, level counts, change-state counts.
* `session_regime_counts` (plus `session_windows`) — classified bars per session
  (for H4, under `not_applicable`).
* `data_quality` — status, bars, classified/unclassified, warm-up bars,
  `unavailable_frequency`, `unavailable_by_reason`, incomplete buckets,
  duplicate/invalid/parse-dropped counts, `missing_values_filled=false`,
  `lookahead=false`.

**No lookahead.** A classification at bar `i` (open `t`) uses only bars `0..i`
(closed at `t + timeframe`); every rolling window ends at `i`; swing pivots
count only once their right-hand `SWING_LOOKBACK` bars have closed; higher
timeframes are released only when complete. The service validates this by
construction and tests pin it (truncating the series at any bar leaves that
bar's features identical; appending future bars does not change the
classification at `as_of`). Historical observations are descriptions of past
conditions and are **not** evidence of future profitability.

## API integration

`GET /api/intelligence/regime` — registered from `app.api.register_api` via
`market_intelligence.regime_api.register_regime_api`, `@admin_required`
(anonymous → 401, client → 403), read-only, `Cache-Control: no-store`.

Query parameters (all optional):

| Parameter | Meaning |
| --- | --- |
| `asset` | configured asset name (e.g. `XAUUSD`); omit for all configured assets |
| `timeframe` | `M1` \| `M5` \| `M15` \| `H1` \| `H4`; omit for all |
| `history` | `1`/`true`/`yes` adds per-bar historical analysis; default **off** (the current-condition report is the fast path) |
| `history_limit` | trailing points per timeframe (default 200, max 5000) |
| `segment_limit` | trailing segments and transitions per timeframe (default 100, max 5000) |
| `as_of` | ISO-8601 UTC instant (or date) for the evaluation "now"; default real UTC now |

Responses: `{"available": true, "report": {...}, "filters": {...}}`; 400 with
an explicit reason for invalid asset/timeframe/limits/history/as_of; 503 on a
database or file error. The endpoint only performs reads (one
`latest_conditions_by_asset` query for the optional stored snapshot; no
session writes, no MT5, no network).

The API is deliberately the minimum integration; no dashboard page or template
was added or redesigned (the investor/reporting UI belongs to a later task).

## Testing evidence

`tests/test_phase4_task3_regime.py` — 88 focused offline tests, all passing
(`python -m pytest tests/test_phase4_task3_regime.py -q`). All fixtures are
synthetic candles or temporary export trees; the real exports, MT5 and the
network are not required and not touched.

Coverage against the required list:

1–7. Each regime (trending up/down, ranging, high/low volatility, expansion,
contraction, unclear) on a canonical synthetic fixture, plus the
trending-with-elevated-volatility precedence case and the methodology's
precedence table.
8. Insufficient history → `insufficient_data`, `required_bars`, warm-up bars
unclassified.
9. Missing candles → gaps counted (within vs outside session), status
`incomplete`, `missing_values_filled=false`, no fabrication.
10. Duplicate candles dropped and counted.
11. Invalid prices dropped and counted; all-invalid source → `invalid`;
parse-time rejected rows surface in quality.
12. Stale data → `stale`, not classified; within the window → classified;
forming bars excluded; missing export, blocked export and invalid source
reported explicitly.
13. Two instruments in one temp store are analysed independently; scale-free
ratios across price levels.
14. Independent per-timeframe aggregation; incomplete/forming buckets
excluded; H1/H4 report `insufficient_data`; unsupported timeframe rejected.
15–16. Session definitions from `CORE_SESSIONS`; NY-clock boundary table
summer/winter/weekend (DST-aware); session summaries, insufficient-session
reporting and H4 `not_applicable`.
17. No lookahead: truncation-invariance, future-bar exclusion, swing-pivot
confirmation timing, segments/transitions/durations, direction flips,
unavailable frequency.
18. Reproducibility: two identical report builds are byte-identical; tail-slice
context equals the full series.
Spread: zero/missing spreads never filled; hash/row-count/timestamp checks;
adjusted views load with hash-pinned spreads.
19. API: admin-only (401/403), read-only (405 on write verbs), validation
errors, `no-store`, default without history, no session write/commit.
20. Regression protection: no `trading/` module imports the regime package;
the regime package does not import strategy/execution/risk modules and performs
no DB writes, network or MT5 calls; Task 1/2 modules still present; the route
sits alongside the existing intelligence and monitor routes.

Broader regression: see the final report of the task for the full-suite run
and its comparison with the established baseline (the 122 pre-existing Model 2
research failures/errors in `test_model2_historical_preparation`,
`test_model2_mt5_export` and `test_model2_stage2` are unrelated to Task 3).

## Limitations

* Local history covers 1–4 September 2026 only; "current" classifications at
  the real present time are honestly `stale`, and H4 lacks the 33 bars needed
  for a classification on that window.
* Timestamps in the exports are provisional (+3h bound to the September 2026
  interval, not first-party verified); every source says so.
* GER40 and UK100 have no usable local export (not matching contract /
  export blocked) and are reported as missing.
* FX adjusted views carry recorded zero spreads for most bars, so their spread
  summary is `limited`; the engine does not use live tick spreads here.
* Fine-grained (sub-bar) regime transitions are not detected: classification
  is at bar close.
* No confidence score: by design only the data-quality status and the
  explicit metrics/thresholds are exposed.
* The stored Phase 3 snapshot is context only and is typically absent/stale on
  a dev database.
* Thresholds are documented engineering defaults, not validated parameters.

## Future integration opportunities (planned, not implemented)

* Persisting regime observations alongside trade outcomes to evaluate model
  performance by market condition — **requires separate research and approval**.
* A read-only dashboard/reporting view consuming `GET /api/intelligence/regime`.
* Live MT5 closed-candle provision (without opening a second terminal session
  beside the running scanner) so the current-condition view is fresh.
* Additional history exports (more dates, H4 depth) to unlock H4 and longer
  regime histories.

None of these change Models 1–3. Any future use of regime information to alter
model behaviour is a separate, approval-gated task.
