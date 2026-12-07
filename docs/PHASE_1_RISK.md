# Phase 1, Task 1: Global stop and execution limits

The shared Executor checks the durable stop and configured limits before calling MT5. These controls block **new bot submissions**. They do not close positions, cancel broker orders, change model rules, or change the `AUTO_TRADING` baseline/override. Manual and other applications' trading is outside this gate.

## Review and rollout

1. Do not deploy to a live trading environment until the Phase 1 changes have been reviewed. Verify the enabled limits against a demo account before using them live; in particular, compare the daily/weekly deal-history windows with the terminal around a New York boundary.
2. Back up the SQLite database with a consistent SQLite backup or with its writers stopped. The scanner and console must use **the same database file**, and all MT5 orders from this application must use the upgraded Executor. Do not start a second scanner against the same terminal.
3. The normal Flask startup creates the two additive tables (`emergency_stop` and `risk_state`). For a standalone scanner, run the existing schema initializer during maintenance **before** starting the scanner: `python -c "from database.repository import init_db; init_db()"`. Practice with an isolated database first. `run.py web --no-engine` can be used to inspect the console without starting its scanner. No existing signal, trade, or event rows are rewritten.
4. Leave the master switch off while inspecting the store and exercising the stop. A missing or inaccessible risk schema prevents broker submission. Malformed limit configuration is rejected rather than interpreted as an unconfigured limit.

## Optional limits

Blank values mean unconfigured. Supply a positive finite value in the account currency, or a positive integer for the two count limits. There are no default caps. Keep the same host clock and NY timezone data as the existing application.

| Setting | What is enforced by the Executor |
| --- | --- |
| `RISK_MAX_DAILY_LOSS` | Net booked trading loss since midnight in `America/New_York`. Uses MT5 deal-history timestamps in UTC, with trade profit, commission, swap and fees, including standalone commission and interest. Deposits, withdrawals, credit, bonuses and other non-trade adjustments are excluded. Blocks at the cap. |
| `RISK_MAX_WEEKLY_LOSS` | Same calculation, from Monday midnight in New York. The shared timezone conversion handles DST. Blocks at the cap. |
| `RISK_MAX_DRAWDOWN` | Current equity (includes floating P/L) below the highest **observed** equity for the login/server/currency. Checked on reservation and again using the final account read before dispatch; reaching the cap or an unverifiable final sample blocks the order. The first verified sample establishes the baseline; later highs survive restart. Cash transfers affect this measure, and peaks between observations are not reconstructed. |
| `RISK_MAX_OPEN_POSITIONS` | Broker open positions plus working orders and one slot for the candidate. Intentionally takes no credit for possible reductions, hedges or netting. The projected count must not exceed the cap. |
| `RISK_MAX_CONCURRENT_EXPOSURE` | Gross **estimated loss to protective stops**, in account currency, not lots or notional. Includes open positions at the broker's current marks, working orders, and the candidate at the worse of its request price and a fresh executable quote. Uses MT5 contract and currency calculations. Unverifiable stops, quotes or broker calculations block orders. Does not guarantee a fill price or a loss bound through gaps. |
| `RISK_MAX_TRADES_PER_MODEL` | A separate NY-day submission budget for each model sharing the database. A durable reservation consumes a slot before dispatch; rejects, ambiguous replies, and reservations interrupted before dispatch are conservatively charged. It also counts older recorded live `SENT` rows without a matching reservation that day. Paper trades and ordinary skips do not count. This is a submission cap, not a count of confirmed positions or fills. |

## Operator controls

`GET /api/risk` is admin-only and returns the current stop, capacity holds, configured limits, recent risk events and a session CSRF token. The same risk data appear in `GET /api/status` under `risk` (without the token). `risk.held` describes known global holds or an unreadable store; `false` does not mean a future order will pass its execution-time checks. The existing event log records rejected attempts. The dashboard's master-switch setting is separate from the persisted stop.

With an authenticated admin session, send a same-origin `POST /api/risk` with `Content-Type: application/json` and the `X-CSRF-Token` header from `GET /api/risk`:

- **Activate:** `{"action":"activate_stop","reason":"Reason for the hold"}`. Confirmation is the returned `risk.emergency_stop.active: true`. SQLite orders control changes and dispatches: a call already being dispatched cannot be recalled. If activation times out or the store is unavailable, do not assume the stop committed; confirm it or use the terminal's own Algo Trading switch.
- **Reset:** First decide whether to leave the master switch off. Read the active `activation_id` and post `{"action":"reset_stop","activation_id":"<current id>","reason":"What was reviewed"}`. A stale ID cannot clear a later activation. Audit entries contain the action, admin ID, reason and UTC timestamp, committed with the stop change. Reset does not arm the master switch, reset a risk cap, or release a capacity hold. If the master switch was already on, reset can permit future eligible orders.
- **Independent configuration hold:** `RISK_EMERGENCY_STOP=true` is a hard configuration hold. The API cannot clear it. Setting it to false does not release a persisted stop.
- **Uncertain capacity:** With a position or exposure cap configured, the Executor reserves capacity before dispatch. A no-fill rejection accompanied by a deal ticket does not release the hold. A `DONE` reply releases it only when the distinct matching deals cover the entire requested volume and their affected positions are reflected in the account view. If split fills on one position share an update timestamp, the net volume change must also match the pre-dispatch snapshot. Timeouts and incomplete or contradictory evidence keep the reservation, which prevents further submissions even after restart. With the persisted stop active, verify the order, deals and open positions in the same MT5 account, then post `{"action":"acknowledge_submission","claim_id":"<reviewed id>","reason":"What was verified at the broker"}`. This records the review and releases only that reservation; the emergency stop stays active. Never acknowledge a claim just to clear a warning. This manual review does not mark a trade as filled or closed.

`RISK_TELEGRAM_ALERTS=true` is an optional addition to the existing Telegram setup. Use it only if `TELEGRAM_CHAT_ID` is the designated operator chat. It sends only breach codes, throttled by reason; it does not mirror risk notices to the broadcast channel.
