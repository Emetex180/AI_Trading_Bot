"""Batch 5 quote-contact and fill-scenario tests.

All scenarios are explicit assertions — no fill is inferred from quote contact.
"""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json

import pytest

from test_model2_stage3_ledger import contract
from trading.model2_stage3 import (
    ExecutionTerms, FillOutcome, Quote, SimulationLedger, apply_fill_scenario,
    cancel_before_scenario, cancel_race_scenario, expiry_scenario,
    gap_through_scenario, limit_protected_scenario, limit_touch_scenario,
    partial_fill_scenario,
)
from trading.model2_stage3.ledger import LedgerEvent

T = datetime(2026, 9, 2, 12)


def _execution(original_p="65", expires=None):
    return ExecutionTerms(
        Decimal(original_p), "LIMIT", "ask",
        expires or T + timedelta(minutes=1),
        "fixture-lifetime", "fixture-target")


def test_limit_touch_full_fill_at_limit_price():
    contract_ = contract()
    # For BUY limit at 65, ask must be <= 65 to fill
    quote = Quote("TEST", T, "64.99", "65.0", "touch-quote")
    scenario = limit_touch_scenario(
        quote=quote, contract=contract(), execution=_execution(),
        quantity="1", fee=Decimal("1"), source="touch-fixture")
    assert scenario.outcome == FillOutcome.FULL
    assert scenario.quantity == Decimal("1")
    assert scenario.fill_price == Decimal("65")
    assert scenario.fee == Decimal("1")
    assert scenario.reason == "limit_touch_full"


def test_limit_touch_missed_when_ask_above_limit():
    contract_ = contract()
    quote = Quote("TEST", T, "65.01", "65.02", "miss-quote")
    scenario = limit_touch_scenario(
        quote=quote, contract=contract(), execution=_execution(),
        quantity="1", fee=Decimal("0"), source="miss-fixture")
    assert scenario.outcome == FillOutcome.MISSED
    assert scenario.quantity == Decimal("0")


def test_limit_touch_full_when_ask_equals_limit():
    contract_ = contract()
    quote = Quote("TEST", T, "64.99", "65.0", "equal-quote")
    scenario = limit_touch_scenario(
        quote=quote, contract=contract(), execution=_execution(),
        quantity="1", fee=Decimal("0"), source="equal-fixture")
    assert scenario.outcome == FillOutcome.FULL


def test_gap_through_fills_at_limit_not_quote():
    contract_ = contract()
    # Gap-through: ask jumps ABOVE limit (for buy limit), limit protects
    quote = Quote("TEST", T, "65.05", "65.10", "gap-quote")
    scenario = gap_through_scenario(
        quote=quote, contract=contract(), execution=_execution(),
        quantity="1", fee=Decimal("1"), source="gap-fixture")
    assert scenario.outcome == FillOutcome.GAP_THROUGH
    assert scenario.quantity == Decimal("1")
    assert scenario.fill_price == Decimal("65")
    assert scenario.reason == "gap_through_limit_protected"


def test_partial_fill_leaves_remaining_quantity():
    contract_ = contract()
    # For partial fill at limit 65, ask must be <= 65
    quote = Quote("TEST", T, "64.99", "65.0", "partial-quote")
    scenario = partial_fill_scenario(
        quote=quote, contract=contract(), execution=_execution(),
        requested_quantity="1", filled_quantity="0.4",
        fee=Decimal("0.4"), source="partial-fixture")
    assert scenario.outcome == FillOutcome.PARTIAL
    assert scenario.quantity == Decimal("0.4")
    assert scenario.fill_price == Decimal("65")


def test_cancel_before_contact():
    contract_ = contract()
    quote = Quote("TEST", T, "64.99", "65.01", "cancel-quote")
    scenario = cancel_before_scenario(
        quote=quote, contract=contract(), execution=_execution(),
        source="cancel-fixture")
    assert scenario.outcome == FillOutcome.CANCELLED_BEFORE
    assert scenario.quantity == Decimal("0")


def test_cancel_race_records_fill_before_ack():
    contract_ = contract()
    quote = Quote("TEST", T, "65.0", "65.01", "race-quote")
    scenario = cancel_race_scenario(
        quote=quote, contract=contract(), execution=_execution(),
        filled_before_cancel="0.5", fee=Decimal("0.5"), source="race-fixture")
    assert scenario.outcome == FillOutcome.CANCEL_RACE
    assert scenario.quantity == Decimal("0.5")
    assert scenario.fill_price == Decimal("65")


def test_expiry_scenario():
    contract_ = contract()
    execution = _execution(expires=T - timedelta(seconds=1))
    quote = Quote("TEST", T, "65.0", "65.01", "expiry-quote")
    scenario = expiry_scenario(
        quote=quote, contract=contract(), execution=execution, source="expiry-fixture")
    assert scenario.outcome == FillOutcome.EXPIRED
    assert scenario.quantity == Decimal("0")


def test_limit_protection_not_worse_quote_price():
    contract_ = contract()
    # For gap-through: ask > 65 triggers limit protection
    quote = Quote("TEST", T, "65.05", "65.10", "protection-quote")
    scenario = limit_protected_scenario(
        quote=quote, contract=contract(), execution=_execution(),
        quantity="1", fee=Decimal("1"), source="protection-fixture")
    assert scenario.outcome == FillOutcome.LIMIT_PROTECTED
    assert scenario.fill_price == Decimal("65")


def test_apply_fill_scenario_adds_ledger_entry():
    contract_ = contract()
    ledger = SimulationLedger(contract(), starting_cash="1000")
    ledger.apply(LedgerEvent.create(
        "budget", T, "budget", source="batch5", narrative_id="n", total="100"))
    # Submit an order before filling
    ledger.apply(LedgerEvent.create(
        "submit", T + timedelta(seconds=1), "submit", source="batch5",
        narrative_id="n", order_id="o1", quantity="1",
        entry_reference="65", stop_price="60", target_price="75",
        allocation="100", cost_allowance="2"))
    scenario = limit_touch_scenario(
        quote=Quote("TEST", T, "65.0", "65.0", "apply-quote"),
        contract=contract(), execution=_execution(), quantity="1",
        fee=Decimal("1"), source="apply-fixture")
    applied = apply_fill_scenario(
        ledger, scenario, "o1", "apply-fill", T + timedelta(seconds=2),
        reason_ref="apply-reason")
    assert applied
    order = ledger.orders["o1"]
    assert order.quantity == Decimal("1")


def test_apply_missed_fill_does_not_add_ledger_entry():
    contract_ = contract()
    ledger = SimulationLedger(contract(), starting_cash="1000")
    scenario = limit_touch_scenario(
        quote=Quote("TEST", T, "65.01", "65.02", "missed-quote"),
        contract=contract(), execution=_execution(),
        quantity="1", fee=Decimal("0"), source="missed-fixture")
    applied = apply_fill_scenario(
        ledger, scenario, "o1", "apply-fill", T + timedelta(seconds=1),
        reason_ref="apply-reason")
    assert not applied


def test_fill_scenario_serialization():
    scenario = limit_touch_scenario(
        quote=Quote("TEST", T, "65.0", "65.0", "json-quote"),
        contract=contract(), execution=_execution(),
        quantity="1", fee=Decimal("1"), source="json-fixture")
    data = {
        "outcome": scenario.outcome.value,
        "quantity": str(scenario.quantity),
        "fill_price": str(scenario.fill_price),
        "fee": str(scenario.fee),
        "reason": scenario.reason,
        "source": scenario.source,
    }
    json.dumps(data, allow_nan=False)
    assert data["outcome"] == "full"


def test_execution_terms_preserve_original_p():
    execution = ExecutionTerms(
        Decimal("65"), "LIMIT", "ask", T + timedelta(minutes=1),
        "fixture-lifetime", "fixture-target")
    assert execution.original_p == Decimal("65")
    assert execution.trigger_side == "ask"


def test_gap_through_requires_limit_order():
    contract_ = contract()
    market_execution = replace(_execution(), order_type="MARKET")
    with pytest.raises(ValueError, match="LIMIT"):
        gap_through_scenario(
            quote=Quote("TEST", T, "65.0", "65.01", "q"),
            contract=contract(), execution=market_execution,
            quantity="1", fee=Decimal("0"), source="bad-fixture")


def test_partial_must_be_less_than_requested():
    contract_ = contract()
    quote = Quote("TEST", T, "65.0", "65.0", "partial-quote")
    with pytest.raises(ValueError, match="less than requested"):
        partial_fill_scenario(
            quote=quote, contract=contract(), execution=_execution(),
            requested_quantity="1", filled_quantity="1",
            fee=Decimal("0"), source="bad-fixture")


def test_expiry_requires_matching_expires_at():
    contract_ = contract()
    execution = _execution(expires=T + timedelta(minutes=5))
    quote = Quote("TEST", T, "65.0", "65.01", "early-quote")
    with pytest.raises(ValueError, match="at or after expires_at"):
        expiry_scenario(
            quote=quote, contract=contract(), execution=execution, source="bad-fixture")


def test_limit_protection_requires_gap_through():
    contract_ = contract()
    # For gap-through: ask > 65 triggers limit protection
    quote = Quote("TEST", T, "65.05", "65.10", "protection-quote")
    scenario = limit_protected_scenario(
        quote=quote, contract=contract(), execution=_execution(),
        quantity="1", fee=Decimal("1"), source="protection-fixture")
    assert scenario.outcome == FillOutcome.LIMIT_PROTECTED
    assert scenario.fill_price == Decimal("65")


def test_limit_protection_fails_when_touch():
    contract_ = contract()
    quote = Quote("TEST", T, "64.99", "65.0", "touch-quote")
    scenario = limit_protected_scenario(
        quote=quote, contract=contract(), execution=_execution(),
        quantity="1", fee=Decimal("0"), source="protection-fixture")
    assert scenario.outcome == FillOutcome.MISSED
    assert scenario.reason == "crossing_quote_not_reached"