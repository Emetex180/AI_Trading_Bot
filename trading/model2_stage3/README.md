# Model 2 Stage 3 package

An additive, isolated implementation. Nothing here registers Flask endpoints,
changes the scanner, opens a database, initializes MT5, or emits a production
`Signal`. Existing Model 1/Model 2 code and execution holds are unchanged.

## Implemented

- `contracts.py`: validated UTC/Decimal quotes, explicit linear instrument units,
  cost-inclusive quantity arithmetic, route-specific ER01/ER02/ER03 evidence
  contracts, typed D05–D16/D18 shared-decision closures and active unresolved-rule
  ports.
- `er01.py`: immutable adapter for `Model2Strategy.observations()`, independent
  P/G/D observations, separate bid/ask P contacts, shared NY session-window
  lookup and structured candidate blockers. Unknown/rejected/future/failing
  policy results block rather than default to permission.
- `ledger.py`: simulation-only order/position/cash accounting with explicit
  event ordering, atomic failures, idempotent event IDs, partial fills,
  cancellation races, paid fees/realized P&L, protection request/ack/rejection,
  reserved-risk accounting, persistent narrative locks and JSON replay.
- Read-only diagnostics are compatible with the existing Flask JSON provider.
  No new public or administrative endpoint is registered.

## Legacy pre-v1 ER01 boundary

`ER01Candidate.from_stage2(asset, observation, as_of_utc=...)` consumes the public
Stage 2 snapshot, not private `_Setup` state. Stage 2 remains responsible for its
existing first-purge/closed-CISD observations. Missing candidates and future or
incompatible snapshots are distinguished explicitly.

`ER01Evaluator.evaluate(candidate, quote)` returns observations and blockers,
**not entry permission**. `evaluate_stage2(...)` combines adaptation/evaluation.
Bid and ask contact are separate observations; neither is silently selected as
the strategy's trigger. G clearance is recorded without inventing a universal
post-G requirement. Short candidate execution is not implemented.

`PolicyPorts` accepts explicit `PolicyBinding` callbacks returning a typed,
provenanced, causal `PolicyVerdict`. No callbacks are supplied by default. These
ports are active, tested dependencies, not approval flags. Even hypothetical
positive verdicts cannot bypass `execution_blockers()` or the unimplemented
ER01 order planner. `submit_candidate(...)` raises `RouteBlocked` without
mutating the supplied ledger. No stop, target, quantity or partial fraction is
selected by the candidate layer.

## Frozen v1.0 held-policy boundary

`model2_v1_policy.py` is the immutable, hash-bound adapter for the frozen
2026-11-22 strategy. It supports ER01, ER02 and ER03 for BUY and SELL, validates
outcome-blind governing-range/origin/gap/D/MSS/window/news/ownership records, and
binds approved strategy decisions to the existing `PolicyPorts`. The complete
route evaluators enforce direction-specific LIMIT contact, strict causal
confirmation, structural-anchor and nearest-target selection. The planner binds
those frozen selections to separately supplied contract, allowance, cost, margin
and quantity facts.

Every result is still a held offline assessment or held order draft.
`RouteContract.executable` remains false, production blockers remain present,
and no adapter emits a `Signal`, submits an order, opens MT5 or starts a
performance replay. Post-entry partial/protection management is not part of the
v1.0 adapter.

## Simulation ledger boundary

A ledger requires an explicit `LinearContract` and starting cash. Its valuation
is **long-side linear margin-style cash P&L in account currency**. Contract/FX
conversion, costs and valid grids must be supplied; it does not infer them from
symbols or legacy strategy settings. Nonlinear valuation, changing FX/funding,
margin/portfolio eligibility and automatic execution simulation remain open.

Use `LedgerEvent.create(id, at_utc, kind, source=..., **payload)` and
`ledger.apply(event)`. Every event needs provenance and true-UTC time. Equal
timestamps retain explicit supplied order; they do not establish OHLC chronology.
A typed `SimulationOrderPlan` is also available for future planner/fixture
handoff via `ledger.submit_plan(...)`: all prices, quantities, allocation and
cost allowance are mandatory, and future-dated/wrong-asset plans are rejected.
The typed plan is not an executable production signal or a strategy approval.

| Event | Required payload |
|---|---|
| `budget` | `narrative_id`, `total` |
| `submit` | `narrative_id`, `order_id`, `quantity`, `entry_reference`, `stop_price`, `target_price`, `allocation`, `cost_allowance` |
| `submit_plan` | The `submit` fields plus `asset`, `known_at`; emitted by the typed handoff and revalidated on restore |
| `entry_fill` | `order_id`, `quantity`, `price`, `fee` |
| `cancel_requested`, `cancelled` | `order_id` |
| `exit_fill` | `order_id`, `quantity`, `price`, `fee`, `reason` |
| `protect_requested`, `protect_applied` | `order_id`, `stop_price`, `reference` |
| `protect_rejected` | `order_id`, `reference` |
| `daily_objective` | `narrative_id`, `reference` |
| `resolve` | `narrative_id`, `reference`, `reason` (`destination_reached` or `origin_breached`) |

These events are explicit fixture/caller assertions, **not discovered trading
triggers or ER01-generated orders**. Supplying an order tests accounting without
claiming its entry, stop or target is an approved strategy rule.

- Pending orders reserve the supplied narrative budget via existing
  `RiskBudget`. Cancellation, profit and protection do not recycle allocation.
- A daily-objective lock blocks new orders on this ledger's instrument while
  the narrative remains unresolved, including relabelled narratives.
- Already pending orders can still receive racing fills until effective
  cancellation; such fills are accounted for and flagged, not deleted.
- Actual adverse fills are not capped to a planned stop/allocation. Entry
  exposure and realized-loss overruns, late fills after reductions and
  below-minimum residuals are visible flags.
- An executed reduction leaving quantity open requests protection. A request
  is not effective protection; an acknowledgement must match. Rejection leaves
  the old stop and outstanding need intact. The nominal entry floor does **not**
  guarantee net-cost break-even or implement the missing D13 swing/fallback rule.
- An exit does not resolve the narrative. Resolution is an explicit source
  event, not a candle rule, midnight reset, reversed entry or budget refill.
- `diagnostics(quote)` marks open longs at supplied bid without inventing fills.
  Unknown marks are `None`; marked equity excludes hypothetical future exit
  costs. Cash includes paid entry/exit fees and realized price P&L.
- `snapshot()` contains contract, initial cash and the validated event journal.
  `SimulationLedger.restore(snapshot)` reconstructs through the same reducer;
  corrupt identities/orderings and unsupported versions are rejected. No file
  or database is opened by either operation.

## Verification

Use the existing isolation launcher, which disables external sockets, stubs
MT5 with failing methods, disables engine/trading/notification startup and uses
a temporary test database configuration:

```sh
python -I -B tools/model2_safe_tests.py -q tests -k model2
```

Tests include positive Stage 2 -> ER01 integration, causal ER02 selected-gap
availability, ER03 far-G validation without invented entry permission,
route-specific D-boundary checks, unresolved-policy and production-hold checks,
existing Flask factory serialization with injected services, full explicit
partial/protection/exit lifecycles, replay/prefix consistency and negative
accounting/chronology cases. Fixtures are not measured historical performance;
no Stage 4 backtest is provided or run.

The exact 2026-11-12 evidence closure and per-route Stage 4 blockers are recorded
in [`route_rule_closure_2026-11-12.md`](../../research/model_2_reconstruction/route_rule_closure_2026-11-12.md).

## Still incomplete

The frozen v1.0 strategy policy is represented at the held Stage 3 boundary, but
execution and performance remain deliberately unavailable. Admission still
requires verified timestamp/feed calendars, native bid/ask chronology,
instrument grid/contract/cost/FX/margin facts, causal annotations, and venue fill,
cancellation, amendment, latency and gap behavior (or frozen labelled
scenarios). A hash-bound dataset, implementation acceptance record and named
offline-run authorization are also required before performance work. Production
release is a separate task; the existing scanner/executor holds are unchanged.
