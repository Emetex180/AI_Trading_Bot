# Phase 1, Task 6: Execution monitoring

An authenticated admin can read `GET /api/execution-monitoring`. It returns a non-cacheable JSON report, separate from the dashboard's fast polling loop. It uses only the existing SQLite execution journal: there is no new terminal read, order action, background service, or SQLite migration. An unreadable journal returns HTTP 503, not an all-zero report.

## Window and denominators

The report follows live pipeline attempts whose `SIGNAL_GENERATED` was observed since the current New York midnight (DST-aware). `date_ny`, `from_utc`, and `through_utc` identify that cohort and the read cutoff. It includes rejected and blocked live signals in the conversion denominator; it excludes warm-up, paper trades, legacy `Trade.status` rows, and broker activity with no exact live trace. Later reconciliation can change the observed outcome of an attempt. This is not an attribution or profitability report.

| Metric | Evidence and meaning |
| --- | --- |
| `order_submission_latency_ms` | Monotonic time from the live trace start to invoking the native `order_send` binding, including the local checks. Not elapsed time since the signal's candle timestamp. |
| `broker_response_latency_ms` | Monotonic duration of the native call when it returned a reply; includes terminal, transport and broker time. A `None` result or raised exception is not a latency sample. A returned timeout status is a reply, not a confirmed fill or rejection. Both latency distributions show sample count, mean and nearest-rank p95. |
| `slippage_bps` | Signed price difference against the **price actually sent** after broker rounding, divided by that price and scaled by 10,000. Positive is adverse for both BUY and SELL. Each attempt contributes at most one sample: volume-weighted exact order deals when priced and without a known fill-history/volume gap, otherwise the observed native fill price and volume tied to a deal ticket. It is not a spread, quote comparison, or P/L forecast. |
| `rejection_frequency` | `rejected_attempts / submitted_attempts`. Counts witnessed no-fill broker rejections or reconciled exact rejected orders, not local holds, price slippage, timeouts, or contradictory evidence. |
| `execution_success_rate` | `filled_attempts / submitted_attempts`. An exact positive fill, an exact broker order reporting partial/full fill, or a native DONE/DONE_PARTIAL reply with a nonzero deal ticket counts. Placed or accepted alone does not. It measures some execution, not full requested volume or a currently open position. |
| `signal_to_execution_conversion` | Distinct live setups with fill evidence divided by distinct generated setups, keyed by model and fingerprint within the cohort. Multiple attempts do not inflate conversion. |
| `unconfirmed_orders` | Dispatched attempts without trustworthy evidence of a fill or definite no-fill disposition. A cancelled/expired order only counts as other no-fill when the broker reports that its full starting volume remained and no known fill gap contradicts that. An attempt with a verified partial fill can still have a working remainder in the dashboard's pending list. |
| `prepared_unverified` | A prepared attempt with no native invocation observed and no usable exact broker dispatch evidence, excluding known pre-call failures/holds. Not counted as a submission. |
| `repeat_dispatches` | Dispatched attempts beyond the first for the same model/fingerprint in the cohort. An operator diagnostic across this database, not proof that two orders filled or that a legitimate new attempt was an error. No retry or blocking action is taken. |

`submitted_attempts` includes observed native invocations plus separately reported `broker_evidence_only` dispatches recovered by exact correlation. Unconfirmed submissions remain in rate denominators; the rates describe the evidence available so far. Rates are fractions (0–1), or `null` with no denominator. Missing timing or price information is excluded, not replaced with zero. Reconciliation-only recovery cannot create a local send or reply time. Older trace rows can support counts but have no measured latency or sent price to backfill. The admin console's existing pending view still shows unresolved attempts from prior days outside the daily cohort.

## Review and rollout

- The two durations and the native price facts are stored in the existing JSON evidence on `ORDER_SUBMITTED` and `BROKER_RESPONSE`; no old rows are rewritten. No new settings to enable. Reconciled evidence still requires the existing opt-in Task 2 configuration on the scanner.
- After approval, roll out the scanner and Flask on the normal maintenance path against the same database. Verify the report against one isolated demo trace and its exact broker tickets before live use; do not connect a second process to the scanner's terminal.
- Focused offline validation: `python -I -B tools/model2_safe_tests.py tests/test_execution_monitoring.py tests/test_execution_trace.py -q`.
