# Phase 1 — Reliability, execution integrity and risk review

> **Not approved for trading-enabled validation or deployment.** The [four high-priority fixes](PHASE_1_REVIEW.md#high-priority--findings-and-fixes) passed focused offline testing and await review. Other findings remain open; offline tests do not constitute permission to trade.

This report covers Tasks 1–7 against the original eight objectives and records the subsequent high-priority fixes separately. It records offline evidence, not a deployment approval. Phase 2 has not started.

## Initial audit and reused components

3rader already had an MT5-owning live scanner, three strategy engines, a shared `Executor`, deterministic signal and sizing checks, the master/model/asset switches, SQLite signals/trades, system events, Telegram, and a Flask/Jinja operator console. The missing pieces were durable global controls, exact broker-to-record correlation, distinction between local intent and broker outcome, validation of the *final* sized volume against the broker grid, health evidence for a separate scanner process, and measured execution outcomes. The original `tests/` run passed **2,295 tests**.

Phase 1 retains Python 3.12, Flask/Jinja, SQLite, MT5, the existing scanner/Executor, and the existing dashboard. No changes to the models' entry conditions, SL/TP, liquidity logic, session rules, or risk-to-reward requirements. The `Trade` status contract and paper execution are preserved.

## Objective status

| Original objective | Status and evidence |
| --- | --- |
| 1. Execution intelligence | **Implemented; verified offline.** The append-only journal distinguishes a live signal, decision, risk/eligibility, preparation, invocation, reply, acceptance, and position evidence. A crash, contradictory reply, or incomplete history can leave an unresolved outcome; the journal does not invent a fill, timestamp, or P/L. See [traceability](PHASE_1_EXECUTION_TRACE.md). |
| 2. Order execution reliability | **Implemented; verified offline.** BUY/SELL, symbol and price precision, filling mode, SL/TP, final lot limits, broker replies, and timeout/restart behavior are covered. The shared Executor still owns the only native `order_send` call. The Task 7 regression exposed a real Model 1 duplicate and now tests durable admission before dispatch and after restart. See [volume validation](PHASE_1_BROKER_VOLUME.md). |
| 3. Broker and database reconciliation | **Implemented; verified offline, opt-in.** Exact account-scoped order/deal/position links, discrepant and orphaned records, partials, closure, restart, and incomplete/poll failure paths are covered. Only the owner's live position snapshot can confirm an open book. Historical records are not rewritten. See [reconciliation](PHASE_1_RECONCILIATION.md). |
| 4. Global risk management | **Implemented; verified offline.** Persisted stop, model/asset gates, six opt-in limits, serialized final dispatch, and durable uncertain capacity holds are tested. No new cash cap or liquidation default. Risk holds are audited; the dashboard and optional primary-chat Telegram alert surface breaches. See [risk controls](PHASE_1_RISK.md). |
| 5. System health monitoring | **Partially addressed.** The console distinguishes scanner error/stopped/waiting, expected vs loaded model scanners, completed passes and stale market data. It shows the last observed MT5 connectivity, readable database state, last persisted heartbeat and execution failures. Telegram status indicates configuration; neither Telegram delivery, the next database write, nor broker execution readiness is independently probed. Offline tests do not establish live service availability. |
| 6. Execution monitoring | **Implemented; verified offline.** The admin API reports measured submission and reply latency, slippage, rejections, fills, conversion, unconfirmed attempts and repeats for the current NY day. Missing samples are not replaced with zero. See [monitoring](PHASE_1_EXECUTION_MONITORING.md). |
| 7. Dashboard improvements | **Implemented; verified offline.** The existing admin console separates generated signals, pending requests, broker-confirmed positions, discrepancies and failures. It shows stops, limits, breaches and health without making a request-thread MT5 connection or changing the customer dashboard. See [Operations panel](PHASE_1_DASHBOARD.md). |
| 8. Automated testing | **Verified offline.** The full suite finished with 2,507 passed, no failures, and one intentionally skipped manual MT5 diagnostic. The strategy, execution and risk-control tests passed. See results below. |

## Task 7 finding and verification

The first acceptance run had **210 passed and one failure**. A timed-out Model 1 signal reached the fake `order_send` twice after a fresh scanner and repository were created for the same file. Model 1's recent-signal set was process-local; reusing the existing SQLite `Signal` row did not stop the executor. The live path now refuses an already persisted fingerprint in the same SQLite writer transaction that admits a new trace. The fingerprint formula, paper/injected paths, and risk checks are unchanged. A prepared, blocked, or uncertain signal already persisted on the live path is not automatically retried. This is same-database protection, not a cross-database broker order lock.

[The five cross-layer cases](../tests/test_phase1_regression.py) test all three models through a fake native timeout, restart, exact broker proof, console and metrics update, outage and verifiable closure; they also cover a second scanner arriving before the first can dispatch and a scanner failure reaching a separate console. Existing focused suites cover the individual BUY/SELL requests, global/model/asset gates, stop and limit enforcement, volume boundaries, rejections, failed writes, unavailable history, and old-schema preservation. The Task 7 focused run after the fix had **213 passed**.

| Run | Result |
| --- | --- |
| Original `python -m pytest tests/` | 2,295 passed, 3 warnings (pre-change baseline) |
| Task 7 focused: Phase 1 and cross-layer tests | 213 passed |
| First guarded full suite | 2,500 passed, 7 failed, 1 skipped, 3 warnings. All seven failures were CLI tests reading the harness's deliberate `ENGINE_AUTOSTART=false` instead of setting their fake jobs' input. |
| Startup and diagnostic rerun | 24 passed, 1 skipped. The tests now supply explicit settings to the fake jobs, with assertions unchanged. The manual live diagnostic is opt-in, no longer connects during collection, and remains disabled under the offline runner even when its opt-in is inherited. |
| Final `python -I -B tools/model2_safe_tests.py tests/ -q --tb=short -ra` | **2,507 passed, 0 failed, 1 intentionally skipped, 3 pre-existing pytest deprecation warnings** in 708.20 seconds. |

The final Task 7 run collected **2,508 cases**: 213 more than the 2,295-test baseline, with **212 more passing tests**. The only skip was the manual live MT5 account diagnostic. The warnings are the existing class-scoped fixture deprecations in `tests/test_model2_stage4_er01_replay.py`.

The isolated `phase-1-reliability` branch, without the unrelated research changes, separately passed **574 selected offline tests**, with the manual MT5 diagnostic intentionally skipped. Python and JavaScript syntax and staged whitespace checks also passed. This was a pre-commit check, not a new full-suite run or approval to trade.

The guarded run targets the whole application `tests/` directory, not copies under research archives. It uses a temporary SQLite database, a fake MT5 module, blocked socket connections, and no engine autostart. The repo's full strategy tests are included; mock broker results do not certify actual broker execution. Desktop and mobile console rendering were separately inspected offline using synthetic data in Task 5. A separate **passed** upgrade drill applied `ensure_schema()` twice to the checked-in baseline schema seeded with synthetic signal, live trade, paper trade, event and engine-state rows; all original columns and row values were preserved and no broker records were backfilled.

## High-priority follow-up in the isolated worktree

The four fixes address contradictory replies, premature capacity release on split fills, drawdown on the final account read, and account refresh during an expired scanner lease. The [review](PHASE_1_REVIEW.md#high-priority--findings-and-fixes) preserves each original finding and links to its fix. This follow-up adds no schema change and leaves the eight medium and one low finding open.

The revised patch passed **210 focused offline tests**, including [25 new mocked cases](../tests/test_phase1_high_findings.py). The guarded full `tests/` run on the isolated worktree exited 1: **2,329 passed, 45 failed, 83 setup errors, and 37 skipped**, with three pre-existing warnings, in 343.31 seconds. Of the skips, 36 required an absent September historical dataset; one was the intentionally disabled manual MT5 diagnostic.

All failures and errors came from five Model 2 research test modules (`test_model2_historical_preparation.py`, `test_model2_mt5_export.py`, `test_model2_stage2.py`, `test_model2_stage4_contract_schedule.py`, and `test_model2_stage4_replay.py`). Their research documents, historical data, or raw export helpers are not present in the published Phase 1 tree. Rerunning those five modules with the same offline guard on a clean archive of `8166ba1` reproduced all 128 failing or errored test IDs with the same failure/error classification. No unrelated research, data, or tests were changed to make the suite pass. These results are separate from the original Task 7 working-tree run and the published branch's selected pre-commit checks.

## Files and schema

| Area | Files |
| --- | --- |
| Execution and live pipeline | `scanner.py`, `runner.py`, `trading/executor.py`, `trading/execution_trace.py`, `trading/execution_monitoring.py`, `trading/risk_limits.py`, `trading/reconciliation.py`, `trading/mt5_client.py`, `trading/symbol_spec.py`, `trading/instrument.py` |
| Configuration, persistence and alerts | `.env.example`, `config.py`, `database/models.py`, `database/repository.py`, `notifications/telegram.py` |
| Admin console/API | `app/api.py`, `app/web.py`, `app/operations.py`, `app/templates/index.html`, `app/templates/_operations.html`, `app/static/css/app.css`, `app/static/js/dashboard.js` |
| Tests | `tests/conftest.py`, `tests/test_executor.py`, `tests/test_auto_trading_models.py`, `tests/test_phase1_risk.py`, `tests/test_broker_reconciliation.py`, `tests/test_execution_trace.py`, `tests/test_broker_volume.py`, `tests/test_dashboard_operations.py`, `tests/test_execution_monitoring.py`, `tests/test_phase1_regression.py`, `tests/test_run.py`, `tests/test_tmp_verify_tile.py` |
| Offline test runner | `tools/model2_safe_tests.py` |
| Documentation | `docs/PHASE_1_*.md` (linked task notes above and this report) |

Task 7 changed `scanner.py`, `database/repository.py`, the three regression/startup/diagnostic test files above, the offline runner, and this report. Touched existing Task 7 files were backed up and byte-compared in `%TEMP%\3rader-phase1-task7.Ay5PHsUb`. Unrelated work is not part of this inventory.

The additive initializer creates `emergency_stop`, `risk_state`, `broker_submissions`, `broker_observations`, and `execution_events`, with their indexes. It also adds `engine_state.operator_snapshot` with default `{}` and `ix_execution_events_stage`. Task 7 adds no migration. Migration tests use temporary databases; **no production migration or data rewrite was performed**.

## Outstanding issues and safe rollout

- A verified book is the account-matched last successful observation, not a real-time feed. Stale, disabled, and unavailable reconciliation hide the open book; they do not prove zero positions. A legacy row without exact broker identity is not safely backfillable. A netted position is not an allocation of P/L to a local trade.
- An unresolved capacity claim has an account-scoped audit record, but the shared SQLite gate holds **all** new bot submissions until reviewed. The Operations text referring to affected accounts is narrower than that enforcement. Treat it as a store-wide hold. The stop neither closes positions nor revokes a call already in dispatch, and it does not control manual/external orders.
- The active worker's persisted lease is not a cross-process mutex. Keep one MT5 owner per terminal and one shared database. There has been no isolated demo or live broker run in Phase 1. There is no proof here of broker-specific order behavior, real latency, live service delivery, or a guaranteed fill/loss bound.
- Only authenticated admins can view the operations and monitoring endpoints or change the stop. Stop mutations are origin- and CSRF-checked and audited; resets require the current activation ID. Do not include raw broker references or private credentials when sharing test or rollout evidence.

After the blockers are resolved, the full offline suite passes, and the user gives explicit approval:

1. Back up SQLite consistently with the writers stopped or via the normal SQLite backup procedure. Preserve the working settings, signal identities, and audit tables. Do not edit the production `.env` as part of installing code.
2. Practice the ordinary additive schema initialization on a **copy**. Plan to upgrade the scanner and Flask together against the same database. Use the normal startup or maintenance initializer from the task notes; do not start another terminal owner to inspect it.
3. On an isolated demo deployment, begin with automated trading off. Verify the stop, limits, lease, broker-specific volume constraints and notification destination. Enable optional reconciliation or limits only with explicit demo settings; leave live defaults unchanged.
4. With approval to use the demo account, compare one known trace and exact order/deal/position IDs against the terminal. Verify that restarting does not resend the same setup, and verify outage and closure are distinct in the console. Review actual latency, slippage, and NY reporting boundaries. Confirm the DB write and Telegram operational checks the report does not independently certify.
5. Review the demo evidence and approve production separately. No code, schema, or setting has been deployed by this task.
