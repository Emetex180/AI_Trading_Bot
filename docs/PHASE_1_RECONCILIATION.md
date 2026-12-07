# Phase 1, Task 2: Broker reconciliation

Reconciliation compares broker positions, working orders, order history and deals with the existing SQLite records. It is opt-in, runs in the scanner's **existing** MT5 session, and never submits, retries, cancels or closes a broker order. The strategy engines, `Trade` lifecycle, and Task 1 stop and capacity controls are unchanged.

## Evidence and audit

- MT5 order tickets join to `deal.order`; deals join to live positions by `deal.position_id` and `position.identifier`. A position's current ticket can change. A netting position can have deals from several trades or external orders; a deal link is not an allocation of the position or its P/L to that trade.
- When enabled, the Executor commits a unique `ICT#…` reference before sending, uses it as the order comment, and retains native reply IDs when present. The reference and tickets are reconciliation identifiers, not proof of a fill. Orders that never reached the send boundary are excluded when that fact is known. A crash or uncertain reply leaves an unresolved reference; reconciliation only looks for evidence and never retries it.
- Live positions come from `positions_get`. If a previously seen position disappears, it stays `MISSING_UNVERIFIED` unless exact position history proves a full exit consistent with its last open observation. The last exit deal is recorded as broker evidence, not as an averaged exit price or a trade-level outcome. Rejected, cancelled, expired and part-filled orders remain distinct from positions. A cancelled remainder does not erase evidence of prior partial execution or missing fills.
- The two additive tables are `broker_submissions` (correlation anchors and links to existing trades) and `broker_observations` (the latest account-scoped evidence). State and issue changes are recorded in `system_events` with source `reconciliation`. A failed pass leaves prior observations intact. The terminal poll record distinguishes `OBSERVED` from `UNAVAILABLE`; `OBSERVED` means the reads succeeded, not that every item was verified. Repeated identical evidence does not produce another transition or create a Trade.
- The recent-history window starts at the previous New York midnight and uses the shared DST-aware conversion to UTC. Exact order/position lookups cover unresolved identifiers outside that window. Evidence retains native broker timestamps; local observation times are UTC. Paper trades are excluded.

## Limitations

Legacy `SENT`/ambiguous `FAILED` trades have no durable account and broker ID. Recent ones are flagged separately; a matching symbol, lot count or timestamp cannot establish ownership. If a broker rewrites the comment and no native reply or other exact link survived, that submission stays unresolved. A reference with no native ticket or associated open position may also remain unresolved when it falls outside the recent-history window. Review those cases in the terminal; do not infer a closure or clear a Task 1 hold from this report.

## Rollout after review

1. Back up SQLite consistently and use the same database for the scanner and console. Apply the additive schema through the usual Flask startup, or with the scanner stopped run `python -c "from database.repository import init_db; init_db()"` for a standalone scanner. No existing rows need to be rewritten.
2. First set `BROKER_RECONCILIATION_ENABLED=true` in an **isolated demo deployment** with automatic trading off. Start only the usual scanner; do not connect another process to the same terminal. The feature is off by default. When enabled, a new automatic submission requires a verifiable broker account and a writable correlation store.
3. Compare the `reconciliation` events in the existing console log with the terminal's open book and history. Confirm timestamps around a NY boundary and check that a disconnect reports unavailable without closing anything. The first pass runs after scanner warm-up; later passes run at most once a minute on the live loop and can be delayed by out-of-session sleep.
4. Before any production rollout, review Task 1 and Task 2 together on demo. To stop the reconciliation reads, turn the opt-in setting off at the next maintenance restart. Leave its tables and audit events in place.

Offline checks: `python -I -B tools/model2_safe_tests.py tests/test_broker_reconciliation.py -q`.
