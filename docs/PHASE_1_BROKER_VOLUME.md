# Phase 1, Task 4: Broker volume validation

The shared Executor validates the **final** risk-sized lots for BUY and SELL against the resolved broker symbol's `volume_min`, `volume_max`, and `volume_step`. It checks the same numeric amount that would be sent to MT5, with inclusive bounds and exact decimal multiples of the step from zero. The validation gate never rounds, clamps, or increases an order volume. The existing sizer can still snap down or cap a valid size, retaining the broker step's precision instead of applying a second fixed-decimal round. If the risk budget is below the first tradable step at or above the minimum, it returns zero instead of increasing risk to make the order tradable.

The check runs before the Executor reserves any daily model submission slot, account capacity, or broker correlation reference. A blocked attempt stays `SKIPPED`, with the corresponding `INELIGIBLE` reason in the live execution journal. No request is sent or retried.

| Reason | Meaning |
| --- | --- |
| `invalid_lot_size` | Sizing did not produce a positive, finite amount in lots, including budgets too small to take within risk. |
| `broker_volume_limits_unavailable` | The spec is missing, a required limit is missing or unusable, or the volume settings came from registry fallback. |
| `broker_volume_symbol_mismatch` | The spec belongs to a different symbol than the order request. |
| `broker_volume_limits_invalid` | There is no permissible step inside the reported range. |
| `volume_below_min`, `volume_above_max`, `volume_off_step` | The sized amount violates a broker constraint. |

The Executor uses the same broker spec the scanner obtains when it prepares an instrument in the existing MT5 session. Registry fallback still supports offline sizing, but cannot authorize submission. There is no extra terminal connection or per-order metadata read. If the broker changes its rules mid-session, treat the broker response as authoritative and refresh the symbol spec at the next controlled scanner restart; do not increase lots or automatically retry a rejected request.

There is no migration or new setting. Review with temporary SQLite and mocked MT5 using `python -I -B tools/model2_safe_tests.py tests/test_broker_volume.py tests/test_symbol_spec.py tests/test_executor.py -q`. Verify broker-reported limits in an isolated demo environment before any deployment to production.
