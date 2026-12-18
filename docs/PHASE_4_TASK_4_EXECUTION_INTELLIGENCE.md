# Phase 4 — Task 4: Execution Intelligence

Status: implemented, **not committed, not deployed**. Read-only and diagnostic
only. No schema migration, no change to order submission/execution, MT5
behaviour, entry/SL/TP, lot sizing, risk settings, model enablement, sessions,
assets, strategy rules, outcome capture or emergency stop. Tasks 1–3 are
preserved unchanged. The production `.env` and production database were not
modified.

## What changed

| File | Change |
| --- | --- |
| `trading/execution_intelligence.py` | **new**: read-only execution diagnostics over the existing execution journal, broker observations, Task 1 outcomes and stored signal attribution. Per-model metrics, comparative breakdowns, deterministic quality classification, data-quality accounting, unavailable-metric declarations. |
| `app/execution_intelligence_api.py` | **new**: admin-only read-only `GET /api/execution-intelligence` (Flask conventions, `Cache-Control: no-store`, 400/503, `include_attempts`/`attempt_limit`). |
| `app/api.py` | +5 lines in `register_api`: registers the new read-only route. |
| `tests/test_phase4_task4_execution_intelligence.py` | **new**: 55 focused offline tests. |
| `docs/PHASE_4_TASK_4_EXECUTION_INTELLIGENCE.md` | this document. |

No existing trading, scanner, executor, risk, reconciliation, outcome-capture,
monitor, regime or Phase 3 module was modified.

## Architecture and integration

```
execution_events (live journal: SIGNAL_GENERATED / SUBMISSION_PREPARED /
                  ORDER_SUBMITTED / BROKER_RESPONSE / EXECUTION_FAILED /
                  EXECUTION_UNCERTAIN / ORDER_* / ACCEPTED)
broker_observations (submission + order rows: broker order state, exact
                     linked deals with broker clock/price/volume, issues)
trade_outcomes (Task 1; broker environment only, joined by exact trade_id)
signals (stored session/model attribution only)
        │
        ▼  trading.execution_intelligence.build_execution_intelligence_report
           (reuses execution_monitoring._slippage / _order_evidence /
            _known_cancel_without_fill, execution_trace constants and
            order_facts, outcomes.broker_msc_to_utc / verified_broker_offset)
        │
        ▼  report_to_dict → GET /api/execution-intelligence
```

* **Pure read layer.** Only repository read methods are called
  (`execution_events`, `all_broker_observations`, `signals_by_ids`,
  `trade_outcomes`, `execution_attempts_by_reason`, `all_backtest_trade_rows`).
  No ORM writes, no commits, no MT5, no network.
* **Reuse, never re-derive.** Slippage and the linked-deal / native-reply
  interpretation come from `trading.execution_monitoring._slippage` and
  `_order_evidence` so this report and the Phase 1 `GET /api/execution-monitoring`
  report can never disagree on the same attempt. The no-fill retcode set
  mirrors `trading.executor._NO_FILL_RETCODES` (a test pins the two equal;
  the executor itself is not imported).
* **Nothing in the trading path imports this module** (pinned by AST test).

## Available data sources (mandatory initial audit)

| Existing record | Fields used | Reliability |
| --- | --- | --- |
| `execution_events` stage `SIGNAL_GENERATED` | `occurred_at_utc` (local observation time), `evidence.signal_time_utc` (producing candle time), model/asset/direction/signal_id | reliable local stamp; written inside the trace-start transaction |
| `execution_events` `SUBMISSION_PREPARED` | `evidence.symbol`, `evidence.requested_volume`, `occurred_at_utc` (risk-check timestamp), `broker_reference` | reliable |
| `execution_events` `ORDER_SUBMITTED` | `occurred_at_utc` (wall clock just before the native call), `evidence.requested_price` (price actually sent after broker rounding), `evidence.submission_latency_ns` (monotonic trace-start → native-call duration) | reliable; absent on reconciliation-only recovery |
| `execution_events` `BROKER_RESPONSE` | `occurred_at_utc` (immediately after the native call returned), `evidence.retcode`, `order_ticket`, `deal_ticket`, `reported_fill_price`, `reported_fill_volume`, `response_latency_ns` (monotonic duration of the native call) | reliable; only exists when the native binding returned a reply |
| `execution_events` `EXECUTION_FAILED` / `EXECUTION_UNCERTAIN` / `ACCEPTED` | `subject` (`""` local, `broker_rejection`, `acceptance`), `reason`, `evidence.source` (`order_send` or `reconciliation`), `occurred_at_utc` | reliable; distinguishes local hold/failure from broker rejection and unverified disposition |
| `execution_events` `ORDER_*` (`subject="order"`, `source="reconciliation"`) | `reported_state`, `broker_order` (ticket, symbol, direction, state, volume_initial/current, broker_done_msc), `deals` (ticket, order, position, symbol, direction, entry, volume, price, broker_time_msc), `issues`, `retcode`, `trade_id` | reliable reconciliation evidence; written only for exact correlation anchors |
| `broker_submissions` | requested volume, prepared time, retcode/tickets/rejected flag | reachable through the `SUBMISSION_PREPARED` event and the submission observation; not queried directly |
| `trade_outcomes` (Task 1) | `environment` (`broker` only), `entry_fill_msc`, `entry_fill_time_utc`, `broker_offset_hours/source` | only used when the outcome's `entry_fill_msc` equals the observation's opening-deal stamp and the instant was verified at capture; never joined by fingerprint/symbol |
| `signals` | `session_primary`, `model` | stored attribution only; never re-derived |
| `trades` | legacy `status` (`SENT`/`FAILED`) | **not used** as an execution metric (Phase 1 rule: legacy `Trade.status` is not a metric) |
| `engine_state.quotes` | latest bid/ask/spread snapshot per asset | **not used** for execution (not tied to any execution; see unavailable metrics) |
| `trading/execution_monitoring.py` | Phase 1 daily cohort report | existing read-only report, left untouched; this module generalises the same evidence model over arbitrary date ranges, models, instruments, sessions, order types and directions |

## Metrics implemented

All metrics are per attempt; an attempt contributes at most one sample to each
distribution. Denominators are *submitted attempts*: native invocations plus
dispatches evidenced only by exact reconciliation (the same definition as the
Phase 1 execution monitoring report). Holds, ineligible signals, local
pre-call failures and `prepared_unverified` attempts are counted separately and
never enter the rate denominators.

### Timestamps (all naive UTC, as throughout the project)

| Metric | Definition |
| --- | --- |
| `signal_generated_at_utc` | `SIGNAL_GENERATED.occurred_at_utc` — the journal observation time (the candle's own `entry_time_utc` travels alongside as `signal_time_utc` and is never substituted for a fill time). |
| `order_submitted_at_utc` | `ORDER_SUBMITTED.occurred_at_utc` (wall clock captured in `Executor._order_send` just before `order_send`). |
| `broker_acknowledged_at_utc` | `BROKER_RESPONSE.occurred_at_utc` (just after the native call returned). Absent for reconciliation-only attempts; a reconciler poll time is never presented as an acknowledgement. |
| `fill_time_utc` | Earliest opening deal's `broker_time_msc` converted to UTC under a **verified** broker offset (`trading.outcomes.broker_msc_to_utc`), or the Task 1 `TradeOutcome.entry_fill_time_utc` when the outcome's `entry_fill_msc` equals that deal stamp. Refused when it would precede the submission/preparation bound by more than 5 s. |

### Latency (milliseconds; samples, mean, nearest-rank p95, max)

| Metric | Formula |
| --- | --- |
| `signal_to_submission_latency_ms` | `order_submitted_at_utc − signal_generated_at_utc` (wall clock). Negative values are refused and disclosed (`signal_to_submission_wall_clock_negative`). |
| `submission_monotonic_latency_ms` | `ORDER_SUBMITTED.evidence.submission_latency_ns / 1e6` — process-local monotonic measurement from trace start to entering `order_send`; immune to wall-clock jumps. Same definition as Phase 1 `order_submission_latency_ms`. |
| `submission_to_response_latency_ms` | `BROKER_RESPONSE.evidence.response_latency_ns / 1e6` (monotonic native-call duration), else `acknowledged_at − submitted_at` when non-negative. Reconciliation-only attempts contribute no sample. |
| `submission_to_fill_latency_ms` | `fill_time_utc − order_submitted_at_utc`. For a fill known only from exact deal evidence with no recorded submission stamp, the `SUBMISSION_PREPARED` time is the anchor and the attempt is flagged `submission_to_fill_anchored_on_preparation`. Only computed with a verified broker offset. |

### Entry price and slippage

* `requested_price` — `ORDER_SUBMITTED.evidence.requested_price`: the price
  actually sent after broker rounding.
* `fill_price` — from the exact linked deals' volume-weighted average (when
  priced, without a known fill-history/volume gap, and matching the reported
  deal ticket), else the native reported fill price tied to a reported fill
  volume. Recovered from `_slippage`'s signed bps in `Decimal` whenever a
  requested price exists, so price and slippage are exact inverses; otherwise
  reported directly (`reconciled_deals` / `reported_reply` source labels).
* `slippage_bps = (fill_price − sent_price) / sent_price × 10_000 × (+1 buy / −1 sell)`;
  positive is adverse for both sides. One sample per filled attempt; never
  computed from a position, a strategy price, a quote snapshot or a
  temporally unrelated price. Aggregates: samples, mean (signed), mean
  absolute, p95 absolute, adverse/favourable counts, reconciled sample count.

### Rejections, failures, partial fills, volumes, status

| Metric | Definition |
| --- | --- |
| `rejected_attempts` / `rejection_frequency` | Confirmed broker rejections (native `EXECUTION_FAILED` with `subject=broker_rejection` and `source=order_send`, or a reconciled exact `REJECTED` order) over submitted attempts. `rejection_reasons` groups the stored reasons (e.g. `broker_rejected:10006`). |
| `execution_failure_frequency` | `(rejected + no_fill) / submitted`, where `no_fill` is a cancelled/expired exact order whose full starting volume remained unfilled and no fill gap contradicts it. |
| `partial_fill_attempts` / `partial_fill_rate` | Filled attempts whose executed volume is below requested or that carry a `PARTIAL` order state / retcode 10010 / `partially_executed` flag; rate over filled attempts. |
| `requested_volume`, `executed_volume`, `fill_ratio` | Prepared volume vs observed filled volume (reconciliation `observed_filled_volume`, sum of linked deal volumes, or native reported fill volume) over submitted attempts; `volume` block aggregates totals, full/partial/zero/overfill/unknown counts, mean fill ratio and largest shortfall volume (`requested − executed` for an under-filled attempt). |
| `execution_success_rate` | `filled / submitted` (a filled attempt has at least one exact positive fill or a native fill reply with a deal ticket). |
| `unconfirmed_attempts` / `unconfirmed_frequency` | Submitted attempts without trustworthy evidence of a fill or definite no-fill disposition, including contradictions between native reply and reconciliation. |
| `broker_statuses` | Retcode histogram with derived status (`filled`, `partial_fill`, `accepted_not_filled`, `broker_rejected`, `other`, `no_retcode`). |
| `execution_success_rate`, `signal_attempts`, `ineligible_attempts`, `prepared_unverified_attempts`, `local_failure_attempts`, `native_submissions`, `broker_evidence_only` | Counts for the funnel and evidence-attribution accounting. |

Report-level sections: `models_report` (per Model 1/2/3 metrics, quality and
optional attempts), `by_instrument`, `by_session`, `by_order_type`,
`by_direction` (per model × key slices with their own quality), `daily`
(per-model NY-day counts), `comparison` (one row per model), `other_environments`
(paper/backtest record counts and separation notes), `data_quality`,
`unavailable_metrics`, `methodology`.

Order type: every live request is `TRADE_ACTION_DEAL` (market); `order_type`
is therefore `"market"` and `ORDER_TYPES = ("market",)` — no limit/stop
request is recorded anywhere, so nothing is invented.

Sessions use the shared `trading.sessions` NY-clock windows; the stored
`Signal.session_primary` is preferred, with the derived primary session from
`signal_time_utc` (else `generated_at_utc`) as fallback, and `outside` /
`unknown` when neither applies.

## Timestamp conventions and timezone handling

* All stored timestamps are naive UTC. Journal wall-clock fields are host UTC;
  deal `broker_time_msc` is the broker server wall clock in milliseconds.
* A broker deal clock is converted only when a verified offset exists:
  operator-configured `MT5_SERVER_UTC_OFFSET` (`configured`) or the value
  measured from the live terminal (`measured`). Without one, the raw stamp is
  kept and the attempt carries `unverified_broker_offset`; no fill time or
  latency is produced (counted in `data_quality.unverified_offset_fills`).
* A conversion that places the fill before the application's submission
  (beyond the 5 s synchronisation tolerance Task 1 already uses) is refused
  (`fill_before_submission`) and counted in `missing_fill_timestamp`.
* Reconciliation-only evidence has no acknowledgement timestamp and no
  response latency; the reconciler's poll time is never reported as a broker
  acknowledgement.

## Slippage methodology

Identical to the Phase 1 execution monitoring definition, computed by the same
function (`trading.execution_monitoring._slippage`):

1. `requested_price` must be a positive finite number recorded on
   `ORDER_SUBMITTED` (the price actually sent after broker rounding).
2. Preferred broker price: volume-weighted average of the exact linked deals
   (`order_facts` returns only deals matching the order ticket, symbol and
   direction with a truthy volume), provided none of the gap issues
   (`fill_history_incomplete`, `filled_volume_exceeds_request`,
   `order_volume_mismatch`) is present, all linked deals are priced with a
   positive volume, and the total is not below the native reported fill volume.
3. Otherwise: the native reported fill price, only when it is accompanied by a
   positive reported fill volume and a deal ticket.
4. Otherwise no sample (`slippage_unavailable`); never a position price, an
   account-average price, a strategy entry or a quote snapshot.
5. Signed bps relative to the sent price, adverse positive for both BUY and
   SELL.

## Data-quality handling

Counters in `report.data_quality`:

| Field | Meaning |
| --- | --- |
| `journal_events_scanned` | journal rows at or before the read cutoff |
| `attempts_total` / `attempts_included` | attempts with a `SIGNAL_GENERATED` row / included after date-range, cutoff and filter checks |
| `attempts_out_of_range` / `attempts_excluded_by_filter` | attempts excluded by the date range/read cutoff / by model or dimension filters |
| `attempts_without_signal_event` | attempt ids with journal rows but no `SIGNAL_GENERATED` |
| `duplicate_events_collapsed` | exact duplicate facts collapsed (one sample per attempt; a repeated `ORDER_SUBMITTED` is never a second order) |
| `out_of_order_attempts` | attempts whose journal timestamps move backwards in insertion order; interpretation is by stage meaning, and negative wall-clock latencies are refused |
| `missing_signal_time_evidence` | `SIGNAL_GENERATED` without a parseable `signal_time_utc` |
| `signal_time_mismatch` | `signal_time_utc` more than 1 h before (beyond tolerance) or after the observation time |
| `missing_signal_timestamp` | defensive count of `SIGNAL_GENERATED` rows without a usable timestamp (the column is `NOT NULL`; such an attempt is never placed in a date cohort) |
| `missing_submission_timestamp` / `missing_reply_timestamp` | submitted attempts with no recorded submission clock / no native reply clock |
| `missing_fill_timestamp` | filled attempts without a verified fill instant (no deal stamp, unverified offset, or refused conversion) |
| `invalid_prices` | present-but-unusable prices/volumes in journal or deal/observation evidence (NaN, ±inf, ≤ 0, non-numeric) — each item counted once after interpretation and treated as absent, never clipped |
| `unverified_offset_fills` | filled attempts whose deal clock could not be converted (no verified broker offset) |
| `unmatched_observations` | submission observations whose reference has no trace anchor — counted, never attached to any signal |
| `unmatched_deals` | deals inside a matched observation whose order ticket is not the observation's own order — excluded from pricing |
| `detached_order_observations` | reconciliation `order` rows not linked to a submission (broker facts without an exact trace) |

Additional per-attempt `issues` explain every missing measurement (e.g.
`missing_requested_price`, `slippage_unavailable`, `missing_fill_price`,
`fill_before_submission`, `disposition_unconfirmed`, `conflicting_evidence`,
`rejection_conflicts_with_fill_evidence`, `deal_timestamp_missing`,
`deals_without_opening_entry`, `submission_to_fill_anchored_on_preparation`),
and the reconciliation observation's own `issues` travel with the attempt.

Never silently treated as success: an attempt with no native reply and no
reconciled fill is `unconfirmed` (not filled, not rejected); a native fill
reply contradicted by reconciled evidence is `unconfirmed`; a prepared attempt
without a broker order witness is `not_submitted` / `prepared_unverified`.
Missing evidence is `None`, never zero.

## Execution-quality classification (deterministic engineering defaults)

Engineering defaults — **not** proven profitability thresholds and not claims
that execution caused any P/L outcome.

| Constant | Value | Input |
| --- | --- | --- |
| `MIN_EXECUTION_SAMPLES` | 10 | submitted attempts |
| `GOOD_MAX_REJECTION` / `DEGRADED_MAX_REJECTION` | 0.05 / 0.15 | `rejection_frequency` |
| `GOOD_MAX_UNCONFIRMED` / `DEGRADED_MAX_UNCONFIRMED` | 0.10 / 0.25 | `unconfirmed_frequency` |
| `GOOD_MAX_ABS_SLIPPAGE_BPS` / `DEGRADED_MAX_ABS_SLIPPAGE_BPS` | 1.0 / 5.0 | `slippage.mean_abs_bps` |
| `GOOD_MAX_P95_FILL_LATENCY_MS` / `DEGRADED_MAX_P95_FILL_LATENCY_MS` | 2,000 / 10,000 | `submission_to_fill_latency_ms.p95_ms` |

Order of assessment:

1. submitted attempts < `MIN_EXECUTION_SAMPLES` → `insufficient_evidence`;
2. any input above its degraded max → `poor_execution`;
3. any input above its good max → `degraded_execution`;
4. otherwise → `good_execution`.

An input with no samples (e.g. no verified-offset fill timestamps, so no
fill-latency samples) is reported as "no samples" in the reasons and cannot
breach its threshold. Every assessment carries the inputs it used. Slices
without submitted attempts produce no breakdown row.

## Relationship with existing systems / read-only guarantees

* No modification to `trading/executor.py`, `trading/reconciliation.py`,
  `trading/outcomes.py`, `scanner.py`, risk, strategy, sessions, assets, the
  Task 1 outcome capture (`TRADE_OUTCOME_CAPTURE_ENABLED` stays false by
  default), the Task 2 monitor or the Task 3 regime package.
* No new tables, no schema migration; existing tables are read only.
* No new settings, no paid APIs, no LLM, no network, no MT5 connection.
* The endpoint is admin-only (`@admin_required`: 401 anonymous, 403 client),
  GET only (other verbs 405), `Cache-Control: no-store`, 400 for invalid
  filters, 503 `{"available": false, "reason": "execution_intelligence_unavailable"}`
  when the store cannot be read (never an all-zero success report).
  `environment` accepts only `broker`; `paper`/`backtest` are refused as
  filters because they carry no execution evidence.
* Dashboard UI was not redesigned or extended.

## Tests and results

Focused offline validation (temporary SQLite, mocked MT5 binding, synthetic
broker rows; no live terminal):

```
python -I -B tools/model2_safe_tests.py \
    tests/test_phase4_task4_execution_intelligence.py \
    tests/test_phase4_task2_monitor.py tests/test_phase4_task3_regime.py \
    tests/test_execution_monitoring.py tests/test_execution_trace.py \
    tests/test_broker_reconciliation.py -q
```

Combined focused regression set (Task 4 + Tasks 2–3 + execution monitoring /
trace / reconciliation): **257 passed**. With the Task 1 suites included
(`test_phase4_a1_schema`, `test_phase4_a2_outcomes`, `test_phase4_a3_audit`,
`test_phase4_a3_broker_path`, `test_phase4_task1_followup`): 372 passed.

Task 4 focused file: **55 passed**. The tests cover latency, slippage (both
sides, reconciled VWAP, no-anchor), spread unavailability, rejected orders,
partial fills and volume shortfall, missing timestamps, missing fills,
duplicate events, out-of-order rows, verified/configured/wrong-offset timezone
handling, unmatched observations and deals, reconciliation-only evidence,
live/paper/backtest separation, model-specific diagnostics and comparisons by
instrument/session/order type/direction/date range, classification thresholds,
insufficient evidence, invalid prices, native-vs-reconciled conflict, Task 1
outcome fill-time join, API auth/validation/no-store/503, read-only behaviour
(journal/trades/observations unchanged; commit raises), and regression
protection (no trading module imports this module; AST import/write checks;
Tasks 1–3 modules and routes intact).

Full regression suite: see the final report for the run compared against the
established baseline (2927 passed / 42 failed / 80 errors / 1 skipped; the 122
failures/errors are the known pre-existing research nodes in
`test_model2_historical_preparation`, `test_model2_mt5_export` and
`test_model2_stage2`).

## Known limitations

* **Spread at execution is unavailable** — no record stores it per execution;
  declared in `unavailable_metrics`, never estimated.
* Broker acknowledgement timestamp and response latency are unavailable for
  reconciliation-only dispatches; the poll time is not substituted.
* Fill time/latency require a verified broker offset and an exact opening-deal
  stamp; native replies alone carry no broker clock. Without an offset, slippage
  and volumes are still measured but fill latency is not.
* `signal_generated_at_utc` is the journal observation time, not the moment the
  producing model first computed the setup; `signal_time_utc` (the candle
  time) is reported separately.
* Order type is only `market` (the only order type the executor sends).
* The journal is a live-path record: for its lifetime, "broker" covers the
  live account regardless of whether the account is demo or real (account
  type is not recorded in the execution evidence); paper and backtest are
  separate simulations and never enter these metrics.
* Because reconciliation state is stored as the latest observation per
  submission, a later partial update can replace earlier linked deals; the
  report reflects stored evidence as of the read, and any gap is disclosed
  through the observation's own issues.
* `entry_fill_time_utc` from a Task 1 outcome is used only when linked to the
  attempt through the observation's `trade_id` and matching deal stamp;
  outcomes not linked lose nothing else they hold. A historically backfilled
  outcome row is handled identically because only its verified deal-clock
  conversion is read, never its capture time; live vs backfilled outcomes are
  not distinguished here (that distinction belongs to Task 1's
  `reconciliation_audit`).
* Thresholds are engineering defaults for diagnosis, not validated
  profitability boundaries; a classification describes observed execution
  quality and does not attribute P/L.
