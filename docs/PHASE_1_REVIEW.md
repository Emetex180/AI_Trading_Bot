# Phase 1 review — changes required

**Phase 1 is not approved for trading-enabled validation, including on demo, or for deployment.** All four high-priority findings below remain open. This branch preserves the Tasks 1–7 implementation and review evidence; it does not remediate the findings, authorize live testing, or start Phase 2.

The read-only review covered the Phase 1 files, not the unrelated research work. The earlier [Task 7 regression](PHASE_1_COMPLETION.md#task-7-finding-and-verification) reported 2,507 passes and one intentionally skipped live diagnostic on the original working tree. That offline result is not a sign-off on the scenarios below. No live terminal checks or orders were used in the review.

## High priority — blockers (all open)

| ID | Finding | Impact |
| --- | --- | --- |
| H1 | [Contradictory rejection clears reserved capacity](../trading/executor.py#L422) | A no-fill retcode releases the capacity reservation even when the reply carries a nonzero deal ticket. The journal correctly treats that outcome as uncertain. A later dispatch can proceed before the possible fill is visible in the account book. |
| H2 | [Split fill can release capacity early](../trading/mt5_client.py#L205) | A `DONE` reply can clear the hold after only the returned deal and its associated position update are visible. The check does not establish that all executed volume is reflected, so a later dispatch can exceed a position or exposure cap. |
| H3 | [Dispatch does not enforce drawdown against its final account read](../trading/executor.py#L334) | The final read verifies identity but ignores the equity it just received. For example, a reservation at $1,000 can still dispatch when final equity is $850 and the cap is $100 below the $1,000 peak. |
| H4 | [Expired scanner lease can allow a second MT5 connection](../runner.py#L1673) | A slow reconciliation pass can outlast its heartbeat lease while it still owns MT5. A separate console can then start an account refresh and disconnect the scanner. An expired heartbeat is not proof that the terminal is free. |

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

Resolve H1–H4, add isolated mocked regressions for each, and rerun the full offline suite. Reassess the other open findings and obtain separate approval before any trading-enabled validation. Keep deployment and Phase 2 on hold.
