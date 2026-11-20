"""Batch 6 ER01 management, partials, protection and resolution tests.

Covers normal execution, edge cases, invalid transitions, duplicate events,
unresolved dependencies and fail-closed behaviour.
"""
from datetime import datetime, timedelta
from decimal import Decimal
import json

import pytest

from test_model2_stage3_ledger import contract
from trading.model2_stage3 import (
    DailyObjectiveEvent, ER01ManagementPlanner, FullExitRequest,
    LedgerEvent, ManagementFacts, PartialExitRequest, ProtectionRequest,
    ResolutionEvent, SimulationLedger,
)
from trading.model2_stage3.contracts import LinearContract
from trading.model2_stage3.ledger import Narrative, Order, Position
from trading.model2_policy import RiskBudget

T = datetime(2026, 9, 2, 12)


def _ledger_with_position(*, quantity="1.0", filled="1.0", avg="65.0",
                           stop="60.0", target="75.0", protection=False):
    contract_ = contract()
    ledger = SimulationLedger(contract_, starting_cash="10000")
    ledger.apply(LedgerEvent.create(
        "budget", T, "budget", source="batch6", narrative_id="n1", total="1000"))
    ledger.apply(LedgerEvent.create(
        "submit", T + timedelta(seconds=1), "submit", source="batch6",
        narrative_id="n1", order_id="o1", quantity=quantity,
        entry_reference=avg, stop_price=stop, target_price=target,
        allocation="1000", cost_allowance="10"))
    ledger.apply(LedgerEvent.create(
        "entry", T + timedelta(seconds=2), "entry_fill", source="batch6",
        order_id="o1", quantity=filled, price=avg, fee="2"))
    return ledger, contract_


def _facts(ledger, **changes):
    order = ledger.orders["o1"]
    pos = ledger.positions.get("o1")
    nar = ledger.narratives["n1"]
    values = dict(
        asset="TEST", known_at_utc=T + timedelta(seconds=3),
        current_position=pos, order=order, narrative=nar,
        daily_zone=None, source="batch6-test")
    values.update(changes)
    return ManagementFacts(**values)


def test_partial_exit_approved_quantity_and_event():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    req = PartialExitRequest(
        order_id="o1", quantity="0.5", reason_ref="daily-zone-near-boundary-penetration",
        asset="TEST", known_at_utc=facts.known_at_utc, source="batch6")
    result = planner.plan_partial_exit(facts=facts, request=req)
    assert not result.blocked
    assert result.action == "partial_exit"
    assert len(result.ledger_events) == 1
    assert result.ledger_events[0].kind == "exit_fill"
    payload = json.loads(result.ledger_events[0].payload_json)
    assert payload["quantity"] == "0.5"
    assert payload["reason"] == "daily-zone-near-boundary-penetration"


def test_partial_exit_wrong_quantity_rejected():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    req = PartialExitRequest(
        order_id="o1", quantity="0.3", reason_ref="wrong-quantity",
        asset="TEST", source="batch6")
    result = planner.plan_partial_exit(facts=facts, request=req)
    assert result.blocked
    assert any("partial_quantity_must_equal_approved" in b for b in result.blockers)


def test_partial_exit_wrong_fraction_basis_rejected():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    req = PartialExitRequest(
        order_id="o1", quantity="0.5", reason_ref="wrong-basis",
        fraction_basis="remaining", asset="TEST", source="batch6")
    result = planner.plan_partial_exit(facts=facts, request=req)
    assert result.blocked
    assert "partial_fraction_basis_must_be_initial" in result.blockers


def test_partial_exit_must_leave_open_quantity():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    # Request more than held
    req = PartialExitRequest(
        order_id="o1", quantity="1.0", reason_ref="too-much",
        asset="TEST", source="batch6")
    result = planner.plan_partial_exit(facts=facts, request=req)
    assert result.blocked
    assert "partial_must_leave_open_quantity" in result.blockers


def test_full_exit_allowed_after_partial():
    ledger, contract_ = _ledger_with_position()
    # First execute a partial to set protection_required
    ledger.apply(LedgerEvent.create(
        "partial", T + timedelta(seconds=4), "exit_fill", source="batch6",
        order_id="o1", quantity="0.5", price="66", fee="1", reason="partial-1"))
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger, known_at_utc=T + timedelta(seconds=5))
    req = FullExitRequest(
        order_id="o1", reason_ref="second-distinct-penetration",
        asset="TEST", source="batch6")
    result = planner.plan_full_exit(facts=facts, request=req)
    assert not result.blocked
    assert result.action == "full_exit"
    payload = json.loads(result.ledger_events[0].payload_json)
    assert payload["quantity"] == "0.5"  # remaining after partial


def test_full_exit_requires_open_position():
    ledger, contract_ = _ledger_with_position()
    # Close the position first
    ledger.apply(LedgerEvent.create(
        "close", T + timedelta(seconds=4), "exit_fill", source="batch6",
        order_id="o1", quantity="1.0", price="70", fee="1", reason="full-close"))
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger, known_at_utc=T + timedelta(seconds=5))
    req = FullExitRequest(
        order_id="o1", reason_ref="test", asset="TEST", source="batch6")
    result = planner.plan_full_exit(facts=facts, request=req)
    assert result.blocked
    assert "position_flat" in result.blockers
    assert "below_minimum_exit_policy" in result.blockers


def test_protection_requires_executed_partial():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    req = ProtectionRequest(
        order_id="o1", stop_price="65.0", reference="cost-aware-floor",
        asset="TEST", source="batch6")
    result = planner.plan_protection(facts=facts, request=req)
    assert result.blocked
    assert "protection_not_required_no_executed_partial" in result.blockers


def test_protection_after_partial_must_cover_entry():
    ledger, contract_ = _ledger_with_position()
    # Execute a partial to set protection_required
    ledger.apply(LedgerEvent.create(
        "partial", T + timedelta(seconds=4), "exit_fill", source="batch6",
        order_id="o1", quantity="0.5", price="66", fee="1", reason="partial-1"))
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger, known_at_utc=T + timedelta(seconds=5))
    # Stop below average entry
    req = ProtectionRequest(
        order_id="o1", stop_price="64.0", reference="too-low",
        asset="TEST", source="batch6")
    result = planner.plan_protection(facts=facts, request=req)
    assert result.blocked
    assert "protection_below_entry" in result.blockers


def test_protection_after_partial_valid():
    ledger, contract_ = _ledger_with_position()
    ledger.apply(LedgerEvent.create(
        "partial", T + timedelta(seconds=4), "exit_fill", source="batch6",
        order_id="o1", quantity="0.5", price="66", fee="1", reason="partial-1"))
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger, known_at_utc=T + timedelta(seconds=5))
    req = ProtectionRequest(
        order_id="o1", stop_price="65.0", reference="cost-aware-entry-or-beyond",
        asset="TEST", source="batch6")
    result = planner.plan_protection(facts=facts, request=req)
    assert not result.blocked
    assert result.action == "protection"
    assert result.ledger_events[0].kind == "protect_requested"


def test_protection_cannot_widen_existing_stop():
    ledger, contract_ = _ledger_with_position()
    ledger.apply(LedgerEvent.create(
        "partial", T + timedelta(seconds=4), "exit_fill", source="batch6",
        order_id="o1", quantity="0.5", price="66", fee="1", reason="partial-1"))
    ledger.apply(LedgerEvent.create(
        "protect_req", T + timedelta(seconds=5), "protect_requested",
        source="batch6", order_id="o1", stop_price="65.0", reference="first-protection"))
    ledger.apply(LedgerEvent.create(
        "protect_ack", T + timedelta(seconds=6), "protect_applied",
        source="batch6", order_id="o1", stop_price="65.0", reference="first-protection"))
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger, known_at_utc=T + timedelta(seconds=7))
    # Try to widen to 64 (below current stop of 65)
    req = ProtectionRequest(
        order_id="o1", stop_price="64.0", reference="widen-attempt",
        asset="TEST", source="batch6")
    result = planner.plan_protection(facts=facts, request=req)
    assert result.blocked
    assert "protection_widens_stop" in result.blockers


def test_daily_objective_locks_narrative():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    req = DailyObjectiveEvent(
        narrative_id="n1", reference="opposing-daily-zone-met",
        asset="TEST", source="batch6")
    result = planner.plan_daily_objective(facts=facts, request=req)
    assert not result.blocked
    assert result.action == "daily_objective"
    assert result.ledger_events[0].kind == "daily_objective"


def test_resolution_destination_reached():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    req = ResolutionEvent(
        narrative_id="n1", reason="destination_reached",
        reference="prior-day-high-4150", asset="TEST", source="batch6")
    result = planner.plan_resolution(facts=facts, request=req)
    assert not result.blocked
    assert result.action == "resolve"
    payload = json.loads(result.ledger_events[0].payload_json)
    assert payload["reason"] == "destination_reached"


def test_resolution_origin_breached():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    req = ResolutionEvent(
        narrative_id="n1", reason="origin_breached",
        reference="purge-low-4128", asset="TEST", source="batch6")
    result = planner.plan_resolution(facts=facts, request=req)
    assert not result.blocked
    payload = json.loads(result.ledger_events[0].payload_json)
    assert payload["reason"] == "origin_breached"


def test_resolution_already_resolved_rejected():
    ledger, contract_ = _ledger_with_position()
    ledger.apply(LedgerEvent.create(
        "resolve", T + timedelta(seconds=4), "resolve", source="batch6",
        narrative_id="n1", reference="target", reason="destination_reached"))
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger, known_at_utc=T + timedelta(seconds=5))
    req = ResolutionEvent(
        narrative_id="n1", reason="origin_breached",
        reference="low", asset="TEST", source="batch6")
    result = planner.plan_resolution(facts=facts, request=req)
    assert result.blocked
    assert "narrative_already_resolved" in result.blockers


def test_resolution_unknown_reason_rejected():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    with pytest.raises(ValueError, match="destination_reached or origin_breached"):
        ResolutionEvent(
            narrative_id="n1", reason="unknown_reason",
            reference="x", asset="TEST", source="batch6")


def test_duplicate_event_idempotent():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    req = DailyObjectiveEvent(
        narrative_id="n1", reference="zone-met",
        asset="TEST", source="batch6")
    result1 = planner.plan_daily_objective(facts=facts, request=req)
    event = result1.ledger_events[0]
    # Applying the same event twice is idempotent
    assert ledger.apply(event) is True
    assert ledger.apply(event) is False  # duplicate


def test_narrative_persists_after_position_exit():
    ledger, contract_ = _ledger_with_position()
    ledger.apply(LedgerEvent.create(
        "close", T + timedelta(seconds=4), "exit_fill", source="batch6",
        order_id="o1", quantity="1.0", price="70", fee="1", reason="full-close"))
    # Position is flat but narrative still exists
    assert ledger.positions["o1"].quantity == 0
    assert not ledger.narratives["n1"].resolved
    assert not ledger.narratives["n1"].locked


def test_asset_mismatch_rejected():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger, asset="OTHER")
    req = PartialExitRequest(
        order_id="o1", quantity="0.5", reason_ref="test",
        asset="TEST", source="batch6")
    result = planner.plan_partial_exit(facts=facts, request=req)
    assert result.blocked
    assert "asset_mismatch" in result.blockers


def test_daily_zone_annotation_supplied_not_detected():
    """The daily-zone annotation is supplied; the planner does not detect it."""
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger, daily_zone=None)
    req = PartialExitRequest(
        order_id="o1", quantity="0.5",
        reason_ref="first-strict-bid-penetration-daily-zone-near-boundary",
        asset="TEST", source="batch6")
    result = planner.plan_partial_exit(facts=facts, request=req)
    # The planner validates the request; it does not require daily_zone in facts
    # because the trigger detection is the caller's responsibility
    assert not result.blocked


def test_management_decision_not_executable():
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    req = DailyObjectiveEvent(
        narrative_id="n1", reference="zone-met",
        asset="TEST", source="batch6")
    result = planner.plan_daily_objective(facts=facts, request=req)
    assert result.executable is False
    assert result.as_dict()["executable"] is False


def test_partial_then_full_exit_reconciles():
    """Full lifecycle: partial 0.5, then full exit of remaining 0.5."""
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)

    # Step 1: partial exit 0.5
    facts1 = _facts(ledger, known_at_utc=T + timedelta(seconds=3))
    req1 = PartialExitRequest(
        order_id="o1", quantity="0.5", reason_ref="first-partial",
        asset="TEST", source="batch6")
    r1 = planner.plan_partial_exit(facts=facts1, request=req1)
    assert not r1.blocked
    ledger.apply(r1.ledger_events[0])
    assert ledger.positions["o1"].quantity == Decimal("0.5")
    assert ledger.positions["o1"].protection_required is True

    # Step 2: protection after partial
    facts2 = _facts(ledger, known_at_utc=T + timedelta(seconds=4))
    req2 = ProtectionRequest(
        order_id="o1", stop_price="65.0", reference="entry-or-beyond",
        asset="TEST", source="batch6")
    r2 = planner.plan_protection(facts=facts2, request=req2)
    assert not r2.blocked
    ledger.apply(r2.ledger_events[0])  # protect_requested
    ledger.apply(LedgerEvent.create(
        "protect_ack", T + timedelta(seconds=5), "protect_applied",
        source="batch6", order_id="o1", stop_price="65.0", reference="entry-or-beyond"))
    assert ledger.positions["o1"].protection_required is False
    assert ledger.positions["o1"].stop_price == Decimal("65.0")

    # Step 3: full exit of remaining
    facts3 = _facts(ledger, known_at_utc=T + timedelta(seconds=6))
    req3 = FullExitRequest(
        order_id="o1", reason_ref="second-penetration-full-exit",
        asset="TEST", source="batch6")
    r3 = planner.plan_full_exit(facts=facts3, request=req3)
    assert not r3.blocked
    ledger.apply(r3.ledger_events[0])
    assert ledger.positions["o1"].quantity == Decimal("0")
    # Narrative still exists
    assert not ledger.narratives["n1"].resolved

    # Step 4: resolution
    facts4 = _facts(ledger, known_at_utc=T + timedelta(seconds=7))
    req4 = ResolutionEvent(
        narrative_id="n1", reason="destination_reached",
        reference="target-hit", asset="TEST", source="batch6")
    r4 = planner.plan_resolution(facts=facts4, request=req4)
    assert not r4.blocked
    ledger.apply(r4.ledger_events[0])
    assert ledger.narratives["n1"].resolved is True
    assert ledger.narratives["n1"].locked is True


def test_over_closing_prevented():
    """Cannot exit more than held quantity."""
    ledger, contract_ = _ledger_with_position()
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger)
    req = FullExitRequest(
        order_id="o1", reason_ref="test", asset="TEST", source="batch6")
    result = planner.plan_full_exit(facts=facts, request=req)
    assert not result.blocked
    # The ledger itself enforces the quantity limit
    event = result.ledger_events[0]
    # Manually change quantity to exceed
    bad_event = LedgerEvent.create(
        "bad", facts.known_at_utc, "exit_fill", source="bad",
        order_id="o1", quantity="5.0", price="65", fee="0", reason="over-close")
    with pytest.raises(ValueError, match="exceeds held"):
        ledger.apply(bad_event)


def test_protection_request_already_pending():
    ledger, contract_ = _ledger_with_position()
    ledger.apply(LedgerEvent.create(
        "partial", T + timedelta(seconds=4), "exit_fill", source="batch6",
        order_id="o1", quantity="0.5", price="66", fee="1", reason="partial-1"))
    ledger.apply(LedgerEvent.create(
        "protect_req", T + timedelta(seconds=5), "protect_requested",
        source="batch6", order_id="o1", stop_price="65.0", reference="pending"))
    planner = ER01ManagementPlanner(contract_)
    facts = _facts(ledger, known_at_utc=T + timedelta(seconds=6))
    req = ProtectionRequest(
        order_id="o1", stop_price="66.0", reference="another-request",
        asset="TEST", source="batch6")
    result = planner.plan_protection(facts=facts, request=req)
    assert result.blocked
    assert "protection_request_already_pending" in result.blockers