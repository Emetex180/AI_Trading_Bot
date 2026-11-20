"""Stage 3 typed handoffs: synthetic correctness fixtures, never a backtest."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json

import pytest

from test_model2_stage3 import observed
from test_model2_stage3_ledger import contract, event, funded, fill, T
from trading.model2_policy import execution_blockers
from trading.model2_stage3 import (
    ER01_BOUNDARIES, EntryPlanInputs, ExecutionTerms, InitialStopTerms, LedgerEvent,
    OrderPlanner, PolicyBinding, PolicyPorts, PolicyVerdict, Quote,
    SimulationLedger, SimulationOrderPlan, SizingTerms, apply_entry_plan,
    entry_events_from_plan, exit_fill_from_plan, protection_event_from_plan,
)


def inputs(candidate, quote, **changes):
    row = EntryPlanInputs(
        quote.at_utc, "synthetic-planning-inputs-not-strategy-approval",
        InitialStopTerms("60", "2", quote.at_utc, "supplied-low", "supplied-freeze", "fixture"),
        SizingTerms("100", "1", "2", quote.at_utc, "fixture-cost-and-budget"),
        ExecutionTerms(candidate.purge_open, "LIMIT", "ask", quote.at_utc + timedelta(minutes=1),
                       "fixture-lifetime-not-source-default", candidate.destination_ids[0]),
    )
    return replace(row, **changes)


def explicit_plan(**changes):
    plan = SimulationOrderPlan("TEST", "n", "o", T, "explicit-synthetic-not-ER01-approval",
                               "1", "100", "98", "105", "25", "2",
                               ExecutionTerms("100", "LIMIT", "ask", T + timedelta(seconds=10),
                                              "fixture-lifetime", "fixture-destination"))
    return replace(plan, **changes)


def submitted(plan=None):
    plan = explicit_plan() if plan is None else plan
    ledger = SimulationLedger(contract(), starting_cash="1000")
    events = entry_events_from_plan(plan, event_id="entry-plan", at_utc=T, narrative_total="50")
    assert ledger.apply_batch(events)
    return ledger, plan, events


def draft(policies=None):
    engine, candidate, quote = observed()
    planner = OrderPlanner(contract(), policies)
    result = planner.plan_entry(candidate=candidate, quote=quote, narrative_id="n", order_id="o",
                                inputs=inputs(candidate, quote))
    return engine, candidate, quote, planner, result


def test_stage2_to_typed_draft_preserves_P_costs_targets_and_all_holds():
    engine, candidate, quote = observed()
    before = engine.consumption_state()
    planner = OrderPlanner(contract())
    result = planner.plan_entry(candidate=candidate, quote=quote, narrative_id="n", order_id="o",
                                inputs=inputs(candidate, quote))
    assert result.draft_complete and result.blocked
    assert result.plan.entry_reference == candidate.purge_open == 65
    assert result.plan.execution.original_p == 65
    assert result.plan.execution.original_p != candidate.opposing_gap.associated_open
    assert result.plan.stop_price == Decimal("59.98")  # 2 ticks, not 2 price units
    assert result.plan.target_price == dict(candidate.destination_prices)[candidate.destination_ids[0]]
    assert result.plan.cost_allowance == 1 + result.plan.quantity * 2
    loss = result.plan.quantity * (65 - Decimal("59.98")) * 10 + result.plan.cost_allowance
    assert loss <= 100
    assert not result.submit_events and not result.assessment.executable
    assert all(reason in result.blockers for reason in execution_blockers())
    assert sum(reason.startswith("unresolved:") for reason in result.blockers) == len(ER01_BOUNDARIES)
    assert engine.consumption_state() == before
    ledger = SimulationLedger(contract(), starting_cash="1000")
    before_ledger = ledger.snapshot()
    assert not apply_entry_plan(ledger, result)
    assert ledger.snapshot() == before_ledger
    payload = json.loads(json.dumps(result.as_dict(), allow_nan=False))
    assert payload["mode"] == "held_ER01_draft" and not payload["executable"]
    assert payload["plan"]["execution"]["trigger_side"] == "ask"


def test_positive_policy_verdicts_cannot_activate_complete_draft():
    allow = lambda c, q: PolicyVerdict(True, q.at_utc, "hypothetical-fixture", "not route approval")
    ports = PolicyPorts(tuple(PolicyBinding(key, allow) for key, _ in ER01_BOUNDARIES))
    _, _, _, _, result = draft(ports)
    assert result.draft_complete and result.blocked
    assert "stage3_ER01_execution_contract_unresolved" in result.blockers
    assert not result.submit_events


@pytest.mark.parametrize("field", ["stop", "sizing", "execution"])
def test_missing_primitives_remain_blocked_without_order_quote_or_expiry_defaults(field):
    _, candidate, quote = observed()
    result = OrderPlanner(contract()).plan_entry(
        candidate=candidate, quote=quote, narrative_id="n", order_id="o",
        inputs=replace(inputs(candidate, quote), **{field: None}))
    assert result.plan is None and result.blocked and not result.submit_events
    assert any(reason.startswith(f"missing_input:{field}") for reason in result.blockers)


def test_absent_inputs_reports_each_independent_dependency():
    _, candidate, quote = observed()
    result = OrderPlanner(contract()).plan_entry(candidate=candidate, quote=quote,
                                                narrative_id="n", order_id="o")
    for field in ("stop", "sizing", "execution"):
        assert any(reason.startswith(f"missing_input:{field}") for reason in result.blockers)
    assert not result.draft_complete


@pytest.mark.parametrize("change,expected", [
    ("locked", "narrative_locked"), ("short", "stage3_short_route_not_implemented"),
    ("no_cisd", "P_CISD_not_observed"), ("no_gap", "missing_opposing_M5_gap"),
    ("same_time", "same_timestamp_retracement_order_unknown"),
    ("no_destinations", "missing_attached_prior_day_destination"),
])
def test_hard_candidate_failures_prevent_even_a_draft(change, expected):
    _, candidate, quote = observed()
    supplied = inputs(candidate, quote)
    if change == "locked":
        candidate = replace(candidate, locked=True)
    elif change == "short":
        candidate = replace(candidate, direction="sell")
    elif change == "no_cisd":
        candidate = replace(candidate, cisd_at=None)
    elif change == "no_gap":
        candidate = replace(candidate, opposing_gap=None, g_cleared_at=None, d_cleared_at=None)
    elif change == "same_time":
        candidate = replace(candidate, observed_at=candidate.cisd_at)
        quote = replace(quote, at_utc=candidate.cisd_at)
        supplied = inputs(candidate, quote)
    else:
        candidate = replace(candidate, destination_ids=(), destination_prices=())
    result = OrderPlanner(contract()).plan_entry(candidate=candidate, quote=quote,
                                                narrative_id="n", order_id="o", inputs=supplied)
    assert not result.draft_complete and expected in result.blockers


def test_absent_candidate_and_outside_session_are_explicit():
    planner = OrderPlanner(contract())
    result = planner.plan_entry(candidate=None, quote=Quote("TEST", T, "1", "1", "fixture"),
                                narrative_id="n", order_id="o")
    assert "no_stage2_candidate" in result.blockers
    _, candidate, quote = observed()
    quote = replace(quote, at_utc=quote.at_utc.replace(hour=23))
    candidate = replace(candidate, observed_at=quote.at_utc)
    result = planner.plan_entry(candidate=candidate, quote=quote, narrative_id="n", order_id="o",
                                inputs=inputs(candidate, quote))
    assert "outside_session_window" in result.blockers and not result.draft_complete


@pytest.mark.parametrize("change,expected", [
    ("P", "original_P_rebased"), ("target", "target_reference_not_attached_with_price"),
    ("expiry", "expired_execution_terms"), ("future", "future_planning_inputs"),
    ("stop", "stop_anchor_or_price_not_below_original_P"),
    ("budget", "size_below_minimum_or_over_budget"),
])
def test_wrong_or_unavailable_primitive_blocks_draft(change, expected):
    _, candidate, quote = observed()
    supplied = inputs(candidate, quote)
    if change == "P":
        supplied = replace(supplied, execution=replace(supplied.execution, original_p="72"))
    elif change == "target":
        supplied = replace(supplied, execution=replace(supplied.execution, target_reference="unattached"))
    elif change == "expiry":
        supplied = replace(supplied, execution=replace(supplied.execution, expires_at=quote.at_utc))
    elif change == "future":
        supplied = replace(supplied, known_at=quote.at_utc+timedelta(seconds=1))
    elif change == "stop":
        supplied = replace(supplied, stop=replace(supplied.stop, structural_low="66"))
    else:
        supplied = replace(supplied, sizing=replace(supplied.sizing, allocation="0.5"))
    result = OrderPlanner(contract()).plan_entry(candidate=candidate, quote=quote,
                                                narrative_id="n", order_id="o", inputs=supplied)
    assert expected in result.blockers and not result.draft_complete


@pytest.mark.parametrize("ticks", ["0", "-1", "1.5", "NaN"])
def test_stop_allowance_never_infers_units_or_rounding(ticks):
    with pytest.raises(ValueError):
        InitialStopTerms("60", ticks, T, "a", "f", "fixture")


def test_contract_asset_grid_and_input_availability_are_enforced():
    _, candidate, quote = observed()
    planner = OrderPlanner(contract())
    with pytest.raises(ValueError, match="another instrument"):
        planner.plan_entry(candidate=candidate, quote=replace(quote, asset="OTHER"),
                           narrative_id="n", order_id="o")
    supplied = inputs(candidate, quote)
    with pytest.raises(ValueError, match="tick grid"):
        planner.plan_entry(candidate=candidate, quote=quote, narrative_id="n", order_id="o",
                           inputs=replace(supplied, stop=replace(supplied.stop, structural_low="60.001")))
    with pytest.raises(ValueError, match="availability"):
        replace(supplied, stop=replace(supplied.stop, known_at=quote.at_utc+timedelta(seconds=1)))
    with pytest.raises(ValueError, match="Original P"):
        replace(explicit_plan(), execution=replace(explicit_plan().execution, original_p="101"))


def test_explicit_submission_preserves_terms_and_replays_old_and_new_journals():
    ledger, plan, events = submitted()
    assert ledger.orders["o"].execution == plan.execution
    assert ledger.narratives["n"].budget.allocated == 25
    before = ledger.snapshot()
    assert not ledger.apply_batch(events)
    assert ledger.snapshot() == before
    restored = SimulationLedger.restore(json.loads(json.dumps(before)))
    assert restored.snapshot() == before
    assert restored.orders["o"].execution == plan.execution
    json.dumps(restored.diagnostics(), allow_nan=False)
    old = funded()
    assert old.orders["o1"].execution is None
    assert SimulationLedger.restore(old.snapshot()).snapshot() == old.snapshot()


@pytest.mark.parametrize("failure", ["asset", "budget", "grid", "chronology", "conflict"])
def test_submit_batch_is_atomic_including_new_budget(failure):
    ledger = SimulationLedger(contract(), starting_cash="1000")
    plan = explicit_plan()
    if failure == "asset":
        plan = replace(plan, asset="OTHER")
    elif failure == "budget":
        plan = replace(plan, allocation="10")
    elif failure == "grid":
        plan = replace(plan, quantity="0.15")
    elif failure == "chronology":
        ledger.apply(event("later", "budget", 1, narrative_id="existing", total="1"))
    else:
        ledger.apply(event("entry-plan:submit", "budget", narrative_id="existing", total="1"))
    before = ledger.snapshot()
    events = entry_events_from_plan(plan, event_id="entry-plan", at_utc=T, narrative_total="50")
    with pytest.raises(ValueError):
        ledger.apply_batch(events)
    assert ledger.snapshot() == before and "n" not in ledger.narratives


def test_shared_narrative_allocations_never_recreate_or_replenish_budget():
    ledger, _, _ = submitted()
    second = explicit_plan(order_id="reserved-leg")
    events = entry_events_from_plan(second, event_id="reserved", at_utc=T+timedelta(seconds=1))
    assert ledger.apply_batch(events)
    assert ledger.narratives["n"].budget.allocated == 50
    before = ledger.snapshot()
    with pytest.raises(ValueError, match="replenished"):
        ledger.apply_batch(entry_events_from_plan(explicit_plan(order_id="bad"), event_id="refill",
                                                 at_utc=T+timedelta(seconds=2), narrative_total="100"))
    assert ledger.snapshot() == before


def test_typed_submission_rejects_future_or_expired_terms_and_corrupt_replay():
    plan = explicit_plan()
    ledger = SimulationLedger(contract(), starting_cash="1000")
    ledger.apply(event("budget", "budget", narrative_id="n", total="50"))
    before = ledger.snapshot()
    with pytest.raises(ValueError, match="expired"):
        ledger.submit_plan(plan, event_id="s", at_utc=T+timedelta(seconds=10))
    with pytest.raises(ValueError, match="Future"):
        entry_events_from_plan(replace(plan, known_at=T+timedelta(seconds=1)), event_id="s", at_utc=T)
    assert ledger.snapshot() == before
    ledger.submit_plan(plan, event_id="s", at_utc=T)
    assert ledger.orders["o"].execution == plan.execution
    bad = ledger.snapshot()
    bad["events"][-1]["payload"]["execution"]["original_p"] = "101"
    with pytest.raises(ValueError, match="Original P"):
        SimulationLedger.restore(bad)


def test_declared_expiry_does_not_invent_cancellation_or_erase_racing_facts():
    ledger, _, _ = submitted()
    ledger.apply(event("late-fill", "entry_fill", 10, order_id="o", quantity="1", price="101", fee="1"))
    assert "fill_after_declared_expiry" in ledger.orders["o"].flags
    assert ledger.positions["o"].quantity == 1
    assert SimulationLedger.restore(ledger.snapshot()).orders == ledger.orders


def test_end_to_end_explicit_partial_protection_rejection_ack_full_exit_and_narrative():
    ledger, _, _ = submitted()
    planner = OrderPlanner(contract())
    ledger.apply(event("filled", "entry_fill", 1, order_id="o", quantity="1", price="100", fee="1"))
    ledger.apply(event("daily", "daily_objective", 2, narrative_id="n", reference="asserted-daily-contact"))
    before = ledger.snapshot()
    partial = planner.plan_partial_exit(ledger=ledger, order_id="o", at_utc=T+timedelta(seconds=3),
                                       source="explicit-fixture-D12", quantity="0.4",
                                       fraction_basis="initial", reason_ref="asserted-contact-and-quantity-decision")
    assert not partial.blocked and partial.plan.quantity == Decimal("0.4")
    assert ledger.snapshot() == before and not ledger.positions["o"].protection_required
    ledger.apply(exit_fill_from_plan(partial.plan, event_id="partial", at_utc=T+timedelta(seconds=4),
                                     quantity="0.4", price="103", fee="0.4", source="asserted-fill"))
    assert ledger.positions["o"].quantity == Decimal("0.6")
    assert ledger.positions["o"].protection_required and ledger.positions["o"].stop_price == 98
    missing = planner.plan_protection(ledger=ledger, order_id="o", at_utc=T+timedelta(seconds=5), source="fixture")
    assert missing.blocked and any("D13" in b for b in missing.blockers)
    protection = planner.plan_protection(ledger=ledger, order_id="o", at_utc=T+timedelta(seconds=5),
                                         source="explicit-D13-output", stop_price="100.2", reference="supplied-causal-stop")
    assert not protection.blocked
    ledger.apply(protection_event_from_plan(protection.plan, event_id="request", at_utc=T+timedelta(seconds=5),
                                            outcome="requested", source="fixture-request"))
    assert ledger.positions["o"].stop_price == 98 and ledger.positions["o"].protection_required
    ledger.apply(protection_event_from_plan(protection.plan, event_id="reject", at_utc=T+timedelta(seconds=6),
                                            outcome="rejected", source="fixture-rejection"))
    assert ledger.orders["o"].pending_stop is None and ledger.positions["o"].protection_required
    ledger.apply(protection_event_from_plan(protection.plan, event_id="request2", at_utc=T+timedelta(seconds=7),
                                            outcome="requested", source="explicit-retry-not-automatic"))
    ledger.apply(protection_event_from_plan(protection.plan, event_id="ack", at_utc=T+timedelta(seconds=8),
                                            outcome="applied", source="fixture-ack"))
    assert ledger.positions["o"].stop_price == Decimal("100.2") and not ledger.positions["o"].protection_required
    full = planner.plan_full_exit(ledger=ledger, order_id="o", at_utc=T+timedelta(seconds=9),
                                  source="fixture", reason_ref="supplied-adverse-stop-exit-decision")
    assert not full.blocked and full.plan.quantity == Decimal("0.6")
    ledger.apply(exit_fill_from_plan(full.plan, event_id="full", at_utc=T+timedelta(seconds=9),
                                     quantity="0.6", price="100.1", fee="0.6", source="asserted-adverse-fill"))
    assert ledger.positions["o"].quantity == 0 and ledger.cash == Decimal("1010.6")
    assert ledger.narratives["n"].locked and not ledger.narratives["n"].resolved
    assert ledger.narratives["n"].budget.allocated == 25
    ledger.apply(event("resolution", "resolve", 10, narrative_id="n", reference="asserted-original-destination",
                       reason="destination_reached"))
    assert ledger.narratives["n"].resolved
    restored = SimulationLedger.restore(json.loads(json.dumps(ledger.snapshot())))
    assert restored.diagnostics() == ledger.diagnostics()
    assert restored.snapshot() == ledger.snapshot()
    json.dumps(dict(partial=partial.as_dict(), protection=protection.as_dict(), full=full.as_dict()))


def test_management_outputs_work_independently_of_unresolved_ER01_entry():
    ledger = funded()
    fill(ledger)
    planner = OrderPlanner(contract())
    before = ledger.snapshot()
    missing = planner.plan_partial_exit(ledger=ledger, order_id="o1", at_utc=T+timedelta(seconds=3), source="fixture")
    assert missing.blocked and any("D12" in b for b in missing.blockers)
    full = planner.plan_full_exit(ledger=ledger, order_id="o1", at_utc=T+timedelta(seconds=3), source="fixture")
    assert full.blocked
    partial = planner.plan_partial_exit(ledger=ledger, order_id="o1", at_utc=T+timedelta(seconds=3), source="fixture",
                                       quantity="0.5", fraction_basis="remaining", reason_ref="explicit-D12")
    assert not partial.blocked
    assert ledger.snapshot() == before
    ledger.apply(exit_fill_from_plan(partial.plan, event_id="half-of-request-fill", at_utc=T+timedelta(seconds=4),
                                     quantity="0.2", price="102", fee="0.2", source="asserted-partial-fill"))
    assert ledger.positions["o1"].quantity == Decimal("0.8") and ledger.positions["o1"].protection_required


@pytest.mark.parametrize("quantity,expected", [("1", "partial_must_leave_open_quantity"),
    ("1.1", "partial_must_leave_open_quantity"), ("0.9", "impractical_partial_or_residual"),
    ("0.1", "impractical_partial_or_residual")])
def test_impractical_partial_never_becomes_automatic_full_exit(quantity, expected):
    c = contract(quantity_min="0.2")
    ledger = SimulationLedger(c, starting_cash="1000")
    plan = explicit_plan()
    ledger.apply_batch(entry_events_from_plan(plan, event_id="s", at_utc=T, narrative_total="25"))
    ledger.apply(event("e", "entry_fill", 1, order_id="o", quantity="1", price="100", fee="0"))
    before = ledger.snapshot()
    result = OrderPlanner(c).plan_partial_exit(ledger=ledger, order_id="o", at_utc=T+timedelta(seconds=2),
                                              source="fixture", quantity=quantity,
                                              fraction_basis="remaining", reason_ref="supplied-decision")
    assert result.blocked and any(expected in b for b in result.blockers)
    assert ledger.snapshot() == before


@pytest.mark.parametrize("stop", ["99", "99.99"])
def test_protection_never_falls_back_to_a_widened_or_below_entry_stop(stop):
    ledger = funded()
    fill(ledger)
    before = ledger.snapshot()
    result = OrderPlanner(contract()).plan_protection(ledger=ledger, order_id="o1", at_utc=T+timedelta(seconds=3),
                                                      source="fixture", stop_price=stop, reference="explicit-D13")
    assert result.blocked and "protection_below_entry_or_widens_stop" in result.blockers
    assert ledger.snapshot() == before


def test_management_validates_chronology_position_and_contract():
    ledger = funded()
    fill(ledger)
    planner = OrderPlanner(contract())
    assert planner.plan_full_exit(ledger=ledger, order_id="missing", at_utc=T, source="fixture").blocked
    assert planner.plan_protection(ledger=ledger, order_id="o1", at_utc=T, source="fixture").blocked
    with pytest.raises(ValueError, match="matching simulation contract"):
        OrderPlanner(contract(asset="OTHER")).plan_full_exit(ledger=ledger, order_id="o1", at_utc=T, source="fixture")
    partial = planner.plan_partial_exit(ledger=ledger, order_id="o1", at_utc=T+timedelta(seconds=3), source="fixture",
                                       quantity="0.5", fraction_basis="remaining", reason_ref="explicit-D12").plan
    for at, quantity in [(T, "0.5"), (T+timedelta(seconds=4), "0.6")]:
        with pytest.raises(ValueError, match="predates or exceeds"):
            exit_fill_from_plan(partial, event_id="bad", at_utc=at, quantity=quantity, price="100", fee="0", source="fixture")
    protect = planner.plan_protection(ledger=ledger, order_id="o1", at_utc=T+timedelta(seconds=3), source="fixture",
                                      stop_price="100", reference="explicit-D13").plan
    with pytest.raises(ValueError):
        protection_event_from_plan(protect, event_id="bad", at_utc=T, outcome="applied", source="fixture")
    ledger.apply(protection_event_from_plan(protect, event_id="request", at_utc=protect.known_at,
                                            outcome="requested", source="fixture"))
    assert planner.plan_protection(ledger=ledger, order_id="o1", at_utc=protect.known_at, source="fixture",
                                   stop_price="100", reference="explicit-D13").blocked


def test_explicit_full_exit_partial_fill_keeps_remaining_protection_obligation():
    ledger = funded()
    fill(ledger)
    result = OrderPlanner(contract()).plan_full_exit(ledger=ledger, order_id="o1", at_utc=T+timedelta(seconds=3),
                                                    source="fixture", reason_ref="supplied-full-exit-decision")
    ledger.apply(exit_fill_from_plan(result.plan, event_id="incomplete-full-exit", at_utc=T+timedelta(seconds=4),
                                     quantity="0.5", price="99", fee="0.5", source="fixture-fill"))
    assert ledger.positions["o1"].quantity == Decimal("0.5") and ledger.positions["o1"].protection_required
    assert not ledger.narratives["n1"].resolved


def test_prefix_replay_matches_each_typed_lifecycle_checkpoint():
    ledger, _, _ = submitted()
    ledger.apply(event("e", "entry_fill", 1, order_id="o", quantity="1", price="100", fee="1"))
    planner = OrderPlanner(contract())
    partial = planner.plan_partial_exit(ledger=ledger, order_id="o", at_utc=T+timedelta(seconds=2), source="fixture",
                                       quantity="0.5", fraction_basis="initial", reason_ref="explicit-D12").plan
    checkpoints = [ledger.snapshot()]
    ledger.apply(exit_fill_from_plan(partial, event_id="p", at_utc=T+timedelta(seconds=3),
                                     quantity="0.5", price="102", fee="0.5", source="fixture"))
    checkpoints.append(ledger.snapshot())
    protection = planner.plan_protection(ledger=ledger, order_id="o", at_utc=T+timedelta(seconds=4), source="fixture",
                                         stop_price="100", reference="explicit-D13").plan
    for seconds, outcome in [(4, "requested"), (5, "applied")]:
        ledger.apply(protection_event_from_plan(protection, event_id=outcome, at_utc=T+timedelta(seconds=seconds),
                                                outcome=outcome, source="fixture"))
        checkpoints.append(ledger.snapshot())
    full = ledger.snapshot()
    for prefix in checkpoints:
        replay = dict(full, events=full["events"][:len(prefix["events"])])
        assert SimulationLedger.restore(replay).snapshot() == prefix


def test_full_planner_to_ledger_pipeline_held_draft_to_explicit_accounting():
    """Stage 2 -> held draft -> explicit fixture ledger -> management -> replay.

    Every fill/decision is explicitly supplied. This positive accounting control
    does not bypass ER01 eligibility or establish an approved execution route.
    """
    engine, candidate, quote = observed()
    before_engine = engine.consumption_state()
    planner = OrderPlanner(contract())
    held = planner.plan_entry(candidate=candidate, quote=quote, narrative_id="n", order_id="o",
                              inputs=inputs(candidate, quote))
    assert held.draft_complete and held.blocked and not held.submit_events
    ledger = SimulationLedger(contract(), starting_cash="1000")
    assert not apply_entry_plan(ledger, held)
    assert not ledger.events

    # All pipeline events use the candidate's actual known-at clock, not T.
    at = quote.at_utc
    plan = held.plan
    assert ledger.apply_batch(entry_events_from_plan(
        plan, event_id="pipeline", at_utc=at, narrative_total=plan.allocation))
    assert ledger.orders["o"].execution == plan.execution
    assert ledger.narratives["n"].budget.allocated == plan.allocation
    ledger.apply(LedgerEvent.create(
        "entry-fill", at+timedelta(seconds=1), "entry_fill", source="asserted-fixture-fill",
        order_id="o", quantity=plan.quantity, price=plan.entry_reference, fee="1"))
    assert ledger.positions["o"].quantity == plan.quantity and ledger.cash == Decimal("999")
    ledger.apply(LedgerEvent.create(
        "daily", at+timedelta(seconds=2), "daily_objective", source="asserted-fixture-contact",
        narrative_id="n", reference="asserted-daily-contact"))

    half = plan.quantity / 2  # Explicit fixture choice, not a strategy default.
    partial = planner.plan_partial_exit(
        ledger=ledger, order_id="o", at_utc=at+timedelta(seconds=3), source="fixture-D12",
        quantity=half, fraction_basis="initial", reason_ref="asserted-contact-and-quantity-decision")
    assert not partial.blocked
    ledger.apply(exit_fill_from_plan(
        partial.plan, event_id="partial", at_utc=at+timedelta(seconds=4), quantity=half,
        price=plan.entry_reference+Decimal("2"), fee="0.5", source="asserted-fill"))
    assert ledger.positions["o"].quantity == half and ledger.positions["o"].protection_required
    protection = planner.plan_protection(
        ledger=ledger, order_id="o", at_utc=at+timedelta(seconds=5), source="fixture-D13",
        stop_price=plan.entry_reference+Decimal("0.2"), reference="supplied-causal-stop")
    assert not protection.blocked
    for seconds, outcome in [(5, "requested"), (6, "rejected"), (7, "requested"), (8, "applied")]:
        ledger.apply(protection_event_from_plan(
            protection.plan, event_id=f"prot-{seconds}-{outcome}",
            at_utc=at+timedelta(seconds=seconds), outcome=outcome, source="fixture"))
        if outcome != "applied":
            assert ledger.positions["o"].stop_price == plan.stop_price
            assert ledger.positions["o"].protection_required
    assert ledger.positions["o"].stop_price == plan.entry_reference+Decimal("0.2")
    assert not ledger.positions["o"].protection_required

    full = planner.plan_full_exit(
        ledger=ledger, order_id="o", at_utc=at+timedelta(seconds=9), source="fixture-D11",
        reason_ref="asserted-final-exit-decision")
    assert not full.blocked
    ledger.apply(exit_fill_from_plan(
        full.plan, event_id="full-exit", at_utc=at+timedelta(seconds=9), quantity=half,
        price=plan.entry_reference+Decimal("0.1"), fee="0.5", source="asserted-adverse-fill"))
    assert ledger.positions["o"].quantity == 0
    assert ledger.narratives["n"].locked and not ledger.narratives["n"].resolved
    ledger.apply(LedgerEvent.create(
        "resolution", at+timedelta(seconds=10), "resolve", source="asserted-fixture-resolution",
        narrative_id="n", reference="asserted-original-destination", reason="destination_reached"))
    assert ledger.narratives["n"].resolved

    # Exactly three paid fees: entry 1, partial 0.5, final exit 0.5.
    paid_fees = Decimal("1") + Decimal("0.5") + Decimal("0.5")
    realized = Decimal("2") * half * 10 + Decimal("0.1") * half * 10
    assert ledger.positions["o"].fees == paid_fees
    assert ledger.cash == Decimal("1000") + realized - paid_fees
    assert ledger.narratives["n"].budget.allocated == plan.allocation
    assert engine.consumption_state() == before_engine
    restored = SimulationLedger.restore(json.loads(json.dumps(ledger.snapshot())))
    assert restored.snapshot() == ledger.snapshot()
    assert restored.diagnostics() == ledger.diagnostics()
    json.dumps(dict(held=held.as_dict(), partial=partial.as_dict(),
                    protection=protection.as_dict(), full=full.as_dict()), allow_nan=False)