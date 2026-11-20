"""Dated linear-CFD valuation, explicit FX, funding cashflows and venue constraints.

The protected simulation ledger remains the quantity/order reducer. Dated
contract/FX/venue facts are selected per event; realised cash under an older
contract is never revalued later. No broker terms, FX rates, rollover dates or
costs are inferred from a symbol name or current settings.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import json

from trading.model2_stage3 import SimulationLedger
from trading.model2_stage3.contracts import identity, number, utc
from trading.model2_stage3.ledger import LedgerEvent
from .contract_schedule import DatedFXRate
from .historical_streams import PlanningTimeline


@dataclass(frozen=True)
class VenueConstraints:
    effective_from_utc: datetime
    effective_to_utc: datetime
    asset: str
    minimum_stop_distance_ticks: Decimal
    minimum_exit_quantity: Decimal
    source: str
    verification_status: str

    def __post_init__(self):
        utc(self.effective_from_utc); utc(self.effective_to_utc)
        if self.effective_to_utc <= self.effective_from_utc:
            raise ValueError("Empty venue interval")
        identity(self.asset); identity(self.source)
        if self.verification_status not in {"VERIFIED", "SCENARIO"}:
            raise ValueError("Unverified venue constraints")
        for key in ("minimum_stop_distance_ticks", "minimum_exit_quantity"):
            object.__setattr__(self, key, number(getattr(self, key), nonnegative=True))
        if self.minimum_stop_distance_ticks % 1:
            raise ValueError("Venue distance must be integral ticks")


@dataclass(frozen=True)
class FundingEvent:
    event_id: str
    at_utc: datetime
    cash_per_quantity: Decimal  # signed: negative charge, positive rebate
    currency: str
    quote_order: str  # BEFORE_QUOTES or AFTER_QUOTES
    source: str

    def __post_init__(self):
        for text in (self.event_id, self.currency, self.source): identity(text)
        utc(self.at_utc)
        object.__setattr__(self, "cash_per_quantity", number(self.cash_per_quantity))
        if self.quote_order not in {"BEFORE_QUOTES", "AFTER_QUOTES"}:
            raise ValueError("Funding/quote ordering must be declared")


@dataclass(frozen=True)
class RacePolicy:
    cancel_ack_order: str  # ACK_BEFORE_FILL | FILL_BEFORE_ACK
    partial_amend_delay_ms: int
    allow_expiry_racing_fill: bool
    source: str

    def __post_init__(self):
        identity(self.source)
        if self.cancel_ack_order not in {"ACK_BEFORE_FILL", "FILL_BEFORE_ACK"}:
            raise ValueError("Explicit cancellation-race ordering required")
        if type(self.partial_amend_delay_ms) is not int or self.partial_amend_delay_ms < 0:
            raise ValueError("Explicit amendment latency required")
        if type(self.allow_expiry_racing_fill) is not bool:
            raise ValueError("Explicit expiry-race policy required")


@dataclass(frozen=True)
class FinancialTimeline:
    planning: PlanningTimeline
    fx: tuple[DatedFXRate, ...]
    venue: tuple[VenueConstraints, ...]
    funding: tuple[FundingEvent, ...]
    race_policy: RacePolicy | None = None

    def __post_init__(self):
        if not isinstance(self.planning, PlanningTimeline):
            raise ValueError("Planning timeline required")
        for name, kind in (("fx", DatedFXRate), ("venue", VenueConstraints),
                           ("funding", FundingEvent)):
            values = tuple(getattr(self, name))
            if any(not isinstance(v, kind) for v in values):
                raise ValueError("Typed " + name + " required")
            object.__setattr__(self, name, values)
        if not self.venue:
            raise ValueError("Dated venue constraints required")
        if not self.fx and any(
                v.contract.profit_currency != v.contract.account_currency
                for v in self.planning.entries):
            raise ValueError("Cross-currency planning needs dated FX rates")
        previous: dict = {}
        for value in sorted(self.fx, key=lambda v: v.effective_from_utc):
            key = (value.base_currency, value.quote_currency)
            if key in previous and value.effective_from_utc < previous[key]:
                raise ValueError("Overlapping dated FX facts")
            previous[key] = value.effective_to_utc
        previous = {}
        for value in sorted(self.venue, key=lambda v: v.effective_from_utc):
            if value.asset in previous and value.effective_from_utc < previous[value.asset]:
                raise ValueError("Overlapping dated venue facts")
            previous[value.asset] = value.effective_to_utc
        if len({v.event_id for v in self.funding}) != len(self.funding):
            raise ValueError("Duplicate funding event")
        if self.race_policy is not None and not isinstance(self.race_policy, RacePolicy):
            raise ValueError("Typed race policy required")

    def rate(self, currency: str, account: str, at: datetime) -> Decimal:
        if currency == account:
            return Decimal("1")
        values = [v for v in self.fx
                  if v.base_currency == currency and v.quote_currency == account and v.effective_at(at)]
        if len(values) != 1 or not values[0].usable:
            raise ValueError("Missing or ambiguous verified FX rate")
        return values[0].rate

    def at(self, at: datetime):
        utc(at)
        record = self.planning.at(at)
        c = record.contract
        rate = self.rate(c.profit_currency, c.account_currency, at)
        if c.profit_currency != c.account_currency:
            if c.profit_to_account_fx != rate:
                raise ValueError("Dated contract/FX conflict")
        if c.contract_size is not None and c.cash_per_price_unit != c.contract_size * rate:
            raise ValueError("Dated multiplier/valuation conflict")
        venues = [v for v in self.venue
                  if v.asset == c.asset and v.effective_from_utc <= at < v.effective_to_utc]
        if len(venues) != 1:
            raise ValueError("Missing or ambiguous dated venue constraints")
        return record, venues[0]


class _DatedCore(SimulationLedger):
    """Ledger whose active contract tracks the dated valuation in force."""
    @property
    def contract(self):
        return getattr(self, "active_contract", super().contract)


class FinancialLedger:
    """Dated public ledger-compatible reducer with a signed funding side journal."""
    def __init__(self, finance: FinancialTimeline, *, starting_cash, at_utc):
        self.finance = finance
        record, _venue = finance.at(at_utc)
        self.at_utc = at_utc
        self.core = _DatedCore(record.contract.to_linear_contract(), starting_cash=starting_cash)
        self.journal: dict = {}
        self.funding_by_order: dict = {}
        self.cashflows: list = []

    def set_time(self, at: datetime):
        if at < self.at_utc:
            raise ValueError("Financial time regresses")
        self.core.active_contract = self.finance.at(at)[0].contract.to_linear_contract()
        self.at_utc = at

    @property
    def contract(self):
        return self.core.contract

    @property
    def starting_cash(self):
        return self.core.starting_cash

    @property
    def cash(self) -> Decimal:
        return self.core.cash + sum(self.funding_by_order.values(), Decimal("0"))

    @property
    def orders(self):
        return self.core.orders

    @property
    def narratives(self):
        return self.core.narratives

    @property
    def positions(self):
        return self.core.positions

    @property
    def events(self):
        return tuple(self.journal.values())

    def net_realized(self, order_id: str) -> Decimal:
        pos = self.positions.get(order_id)
        base = pos.realized_net if pos is not None else Decimal("0")
        return base + self.funding_by_order.get(order_id, Decimal("0"))

    def apply(self, event):
        prior = self.journal.get(event.event_id)
        if prior is not None:
            if prior != event:
                raise ValueError("Conflicting financial journal identity")
            return False
        if self.events and event.at_utc < self.events[-1].at_utc:
            raise ValueError("Financial journal regresses")
        self.set_time(event.at_utc)
        before = self.cash
        payload = json.loads(event.payload_json)
        if event.kind == "funding_cashflow":
            if set(payload) != {"order_id", "cash", "funding_event_id"}:
                raise ValueError("Invalid funding fields")
            position = self.positions.get(payload["order_id"])
            if position is None or position.quantity <= 0:
                raise ValueError("Funding requires an open position")
            funding = [v for v in self.finance.funding
                       if v.event_id == payload["funding_event_id"] and v.at_utc == event.at_utc]
            if len(funding) != 1:
                raise ValueError("Funding event not bound to dated schedule")
            expected = position.quantity * funding[0].cash_per_quantity * self.finance.rate(
                funding[0].currency, self.contract.currency, event.at_utc)
            if number(payload["cash"]) != expected:
                raise ValueError("Funding amount does not match open quantity/schedule/FX")
            self.funding_by_order[payload["order_id"]] = (
                self.funding_by_order.get(payload["order_id"], Decimal("0")) + expected)
        else:
            self.core.apply(event)
        self.journal[event.event_id] = event
        if self.cash != before:
            self.cashflows.append(dict(
                at_utc=event.at_utc.isoformat(), event_id=event.event_id,
                order_id=payload.get("order_id"), cash=str(self.cash), delta=str(self.cash - before)))
        return True

    def apply_batch(self, events) -> bool:
        trial = deepcopy(self)
        changed = False
        for event in events:
            changed = trial.apply(event) or changed
        self.__dict__.update(trial.__dict__)
        return changed

    def fund(self, funding: FundingEvent):
        self.set_time(funding.at_utc)
        for order_id, position in self.positions.items():
            if position.quantity > 0:
                cash = position.quantity * funding.cash_per_quantity * self.finance.rate(
                    funding.currency, self.contract.currency, funding.at_utc)
                self.apply(LedgerEvent.create(
                    "funding:" + funding.event_id + ":" + order_id, funding.at_utc,
                    "funding_cashflow", source=funding.source, order_id=order_id,
                    cash=str(cash), funding_event_id=funding.event_id))

    def diagnostics(self, quote=None) -> dict:
        from .historical_inputs import wire
        value = self.core.diagnostics(quote)
        funding = sum(self.funding_by_order.values(), Decimal("0"))
        value["cash"] = str(self.cash)
        value["funding_cash"] = str(funding)
        if quote is not None:
            equity = Decimal(value["unrealized_gross"])
            value["marked_equity_before_future_exit_costs"] = str(self.cash + equity)
            costs = self.finance.at(quote.at_utc)[0].costs
            allowance = sum(
                (costs.fixed_fee_per_fill + p.quantity * costs.commission_per_quantity_per_side
                 + costs.adverse_slippage_price * self.contract.cash_per_price_unit * p.quantity
                 for p in self.positions.values() if p.quantity > 0),
                Decimal("0"))
            value["marked_net_liquidation_cash"] = str(self.cash + equity - allowance)
        return value

    def snapshot(self) -> dict:
        from .historical_inputs import wire
        return dict(
            version="er01-dated-ledger-v1", mode="simulation_only",
            finance=wire(self.finance), starting_cash=str(self.starting_cash),
            at_utc=wire(self.at_utc),
            events=[v.as_dict() for v in self.events])

    @classmethod
    def restore(cls, value: dict):
        from .data import parse_utc
        from .historical_inputs import _record
        if (set(value) != {"version", "mode", "finance", "starting_cash", "at_utc", "events"}
                or value["version"] != "er01-dated-ledger-v1"
                or value["mode"] != "simulation_only"):
            raise ValueError("Invalid dated ledger snapshot")
        finance = _record(FinancialTimeline, value["finance"])
        start = min(v.start for v in finance.planning.entries)
        ledger = cls(finance, starting_cash=value["starting_cash"], at_utc=start)
        for row in value["events"]:
            ledger.apply(LedgerEvent.create(
                row["event_id"], datetime.fromisoformat(row["at_utc"]), row["kind"],
                source=row["source"], **row["payload"]))
        ledger.set_time(parse_utc(value["at_utc"], "utc_iso"))
        return ledger


def restore_ledger(value):
    if isinstance(value, dict) and value.get("version") == "er01-dated-ledger-v1":
        return FinancialLedger.restore(value)
    return SimulationLedger.restore(value)
