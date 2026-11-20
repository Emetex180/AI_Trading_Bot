"""ER01 position-management lifecycle for the approved restricted profile.

This module encodes only the approved management rules:

- Partial quantity is 50% of aggregate initial filled quantity.
- Partial trigger is the first strict bid penetration of the frozen
  daily-zone near boundary; the annotation itself is supplied (no detector).
- Second distinct penetration requests full exit of the remainder.
- After an executed partial, protection must be entry-or-beyond.
- Narrative persists after position exit; resolution requires the frozen
  destination or invalidating extreme.
- All state transitions are deterministic and idempotent by event ID.

No trigger detector, no daily-zone auto-annotation, no protection-price
selector is inferred.  The planner validates supplied events against the
approved policy and produces typed simulation events for the ledger.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Mapping

from trading.model2_stage3.contracts import (
    ExecutionTerms, LinearContract, Quote, SimulationOrderPlan,
    identity, number, utc,
)
from trading.model2_stage3.er01_fills import (
    FillOutcome, FillScenario,
)
from trading.model2_stage3.er01_policy import (
    APPROVED_ER01_POLICY, AnnotatedDailyZone, ER01RestrictedPolicy,
)
from trading.model2_stage3.ledger import (
    LedgerEvent, Narrative, Order, Position, SimulationLedger,
)
from trading.model2_policy import execution_blockers


@dataclass(frozen=True)
class ManagementFacts:
    """Typed management inputs; no trigger detection or price selection."""
    asset: str
    known_at_utc: datetime
    current_position: Position | None
    order: Order | None
    narrative: Narrative | None
    daily_zone: AnnotatedDailyZone | None
    source: str

    def __post_init__(self):
        identity(self.asset)
        identity(self.source)
        utc(self.known_at_utc)
        if self.current_position is not None and not isinstance(self.current_position, Position):
            raise ValueError("Expected typed position")
        if self.order is not None and not isinstance(self.order, Order):
            raise ValueError("Expected typed order")
        if self.narrative is not None and not isinstance(self.narrative, Narrative):
            raise ValueError("Expected typed narrative")
        if self.daily_zone is not None and not isinstance(self.daily_zone, AnnotatedDailyZone):
            raise ValueError("Expected typed daily zone")


@dataclass(frozen=True)
class PartialExitRequest:
    """Explicit partial-exit request; not a fill, not a trigger."""
    order_id: str
    quantity: Decimal
    reason_ref: str
    fraction_basis: str = "initial"
    asset: str = ""
    known_at_utc: datetime | None = None
    source: str = ""

    def __post_init__(self):
        for value in (self.order_id, self.reason_ref, self.asset, self.source):
            identity(value)
        if self.fraction_basis not in {"initial", "remaining"}:
            raise ValueError("fraction_basis must be initial or remaining")
        object.__setattr__(self, "quantity", number(self.quantity, positive=True))
        if self.known_at_utc is not None:
            utc(self.known_at_utc)

    def as_dict(self) -> dict:
        return {
            "order_id": self.order_id,
            "quantity": str(self.quantity),
            "reason_ref": self.reason_ref,
            "fraction_basis": self.fraction_basis,
            "asset": self.asset,
            "known_at_utc": None if self.known_at_utc is None else self.known_at_utc.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True)
class FullExitRequest:
    """Explicit full-exit request; not a fill, not a trigger."""
    order_id: str
    reason_ref: str
    asset: str = ""
    known_at_utc: datetime | None = None
    source: str = ""

    def __post_init__(self):
        for value in (self.order_id, self.reason_ref, self.asset, self.source):
            identity(value)
        if self.known_at_utc is not None:
            utc(self.known_at_utc)

    def as_dict(self) -> dict:
        return {
            "order_id": self.order_id,
            "reason_ref": self.reason_ref,
            "asset": self.asset,
            "known_at_utc": None if self.known_at_utc is None else self.known_at_utc.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True)
class ProtectionRequest:
    """Explicit protection request; not an effective amendment."""
    order_id: str
    stop_price: Decimal
    reference: str
    asset: str = ""
    known_at_utc: datetime | None = None
    source: str = ""

    def __post_init__(self):
        for value in (self.order_id, self.reference, self.asset, self.source):
            identity(value)
        object.__setattr__(self, "stop_price", number(self.stop_price, positive=True))
        if self.known_at_utc is not None:
            utc(self.known_at_utc)

    def as_dict(self) -> dict:
        return {
            "order_id": self.order_id,
            "stop_price": str(self.stop_price),
            "reference": self.reference,
            "asset": self.asset,
            "known_at_utc": None if self.known_at_utc is None else self.known_at_utc.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True)
class DailyObjectiveEvent:
    """Explicit daily-objective lock event; not a position exit."""
    narrative_id: str
    reference: str
    asset: str = ""
    known_at_utc: datetime | None = None
    source: str = ""

    def __post_init__(self):
        for value in (self.narrative_id, self.reference, self.asset, self.source):
            identity(value)
        if self.known_at_utc is not None:
            utc(self.known_at_utc)

    def as_dict(self) -> dict:
        return {
            "narrative_id": self.narrative_id,
            "reference": self.reference,
            "asset": self.asset,
            "known_at_utc": None if self.known_at_utc is None else self.known_at_utc.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True)
class ResolutionEvent:
    """Explicit narrative-resolution event; not an automatic reset."""
    narrative_id: str
    reason: str  # "destination_reached" or "origin_breached"
    reference: str
    asset: str = ""
    known_at_utc: datetime | None = None
    source: str = ""

    def __post_init__(self):
        for value in (self.narrative_id, self.reason, self.reference, self.asset, self.source):
            identity(value)
        if self.reason not in {"destination_reached", "origin_breached"}:
            raise ValueError("Resolution reason must be destination_reached or origin_breached")
        if self.known_at_utc is not None:
            utc(self.known_at_utc)

    def as_dict(self) -> dict:
        return {
            "narrative_id": self.narrative_id,
            "reason": self.reason,
            "reference": self.reference,
            "asset": self.asset,
            "known_at_utc": None if self.known_at_utc is None else self.known_at_utc.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True)
class ManagementDecision:
    """Typed management decision; never a fill, never a trigger.

    ``blockers`` contains only request-validation failures.  Global production
    holds are recorded separately in ``holds`` and never silently dropped;
    ``executable`` is always False while those holds remain active.
    """
    action: str  # "partial_exit", "full_exit", "protection", "daily_objective", "resolve"
    request: PartialExitRequest | FullExitRequest | ProtectionRequest | DailyObjectiveEvent | ResolutionEvent
    blockers: tuple[str, ...]
    holds: tuple[str, ...]
    ledger_events: tuple[LedgerEvent, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "blockers", tuple(self.blockers))
        object.__setattr__(self, "holds", tuple(self.holds))
        object.__setattr__(self, "ledger_events", tuple(self.ledger_events))

    @property
    def blocked(self) -> bool:
        return bool(self.blockers)

    @property
    def executable(self) -> bool:
        return False

    def as_dict(self) -> dict:
        return {
            "mode": "ER01_MANAGEMENT_DECISION",
            "action": self.action,
            "request": self.request.as_dict() if hasattr(self.request, "as_dict") else str(self.request),
            "blockers": list(self.blockers),
            "holds": list(self.holds),
            "ledger_events": [e.as_dict() for e in self.ledger_events],
            "blocked": self.blocked,
            "executable": False,
        }


class ER01ManagementPlanner:
    """Validates explicit management events against the approved restricted policy.

    Produces typed ledger events for the simulation ledger; never submits them.
    Never auto-detects a partial trigger, never selects a protection price,
    never resolves a narrative without an explicit resolution event.
    """

    def __init__(self, contract: LinearContract,
                 policy: ER01RestrictedPolicy = APPROVED_ER01_POLICY):
        if not isinstance(contract, LinearContract):
            raise ValueError("ER01 management planner requires an explicit linear contract")
        if not isinstance(policy, ER01RestrictedPolicy):
            raise ValueError("Expected typed ER01 restricted policy")
        if policy.fingerprint != APPROVED_ER01_POLICY.fingerprint:
            raise ValueError("ER01 management policy differs from approved fingerprint")
        self.contract = contract
        self.policy = policy

    @staticmethod
    def _holds() -> tuple[str, ...]:
        return tuple(dict.fromkeys((
            *execution_blockers(),
            "offline_policy_implementation_not_released",
            "route_contract_non_executable:ER01",
        )))

    def _validate_base(self, facts: ManagementFacts) -> tuple[str, ...]:
        blockers: list[str] = []
        if facts.asset != self.contract.asset:
            blockers.append("asset_mismatch")
        if facts.current_position is None:
            blockers.append("no_open_position")
        elif facts.current_position.quantity <= 0:
            blockers.append("position_flat")
        if facts.order is None:
            blockers.append("no_order")
        if facts.narrative is None:
            blockers.append("no_narrative")
        return tuple(dict.fromkeys(blockers))

    def plan_partial_exit(self, *, facts: ManagementFacts,
                          request: PartialExitRequest) -> ManagementDecision:
        """Validate a supplied 50%-of-initial partial-exit request.

        The trigger (first strict bid penetration of frozen daily-zone near
        boundary) is not detected here; the caller must supply the request
        with an explicit reason_ref that documents the causal trigger.
        """
        blockers = list(self._validate_base(facts))
        if request.asset and request.asset != facts.asset:
            blockers.append("request_asset_mismatch")
        if facts.current_position is None or facts.order is None:
            return ManagementDecision("partial_exit", request, tuple(blockers), self._holds())

        position = facts.current_position
        order = facts.order
        # Approved: 50% of aggregate initial filled quantity
        approved_quantity = order.filled_quantity * self.policy.partial_fraction_of_initial
        if request.fraction_basis != "initial":
            blockers.append("partial_fraction_basis_must_be_initial")
        if request.quantity != approved_quantity:
            blockers.append(f"partial_quantity_must_equal_approved:{approved_quantity}")
        if request.quantity >= position.quantity:
            blockers.append("partial_must_leave_open_quantity")
        if position.quantity - request.quantity < self.contract.quantity_min:
            blockers.append("residual_below_minimum_requires_full_exit")
        if blockers:
            return ManagementDecision("partial_exit", request, tuple(dict.fromkeys(blockers)), self._holds())

        event = LedgerEvent.create(
            f"partial:{request.order_id}:{facts.known_at_utc.isoformat()}",
            facts.known_at_utc, "exit_fill", source=request.source or facts.source,
            order_id=request.order_id, quantity=str(request.quantity),
            price=str(self.contract.price(position.average_entry)),
            fee=str(Decimal("0")), reason=request.reason_ref)
        return ManagementDecision("partial_exit", request, (), self._holds(), (event,))

    def plan_full_exit(self, *, facts: ManagementFacts,
                       request: FullExitRequest) -> ManagementDecision:
        """Validate a supplied full-exit request.

        Approved triggers: second distinct penetration, impractical partial,
        narrative resolution. The caller must supply the reason_ref.
        """
        blockers = list(self._validate_base(facts))
        if request.asset and request.asset != facts.asset:
            blockers.append("request_asset_mismatch")
        if facts.current_position is None or facts.order is None:
            return ManagementDecision("full_exit", request, tuple(blockers), self._holds())

        position = facts.current_position
        if position.quantity < self.contract.quantity_min:
            blockers.append("below_minimum_exit_policy")
        if blockers:
            return ManagementDecision("full_exit", request, tuple(dict.fromkeys(blockers)), self._holds())

        event = LedgerEvent.create(
            f"full:{request.order_id}:{facts.known_at_utc.isoformat()}",
            facts.known_at_utc, "exit_fill", source=request.source or facts.source,
            order_id=request.order_id, quantity=str(position.quantity),
            price=str(self.contract.price(position.average_entry)),
            fee=str(Decimal("0")), reason=request.reason_ref)
        return ManagementDecision("full_exit", request, (), self._holds(), (event,))

    def plan_protection(self, *, facts: ManagementFacts,
                        request: ProtectionRequest) -> ManagementDecision:
        """Validate a supplied protection request.

        Approved: cost-aware entry-or-beyond floor after executed partial.
        The stop_price must be >= average_entry and >= current stop.
        No swing/range selector is inferred.
        """
        blockers = list(self._validate_base(facts))
        if request.asset and request.asset != facts.asset:
            blockers.append("request_asset_mismatch")
        if facts.current_position is None or facts.order is None:
            return ManagementDecision("protection", request, tuple(blockers), self._holds())

        position = facts.current_position
        order = facts.order
        stop = self.contract.price(request.stop_price)
        if position.direction == "buy":
            if stop < position.average_entry:
                blockers.append("protection_below_entry")
            if stop < position.stop_price:
                blockers.append("protection_widens_stop")
        else:
            if stop > position.average_entry:
                blockers.append("protection_above_entry")
            if stop > position.stop_price:
                blockers.append("protection_widens_stop")
        if order.pending_stop is not None:
            blockers.append("protection_request_already_pending")
        if not position.protection_required:
            blockers.append("protection_not_required_no_executed_partial")
        if blockers:
            return ManagementDecision("protection", request, tuple(dict.fromkeys(blockers)), self._holds())

        events = (
            LedgerEvent.create(
                f"protect_req:{request.order_id}:{facts.known_at_utc.isoformat()}",
                facts.known_at_utc, "protect_requested",
                source=request.source or facts.source,
                order_id=request.order_id, stop_price=str(stop),
                reference=request.reference),
        )
        return ManagementDecision("protection", request, (), self._holds(), events)

    def plan_daily_objective(self, *, facts: ManagementFacts,
                             request: DailyObjectiveEvent) -> ManagementDecision:
        """Validate a supplied daily-objective lock event.

        Locks the narrative; pending orders can still receive racing fills
        until effective cancellation. No automatic cancellation is inferred.
        """
        blockers: list[str] = []
        if facts.narrative is None:
            blockers.append("no_narrative")
        elif facts.narrative.resolved:
            blockers.append("narrative_already_resolved")
        elif facts.narrative.locked:
            blockers.append("narrative_already_locked")
        if request.asset and request.asset != facts.asset:
            blockers.append("request_asset_mismatch")
        if blockers:
            return ManagementDecision("daily_objective", request, tuple(dict.fromkeys(blockers)), self._holds())

        event = LedgerEvent.create(
            f"daily:{request.narrative_id}:{facts.known_at_utc.isoformat()}",
            facts.known_at_utc, "daily_objective",
            source=request.source or facts.source,
            narrative_id=request.narrative_id, reference=request.reference)
        return ManagementDecision("daily_objective", request, (), self._holds(), (event,))

    def plan_resolution(self, *, facts: ManagementFacts,
                        request: ResolutionEvent) -> ManagementDecision:
        """Validate a supplied narrative-resolution event.

        Approved: destination_reached or origin_breached.
        After resolution, the narrative is locked and resolved; no new
        orders or budget replenishment occur.
        """
        blockers: list[str] = []
        if facts.narrative is None:
            blockers.append("no_narrative")
        elif facts.narrative.resolved:
            blockers.append("narrative_already_resolved")
        if request.asset and request.asset != facts.asset:
            blockers.append("request_asset_mismatch")
        if blockers:
            return ManagementDecision("resolve", request, tuple(dict.fromkeys(blockers)), self._holds())

        event = LedgerEvent.create(
            f"resolve:{request.narrative_id}:{facts.known_at_utc.isoformat()}",
            facts.known_at_utc, "resolve",
            source=request.source or facts.source,
            narrative_id=request.narrative_id, reference=request.reference,
            reason=request.reason)
        return ManagementDecision("resolve", request, (), self._holds(), (event,))


def partial_fill_from_scenario(scenario: FillScenario, *, event_id: str,
                                at_utc: datetime) -> LedgerEvent:
    """Convert a positive-quantity fill scenario to a ledger entry_fill event."""
    if not isinstance(scenario, FillScenario):
        raise ValueError("Expected typed fill scenario")
    if scenario.outcome not in {FillOutcome.FULL, FillOutcome.PARTIAL,
                                FillOutcome.GAP_THROUGH, FillOutcome.LIMIT_PROTECTED,
                                FillOutcome.CANCEL_RACE}:
        raise ValueError("Scenario does not produce a positive fill")
    if Decimal(scenario.quantity) <= 0:
        raise ValueError("Fill quantity must be positive")
    utc(at_utc)
    identity(event_id)
    return LedgerEvent.create(
        event_id, at_utc, "entry_fill", source=scenario.source,
        order_id=scenario.quote.source,  # quote.source carries order_id in fills
        quantity=str(scenario.quantity),
        price=str(scenario.fill_price), fee=str(scenario.fee))


def exit_fill_from_request(request: PartialExitRequest | FullExitRequest, *,
                           event_id: str, at_utc: datetime,
                           fill_price: Decimal, fee: Decimal) -> LedgerEvent:
    """Convert a partial/full exit request to a ledger exit_fill event."""
    utc(at_utc)
    identity(event_id)
    quantity = request.quantity if isinstance(request, PartialExitRequest) else None
    return LedgerEvent.create(
        event_id, at_utc, "exit_fill", source=request.source,
        order_id=request.order_id,
        quantity=str(quantity) if quantity is not None else "ALL",
        price=str(fill_price), fee=str(fee),
        reason=request.reason_ref)


def protection_event_from_request(request: ProtectionRequest, *,
                                  event_id: str, at_utc: datetime,
                                  outcome: str) -> LedgerEvent:
    """Convert a protection request to a ledger protect_requested/applied/rejected event."""
    utc(at_utc)
    identity(event_id)
    if outcome not in {"requested", "applied", "rejected"}:
        raise ValueError("Invalid protection outcome")
    payload: dict = dict(order_id=request.order_id, reference=request.reference)
    if outcome != "rejected":
        payload["stop_price"] = str(request.stop_price)
    return LedgerEvent.create(event_id, at_utc, f"protect_{outcome}",
                              source=request.source, **payload)


__all__ = [
    "ManagementFacts", "PartialExitRequest", "FullExitRequest",
    "ProtectionRequest", "DailyObjectiveEvent", "ResolutionEvent",
    "ManagementDecision", "ER01ManagementPlanner",
    "partial_fill_from_scenario", "exit_fill_from_request",
    "protection_event_from_request",
]