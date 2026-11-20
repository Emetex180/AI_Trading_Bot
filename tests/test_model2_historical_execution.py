"""Synthetic execution-component controls; no historical performance run."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json

import pytest

from test_model2_er01_evaluator_planner import _eligible, _news_calendar, _news_event
from trading.model2_stage3 import LinearContract, SimulationLedger, SimulationOrderPlan, ExecutionTerms, Quote, entry_events_from_plan
from trading.model2_stage3.er01_policy import AnnotatedDailyZone
from backtesting.model2_stage4.execution import ExecutionCostModel
from backtesting.model2_stage4.historical_execution import ExecutionScenario, ER01ExecutionRuntime


@pytest.fixture
def setup():
    candidate, _inputs, _assessment = _eligible()
    t = candidate.observed_at
    contract = LinearContract(candidate.asset, "USD", ".01", ".01", ".01", "10", "10", "synthetic")
    ledger = SimulationLedger(contract, starting_cash="10000")
    plan = SimulationOrderPlan(candidate.asset, "n1", "o1", t, "synthetic", "2", "65", "64", "70", "100", "5",
                               ExecutionTerms("65", "LIMIT", "ask", t + timedelta(hours=1), "one-window", "target"))
    ledger.apply_batch(entry_events_from_plan(plan, event_id="activation", at_utc=t, narrative_total="100"))
    zone = AnnotatedDailyZone("z1", candidate.asset, "OPPOSING_LONG_MANAGEMENT", "67", "68", t, t + timedelta(days=1), "synthetic", "v1")
    costs = ExecutionCostModel(candidate.asset, "USD", "synthetic measured/scenario costs", t + timedelta(days=1),
                               t - timedelta(days=1), t + timedelta(days=1), "1", "1", ".01", ".3", "SCENARIO")
    scenario = ExecutionScenario("synthetic-limit", "LIMIT", "1", "1", 0, 0, 0, True, "1", "1", "synthetic assumptions, not venue facts")
    runtime = ER01ExecutionRuntime(scenario)
    runtime.register(plan, zone, structural_low="64.5", window_start_utc=t - timedelta(minutes=30))
    return ledger, runtime, costs, candidate, plan, zone


def tick(setup, offset, bid, ask=None, sequence=None, news="default"):
    ledger, runtime, costs, candidate, plan, zone = setup
    at = candidate.observed_at + timedelta(seconds=offset)
    quote = Quote(candidate.asset, at, str(bid), str(ask if ask is not None else Decimal(str(bid)) + Decimal(".01")), "synthetic-tick")
    calendar = _news_calendar(candidate) if news == "default" else news
    return runtime.on_quote(ledger, quote, sequence=offset if sequence is None else sequence, costs=costs, news=calendar)


def kinds(ledger):
    return [event.kind for event in ledger.events]


def test_no_fill_on_confirmation_quote_or_ask_not_reached(setup):
    ledger = setup[0]
    tick(setup, 0, "64.99", "65")
    tick(setup, 1, "65", "65.01")
    assert not ledger.positions
    tick(setup, 2, "64.99", "65")
    assert ledger.positions["o1"].quantity == 2
    assert ledger.positions["o1"].fees == 3
    assert ledger.narratives["n1"].budget.total == 100


def test_partial_request_then_fill_then_protection_ack_then_distinct_revisit(setup):
    ledger, runtime = setup[:2]
    tick(setup, 1, "64.99", "65")
    tick(setup, 2, "67")  # equality is not penetration
    assert "partial_exit_request" not in [row["action"] for row in runtime.records]
    tick(setup, 3, "67.1")
    assert ledger.positions["o1"].quantity == 2
    assert "exit_fill" not in kinds(ledger)
    tick(setup, 4, "67.2")
    assert ledger.positions["o1"].quantity == 1
    assert ledger.positions["o1"].stop_price == 64
    assert ledger.orders["o1"].pending_stop is not None
    tick(setup, 5, "67.3")
    assert ledger.positions["o1"].stop_price >= 65
    tick(setup, 6, "67.1")
    assert not any(row["action"] == "full_exit_request" for row in runtime.records)
    tick(setup, 7, "66.9")
    tick(setup, 8, "67.1")
    assert ledger.positions["o1"].quantity == 1
    tick(setup, 9, "67.2")
    assert ledger.positions["o1"].quantity == 0
    assert not ledger.narratives["n1"].resolved
    tick(setup, 10, "70")
    assert not ledger.narratives["n1"].resolved
    tick(setup, 11, "70.01")
    assert ledger.narratives["n1"].resolved
    assert sum(event.kind == "exit_fill" for event in ledger.events) == 2
    assert ledger.narratives["n1"].budget.allocated == 100
    assert not runtime.blockers
    assert SimulationLedger.restore(ledger.snapshot()).snapshot() == ledger.snapshot()


def test_rejected_protection_keeps_old_stop_and_does_not_invent_retry(setup):
    ledger, _runtime, costs, candidate, plan, zone = setup
    scenario = replace(setup[1].scenario, protection_accepted=False)
    runtime = ER01ExecutionRuntime(scenario)
    runtime.register(plan, zone, structural_low="64.5", window_start_utc=candidate.observed_at - timedelta(minutes=30))
    setup = ledger, runtime, costs, candidate, plan, zone
    for offset, bid in ((1, "64.99"), (2, "67.1"), (3, "67.2"), (4, "67.3"), (5, "67.4")):
        tick(setup, offset, bid, "65" if offset == 1 else None)
    assert ledger.positions["o1"].stop_price == 64
    assert ledger.positions["o1"].protection_required
    assert kinds(ledger).count("protect_requested") == 1
    assert kinds(ledger).count("protect_rejected") == 1


def test_off_grid_half_uses_approved_full_exit_fallback(setup):
    ledger, runtime, costs, candidate, plan, zone = setup
    plan = replace(plan, quantity=Decimal(".03"))
    ledger = SimulationLedger(ledger.contract, starting_cash="10000")
    ledger.apply_batch(entry_events_from_plan(plan, event_id="a", at_utc=plan.known_at, narrative_total="100"))
    runtime = ER01ExecutionRuntime(runtime.scenario)
    runtime.register(plan, zone, structural_low="64.5", window_start_utc=candidate.observed_at - timedelta(minutes=30))
    setup = ledger, runtime, costs, candidate, plan, zone
    tick(setup, 1, "64.99", "65")
    tick(setup, 2, "67.1")
    requests = [r for r in runtime.records if r["action"] == "full_exit_request"]
    assert requests[0]["reason"] == "impractical_partial_full_exit"
    assert not any(r["action"] == "partial_exit_request" for r in runtime.records)
    tick(setup, 3, "67.2")
    assert ledger.positions["o1"].quantity == 0


def test_structural_breach_resolves_but_does_not_remove_held_position(setup):
    ledger = setup[0]
    tick(setup, 1, "64.99", "65")
    tick(setup, 2, "64.49")  # above the buffered 64 stop
    assert ledger.narratives["n1"].resolved
    assert ledger.positions["o1"].quantity == 2
    assert "exit_fill" not in kinds(ledger)
    tick(setup, 3, "64.4")
    assert ledger.positions["o1"].quantity == 0
    exit_event = next(e for e in ledger.events if e.kind == "exit_fill")
    payload = json.loads(exit_event.payload_json)
    assert payload["price"] == "64.39"  # executable bid minus dated slippage
    assert payload["fee"] == "3"  # no second spread deduction


def test_missed_fill_and_expiry_preserve_budget_and_no_retry(setup):
    ledger, runtime, costs, candidate, plan, zone = setup
    runtime = ER01ExecutionRuntime(replace(runtime.scenario, entry_price_mode="MISSED"))
    runtime.register(plan, zone, structural_low="64.5", window_start_utc=candidate.observed_at - timedelta(minutes=30))
    setup = ledger, runtime, costs, candidate, plan, zone
    tick(setup, 1, "64.99", "65")
    assert not ledger.positions
    tick(setup, 3600, "64.99", "65")
    assert ledger.orders["o1"].status == "CANCEL_REQUESTED"
    tick(setup, 3601, "64.99", "65")
    assert ledger.orders["o1"].status == "CANCELLED"
    assert ledger.narratives["n1"].budget.allocated == 100
    with pytest.raises(ValueError):
        runtime.register(plan, zone, structural_low="64.5", window_start_utc=candidate.observed_at)


def test_cancel_request_allows_explicit_pre_ack_race_then_ack_stops_fills(setup):
    ledger, runtime, costs, candidate, plan, zone = setup
    scenario = replace(runtime.scenario, cancel_ack_delay_ms=2000, entry_fraction_per_contact=Decimal(".5"))
    runtime = ER01ExecutionRuntime(scenario)
    runtime.register(plan, zone, structural_low="64.5", window_start_utc=candidate.observed_at - timedelta(minutes=30))
    setup = ledger, runtime, costs, candidate, plan, zone
    tick(setup, 1, "64.99", "65", news=None)
    assert ledger.orders["o1"].status == "CANCEL_REQUESTED"
    assert ledger.orders["o1"].filled_quantity == 1
    tick(setup, 2, "64.99", "65", news=None)
    assert ledger.orders["o1"].filled_quantity == Decimal("1.5")
    tick(setup, 3, "64.99", "65", news=None)
    assert ledger.orders["o1"].status == "CANCELLED"
    assert ledger.orders["o1"].filled_quantity == Decimal("1.5")


def test_same_millisecond_quotes_require_sequence_and_are_idempotent(setup):
    ledger = setup[0]
    tick(setup, 1, "64.99", "65", sequence=1)
    count = len(ledger.events)
    assert tick(setup, 1, "64.99", "65", sequence=1) == ()
    assert len(ledger.events) == count
    with pytest.raises(ValueError, match="Conflicting"):
        tick(setup, 1, "64.98", "65", sequence=1)
    tick(setup, 1, "67.1", sequence=2)
    assert ledger.positions["o1"].quantity == 2  # request only
    tick(setup, 1, "67.2", sequence=3)
    assert ledger.positions["o1"].quantity == 1  # later sequence fill


def test_unusable_or_wrong_effective_costs_fail_without_fill(setup):
    ledger, runtime, costs, candidate, plan, zone = setup
    setup = ledger, runtime, replace(costs, verification_status="PROVISIONAL"), candidate, plan, zone
    before = ledger.snapshot()
    with pytest.raises(ValueError, match="dated execution costs"):
        tick(setup, 1, "64.99", "65")
    assert ledger.snapshot() == before


@pytest.mark.parametrize("field,value", [
    ("entry_fraction_per_contact", "0"), ("exit_fraction_per_quote", "1.1"),
    ("exit_delay_ms", True), ("cancel_ack_delay_ms", -1),
    ("protection_accepted", 1), ("entry_price_mode", "best_outcome"),
])
def test_no_implicit_or_invalid_scenario_parameters(setup, field, value):
    with pytest.raises(ValueError):
        replace(setup[1].scenario, **{field: value})


def test_joint_checkpoint_preserves_pending_exit_and_protection_across_restart(setup):
    from backtesting.model2_stage4.historical_checkpoint import checkpoint, restore_checkpoint
    ledger, runtime, costs, candidate, plan, zone = setup
    tick(setup, 1, "64.99", "65")
    tick(setup, 2, "67.1")
    runtime2, ledger2 = restore_checkpoint(json.loads(json.dumps(checkpoint(runtime, ledger))))
    resumed = ledger2, runtime2, costs, candidate, plan, zone
    for offset, bid in ((3, "67.2"), (4, "67.3"), (5, "66.9"), (6, "67.1"), (7, "67.2")):
        tick(setup, offset, bid)
        tick(resumed, offset, bid)
    assert checkpoint(runtime, ledger) == checkpoint(runtime2, ledger2)
    assert ledger.positions["o1"].quantity == 0
    assert kinds(ledger).count("entry_fill") == 1


def test_quote_event_failure_is_atomic_for_runtime_and_ledger(setup):
    from backtesting.model2_stage4.historical_checkpoint import checkpoint
    ledger, runtime = setup[:2]
    tick(setup, 1, "64.99", "65")
    tick(setup, 2, "67.1")
    before = checkpoint(runtime, ledger)
    with pytest.raises(ValueError, match="grid"):
        tick(setup, 3, "67.105")
    assert checkpoint(runtime, ledger) == before
    tick(setup, 3, "67.2")
    assert ledger.positions["o1"].quantity == 1


def test_limit_protection_never_fills_ask_above_P_and_preserves_improvement(setup):
    ledger, runtime, costs, candidate, plan, zone = setup
    runtime = ER01ExecutionRuntime(replace(runtime.scenario, entry_price_mode="ASK_LIMIT_PROTECTED"))
    runtime.register(plan, zone, structural_low="64.5", window_start_utc=candidate.observed_at - timedelta(minutes=30))
    setup = ledger, runtime, costs, candidate, plan, zone
    tick(setup, 1, "65", "65.01")
    assert not ledger.positions
    tick(setup, 2, "64.7", "64.8")
    assert ledger.positions["o1"].average_entry == Decimal("64.81")
    assert ledger.positions["o1"].average_entry <= plan.entry_reference


def test_entry_race_changing_executed_partial_basis_is_an_explicit_blocker(setup):
    ledger, runtime, costs, candidate, plan, zone = setup
    runtime = ER01ExecutionRuntime(replace(runtime.scenario, entry_fraction_per_contact=Decimal(".5"), cancel_ack_delay_ms=2000))
    runtime.register(plan, zone, structural_low="64.5", window_start_utc=candidate.observed_at - timedelta(minutes=30))
    setup = ledger, runtime, costs, candidate, plan, zone
    tick(setup, 1, "64.99", "65")
    tick(setup, 2, "67.1")
    tick(setup, 3, "64.99", "65")
    assert "entry_race_changes_partial_basis:o1" in runtime.blockers
    assert ledger.orders["o1"].filled_quantity == Decimal("1.5")
    assert ledger.narratives["n1"].budget.allocated == 100


def test_late_fill_amends_partial_to_half_of_final_initial_quantity(setup):
    from backtesting.model2_stage4.historical_finance import RacePolicy
    ledger, runtime, costs, candidate, plan, zone = setup
    scenario = replace(runtime.scenario, entry_fraction_per_contact=Decimal(".5"),
                       cancel_ack_delay_ms=10000, future_exit_fixed_fee=Decimal("0"),
                       future_exit_fee_per_quantity=Decimal("0"))
    costs = replace(costs, commission_per_quantity_per_side=Decimal("0"),
                    fixed_fee_per_fill=Decimal("0"), adverse_slippage_price=Decimal("0"))
    race = RacePolicy("FILL_BEFORE_ACK", 0, True, "synthetic explicit race ordering")
    runtime = ER01ExecutionRuntime(scenario, race)
    runtime.register(plan, zone, structural_low="64.5",
                     window_start_utc=candidate.observed_at - timedelta(minutes=30))
    resumed = ledger, runtime, costs, candidate, plan, zone
    tick(resumed, 1, "64.99", "65")       # initial 1.00 entry
    tick(resumed, 2, "67.1")              # partial 0.50 requested
    tick(resumed, 3, "64.99", "65")       # partial fills; late entry adds 0.50
    tick(resumed, 4, "65.1", "65.2")      # amendment ack to total partial 0.75
    tick(resumed, 5, "65.1", "65.2")      # supplemental 0.25 partial fills
    assert ledger.orders["o1"].filled_quantity == Decimal("1.5")
    exits = [json.loads(value.payload_json)["quantity"] for value in ledger.events
             if value.kind == "exit_fill"]
    assert sum(map(Decimal, exits)) == Decimal(".75")
    assert ledger.positions["o1"].quantity == Decimal(".75")
    assert not runtime.blockers
    assert any(row["action"] == "partial_amend_request" for row in runtime.records)
    assert any(row["action"] == "partial_amend_ack" for row in runtime.records)


@pytest.mark.parametrize("damage", ["promotion", "plan", "protection", "counter"])
def test_checkpoint_rejects_promoted_or_inconsistent_pending_state(setup, damage):
    from backtesting.model2_stage4.historical_checkpoint import checkpoint, restore_checkpoint
    ledger, runtime = setup[:2]
    tick(setup, 1, "64.99", "65")
    tick(setup, 2, "67.1")
    tick(setup, 3, "67.2")
    snap = json.loads(json.dumps(checkpoint(runtime, ledger)))
    if damage == "promotion":
        snap["performance_computed"] = True
    elif damage == "plan":
        snap["contexts"]["o1"]["plan"]["quantity"] = "9"
    elif damage == "protection":
        snap["contexts"]["o1"]["protect"][2] = "99"
    else:
        snap["counter"] += 1
    with pytest.raises(ValueError):
        restore_checkpoint(snap)


def test_checkpoint_after_partial_preserves_pending_protect_ack_and_paid_costs(setup):
    from backtesting.model2_stage4.historical_checkpoint import checkpoint, restore_checkpoint
    ledger, runtime, costs, candidate, plan, zone = setup
    tick(setup, 1, "64.99", "65")
    tick(setup, 2, "67.1")
    tick(setup, 3, "67.2")
    runtime2, ledger2 = restore_checkpoint(json.loads(json.dumps(checkpoint(runtime, ledger))))
    resumed = ledger2, runtime2, costs, candidate, plan, zone
    tick(setup, 4, "67.3")
    tick(resumed, 4, "67.3")
    assert checkpoint(runtime2, ledger2) == checkpoint(runtime, ledger)
    assert ledger2.orders["o1"].pending_stop is None
    assert ledger2.positions["o1"].fees == ledger.positions["o1"].fees
