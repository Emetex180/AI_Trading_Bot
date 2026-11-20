"""Stage 3 arithmetic/ledger tests: explicit synthetic events, not backtests."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from trading.model2_stage3 import LinearContract, LedgerEvent, Quote, SimulationLedger, size_long

T = datetime(2026, 1, 6, 12)


def contract(**overrides):
    args = dict(asset="TEST", currency="USD", tick_size="0.01", quantity_min="0.1",
                quantity_step="0.1", quantity_max="10", cash_per_price_unit="10",
                source="synthetic-linear-contract-not-broker-data")
    args.update(overrides)
    return LinearContract(**args)


def event(event_id, kind, seconds=0, **payload):
    return LedgerEvent.create(event_id, T + timedelta(seconds=seconds), kind,
                              source="explicit-test-fixture", **payload)


def funded(*, total="30", quantity="1", allocation="25"):
    ledger = SimulationLedger(contract(), starting_cash="1000")
    ledger.apply(event("budget", "budget", narrative_id="n1", total=total))
    ledger.apply(event("submit", "submit", 1, narrative_id="n1", order_id="o1", quantity=quantity,
                       entry_reference="100", stop_price="98", target_price="105",
                       allocation=allocation, cost_allowance="2"))
    return ledger


def fill(ledger, *, quantity="1", price="100", fee="1", seconds=2, event_id="entry"):
    ledger.apply(event(event_id, "entry_fill", seconds, order_id="o1", quantity=quantity, price=price, fee=fee))


def test_full_synthetic_lifecycle_cash_protection_and_persistent_narrative():
    ledger = funded()
    fill(ledger)
    ledger.apply(event("daily", "daily_objective", 3, narrative_id="n1", reference="supplied-daily-zone-event"))
    ledger.apply(event("partial", "exit_fill", 4, order_id="o1", quantity="0.4", price="103", fee="0.4", reason="supplied-partial"))
    assert ledger.positions["o1"].quantity == Decimal("0.6")
    assert ledger.positions["o1"].protection_required
    assert ledger.cash == Decimal("1010.6")
    ledger.apply(event("request", "protect_requested", 5, order_id="o1", stop_price="100.20", reference="explicit-D13-fixture-output"))
    assert ledger.positions["o1"].stop_price == Decimal("98")
    assert ledger.positions["o1"].protection_required
    ledger.apply(event("effective", "protect_applied", 6, order_id="o1", stop_price="100.20", reference="explicit-amendment-ack"))
    assert not ledger.positions["o1"].protection_required
    ledger.apply(event("exit", "exit_fill", 7, order_id="o1", quantity="0.6", price="100.10", fee="0.6", reason="adverse-stop-fill"))
    assert ledger.positions["o1"].quantity == 0
    assert ledger.positions["o1"].realized_net == Decimal("10.6")
    assert ledger.cash == Decimal("1010.6")
    assert ledger.narratives["n1"].locked and not ledger.narratives["n1"].resolved
    assert ledger.narratives["n1"].budget.allocated == Decimal("25")
    ledger.apply(event("resolve", "resolve", 8, narrative_id="n1", reference="original-target", reason="destination_reached"))
    assert ledger.narratives["n1"].resolved
    restored = SimulationLedger.restore(json.loads(json.dumps(ledger.snapshot())))
    assert restored.snapshot() == ledger.snapshot()
    assert restored.diagnostics() == ledger.diagnostics()


def test_split_entry_fills_average_and_partial_exit_accounting():
    ledger = funded()
    fill(ledger, quantity="0.4", fee="0.4")
    assert ledger.orders["o1"].status == "PARTIALLY_FILLED"
    fill(ledger, quantity="0.6", price="101", fee="0.6", seconds=3, event_id="entry-2")
    assert ledger.positions["o1"].average_entry == Decimal("100.6")
    assert ledger.positions["o1"].fees == 1
    assert ledger.orders["o1"].status == "FILLED"
    assert "actual_exposure_exceeds_allocation" in ledger.orders["o1"].flags
    ledger.apply(event("exit", "exit_fill", 4, order_id="o1", quantity="1", price="102", fee="1", reason="explicit-target-fill"))
    assert ledger.cash == Decimal("1012")
    assert ledger.narratives["n1"].budget.allocated == 25
    assert not ledger.narratives["n1"].resolved  # fill does not infer target resolution


def test_cancel_request_and_lock_do_not_erase_a_racing_fill():
    ledger = funded()
    ledger.apply(event("cancel-request", "cancel_requested", 2, order_id="o1"))
    ledger.apply(event("daily", "daily_objective", 3, narrative_id="n1", reference="daily"))
    fill(ledger, quantity="0.4", seconds=4)
    assert ledger.orders["o1"].status == "CANCEL_REQUESTED"
    assert "fill_after_narrative_lock" in ledger.orders["o1"].flags
    ledger.apply(event("cancel-ack", "cancelled", 5, order_id="o1"))
    assert ledger.positions["o1"].quantity == Decimal("0.4")
    assert ledger.narratives["n1"].budget.allocated == 25
    with pytest.raises(ValueError, match="no fillable"):
        fill(ledger, quantity="0.6", seconds=6, event_id="late")
    with pytest.raises(ValueError, match="locked"):
        ledger.apply(event("new", "submit", 6, narrative_id="n1", order_id="o2", quantity="0.1",
                           entry_reference="100", stop_price="98", target_price="105", allocation="3", cost_allowance="0"))


def test_cancelled_reserve_and_partial_profit_are_not_recycled():
    ledger = funded(total="25")
    ledger.apply(event("cancel", "cancelled", 2, order_id="o1"))
    with pytest.raises(ValueError, match="risk exceeded"):
        ledger.apply(event("new", "submit", 3, narrative_id="n1", order_id="o2", quantity="0.1",
                           entry_reference="100", stop_price="98", target_price="105", allocation="3", cost_allowance="0"))
    with pytest.raises(ValueError, match="replenished"):
        ledger.apply(event("budget-again", "budget", 3, narrative_id="n1", total="100"))


def test_declared_reserved_leg_shares_original_budget_without_new_strategy_permission():
    ledger = funded(total="50")
    ledger.apply(event("reserve-leg", "submit", 2, narrative_id="n1", order_id="o2", quantity="1",
                       entry_reference="99", stop_price="97", target_price="104", allocation="25", cost_allowance="2"))
    assert ledger.narratives["n1"].budget.allocated == 50
    assert len(ledger.orders) == 2  # explicitly supplied simulation, not ER07 signal


def test_event_idempotency_and_failure_are_atomic():
    ledger = funded()
    e = event("entry", "entry_fill", 2, order_id="o1", quantity="1", price="100", fee="1")
    assert ledger.apply(e)
    before = ledger.snapshot()
    assert not ledger.apply(e)
    with pytest.raises(ValueError, match="Conflicting"):
        ledger.apply(event("entry", "entry_fill", 2, order_id="o1", quantity="1", price="101", fee="1"))
    with pytest.raises(ValueError, match="held"):
        ledger.apply(event("oversell", "exit_fill", 3, order_id="o1", quantity="1.1", price="105", fee="0", reason="bad"))
    with pytest.raises(ValueError, match="Out-of-order"):
        ledger.apply(event("old", "daily_objective", 1, narrative_id="n1", reference="daily"))
    assert ledger.snapshot() == before
    assert ledger.cash == 999


@pytest.mark.parametrize("quantity,price,fee", [("0", "100", "0"), ("1.1", "100", "0"),
    ("0.15", "100", "0"), ("1", "100.001", "0"), ("1", "NaN", "0"), ("1", "100", "-1")])
def test_invalid_fills_leave_order_budget_and_cash_unchanged(quantity, price, fee):
    ledger = funded()
    before = ledger.snapshot()
    with pytest.raises(ValueError):
        fill(ledger, quantity=quantity, price=price, fee=fee)
    assert ledger.snapshot() == before and not ledger.positions


def test_unsupported_geometry_costs_and_missing_payload_fail_before_mutation():
    ledger = SimulationLedger(contract(), starting_cash="1000")
    ledger.apply(event("b", "budget", narrative_id="n", total="30"))
    before = ledger.snapshot()
    for stop, allowance in [("100", "2"), ("98", "20")]:
        with pytest.raises(ValueError):
            ledger.apply(event("s", "submit", 1, narrative_id="n", order_id="o", quantity="1",
                               entry_reference="100", stop_price=stop, target_price="105", allocation="25", cost_allowance=allowance))
    with pytest.raises(ValueError, match="fields"):
        ledger.apply(event("missing", "entry_fill", 1, order_id="o", quantity="1", price="100"))
    assert ledger.snapshot() == before


def test_protection_requires_request_and_effective_event_with_valid_entry_floor():
    ledger = funded()
    fill(ledger)
    before = ledger.snapshot()
    with pytest.raises(ValueError, match="match the pending"):
        ledger.apply(event("ack", "protect_applied", 3, order_id="o1", stop_price="100", reference="x"))
    with pytest.raises(ValueError, match="entry or beyond"):
        ledger.apply(event("bad", "protect_requested", 3, order_id="o1", stop_price="99", reference="x"))
    assert ledger.snapshot() == before
    ledger.apply(event("r", "protect_requested", 3, order_id="o1", stop_price="100", reference="x"))
    with pytest.raises(ValueError, match="already pending"):
        ledger.apply(event("r2", "protect_requested", 4, order_id="o1", stop_price="101", reference="x"))
    ledger.apply(event("ack", "protect_applied", 4, order_id="o1", stop_price="100", reference="x"))
    with pytest.raises(ValueError, match="entry or beyond"):
        ledger.apply(event("widen", "protect_requested", 5, order_id="o1", stop_price="99.99", reference="x"))


def test_mark_is_not_an_exit_and_snapshot_is_detached():
    ledger = funded()
    fill(ledger)
    snapshot = ledger.snapshot()
    result = ledger.diagnostics(Quote("TEST", T+timedelta(seconds=3), "90", "90.1", "fixture"))
    assert result["unrealized_gross"] == "-100"
    assert result["marked_equity_before_future_exit_costs"] == "899"
    assert ledger.positions["o1"].quantity == 1  # crossing SL does not invent a fill
    snapshot["events"].clear()
    assert len(ledger.events) == 3
    with pytest.raises(ValueError):
        ledger.diagnostics(Quote("OTHER", T+timedelta(seconds=3), "90", "90", "fixture"))
    with pytest.raises(ValueError):
        ledger.diagnostics(Quote("TEST", T, "90", "90", "fixture"))
    json.dumps(result, allow_nan=False)


def test_replay_prefix_agrees_with_full_journal_and_rejects_corruption():
    ledger = funded()
    fill(ledger, quantity="0.5", fee="0.5")
    prefix = ledger.snapshot()
    fill(ledger, quantity="0.5", fee="0.5", seconds=3, event_id="entry-2")
    full = ledger.snapshot()
    full["events"] = full["events"][:len(prefix["events"])]
    assert SimulationLedger.restore(full).snapshot() == prefix
    bad = ledger.snapshot()
    bad["events"].append(bad["events"][-1])
    with pytest.raises(ValueError, match="Duplicate"):
        SimulationLedger.restore(bad)
    bad = ledger.snapshot()
    bad["version"] = 999
    with pytest.raises(ValueError, match="Unsupported"):
        SimulationLedger.restore(bad)


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "0", "-1"])
def test_contract_rejects_invalid_units(bad):
    with pytest.raises(ValueError):
        contract(tick_size=bad)


def test_cost_inclusive_sizing_rounds_down_without_forcing_minimum():
    result = size_long(contract(), entry="100", stop="98", budget="25", fixed_cost="1", cost_per_quantity="2")
    assert result.quantity == Decimal("1.0") and result.estimated_loss == Decimal("23.0")
    assert size_long(contract(), entry="100", stop="98", budget="2", fixed_cost="1", cost_per_quantity="2") is None
    assert size_long(contract(), entry="100", stop="98", budget="1", fixed_cost="1", cost_per_quantity="0") is None
    assert size_long(contract(quantity_max="0.5"), entry="100", stop="98", budget="100", fixed_cost="0", cost_per_quantity="0").quantity == Decimal("0.5")
    with pytest.raises(ValueError):
        size_long(contract(), entry="100", stop="100", budget="25", fixed_cost="0", cost_per_quantity="0")


def test_event_requires_explicit_source_naive_utc_and_finite_json():
    with pytest.raises(ValueError):
        LedgerEvent.create("x", T.replace(tzinfo=timezone.utc), "budget", source="test", narrative_id="n", total="1")
    with pytest.raises(ValueError):
        LedgerEvent.create("x", T, "budget", source="", narrative_id="n", total="1")
    with pytest.raises(ValueError):
        LedgerEvent.create("x", T, "budget", source="test", narrative_id="n", total=float("nan"))


def test_rejected_protection_does_not_fake_success_and_can_be_explicitly_retried():
    ledger = funded()
    fill(ledger)
    ledger.apply(event("p", "exit_fill", 3, order_id="o1", quantity="0.5", price="103", fee="0.5", reason="partial"))
    ledger.apply(event("r", "protect_requested", 4, order_id="o1", stop_price="100", reference="fixture"))
    ledger.apply(event("no", "protect_rejected", 5, order_id="o1", reference="explicit-rejection"))
    assert ledger.positions["o1"].protection_required
    assert ledger.positions["o1"].stop_price == 98
    assert ledger.orders["o1"].pending_stop is None
    ledger.apply(event("r2", "protect_requested", 6, order_id="o1", stop_price="100.1", reference="fixture-2"))
    ledger.apply(event("ack", "protect_applied", 7, order_id="o1", stop_price="100.1", reference="explicit-ack"))
    assert not ledger.positions["o1"].protection_required
    assert SimulationLedger.restore(ledger.snapshot()).diagnostics() == ledger.diagnostics()


def test_locked_asset_cannot_be_reengaged_by_relabelling_narrative():
    ledger = funded()
    ledger.apply(event("daily", "daily_objective", 2, narrative_id="n1", reference="daily"))
    ledger.apply(event("other-budget", "budget", 3, narrative_id="n2", total="30"))
    with pytest.raises(ValueError, match="Asset is locked"):
        ledger.apply(event("other-entry", "submit", 4, narrative_id="n2", order_id="o2", quantity="1",
                           entry_reference="100", stop_price="98", target_price="105", allocation="25", cost_allowance="2"))
    assert ledger.narratives["n2"].budget.allocated == 0
    assert len(ledger.orders) == 1


def test_partial_profit_does_not_restore_spent_original_allocation():
    ledger = funded(total="25")
    fill(ledger)
    ledger.apply(event("profit", "exit_fill", 3, order_id="o1", quantity="0.5", price="110", fee="0", reason="partial"))
    assert ledger.cash > 1000 and not ledger.narratives["n1"].locked
    with pytest.raises(ValueError, match="risk exceeded"):
        ledger.apply(event("recycle", "submit", 4, narrative_id="n1", order_id="o2", quantity="0.1",
                           entry_reference="100", stop_price="98", target_price="105", allocation="3", cost_allowance="0"))


def test_entry_fill_after_reduction_preserves_accounting_and_flags_reconciliation():
    ledger = funded()
    fill(ledger, quantity="0.5", fee="0.5")
    ledger.apply(event("reduce", "exit_fill", 3, order_id="o1", quantity="0.5", price="102", fee="0.5", reason="full-exit-request"))
    assert ledger.positions["o1"].quantity == 0
    fill(ledger, quantity="0.5", price="101", fee="0.5", seconds=4, event_id="racing-remainder")
    position = ledger.positions["o1"]
    assert position.quantity == Decimal("0.5") and position.average_entry == 101
    assert position.realized_gross == 10 and position.fees == Decimal("1.5")
    assert ledger.cash == Decimal("1008.5") and position.protection_required
    assert "entry_fill_after_reduction" in ledger.orders["o1"].flags


def test_contract_and_initial_cash_cannot_change_after_journal_creation():
    ledger = funded()
    with pytest.raises(AttributeError):
        ledger.starting_cash = Decimal("1")
    with pytest.raises(AttributeError):
        ledger.contract = contract(cash_per_price_unit="999")


def test_adverse_stop_fill_beyond_budget_is_recorded_not_capped():
    ledger = funded()
    fill(ledger)
    ledger.apply(event("gap-stop", "exit_fill", 3, order_id="o1", quantity="1", price="90", fee="1", reason="supplied-gap-fill"))
    assert ledger.cash == 898
    assert ledger.positions["o1"].realized_net == -102
    assert "realized_loss_exceeds_allocation" in ledger.orders["o1"].flags


def test_small_residual_is_flagged_without_inventing_full_exit():
    ledger = SimulationLedger(contract(quantity_min="0.2"), starting_cash="1000")
    ledger.apply(event("b", "budget", narrative_id="n", total="25"))
    ledger.apply(event("s", "submit", 1, narrative_id="n", order_id="o1", quantity="1",
                       entry_reference="100", stop_price="98", target_price="105", allocation="25", cost_allowance="2"))
    fill(ledger)
    ledger.apply(event("p", "exit_fill", 3, order_id="o1", quantity="0.9", price="103", fee="0.9", reason="explicit-reduction"))
    assert ledger.positions["o1"].quantity == Decimal("0.1")
    assert "residual_below_minimum" in ledger.orders["o1"].flags
    assert ledger.positions["o1"].protection_required


def test_typed_plan_handoff_validates_time_asset_and_complete_parameters():
    from dataclasses import replace
    from trading.model2_stage3 import SimulationOrderPlan
    plan = SimulationOrderPlan("TEST", "n", "o", T, "explicit-fixture-not-route-approval",
                               "1", "100", "98", "105", "25", "2")
    ledger = SimulationLedger(contract(), starting_cash="1000")
    ledger.apply(event("b", "budget", narrative_id="n", total="25"))
    before = ledger.snapshot()
    for bad in (replace(plan, asset="OTHER"), replace(plan, known_at=T+timedelta(seconds=2))):
        with pytest.raises(ValueError, match="Wrong asset or future"):
            ledger.submit_plan(bad, event_id="s", at_utc=T+timedelta(seconds=1))
    assert ledger.snapshot() == before
    assert ledger.submit_plan(plan, event_id="s", at_utc=T+timedelta(seconds=1))
    assert not ledger.submit_plan(plan, event_id="s", at_utc=T+timedelta(seconds=1))
    assert ledger.orders["o"].quantity == 1
    assert ledger.narratives["n"].budget.allocated == 25
    assert SimulationLedger.restore(ledger.snapshot()).snapshot() == ledger.snapshot()
    corrupt = ledger.snapshot()
    corrupt["events"][-1]["payload"]["known_at"] = (T+timedelta(days=1)).isoformat()
    with pytest.raises(ValueError, match="future"):
        SimulationLedger.restore(corrupt)
    with pytest.raises(ValueError):
        replace(plan, stop_price=None)
    with pytest.raises(ValueError):
        replace(plan, target_price="99")
