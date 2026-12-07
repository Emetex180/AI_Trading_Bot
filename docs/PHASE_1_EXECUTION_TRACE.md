# Phase 1, Task 3: Execution traceability

The three live scanners write an append-only `execution_events` journal in SQLite. Each event carries the model, asset, direction, fingerprint, execution `attempt_id`, local UTC observation time, and saved signal ID when one exists. A fingerprint identifies a setup; an attempt ID identifies one passage through the live pipeline. Rejected or disabled signals that the scanner does not save still have a fingerprint and trace, but no database signal ID. Historical warm-up, paper execution and strategies' internal candidates that never reach the live signal boundary are not live attempts.

## Reading the journal

Use `Repository.execution_events(signal_id=…)`, `execution_events(attempt_id=…)`, or `execution_events(fingerprint=…)` to read it in insertion order. `TRADE_RECORDED` joins the trace to the existing `Trade.id`. The legacy `Trade.status` (`SENT`, `SKIPPED`, `FAILED`), paper `Trade.outcome`, and API payloads keep their previous meanings.

| Stage | Evidence required |
| --- | --- |
| `SIGNAL_GENERATED`, `SIGNAL_APPROVED` / `SIGNAL_REJECTED` | Receipt of a live strategy signal, then its reported decision and strategy risk flag. A signal still pending is `SIGNAL_NOT_APPROVED`. |
| `RISK_VALIDATED` / `RISK_REJECTED`, `ELIGIBLE` / `INELIGIBLE` | The Executor's independent geometry recheck, then whether the attempt passed the execution gates. A switch or stop that blocks earlier does not imply any unevaluated checks passed. |
| `SUBMISSION_PREPARED` | An attempt and, with reconciliation enabled, its account-scoped broker reference were committed before the final send gate. This is **not** proof of invocation. |
| `ORDER_SUBMITTED`, `BROKER_RESPONSE` | A local invocation of `order_send` was observed and, separately, an actual reply was observed. Native order/deal IDs are retained as lossless decimal strings when returned, even with reconciliation off. |
| `ACCEPTED` | MT5 returned `PLACED`, `DONE`, or `DONE_PARTIAL`, or reconciliation found exact positive order/deal evidence. None of these imply a currently open position. |
| `EXECUTION_FAILED` / `EXECUTION_UNCERTAIN` | A known local failure or explicit no-fill rejection is distinct from a missing reply, timeout, or unfamiliar/contradictory broker result. `EXECUTOR_ERROR` is an unexpected local exception, not a broker disposition. |
| `ORDER_*` | The reconciled order state and deal evidence, including cancelled or expired remainders. These describe the order, not a position or its P/L. |
| `CONFIRMED`, `POSITION_UNVERIFIED`, `POSITION_CLOSED` | A matching live position snapshot linked by an exact opening deal, an unresolved association/absence, or broker-supported full position closure. The closing deal is recorded with its native time, price and volume when proved. A position opened and closed between polls can have `POSITION_CLOSED` without a preceding `CONFIRMED`. |

Task 2’s `BROKER_RECONCILIATION_ENABLED` setting is required for account-scoped matching and the reconciled order/position stages. It remains off by default. Traceability adds no terminal connection or broker read of its own. Reconciliation appends only changed evidence to the journal; a failed poll does not imply closure. A `CONFIRMED` event says what was observed *then*. Check the latest reconciliation snapshot and poll status before treating it as current. In netting, the journal records the state of the linked broker position, not a particular order’s share of the volume, exit price or P/L. An exit-only deal cannot confirm a new open position for that attempt.

If the process or database fails between MT5 invocation and the response commit, the last durable fact may be `SUBMISSION_PREPARED`. When Task 2 supplies exact evidence, the trace can advance without inventing an invocation time or reply. With no exact broker identity, the attempt stays unresolved. The trace never retries an order, acknowledges a risk hold, or changes any position.

## Rollout after review

1. Back up SQLite consistently. Use the existing startup schema initialization to create the one new table and its indexes; no legacy trades, signals or broker records are backfilled. If applying schema separately, use the usual `init_db()` with the service stopped and make sure the scanner and Flask use the same database.
2. Verify first on an isolated demo deployment, without a second process connecting to the terminal. Compare one trace to its exact broker tickets and verify that no accepted-only order is displayed as open. Verify the continuation of that trace after the normal reconciliation poll. Do not change live trading settings as part of the schema rollout.
3. To run the focused tests without a real terminal, use `python -I -B tools/model2_safe_tests.py tests/test_execution_trace.py -q`.
