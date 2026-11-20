"""Explicit quote-contact and fill scenarios for restricted ER01.

This module never infers a fill from quote contact.  It provides typed scenario
functions that the planner or an explicit test/fixture can call to model
limit-touch, gap-through, partial-fill, cancellation-race and expiry outcomes.
Every returned event is an explicit assertion, never an inferred outcome.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Mapping

from trading.model2_stage3.contracts import (
    ExecutionTerms, LinearContract, Quote, identity, number, utc,
)
from trading.model2_stage3.ledger import LedgerEvent, SimulationLedger


class FillOutcome(Enum):
    FULL = "full"
    PARTIAL = "partial"
    MISSED = "missed"
    GAP_THROUGH = "gap_through"
    CANCELLED_BEFORE = "cancelled_before"
    CANCEL_RACE = "cancel_race"
    EXPIRED = "expired"
    LIMIT_PROTECTED = "limit_protected"


@dataclass(frozen=True)
class FillScenario:
    outcome: FillOutcome
    quote: Quote
    quantity: Decimal
    fill_price: Decimal
    fee: Decimal
    reason: str
    source: str

    def __post_init__(self):
        utc(self.quote.at_utc)
        identity(self.source)
        if not isinstance(self.outcome, FillOutcome):
            raise ValueError("Outcome must be a typed FillOutcome")
        # Allow zero quantity for missed/cancelled/expired scenarios
        # but require positive for actual fills
        if self.outcome in {FillOutcome.FULL, FillOutcome.PARTIAL} and self.quantity <= 0:
            raise ValueError("Positive quantity required for fills")
        # The ledger expects numeric values; convert strings properly
        for name in ("quantity", "fill_price", "fee"):
            value = getattr(self, name)
            object.__setattr__(self, name, Decimal(str(value)))

    def as_dict(self) -> dict:
        return {
            "outcome": self.outcome.value,
            "quote": self.quote.as_dict() if hasattr(self.quote, "as_dict") else str(self.quote),
            "quantity": str(self.quantity),
            "fill_price": str(self.fill_price),
            "fee": str(self.fee),
            "reason": self.reason,
            "source": self.source,
        }


def _validate(quote: Quote, contract: LinearContract,
              execution: ExecutionTerms) -> None:
    if not isinstance(quote, Quote) or not isinstance(contract, LinearContract):
        raise ValueError("Typed quote and contract are required")
    if quote.asset != contract.asset:
        raise ValueError("Quote asset does not match contract")
    if not isinstance(execution, ExecutionTerms):
        raise ValueError("Typed execution terms are required")


def _contact_price(quote: Quote, trigger_side: str) -> Decimal:
    """The quote price that can interact with the order on the trigger side."""
    if trigger_side == "ask":
        return quote.ask
    if trigger_side == "bid":
        return quote.bid
    raise ValueError("Unsupported trigger side")


def limit_touch_scenario(*, quote: Quote, contract: LinearContract,
                         execution: ExecutionTerms, quantity: Decimal | str,
                         fee: Decimal | str = Decimal("0"),
                         source: str) -> FillScenario:
    """
    Limit order touched by an eligible quote.

    A buy LIMIT fills at the limit when the ask is at or below it.  A sell LIMIT
    fills when the bid is at or above it.  No slippage inside this scenario —
    the limit is the fill price.
    """
    _validate(quote, contract, execution)
    if execution.order_type != "LIMIT":
        raise ValueError("Limit touch requires LIMIT order")
    qty = Decimal(contract.quantity(quantity))
    limit_price = contract.price(execution.original_p)
    if execution.trigger_side == "ask" and quote.ask <= limit_price:
        return FillScenario(FillOutcome.FULL, quote, qty, limit_price,
                            number(fee, nonnegative=True), "limit_touch_full", source)
    if execution.trigger_side == "bid" and quote.bid >= limit_price:
        return FillScenario(FillOutcome.FULL, quote, qty, limit_price,
                            number(fee, nonnegative=True), "limit_touch_full", source)
    return FillScenario(FillOutcome.MISSED, quote, Decimal("0"), limit_price,
                        Decimal("0"), "limit_touch_not_reached", source)


def gap_through_scenario(*, quote: Quote, contract: LinearContract,
                         execution: ExecutionTerms, quantity: Decimal | str,
                         fee: Decimal | str = Decimal("0"),
                         source: str) -> FillScenario:
    """
    Gap-through scenario: quote jumps from one side of the limit to the other
    without an observable touch.  The limit order is filled at the limit price
    (limit protection), not at the gap price.
    """
    _validate(quote, contract, execution)
    if execution.order_type != "LIMIT":
        raise ValueError("Gap through requires LIMIT order")
    qty = Decimal(contract.quantity(quantity))
    limit_price = contract.price(execution.original_p)
    # Gap-through: price jumped past the limit on the wrong side
    if execution.trigger_side == "ask" and quote.ask > limit_price:
        return FillScenario(FillOutcome.GAP_THROUGH, quote, qty, limit_price,
                            number(fee, nonnegative=True),
                            "gap_through_limit_protected", source)
    if execution.trigger_side == "bid" and quote.bid < limit_price:
        return FillScenario(FillOutcome.GAP_THROUGH, quote, qty, limit_price,
                            number(fee, nonnegative=True),
                            "gap_through_limit_protected", source)
    # Not actually a gap through; treat as normal limit touch
    return limit_touch_scenario(
        quote=quote, contract=contract, execution=execution, quantity=quantity,
        fee=fee, source=source)


def partial_fill_scenario(*, quote: Quote, contract: LinearContract,
                          execution: ExecutionTerms,
                          requested_quantity: Decimal | str,
                          filled_quantity: Decimal | str,
                          fee: Decimal | str = Decimal("0"),
                          source: str) -> FillScenario:
    """
    Explicit partial fill.  The quote touches the limit, but only a portion of
    the requested quantity is filled.  The remaining quantity stays on the order.
    """
    _validate(quote, contract, execution)
    if execution.order_type != "LIMIT":
        raise ValueError("Partial fill requires LIMIT order")
    requested = Decimal(contract.quantity(requested_quantity))
    filled = Decimal(contract.quantity(filled_quantity))
    if filled >= requested:
        raise ValueError("Partial fill quantity must be less than requested")
    limit_price = contract.price(execution.original_p)
    # For a buy limit, the ask must reach or go below the limit
    if execution.trigger_side == "ask" and quote.ask > limit_price:
        raise ValueError("Quote does not reach limit for partial fill")
    if execution.trigger_side == "bid" and quote.bid < limit_price:
        raise ValueError("Quote does not reach limit for partial fill")
    return FillScenario(FillOutcome.PARTIAL, quote, filled, limit_price,
                        number(fee, nonnegative=True), "explicit_partial_fill", source)


def cancel_before_scenario(*, quote: Quote, contract: LinearContract,
                           execution: ExecutionTerms,
                           source: str) -> FillScenario:
    """Order cancelled before any quote contact."""
    _validate(quote, contract, execution)
    return FillScenario(FillOutcome.CANCELLED_BEFORE, quote, Decimal("0"),
                        contract.price(execution.original_p), Decimal("0"),
                        "cancelled_before_any_contact", source)


def cancel_race_scenario(*, quote: Quote, contract: LinearContract,
                         execution: ExecutionTerms,
                         filled_before_cancel: Decimal | str,
                         fee: Decimal | str = Decimal("0"),
                         source: str) -> FillScenario:
    """
    Race between a cancellation request and a quote contact.  A fill occurs
    before the cancellation is acknowledged; the filled portion is recorded
    and the remainder is cancelled.
    """
    _validate(quote, contract, execution)
    qty = Decimal(contract.quantity(filled_before_cancel))
    return FillScenario(FillOutcome.CANCEL_RACE, quote, qty,
                        contract.price(execution.original_p),
                        number(fee, nonnegative=True),
                        "fill_before_cancel_ack", source)


def expiry_scenario(*, quote: Quote, contract: LinearContract,
                    execution: ExecutionTerms, source: str) -> FillScenario:
    """Order expires without any fill.  The quote is at or after expiry."""
    _validate(quote, contract, execution)
    if execution.expires_at is None:
        raise ValueError("Expiry scenario requires an execution with expires_at")
    if quote.at_utc < execution.expires_at:
        raise ValueError("Expiry scenario quote must be at or after expires_at")
    return FillScenario(FillOutcome.EXPIRED, quote, Decimal("0"),
                        contract.price(execution.original_p), Decimal("0"),
                        "order_expired_without_fill", source)


def limit_protected_scenario(*, quote: Quote, contract: LinearContract,
                             execution: ExecutionTerms, quantity: Decimal | str,
                             fee: Decimal | str = Decimal("0"),
                             source: str) -> FillScenario:
    """
    Quote crosses the limit but the limit order protects the price — the fill
    is at the limit, not the worse quote price.  Applies when the quote is
    beyond the limit (gap-through price), not on a normal touch.
    """
    _validate(quote, contract, execution)
    qty = Decimal(contract.quantity(quantity))
    limit_price = contract.price(execution.original_p)
    # For a buy limit, ask above the limit means crossing/gap-through
    if execution.trigger_side == "ask" and quote.ask > limit_price:
        return FillScenario(FillOutcome.LIMIT_PROTECTED, quote, qty, limit_price,
                            number(fee, nonnegative=True),
                            "limit_protected_crossing_quote", source)
    if execution.trigger_side == "bid" and quote.bid < limit_price:
        return FillScenario(FillOutcome.LIMIT_PROTECTED, quote, qty, limit_price,
                            number(fee, nonnegative=True),
                            "limit_protected_crossing_quote", source)
    return FillScenario(FillOutcome.MISSED, quote, Decimal("0"), limit_price,
                        Decimal("0"), "crossing_quote_not_reached", source)


def apply_fill_scenario(ledger: SimulationLedger, scenario: FillScenario,
                        order_id: str, event_id: str, at_utc: datetime,
                        reason_ref: str = "explicit-fill-scenario") -> bool:
    """
    Apply a positive-quantity fill scenario to the ledger.

    CANCELLED_BEFORE, MISSED and EXPIRED leave the ledger unchanged; the
    caller must handle cancellation/expiry events separately.
    """
    if not isinstance(ledger, SimulationLedger):
        raise ValueError("Typed ledger required")
    utc(at_utc)
    identity(order_id)
    identity(event_id)
    # Only fill scenarios with positive quantity are applied
    if Decimal(scenario.quantity) <= 0:
        return False
    event = LedgerEvent.create(
        event_id, at_utc, "entry_fill", source=scenario.source,
        order_id=order_id, quantity=str(scenario.quantity),
        price=str(scenario.fill_price), fee=str(scenario.fee))
    return ledger.apply(event)


__all__ = [
    "FillOutcome", "FillScenario", "limit_touch_scenario", "gap_through_scenario",
    "partial_fill_scenario", "cancel_before_scenario", "cancel_race_scenario",
    "expiry_scenario", "limit_protected_scenario", "apply_fill_scenario",
]