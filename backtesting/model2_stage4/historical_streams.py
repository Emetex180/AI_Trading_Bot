"""Causal offline input adapters. No source-time conversion or run authority."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Callable
from math import isfinite


def _observation_float(value):
    result = float(value)
    if not isfinite(result) or Decimal(str(result)) != value:
        raise ValueError("Observation input cannot be represented without numeric loss")
    return result

from trading.bars import make_candle
from trading.model2_stage3 import ER01Candidate, ER01PlannerFacts, LinearContract, Quote, SimulationLedger
from trading.model2_stage3.contracts import identity, number, utc
from trading.model2_stage3.er01_policy import ER01AnnotatedInputs, HistoricalNewsCalendar
from .contract_schedule import DatedContractFacts, DatedMarginFacts
from .data import BarRecord
from .execution import ExecutionCostModel


def causal_news(calendar: HistoricalNewsCalendar, at_utc: datetime) -> HistoricalNewsCalendar:
    """Latest revision *known now*, never a future final calendar revision."""
    utc(at_utc)
    latest, seen = {}, {}
    for event in sorted(calendar.events, key=lambda e: (e.identity, e.revision)):
        previous = seen.get(event.identity)
        if previous and event.known_at_utc < previous.known_at_utc:
            raise ValueError("News revision knowledge regresses")
        seen[event.identity] = event
        if event.known_at_utc <= at_utc:
            latest[event.identity] = event
    return replace(calendar, events=tuple(latest.values()))


@dataclass(frozen=True)
class AnnotationTimeline:
    entries: tuple[ER01AnnotatedInputs, ...]

    def __post_init__(self):
        values = tuple(self.entries)
        if not values or any(not isinstance(v, ER01AnnotatedInputs) for v in values):
            raise ValueError("Typed annotation snapshots required")
        times = [v.snapshot_at_utc for v in values]
        if any(a >= b for a, b in zip(times, times[1:])):
            raise ValueError("Annotation publication times must strictly increase")
        if len({v.asset for v in values}) != 1:
            raise ValueError("Annotation timeline must name one asset")
        revisions = {}
        for value in values:
            for event in value.news_calendar.events:
                key = (event.provider, event.provider_version, event.identity, event.revision)
                if key in revisions and revisions[key] != event:
                    raise ValueError("Conflicting news revision across snapshots")
                revisions[key] = event
        object.__setattr__(self, "entries", values)

    def news_at(self, at_utc: datetime) -> HistoricalNewsCalendar:
        utc(at_utc)
        known = [v for v in self.entries if v.snapshot_at_utc <= at_utc]
        if not known:
            raise ValueError("No causally available news snapshot")
        return causal_news(known[-1].news_calendar, at_utc)

    def at(self, at_utc: datetime) -> ER01AnnotatedInputs:
        utc(at_utc)
        known = [v for v in self.entries if v.snapshot_at_utc <= at_utc]
        if not known:
            raise ValueError("No causally available annotation snapshot")
        # Do not fall back to a superseded snapshot when the latest is stale.
        value = known[-1]
        return replace(value, snapshot_at_utc=at_utc,
                       news_calendar=causal_news(value.news_calendar, at_utc))


@dataclass(frozen=True)
class DatedPlanningRecord:
    contract: DatedContractFacts
    costs: ExecutionCostModel
    margin: DatedMarginFacts
    stop_allowance_ticks: Decimal
    loss_fixed_cost: Decimal
    loss_cost_per_quantity: Decimal
    margin_capacity: Decimal
    source: str

    def __post_init__(self):
        if not isinstance(self.contract, DatedContractFacts) or not isinstance(self.costs, ExecutionCostModel):
            raise ValueError("Dated contract and costs required")
        if not isinstance(self.margin, DatedMarginFacts):
            raise ValueError("Dated margin required")
        identity(self.source)
        for name in ("stop_allowance_ticks", "margin_capacity"):
            object.__setattr__(self, name, number(getattr(self, name), positive=True))
        for name in ("loss_fixed_cost", "loss_cost_per_quantity"):
            object.__setattr__(self, name, number(getattr(self, name), nonnegative=True))
        if self.stop_allowance_ticks % 1:
            raise ValueError("Stop allowance must be integral ticks")
        if (self.costs.asset != self.contract.asset or self.margin.asset != self.contract.asset
                or self.costs.account_currency != self.contract.account_currency
                or self.margin.account_currency != self.contract.account_currency):
            raise ValueError("Planning fact instrument/currency mismatch")
        if self.end <= self.start:
            raise ValueError("Dated planning records have no common effective interval")

    @property
    def start(self):
        return max(v.effective_from_utc for v in (self.contract, self.costs, self.margin))

    @property
    def end(self):
        return min(v.effective_to_utc for v in (self.contract, self.costs, self.margin))

    def assert_usable(self, at_utc: datetime):
        utc(at_utc)
        if not self.start <= at_utc < self.end:
            raise ValueError("Dated planning facts not effective")
        if not all(v.usable for v in (self.contract, self.costs, self.margin)):
            raise ValueError("Provisional or contradictory dated planning facts")
        # recorded_at documents evidence capture, not availability of a causal
        # strategy annotation. Do not backdate it to admit historical facts.


@dataclass(frozen=True)
class PlanningTimeline:
    entries: tuple[DatedPlanningRecord, ...]

    def __post_init__(self):
        values = tuple(self.entries)
        if not values or any(not isinstance(v, DatedPlanningRecord) for v in values):
            raise ValueError("Typed dated planning records required")
        if any(a.end > b.start for a, b in zip(values, values[1:])):
            raise ValueError("Dated planning records overlap or regress")
        object.__setattr__(self, "entries", values)

    def at(self, at_utc: datetime) -> DatedPlanningRecord:
        utc(at_utc)
        matches = [v for v in self.entries if v.start <= at_utc < v.end]
        if len(matches) != 1:
            raise ValueError("Missing or ambiguous dated planning facts")
        matches[0].assert_usable(at_utc)
        return matches[0]

    def facts(self, ledger: SimulationLedger, quote: Quote) -> ER01PlannerFacts:
        record = self.at(quote.at_utc)
        linear = record.contract.to_linear_contract()
        # A changing valuation/grid requires a ledger valuation adapter. Refuse
        # it here rather than valuing all past fills with the newest contract.
        if linear != ledger.contract:
            raise ValueError("Changing contract requires historical valuation adapter")
        equity = Decimal(ledger.diagnostics(quote)["marked_equity_before_future_exit_costs"])
        held = sum((p.quantity for p in ledger.positions.values()), Decimal("0"))
        pending = sum((o.quantity - o.filled_quantity for o in ledger.orders.values()
                       if o.status in {"PENDING", "PARTIALLY_FILLED", "CANCEL_REQUESTED"}), Decimal("0"))
        available = record.margin_capacity - (held + pending) * record.margin.margin_per_quantity
        if equity <= 0 or available <= 0:
            raise ValueError("Nonpositive equity or available scenario margin")
        return ER01PlannerFacts(quote.at_utc, equity, record.stop_allowance_ticks,
                                record.loss_fixed_cost, record.loss_cost_per_quantity,
                                record.margin.margin_per_quantity, available, record.source)


class PublicObservationAdapter:
    """Fresh supplied Stage 2 port; uses feed/observations, never private setup state."""
    def __init__(self, factory: Callable, asset: str):
        identity(asset)
        self.source = factory()
        if not callable(getattr(self.source, "feed", None)) or not callable(getattr(self.source, "observations", None)):
            raise ValueError("Public Stage 2 feed/observations port required")
        self.asset = asset
        self.last_open = None
        self.history = []
        self._context_wire = None
        self._release = None

    def on_bar(self, bar: BarRecord) -> ER01Candidate | None:
        if not isinstance(bar, BarRecord) or bar.available_at_utc != bar.open_time_utc + timedelta(minutes=1):
            raise ValueError("Exact completed M1 bar required")
        if self.last_open is not None and bar.open_time_utc <= self.last_open:
            raise ValueError("Observation bars must strictly increase")
        candle = make_candle(bar.open_time_utc, _observation_float(bar.open), _observation_float(bar.high),
                             _observation_float(bar.low), _observation_float(bar.close), _observation_float(bar.volume))
        if self.source.feed(candle):
            raise ValueError("Observation source unexpectedly emitted executable signals")
        candidate = ER01Candidate.from_stage2(self.asset, self.source.observations("buy"),
                                              as_of_utc=bar.available_at_utc)
        self.last_open = bar.open_time_utc
        from .historical_inputs import wire
        self.history.append({"kind": "bar", "value": wire(bar)})
        return candidate

    def on_quote(self, quote: Quote) -> ER01Candidate | None:
        feed = getattr(self.source, "feed_quote", None)
        if not callable(feed):
            raise ValueError("Public Stage 2 quote observation port required")
        if feed(t_utc=quote.at_utc, bid=_observation_float(quote.bid), ask=_observation_float(quote.ask)):
            raise ValueError("Observation source unexpectedly emitted executable signals")
        from .historical_inputs import wire
        self.history.append({"kind": "quote", "value": wire(quote)})
        return ER01Candidate.from_stage2(self.asset, self.source.observations("buy"),
                                        as_of_utc=quote.at_utc)

    def update_context(self, context):
        from .historical_inputs import wire
        data = wire(context)
        if data != self._context_wire:
            self.source.set_context(context)
            self.history.append({"kind": "context", "value": data})
            self._context_wire = data

    def release_resolved(self, permitted):
        if hasattr(self.source, "release_permission") and permitted != self._release:
            self.source.release_permission = permitted
            self._release = permitted
            self.history.append({"kind": "release", "value": permitted})

    def feedback(self, direction, **event):
        from .historical_inputs import wire
        self.source.record_simulated_event(direction, **event)
        self.history.append({"kind": "feedback", "value": wire(dict(direction=direction, **event))})

    def reserve_risk(self, direction, *, total, amount):
        from .historical_inputs import wire
        self.source.reserve_simulated_risk(direction, total=total, amount=amount)
        self.history.append({"kind": "risk", "value": wire({
            "direction": direction, "total": total, "amount": amount})})

    def checkpoint(self):
        consumption = (self.source.consumption_state()
                       if callable(getattr(self.source, "consumption_state", None)) else None)
        return {"history": self.history, "consumption": consumption}

    def restore(self, state):
        from .historical_inputs import _record
        from trading.model2_policy import Model2Context
        from .data import parse_utc
        if self.history or set(state) != {"history", "consumption"}:
            raise ValueError("Observer restore requires a fresh complete journal")
        for row in state["history"]:
            kind, data = row["kind"], row["value"]
            if kind == "bar": self.on_bar(_record(BarRecord, data))
            elif kind == "quote": self.on_quote(_record(Quote, data))
            elif kind == "context": self.update_context(_record(Model2Context, data))
            elif kind == "release": self.release_resolved(data)
            elif kind == "feedback":
                event = dict(data); event["at_utc"] = parse_utc(event["at_utc"], "utc_iso")
                direction = event.pop("direction"); self.feedback(direction, **event)
            elif kind == "risk":
                event = dict(data); direction = event.pop("direction")
                self.reserve_risk(direction, **event)
            else: raise ValueError("Invalid observer journal event")
        if state["consumption"] is not None and self.checkpoint() != state:
            raise ValueError("Observer journal/state does not reconcile")
