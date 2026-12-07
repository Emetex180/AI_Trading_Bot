# Phase 1 review — high-priority remediation

**Phase 1 is not approved for trading-enabled validation, including on demo, or for deployment.** This revision addresses H1–H4 and adds mocked regressions. The table preserves the original findings at `8166ba1` alongside the fixes. The other findings remain open and Phase 2 has not started.

The read-only review covered the Phase 1 files, not the unrelated research work. The earlier [Task 7 regression](PHASE_1_COMPLETION.md#task-7-finding-and-verification) reported 2,507 passes and one intentionally skipped live diagnostic on the original working tree. That offline result is not a sign-off on the scenarios below. No live terminal checks or orders were used in the review.

## High priority — findings and fixes

| ID | Original finding at `8166ba1` | Fix |
| --- | --- | --- |
| H1 | A no-fill retcode cleared the capacity reservation even with a nonzero deal ticket. The journal correctly marked the reply uncertain, but a later order could proceed before the possible fill was visible. | [Capacity settlement](../trading/executor.py#L430) retains the durable hold when a rejection carries a deal ticket. A regression verifies the hold survives restart and prevents a second dispatch. |
| H2 | A `DONE` reply could clear the hold after only the returned deal and its position update were visible. A later order could exceed the position or exposure cap. | [Capacity verification](../trading/mt5_client.py#L197) requires distinct fills matching the exact order, symbol and side, with volumes totaling the submitted amount. Affected positions must reflect the fills. When a timestamp cannot distinguish split legs, the current position must also match the full signed change from the pre-dispatch book. |
| H3 | The final account read verified identity but ignored the equity it received. For example, a reservation at $1,000 could still dispatch at $850 with a $100 drawdown cap. | [The pre-dispatch check](../trading/executor.py#L335) applies the configured cap to the final account read. It records valid new highs and blocks at the cap or if the final equity is unverifiable. |
| H4 | Slow reconciliation could outlast its heartbeat lease while still owning MT5. A console account refresh could then connect separately and disconnect the scanner. | [Account refresh](../runner.py#L1656) checks ownership both when scheduling and before connecting. An expired heartbeat does not release an active foreign owner; the refresh needs a recorded release or verified process exit. |

The [25 new mocked cases](../tests/test_phase1_high_findings.py) cover the four original findings and correct settlement of split fills, including positions that increase or reverse. **210 focused offline tests passed.** The [full offline run](PHASE_1_COMPLETION.md#high-priority-follow-up-in-the-isolated-worktree) ended with **2,329 passed, 45 failed, 83 setup errors, and 37 skipped**. A clean copy of `8166ba1` reproduced exactly the same 128 failing or errored research test cases. No new failure or setup error was observed, but the full suite did not pass.

## Medium priority — open

| ID | Finding | Impact |
| --- | --- | --- |
| M1 | [A known request-build error leaves an uncertain capacity hold](../trading/executor.py#L243) | A verified pre-call failure can block all subsequent submissions, even after restart, pending review of a request that never reached the binding. |
| M2 | [A later failed risk read rolls back a valid equity peak](../trading/risk_limits.py#L172) | When a position/exposure read fails after an observed peak, subsequent drawdown may be measured against the older, lower peak. |
| M3 | [A first terminal order observation can miss incomplete fill history](../trading/reconciliation.py#L361) | The reported remainder of a cancelled or expired order is not considered on the first observation. Partial deal history can then yield a misleading slippage sample and miss exact history lookups after rollover. |
| M4 | [Conflicting deals can hide an orphan position](../trading/reconciliation.py#L269) | A mismatched symbol or side can still create a position link and clear `position_without_app_trade`, despite the execution trace marking the match unverified. |
| M5 | [Completed native requests can crowd out unresolved attempts](../database/repository.py#L369) | With reconciliation off, `DONE` with a deal ticket remains in the pending preview. Resolving an order is distinct from confirming a position is open. |
| M6 | [Risk API can report the wrong process's configuration](../app/api.py#L83) | A web-only configuration stop can appear as `held: true` while the separate scanner does not enforce it. The API does not establish which limits the scanner is using. |
| M7 | [An idle drawdown check can leave stale connection evidence](../runner.py#L1207) | A failed account read after publication is not published before the worker sleeps. The console may continue showing the prior broker book as verified until its freshness expires. |
| M8 | [Model 2 health omits live quote availability](../app/operations.py#L172) | Recent M1 data can produce an operational label even though missing or stale quotes prevent the live model from entering. |

## Low priority — open

- [Offline runner inherits risk settings](../tools/model2_safe_tests.py#L22). Shell or `.env` flags such as `RISK_EMERGENCY_STOP` can change the outcome of mocked execution tests. This does not bypass MT5 or network isolation, but it makes test results environment-dependent.

## Required before approval

Review the H1–H4 changes and their full offline results. Reassess the other open findings and obtain separate approval before any trading-enabled validation. Keep deployment and Phase 2 on hold.
