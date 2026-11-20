"""Held ER01 drafts and explicit simulation management handoffs.

No missing rule is selected here. Candidate drafts retain every execution hold;
fixture/caller-supplied plans and fills exercise accounting independently. A
quote contact, plan, request, fill and effective amendment are distinct objects.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from .contracts import (
    ExecutionTerms, LinearContract, PolicyPorts, Quote, SimulationOrderPlan,
    identity, number, size_long, utc,
)
from .er01 import CandidateAssessment, ER01Candidate, ER01Evaluator
from .ledger import LedgerEvent, SimulationLedger


@dataclass(frozen=True)
class InitialStopTerms:
    """Supplied relevant low, freeze identity and allowance IN TICKS.

    This does not choose the purging low/freeze event. The allowance must be
    positive, integral ticks; no pip conversion or implicit rounding is used.
    """
    structural_low: Decimal
    allowance_ticks: Decimal
    known_at: datetime
    anchor_reference: str
    freeze_reference: str
    source: str

    def __post_init__(self):
        utc(self.known_at)
        for value in (self.anchor_reference, self.freeze_reference, self.source):
            identity(value)
        object.__setattr__(self, "structural_low", number(self.structural_low, positive=True))
        ticks = number(self.allowance_ticks, positive=True)
        if ticks != ticks.to_integral_value():
            raise ValueError("Supply integral allowance ticks; no rounding policy is inferred")
        object.__setattr__(self, "allowance_ticks", ticks)


@dataclass(frozen=True)
class SizingTerms:
    allocation: Decimal
    fixed_cost: Decimal
    cost_per_quantity: Decimal
    known_at: datetime
    source: str

    def __post_init__(self):
        utc(self.known_at)
        identity(self.source)
        object.__setattr__(self, "allocation", number(self.allocation, positive=True))
        for name in ("fixed_cost", "cost_per_quantity"):
            object.__setattr__(self, name, number(getattr(self, name), nonnegative=True))


@dataclass(frozen=True)
class EntryPlanInputs:
    """Explicit primitives, not an operator approval/profile or a fill policy.

    known_at covers supplied execution and target selection/lifetime semantics.
    None components remain incomplete. An explicit expires_at=None in supplied
    ExecutionTerms asserts a lifetime contract; omission never implies GTC.
    """
    known_at: datetime
    source: str
    stop: InitialStopTerms | None = None
    sizing: SizingTerms | None = None
    execution: ExecutionTerms | None = None

    def __post_init__(self):
        utc(self.known_at)
        identity(self.source)
        for value, expected in ((self.stop, InitialStopTerms), (self.sizing, SizingTerms),
                                (self.execution, ExecutionTerms)):
            if value is not None and not isinstance(value, expected):
                raise ValueError("Expected typed planning inputs")
        if any(value is not None and value.known_at > self.known_at
               for value in (self.stop, self.sizing)):
            raise ValueError("Planning inputs precede a supplied primitive's availability")


@dataclass(frozen=True)
class OrderPlanResult:
    """A complete arithmetic draft may coexist with unresolved route blockers.

    draft_complete is NOT eligibility. Held drafts contain no submission events.
    """
    assessment: CandidateAssessment
    plan: SimulationOrderPlan | None
    submit_events: tuple[LedgerEvent, ...]
    blockers: tuple[str, ...]

    @property
    def blocked(self):
        return bool(self.blockers) or self.plan is None or not self.assessment.executable

    @property
    def draft_complete(self):
        return self.plan is not None

    def as_dict(self):
        return dict(mode="held_ER01_draft", executable=False, blocked=self.blocked,
                    draft_complete=self.draft_complete, assessment=self.assessment.as_dict(),
                    plan=None if self.plan is None else self.plan.as_dict(),
                    blockers=list(self.blockers), submit_events=[e.as_dict() for e in self.submit_events])


@dataclass(frozen=True)
class PartialExitPlan:
    order_id: str
    quantity: Decimal
    reason_ref: str
    fraction_basis: str  # explicit caller label; no denominator/fraction selected
    asset: str
    known_at: datetime
    source: str

    def __post_init__(self):
        for value in (self.order_id, self.reason_ref, self.asset, self.source):
            identity(value)
        utc(self.known_at)
        if self.fraction_basis not in {"initial", "remaining"}:
            raise ValueError("fraction_basis must be initial or remaining")
        object.__setattr__(self, "quantity", number(self.quantity, positive=True))

    def as_dict(self):
        return _record(self)


@dataclass(frozen=True)
class FullExitPlan:
    order_id: str
    quantity: Decimal
    reason_ref: str
    asset: str
    known_at: datetime
    source: str

    def __post_init__(self):
        for value in (self.order_id, self.reason_ref, self.asset, self.source):
            identity(value)
        utc(self.known_at)
        object.__setattr__(self, "quantity", number(self.quantity, positive=True))

    def as_dict(self):
        return _record(self)


@dataclass(frozen=True)
class ProtectionPlan:
    order_id: str
    stop_price: Decimal
    reference: str
    asset: str
    known_at: datetime
    source: str

    def __post_init__(self):
        for value in (self.order_id, self.reference, self.asset, self.source):
            identity(value)
        utc(self.known_at)
        object.__setattr__(self, "stop_price", number(self.stop_price, positive=True))

    def as_dict(self):
        return _record(self)


def _record(value):
    return {name: (str(item) if isinstance(item, Decimal) else
                   item.isoformat() if isinstance(item, datetime) else item)
            for name in value.__dataclass_fields__ for item in [getattr(value, name)]}


@dataclass(frozen=True)
class ManagementPlanResult:
    """Explicit simulation output. Never detects a daily contact/swing/exit."""
    plan: PartialExitPlan | FullExitPlan | ProtectionPlan | None
    blockers: tuple[str, ...]

    @property
    def blocked(self):
        return self.plan is None or bool(self.blockers)

    def as_dict(self):
        return dict(mode="explicit_simulation_management", executable=False,
                    blocked=self.blocked, plan=None if self.plan is None else self.plan.as_dict(),
                    blockers=list(self.blockers))


class OrderPlanner:
    def __init__(self, contract: LinearContract, policies: PolicyPorts | None = None):
        if not isinstance(contract, LinearContract):
            raise ValueError("An explicit linear contract is required")
        self.contract = contract
        self.evaluator = ER01Evaluator(policies)

    def plan_entry(self, *, candidate: ER01Candidate | None, quote: Quote,
                   narrative_id: str, order_id: str, inputs: EntryPlanInputs | None = None):
        """Assemble available primitives even while confirmation policies block.

        Basic causal/candidate failures prevent drafts. Missing rule verdicts
        and production holds remain in the result even for a complete draft.
        No order, fill or budget is emitted and neither input state is mutated.
        """
        identity(narrative_id)
        identity(order_id)
        if quote.asset != self.contract.asset:
            raise ValueError("Quote belongs to another instrument contract")
        assessment = self.evaluator.evaluate(candidate, quote)
        blockers = list(assessment.blockers)
        input_failures = list(assessment.input_blockers)
        if inputs is not None and not isinstance(inputs, EntryPlanInputs):
            raise ValueError("Expected typed entry planning inputs")
        for field, decision in (("stop", "D09: anchor/freeze/allowance"),
                                ("sizing", "D18: allocation/cost/quantity"),
                                ("execution", "D10/D11: order/quote/lifetime/target")):
            if inputs is None or getattr(inputs, field) is None:
                input_failures.append(f"missing_input:{field}:{decision}")
        if inputs is not None and inputs.known_at > quote.at_utc:
            input_failures.append("future_planning_inputs")
        if input_failures:
            return OrderPlanResult(assessment, None, (), tuple(dict.fromkeys(blockers + input_failures)))

        entry = self.contract.price(candidate.purge_open)
        execution, supplied_stop, sizing = inputs.execution, inputs.stop, inputs.sizing
        if execution.original_p != entry:
            input_failures.append("original_P_rebased")
        if execution.expires_at is not None and execution.expires_at <= quote.at_utc:
            input_failures.append("expired_execution_terms")
        low = self.contract.price(supplied_stop.structural_low)
        stop = low - supplied_stop.allowance_ticks * self.contract.tick_size
        if not 0 < stop < low < entry:
            input_failures.append("stop_anchor_or_price_not_below_original_P")
        target = dict(candidate.destination_prices).get(execution.target_reference)
        if target is None:
            input_failures.append("target_reference_not_attached_with_price")
        elif self.contract.price(target) <= entry:
            input_failures.append("target_not_above_original_P")
        if input_failures:
            return OrderPlanResult(assessment, None, (), tuple(dict.fromkeys(blockers + input_failures)))

        estimate = size_long(self.contract, entry=entry, stop=stop, budget=sizing.allocation,
                             fixed_cost=sizing.fixed_cost, cost_per_quantity=sizing.cost_per_quantity)
        if estimate is None:
            return OrderPlanResult(assessment, None, (), tuple(blockers + ["size_below_minimum_or_over_budget"]))
        plan = SimulationOrderPlan(
            self.contract.asset, narrative_id, order_id, quote.at_utc, inputs.source,
            estimate.quantity, entry, stop, target, sizing.allocation,
            sizing.fixed_cost + estimate.quantity * sizing.cost_per_quantity, execution,
        )
        # The evaluator's unchanged execution hold is not bypassed by this draft.
        return OrderPlanResult(assessment, plan, (), tuple(blockers))

    def _position(self, ledger, order_id, at_utc):
        utc(at_utc)
        identity(order_id)
        if not isinstance(ledger, SimulationLedger) or ledger.contract != self.contract:
            raise ValueError("Management requires the matching simulation contract")
        if ledger.events and at_utc < ledger.events[-1].at_utc:
            return None, ("stale_management_time",)
        position = ledger.positions.get(order_id)
        if position is None or position.quantity <= 0:
            return None, ("no_open_position",)
        return position, ()

    def plan_partial_exit(self, *, ledger: SimulationLedger, order_id: str, at_utc: datetime,
                          source: str, quantity=None, fraction_basis=None, reason_ref=None):
        """Validate a supplied quantity and semantic contact/repeat decision.

        No rounding, partial percentage, second-touch/full-exit fallback or
        economic-meaningfulness threshold is inferred. Output is not a fill.
        """
        identity(source)
        position, blockers = self._position(ledger, order_id, at_utc)
        blockers = list(blockers)
        if quantity is None or fraction_basis is None or reason_ref is None:
            blockers.append("unresolved:partials:D12: contact/quantity/basis/repeat decision")
        if blockers:
            return ManagementPlanResult(None, tuple(blockers))
        quantity = self.contract.quantity(quantity)
        if quantity >= position.quantity:
            return ManagementPlanResult(None, ("partial_must_leave_open_quantity",))
        if quantity < self.contract.quantity_min or position.quantity - quantity < self.contract.quantity_min:
            return ManagementPlanResult(None, ("unresolved:partials:D12.c: impractical_partial_or_residual",))
        return ManagementPlanResult(PartialExitPlan(order_id, quantity, reason_ref, fraction_basis,
                                                   self.contract.asset, at_utc, source), ())

    def plan_full_exit(self, *, ledger: SimulationLedger, order_id: str, at_utc: datetime,
                       source: str, reason_ref=None):
        identity(source)
        position, blockers = self._position(ledger, order_id, at_utc)
        if reason_ref is None:
            blockers += ("unresolved:full_exit:D11/D12/D14/D15: supplied exit decision required",)
        if blockers:
            return ManagementPlanResult(None, blockers)
        if position.quantity < self.contract.quantity_min:
            return ManagementPlanResult(None, ("unresolved:full_exit:D12.c: below_minimum_exit_policy",))
        return ManagementPlanResult(FullExitPlan(order_id, position.quantity, reason_ref,
                                                self.contract.asset, at_utc, source), ())

    def plan_protection(self, *, ledger: SimulationLedger, order_id: str, at_utc: datetime,
                        source: str, stop_price=None, reference=None):
        """Nominal entry-or-beyond validation of a supplied D13 output only.

        Does not select a swing, range/EQ, cost-aware price or fallback. The old
        effective stop and outstanding protection requirement are untouched.
        """
        identity(source)
        position, blockers = self._position(ledger, order_id, at_utc)
        if stop_price is None or reference is None:
            blockers += ("unresolved:protection:D13: swing/range/cost/timing/fallback",)
        if blockers:
            return ManagementPlanResult(None, blockers)
        if ledger.orders[order_id].pending_stop is not None:
            return ManagementPlanResult(None, ("protection_request_already_pending",))
        stop = self.contract.price(stop_price)
        valid = (stop >= position.average_entry and stop >= position.stop_price
                 if position.direction == "buy"
                 else stop <= position.average_entry and stop <= position.stop_price)
        if not valid:
            reason = ("protection_below_entry_or_widens_stop"
                      if position.direction == "buy"
                      else "protection_above_entry_or_widens_stop")
            return ManagementPlanResult(None, (reason,))
        return ManagementPlanResult(ProtectionPlan(order_id, stop, reference,
                                                  self.contract.asset, at_utc, source), ())


def entry_events_from_plan(plan: SimulationOrderPlan, *, event_id: str,
                           at_utc: datetime, narrative_total=None) -> tuple[LedgerEvent, ...]:
    """Explicit fixture handoff; no candidate approval or automatic allocation.

    None narrative_total means submit against an ALREADY funded narrative.
    Supplied total creates one budget and must not be used to replenish it.
    Identity, availability, prices and allocation come only from the typed plan.
    The caller applies this tuple via ledger.apply_batch() for atomicity.
    """
    if not isinstance(plan, SimulationOrderPlan):
        raise ValueError("Expected a complete typed simulation plan")
    identity(event_id)
    utc(at_utc)
    if plan.known_at > at_utc:
        raise ValueError("Future simulation plan")
    if plan.execution is not None and plan.execution.expires_at is not None and plan.execution.expires_at <= at_utc:
        raise ValueError("Cannot submit an expired simulation plan")
    payload = {name: getattr(plan, name) for name in (
        "asset", "narrative_id", "order_id", "quantity", "entry_reference", "stop_price",
        "target_price", "allocation", "cost_allowance")}
    payload["known_at"] = plan.known_at.isoformat()
    if plan.direction != "buy":
        payload["direction"] = plan.direction
    if plan.execution is not None:
        payload["execution"] = plan.execution.as_dict()
    events = ()
    if narrative_total is not None:
        total = number(narrative_total, positive=True)
        if total < plan.allocation:
            raise ValueError("Narrative total is below the supplied allocation")
        events = (LedgerEvent.create(f"{event_id}:budget", at_utc, "budget", source=plan.source,
                                    narrative_id=plan.narrative_id, total=total),)
    return events + (LedgerEvent.create(f"{event_id}:submit", at_utc, "submit_plan",
                                       source=plan.source, **payload),)


def apply_entry_plan(ledger: SimulationLedger, result: OrderPlanResult) -> bool:
    """A held ER01 result can never allocate risk, even with a complete draft."""
    if not isinstance(result, OrderPlanResult):
        raise ValueError("Expected a typed ER01 result")
    if result.blocked or not result.submit_events:
        return False
    return ledger.apply_batch(result.submit_events)


def exit_fill_from_plan(plan: PartialExitPlan | FullExitPlan, *, event_id: str,
                        at_utc: datetime, quantity, price, fee, source: str) -> LedgerEvent:
    """Separate actual/synthetic fill assertion, not fill-on-contact simulation.

    A fill may be partial/adverse. Each supplied event is still revalidated by
    the ledger; no fee, price, latency or cumulative venue-fill policy is guessed.
    """
    if not isinstance(plan, (PartialExitPlan, FullExitPlan)):
        raise ValueError("Expected a typed exit plan")
    utc(at_utc)
    quantity = number(quantity, positive=True)
    if at_utc < plan.known_at or quantity > plan.quantity:
        raise ValueError("Fill predates or exceeds the supplied exit plan")
    return LedgerEvent.create(event_id, at_utc, "exit_fill", source=source,
                              order_id=plan.order_id, quantity=quantity,
                              price=number(price, positive=True), fee=number(fee, nonnegative=True),
                              reason=plan.reason_ref)


def protection_event_from_plan(plan: ProtectionPlan, *, event_id: str, at_utc: datetime,
                               outcome: str, source: str) -> LedgerEvent:
    """Explicit request/effective/rejected event; only an ack changes the stop."""
    if not isinstance(plan, ProtectionPlan):
        raise ValueError("Expected a typed protection plan")
    utc(at_utc)
    if at_utc < plan.known_at or outcome not in {"requested", "applied", "rejected"}:
        raise ValueError("Invalid protection event chronology/outcome")
    payload = dict(order_id=plan.order_id, reference=plan.reference)
    if outcome != "rejected":
        payload["stop_price"] = plan.stop_price
    return LedgerEvent.create(event_id, at_utc, f"protect_{outcome}", source=source, **payload)


__all__ = ["InitialStopTerms", "SizingTerms", "EntryPlanInputs", "OrderPlanResult",
           "PartialExitPlan", "FullExitPlan", "ProtectionPlan", "ManagementPlanResult",
           "OrderPlanner", "entry_events_from_plan", "apply_entry_plan",
           "exit_fill_from_plan", "protection_event_from_plan"]
