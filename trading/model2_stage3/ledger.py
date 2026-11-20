"""Event-sourced, long-side simulation accounting; never a broker adapter.

Prices, quantities, costs and semantic management events are supplied explicitly.
No candles are walked, no historical data is fetched, and no SL/TP/partial policy
is inferred. Cash is margin-style realized P&L less paid fees, not asset notional.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal

from trading.model2_policy import RiskBudget
from .contracts import ExecutionTerms, LinearContract, Quote, SimulationOrderPlan, identity, number, utc

ZERO = Decimal("0")


@dataclass(frozen=True)
class LedgerEvent:
    event_id: str
    at_utc: datetime
    kind: str
    source: str
    payload_json: str

    def __post_init__(self):
        for item in (self.event_id, self.kind, self.source):
            identity(item)
        utc(self.at_utc)
        payload = json.loads(self.payload_json)
        if not isinstance(payload, dict):
            raise ValueError("Event payload must be an object")
        object.__setattr__(self, "payload_json", json.dumps(payload, sort_keys=True, allow_nan=False))

    @classmethod
    def create(cls, event_id, at_utc, kind, *, source, **values):
        values = {key: str(value) if isinstance(value, Decimal) else value for key, value in values.items()}
        return cls(event_id, at_utc, kind, source, json.dumps(values, allow_nan=False))

    def as_dict(self):
        return dict(event_id=self.event_id, at_utc=self.at_utc.isoformat(),
                    kind=self.kind, source=self.source, payload=json.loads(self.payload_json))


@dataclass(frozen=True)
class Narrative:
    budget: RiskBudget
    locked: bool = False
    resolved: bool = False
    resolution: str | None = None


@dataclass(frozen=True)
class Order:
    order_id: str
    narrative_id: str
    quantity: Decimal
    entry_reference: Decimal
    stop_price: Decimal
    target_price: Decimal
    allocation: Decimal
    cost_allowance: Decimal
    filled_quantity: Decimal = ZERO
    status: str = "PENDING"
    pending_stop: Decimal | None = None
    flags: tuple[str, ...] = ()
    execution: ExecutionTerms | None = None
    direction: str = "buy"


@dataclass(frozen=True)
class Position:
    order_id: str
    quantity: Decimal
    entered_quantity: Decimal
    average_entry: Decimal
    stop_price: Decimal
    target_price: Decimal
    realized_gross: Decimal = ZERO
    fees: Decimal = ZERO
    protection_required: bool = False
    direction: str = "buy"

    @property
    def realized_net(self):
        return self.realized_gross - self.fees


class SimulationLedger:
    """One explicit linear instrument; no production Signal or transport exists.

    apply() is atomic and idempotent by full event identity. Input order resolves
    equal timestamps explicitly; the ledger never derives intrabar chronology.
    Reservations never recycle automatically, including after cancellation/exit.
    A daily-objective event disallows NEW orders, but a pre-existing order's
    racing fill is accounted for and flagged rather than silently erased.
    """
    VERSION = 1

    def __init__(self, contract: LinearContract, *, starting_cash):
        if not isinstance(contract, LinearContract):
            raise ValueError("An explicit contract is required")
        self._contract = contract
        self._starting_cash = number(starting_cash, nonnegative=True)
        self._cash = self.starting_cash
        self._narratives: dict[str, Narrative] = {}
        self._orders: dict[str, Order] = {}
        self._positions: dict[str, Position] = {}
        self._events: dict[str, LedgerEvent] = {}
        self._last_at: datetime | None = None

    @property
    def contract(self):
        return self._contract

    @property
    def starting_cash(self):
        return self._starting_cash

    @property
    def cash(self):
        return self._cash

    @property
    def narratives(self):
        return dict(self._narratives)

    @property
    def orders(self):
        return dict(self._orders)

    @property
    def positions(self):
        return dict(self._positions)

    @property
    def events(self):
        return tuple(self._events.values())

    def submit_plan(self, plan: SimulationOrderPlan, *, event_id: str, at_utc: datetime) -> bool:
        """Account for an explicit complete simulation plan; never select one."""
        utc(at_utc)
        if not isinstance(plan, SimulationOrderPlan):
            raise ValueError("Expected a complete typed simulation plan")
        if plan.asset != self.contract.asset or plan.known_at > at_utc:
            raise ValueError("Wrong asset or future simulation plan")
        values = {key: getattr(plan, key) for key in (
            "narrative_id", "order_id", "quantity", "entry_reference", "stop_price",
            "target_price", "allocation", "cost_allowance")}
        values.update(asset=plan.asset, known_at=plan.known_at.isoformat())
        if plan.direction != "buy":
            values["direction"] = plan.direction
        if plan.execution is not None:
            values["execution"] = plan.execution.as_dict()
        return self.apply(LedgerEvent.create(event_id, at_utc, "submit_plan", source=plan.source, **values))

    def apply_batch(self, events: tuple[LedgerEvent, ...]) -> bool:
        """Atomic, idempotent handoff of explicit events, including budget+order.

        Frozen records can safely be shared by the trial reducer. No failed
        batch leaves an orphan budget, allocation, fill or journal entry.
        """
        events = tuple(events)
        trial = SimulationLedger(self.contract, starting_cash=self.starting_cash)
        trial._cash, trial._last_at = self._cash, self._last_at
        trial._narratives, trial._orders = dict(self._narratives), dict(self._orders)
        trial._positions, trial._events = dict(self._positions), dict(self._events)
        changed = False
        for event in events:
            changed = trial.apply(event) or changed
        self._cash, self._last_at = trial._cash, trial._last_at
        self._narratives, self._orders = trial._narratives, trial._orders
        self._positions, self._events = trial._positions, trial._events
        return changed

    @staticmethod
    def _fields(payload, names):
        if set(payload) != set(names.split()):
            raise ValueError("Missing or unexpected event fields")

    def apply(self, event: LedgerEvent) -> bool:
        if not isinstance(event, LedgerEvent):
            raise ValueError("Expected a typed simulation event")
        old_event = self._events.get(event.event_id)
        if old_event is not None:
            if old_event != event:
                raise ValueError("Conflicting event identity")
            return False
        if self._last_at is not None and event.at_utc < self._last_at:
            raise ValueError("Out-of-order event; timestamps must be nondecreasing")
        # Frozen records plus copy-on-write maps keep failed events atomic.
        narratives, orders, positions = dict(self._narratives), dict(self._orders), dict(self._positions)
        cash = self._cash
        p = json.loads(event.payload_json)
        kind = event.kind
        c = self.contract

        if kind == "budget":
            self._fields(p, "narrative_id total")
            key = identity(p["narrative_id"])
            if key in narratives:
                raise ValueError("Narrative budget cannot be replaced or replenished")
            narratives[key] = Narrative(RiskBudget(p["total"]))

        elif kind in {"submit", "submit_plan"}:
            fields = "narrative_id order_id quantity entry_reference stop_price target_price allocation cost_allowance"
            has_execution = kind == "submit_plan" and "execution" in p
            has_direction = "direction" in p
            extra = (" execution" if has_execution else "") + (" direction" if has_direction else "")
            self._fields(p, fields + (" asset known_at" if kind == "submit_plan" else "") + extra)
            execution = None
            direction = p.get("direction", "buy")
            if direction not in {"buy", "sell"}:
                raise ValueError("Order direction must be buy or sell")
            if kind == "submit_plan":
                known_at = utc(datetime.fromisoformat(p["known_at"]))
                if p["asset"] != c.asset or known_at > event.at_utc:
                    raise ValueError("Wrong asset or future simulation plan")
                if has_execution:
                    execution = ExecutionTerms.from_dict(p["execution"])
                    if execution.original_p != number(p["entry_reference"]):
                        raise ValueError("Original P/execution reference differs from entry reference")
                    if execution.expires_at is not None and execution.expires_at <= event.at_utc:
                        raise ValueError("Cannot submit an expired simulation plan")
            key, order_id = identity(p["narrative_id"]), identity(p["order_id"])
            narrative = narratives[key]
            if narrative.locked or narrative.resolved:
                raise ValueError("Narrative is locked")
            if any(n.locked and not n.resolved for n in narratives.values()):
                raise ValueError("Asset is locked by an unresolved narrative")
            if order_id in orders:
                raise ValueError("Order identity already exists")
            quantity = c.quantity(p["quantity"], order=True)
            entry, stop, target = (c.price(p[name]) for name in ("entry_reference", "stop_price", "target_price"))
            valid_geometry = (stop < entry < target if direction == "buy"
                              else target < entry < stop)
            if not valid_geometry:
                raise ValueError(f"Explicit {direction} stop/entry/target geometry is invalid")
            allocation = number(p["allocation"], positive=True)
            costs = number(p["cost_allowance"], nonnegative=True)
            risk_distance = entry - stop if direction == "buy" else stop - entry
            if quantity * risk_distance * c.cash_per_price_unit + costs > allocation:
                raise ValueError("Estimated cost-inclusive loss exceeds allocation")
            narratives[key] = replace(narrative, budget=narrative.budget.reserve(allocation))
            orders[order_id] = Order(
                order_id, key, quantity, entry, stop, target, allocation, costs,
                execution=execution, direction=direction)

        elif kind in {"cancel_requested", "cancelled"}:
            self._fields(p, "order_id")
            order = orders[p["order_id"]]
            if order.status not in {"PENDING", "PARTIALLY_FILLED", "CANCEL_REQUESTED"}:
                raise ValueError("Order has no cancellable remainder")
            # No reservation release: cancelled does not establish reuse authority.
            orders[order.order_id] = replace(order, status="CANCEL_REQUESTED" if kind == "cancel_requested" else "CANCELLED")

        elif kind == "entry_fill":
            self._fields(p, "order_id quantity price fee")
            order = orders[p["order_id"]]
            if order.status not in {"PENDING", "PARTIALLY_FILLED", "CANCEL_REQUESTED"}:
                raise ValueError("Order has no fillable remainder")
            quantity, price, fee = c.quantity(p["quantity"]), c.price(p["price"]), number(p["fee"], nonnegative=True)
            filled = order.filled_quantity + quantity
            if filled > order.quantity:
                raise ValueError("Fill exceeds requested quantity")
            previous = positions.get(order.order_id)
            held = previous.quantity if previous else ZERO
            average = ((previous.average_entry * held if previous else ZERO) + price * quantity) / (held + quantity)
            if previous:
                position = replace(previous, quantity=held + quantity,
                                   entered_quantity=previous.entered_quantity + quantity,
                                   average_entry=average, fees=previous.fees + fee)
            else:
                position = Position(
                    order.order_id, quantity, quantity, price, order.stop_price,
                    order.target_price, fees=fee, direction=order.direction)
            flags = set(order.flags)
            if previous and previous.entered_quantity > previous.quantity:
                flags.add("entry_fill_after_reduction")
                position = replace(position, protection_required=True)
            narrative = narratives[order.narrative_id]
            if narrative.locked or narrative.resolved:
                flags.add("fill_after_narrative_lock")
            if (order.execution is not None and order.execution.expires_at is not None
                    and event.at_utc >= order.execution.expires_at):
                # A supplied fill is a fact; expiry does not fabricate venue
                # cancellation. Flag it for explicit D10 reconciliation.
                flags.add("fill_after_declared_expiry")
            # Actual adverse fills are facts, not rejected/rewritten to fit budget.
            adverse_distance = (
                position.average_entry - position.stop_price
                if position.direction == "buy"
                else position.stop_price - position.average_entry
            )
            estimated = max(ZERO, adverse_distance) * position.quantity * c.cash_per_price_unit + position.fees
            if estimated > order.allocation:
                flags.add("actual_exposure_exceeds_allocation")
            status = "FILLED" if filled == order.quantity else (
                "CANCEL_REQUESTED" if order.status == "CANCEL_REQUESTED" else "PARTIALLY_FILLED")
            orders[order.order_id] = replace(order, filled_quantity=filled, status=status, flags=tuple(sorted(flags)))
            positions[order.order_id] = position
            cash -= fee

        elif kind == "exit_fill":
            self._fields(p, "order_id quantity price fee reason")
            identity(p["reason"])  # A caller's asserted reason, not a trigger detector.
            order = orders[p["order_id"]]
            position = positions[order.order_id]
            quantity, price, fee = c.quantity(p["quantity"]), c.price(p["price"]), number(p["fee"], nonnegative=True)
            if quantity > position.quantity:
                raise ValueError("Exit exceeds held quantity")
            remaining = position.quantity - quantity
            move = (price - position.average_entry if position.direction == "buy"
                    else position.average_entry - price)
            gross = move * quantity * c.cash_per_price_unit
            position = replace(position, quantity=remaining,
                realized_gross=position.realized_gross + gross, fees=position.fees + fee,
                protection_required=remaining > 0)
            positions[order.order_id] = position
            flags = set(order.flags)
            if -position.realized_net > order.allocation:
                flags.add("realized_loss_exceeds_allocation")
            if 0 < remaining < c.quantity_min:
                flags.add("residual_below_minimum")
            orders[order.order_id] = replace(order, flags=tuple(sorted(flags)),
                pending_stop=None if remaining == 0 else order.pending_stop)
            cash += gross - fee
            # A flat position does not clear or resolve its original narrative.

        elif kind == "protect_rejected":
            self._fields(p, "order_id reference")
            identity(p["reference"])
            order = orders[p["order_id"]]
            if order.pending_stop is None:
                raise ValueError("No pending protection request")
            orders[order.order_id] = replace(order, pending_stop=None)
            # Existing stop and protection_required are unchanged. No fallback
            # price or automatic retry is inferred from a rejected amendment.

        elif kind in {"protect_requested", "protect_applied"}:
            self._fields(p, "order_id stop_price reference")
            identity(p["reference"])  # Explicit D13 output/provenance; no swing inferred.
            order = orders[p["order_id"]]
            position = positions[order.order_id]
            stop = c.price(p["stop_price"])
            valid_protection = (
                stop >= position.average_entry and stop >= position.stop_price
                if position.direction == "buy"
                else stop <= position.average_entry and stop <= position.stop_price
            )
            if position.quantity <= 0 or not valid_protection:
                raise ValueError(
                    f"Protection must cover an open {position.direction} at entry or beyond without widening")
            if kind == "protect_requested":
                if order.pending_stop is not None:
                    raise ValueError("Protection request is already pending")
                orders[order.order_id] = replace(order, pending_stop=stop)
            else:
                if order.pending_stop != stop:
                    raise ValueError("Effective protection must match the pending request")
                positions[order.order_id] = replace(position, stop_price=stop, protection_required=False)
                orders[order.order_id] = replace(order, pending_stop=None)
            # Nominal entry floor is not a cost-aware break-even guarantee.

        elif kind in {"daily_objective", "resolve"}:
            self._fields(p, "narrative_id reference" if kind == "daily_objective" else "narrative_id reference reason")
            identity(p["reference"])
            key = p["narrative_id"]
            narrative = narratives[key]
            if kind == "resolve":
                if p["reason"] not in {"destination_reached", "origin_breached"}:
                    raise ValueError("Unknown asserted narrative resolution")
                if narrative.resolved:
                    raise ValueError("Narrative is already resolved")
                narratives[key] = replace(narrative, locked=True, resolved=True, resolution=p["reason"])
            else:
                narratives[key] = replace(narrative, locked=True)
            # Locking does not pretend pending orders are effectively cancelled.
        else:
            raise ValueError("Unknown simulation event kind")

        self._narratives, self._orders, self._positions = narratives, orders, positions
        self._cash = cash
        self._events[event.event_id] = event
        self._last_at = event.at_utc
        return True

    def snapshot(self) -> dict:
        """Portable event journal, never a production database write."""
        return dict(version=self.VERSION, mode="simulation_only", contract=self.contract.as_dict(),
                    starting_cash=str(self.starting_cash), events=[e.as_dict() for e in self.events])

    @classmethod
    def restore(cls, snapshot: dict) -> SimulationLedger:
        if set(snapshot) != {"version", "mode", "contract", "starting_cash", "events"}:
            raise ValueError("Invalid ledger snapshot fields")
        if snapshot["version"] != cls.VERSION or snapshot["mode"] != "simulation_only":
            raise ValueError("Unsupported ledger snapshot")
        ledger = cls(LinearContract(**snapshot["contract"]), starting_cash=snapshot["starting_cash"])
        for row in snapshot["events"]:
            if set(row) != {"event_id", "at_utc", "kind", "source", "payload"}:
                raise ValueError("Invalid journal event")
            event = LedgerEvent.create(row["event_id"], datetime.fromisoformat(row["at_utc"]),
                                       row["kind"], source=row["source"], **row["payload"])
            if not ledger.apply(event):
                raise ValueError("Duplicate event in persisted journal")
        return ledger

    def diagnostics(self, quote: Quote | None = None) -> dict:
        if quote is not None:
            if quote.asset != self.contract.asset or (self._last_at and quote.at_utc < self._last_at):
                raise ValueError("Wrong asset or stale mark quote")
        unrealized = None if quote is None else sum(
            (((quote.bid - p.average_entry) if p.direction == "buy"
              else (p.average_entry - quote.ask))
             * p.quantity * self.contract.cash_per_price_unit
             for p in self._positions.values()), ZERO)
        def record(value):
            return {name: (str(item) if isinstance(item, Decimal) else
                           item.as_dict() if isinstance(item, ExecutionTerms) else item)
                    for name in value.__dataclass_fields__ for item in [getattr(value, name)]}
        return dict(mode="simulation_only", executable=False, asset=self.contract.asset,
            currency=self.contract.currency, cash=str(self.cash),
            unrealized_gross=None if unrealized is None else str(unrealized),
            marked_equity_before_future_exit_costs=None if unrealized is None else str(self.cash + unrealized),
            events=len(self._events), orders=[record(o) for o in self._orders.values()],
            positions=[record(p) for p in self._positions.values()],
            narratives={key: dict(total=str(n.budget.total), allocated=str(n.budget.allocated),
                locked=n.locked, resolved=n.resolved, resolution=n.resolution)
                for key, n in self._narratives.items()})
