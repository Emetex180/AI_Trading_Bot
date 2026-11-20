"""Complete Model 2 route contracts: both directions, still fail-closed."""
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from trading.model2_policy import GapEvidence
from trading.model2_stage3 import (
    CompleteRoutePlanner, ER01CompleteEvaluator, ER02CompleteEvaluator,
    ER03CompleteEvaluator, LedgerEvent, LinearContract, Model2RouteCandidate,
    PolicyBinding, PolicyPorts, PolicyVerdict, Quote, RouteContextEvidence,
    RouteLifecycle, RouteLifecycleEvent, RouteLocationEvidence, SimulationLedger,
    SuppliedRoutePlanInputs, candidate_from_stage2, entry_events_from_plan,
    route_boundaries,
)

T = datetime(2026, 1, 6, 12, 30)  # 07:30 New York, inside NY AM


def contract():
    return LinearContract("XAUUSD", "USD", "0.01", "0.1", "0.1", "10", "10",
                          "synthetic-directional-contract")


def gap(direction):
    return GapEvidence(direction, 96.0, 97.0, T - timedelta(minutes=25),
                       T - timedelta(minutes=20), "supplied-opposing-gap", "M5", 98.0)


def context(direction):
    return RouteContextEvidence(
        "XAUUSD", T - timedelta(hours=1), T + timedelta(hours=1), "80", "120",
        (("prior-day-destination", "110" if direction == "buy" else "90"),),
        "outcome-blind-context-fixture")


def location(route_id, direction):
    role = {"ER02": "DIRECTIONAL_FVG", "ER03": "INVERSION_FVG"}[route_id]
    gap_direction = (
        ("bullish" if direction == "buy" else "bearish")
        if route_id == "ER02" else
        ("bearish" if direction == "buy" else "bullish"))
    if direction == "buy":
        lower, upper = ("94", "96") if route_id == "ER02" else ("96", "97")
    else:
        lower, upper = ("104", "106") if route_id == "ER02" else ("103", "104")
    known = T - timedelta(minutes=4) if route_id == "ER02" else T - timedelta(minutes=20)
    return RouteLocationEvidence(
        f"{route_id}-{direction}-location", role, gap_direction, lower, upper,
        known, "selected-location-fixture")


def candidate(route_id, direction):
    p = Decimal("95") if direction == "buy" else Decimal("105")
    extreme = Decimal("90") if direction == "buy" else Decimal("110")
    values = dict(
        observation_id=f"{route_id}-{direction}", asset="XAUUSD", direction=direction,
        observed_at_utc=T, purge_closed_at_utc=T - timedelta(minutes=15),
        original_p=p, structural_extreme=extreme, origin_id="origin",
        cisd_at_utc=T - timedelta(minutes=5),
        opposing_gap=gap("bearish" if direction == "buy" else "bullish"),
    )
    if route_id == "ER01":
        return Model2RouteCandidate.er01(**values)
    values["location"] = location(route_id, direction)
    if route_id == "ER02":
        return Model2RouteCandidate.er02(**values)
    values.update(
        g_cleared_at_utc=T - timedelta(minutes=2),
        g_validation_close=("98" if direction == "buy" else "102"))
    return Model2RouteCandidate.er03(**values)


def quote(route_id, direction):
    if route_id == "ER01":
        return Quote("XAUUSD", T + timedelta(seconds=1),
                     "94.90" if direction == "buy" else "105.00",
                     "95.00" if direction == "buy" else "105.10", "fixture")
    zone = location(route_id, direction)
    middle = (zone.lower + zone.upper) / 2
    return Quote("XAUUSD", T + timedelta(seconds=1), middle - Decimal("0.05"),
                 middle + Decimal("0.05"), "fixture")


def evaluator(route_id, *, resolved=False):
    cls = {"ER01": ER01CompleteEvaluator, "ER02": ER02CompleteEvaluator,
           "ER03": ER03CompleteEvaluator}[route_id]
    if not resolved:
        return cls()
    allow = lambda candidate, market: PolicyVerdict(
        True, market.at_utc, "explicit-test-verdict", "test-only resolved port")
    ports = PolicyPorts(
        tuple(PolicyBinding(key, allow) for key, _ in route_boundaries(route_id)),
        research_id=route_id)
    return cls(ports)


@pytest.mark.parametrize("route_id", ["ER01", "ER02", "ER03"])
@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_all_routes_observe_complete_bullish_and_bearish_setups(route_id, direction):
    result = evaluator(route_id, resolved=True).evaluate(
        candidate(route_id, direction), quote(route_id, direction), context(direction))
    assert result.route_id == route_id and result.direction == direction
    assert result.observation_complete and result.policy_complete and result.eligible
    assert not result.executable and not result.as_dict()["signals"]
    assert f"route_contract_non_executable:{route_id}" in result.holds


@pytest.mark.parametrize("route_id", ["ER01", "ER02", "ER03"])
@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_unresolved_route_decisions_remain_visible_and_fail_closed(route_id, direction):
    result = evaluator(route_id).evaluate(
        candidate(route_id, direction), quote(route_id, direction), context(direction))
    assert result.observation_complete and not result.policy_complete
    assert len([item for item in result.policy_blockers if item.startswith("unresolved:")]) \
        == len(route_boundaries(route_id))
    with pytest.raises(ValueError, match="remains non-executable"):
        evaluator(route_id).submit_candidate(
            candidate(route_id, direction), quote(route_id, direction), context(direction))


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_er01_requires_actual_later_original_p_retracement(direction):
    market = quote("ER01", direction)
    away = Quote("XAUUSD", market.at_utc,
                 "96" if direction == "buy" else "103",
                 "96.1" if direction == "buy" else "103.1", "away")
    result = evaluator("ER01", resolved=True).evaluate(
        candidate("ER01", direction), away, context(direction))
    assert "no_subsequent_original_P_retracement" in result.input_blockers


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_er02_rejects_preavailability_and_wrong_directional_gap(direction):
    c = candidate("ER02", direction)
    with pytest.raises(ValueError, match="direction"):
        Model2RouteCandidate.er02(**{
            **{name: getattr(c, name) for name in c.__dataclass_fields__
               if name != "route_id"},
            "location": RouteLocationEvidence(
                "wrong", "DIRECTIONAL_FVG",
                "bearish" if direction == "buy" else "bullish", "94", "96",
                T - timedelta(minutes=4), "wrong-direction"),
        })
    early = Quote("XAUUSD", T - timedelta(minutes=5), "94.5", "94.6", "early")
    with pytest.raises(ValueError, match="older than candidate"):
        evaluator("ER02").evaluate(c, early, context(direction))


@pytest.mark.parametrize("direction,bad_close", [("buy", "97"), ("sell", "103")])
def test_er03_requires_strict_completed_far_g_close(direction, bad_close):
    c = candidate("ER03", direction)
    c = Model2RouteCandidate.er03(**{
        **{name: getattr(c, name) for name in c.__dataclass_fields__
           if name != "route_id"},
        "g_validation_close": bad_close,
    })
    result = evaluator("ER03", resolved=True).evaluate(
        c, quote("ER03", direction), context(direction))
    assert "far_G_completed_close_not_validated" in result.input_blockers


@pytest.mark.parametrize("route_id", ["ER01", "ER02", "ER03"])
@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_explicit_buy_sell_plan_is_complete_but_never_released(route_id, direction):
    assessment = evaluator(route_id, resolved=True).evaluate(
        candidate(route_id, direction), quote(route_id, direction), context(direction))
    inputs = SuppliedRoutePlanInputs(
        T, "95" if direction == "buy" else "105",
        "90" if direction == "buy" else "110",
        "110" if direction == "buy" else "90",
        "100", "1", "1", "LIMIT", "ask" if direction == "buy" else "bid",
        T + timedelta(hours=1), "explicit-test-primitives")
    result = CompleteRoutePlanner(contract()).plan(
        assessment=assessment, inputs=inputs, narrative_id=f"n-{route_id}-{direction}",
        order_id=f"o-{route_id}-{direction}")
    assert result.draft_complete and result.plan.direction == direction
    assert not result.executable and not result.as_dict()["submit_events"]
    assert f"route_contract_non_executable:{route_id}" in result.blockers


def test_direction_aware_ledger_accounts_sell_partial_protection_and_close():
    c = contract()
    ledger = SimulationLedger(c, starting_cash="1000")
    plan = CompleteRoutePlanner(c).plan(
        assessment=evaluator("ER03", resolved=True).evaluate(
            candidate("ER03", "sell"), quote("ER03", "sell"), context("sell")),
        inputs=SuppliedRoutePlanInputs(
            T, "105", "110", "90", "100", "1", "1", "LIMIT", "bid",
            T + timedelta(hours=1), "explicit-sell-fixture"),
        narrative_id="n-sell", order_id="o-sell").plan
    ledger.apply_batch(entry_events_from_plan(
        plan, event_id="activate", at_utc=T + timedelta(seconds=1),
        narrative_total="100"))
    ledger.apply(LedgerEvent.create(
        "entry", T + timedelta(seconds=2), "entry_fill", source="fixture",
        order_id="o-sell", quantity=str(plan.quantity), price="105", fee="1"))
    partial = Decimal("0.9")
    ledger.apply(LedgerEvent.create(
        "partial", T + timedelta(seconds=3), "exit_fill", source="fixture",
        order_id="o-sell", quantity=str(partial), price="100", fee="0.5",
        reason="explicit-partial"))
    assert ledger.positions["o-sell"].protection_required
    ledger.apply(LedgerEvent.create(
        "protect-request", T + timedelta(seconds=4), "protect_requested",
        source="fixture", order_id="o-sell", stop_price="104",
        reference="entry-or-beyond-for-sell"))
    ledger.apply(LedgerEvent.create(
        "protect-ack", T + timedelta(seconds=5), "protect_applied",
        source="fixture", order_id="o-sell", stop_price="104",
        reference="entry-or-beyond-for-sell"))
    remainder = plan.quantity - partial
    ledger.apply(LedgerEvent.create(
        "close", T + timedelta(seconds=6), "exit_fill", source="fixture",
        order_id="o-sell", quantity=str(remainder), price="95", fee="0.5",
        reason="explicit-full-exit"))
    position = ledger.positions["o-sell"]
    assert position.direction == "sell" and position.quantity == 0
    assert position.realized_gross > 0 and not position.protection_required
    assert SimulationLedger.restore(ledger.snapshot()).snapshot() == ledger.snapshot()


@pytest.mark.parametrize("route_id", ["ER01", "ER02", "ER03"])
@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_route_lifecycle_is_separate_and_requires_valid_transitions(route_id, direction):
    life = RouteLifecycle(route_id, direction)
    kinds = ["confirm", "submit", "partial_fill", "full_fill", "partial_exit",
             "protection_requested", "protection_applied", "position_closed",
             "destination_reached"]
    for index, kind in enumerate(kinds):
        assert life.apply(RouteLifecycleEvent(
            f"{route_id}-{direction}-{kind}", T + timedelta(seconds=index),
            kind, "explicit-lifecycle-fixture"))
    assert life.state == "RESOLVED"
    with pytest.raises(ValueError, match="Terminal"):
        life.apply(RouteLifecycleEvent(
            "late", T + timedelta(minutes=1), "confirm", "fixture"))


def test_stage2_public_observation_bridge_never_selects_er02_gap_implicitly():
    from test_model2_stage3 import observed

    engine, _legacy_candidate, market = observed()
    observation = engine.observations("buy")
    er01 = candidate_from_stage2(
        "ER01", "TEST", observation, as_of_utc=market.at_utc)
    assert er01.route_id == "ER01" and er01.direction == "buy"
    er02 = candidate_from_stage2(
        "ER02", "TEST", observation, as_of_utc=market.at_utc)
    assert er02.route_id == "ER02" and er02.location is None
    result = ER02CompleteEvaluator().evaluate(
        er02, market,
        RouteContextEvidence(
            "TEST", market.at_utc - timedelta(minutes=1),
            market.at_utc + timedelta(minutes=1), "50", "80",
            (("destination", "75"),), "fixture"))
    assert "selected_directional_FVG_missing" in result.input_blockers


@pytest.mark.parametrize("route_id", ["ER01", "ER02", "ER03"])
@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_each_route_direction_has_explicit_terminal_invalidation(route_id, direction):
    life = RouteLifecycle(route_id, direction)
    life.apply(RouteLifecycleEvent(
        "invalid", T, "invalidate", "explicit-invalidating-evidence"))
    assert life.state == "INVALIDATED"
    with pytest.raises(ValueError, match="Terminal"):
        life.apply(RouteLifecycleEvent(
            "late-confirm", T + timedelta(seconds=1), "confirm", "fixture"))


def test_cancelled_partial_order_keeps_position_lifecycle_open():
    life = RouteLifecycle("ER03", "sell")
    for index, kind in enumerate(("confirm", "submit", "partial_fill", "cancel")):
        life.apply(RouteLifecycleEvent(
            kind, T + timedelta(seconds=index), kind, "fixture"))
    assert life.state == "OPEN"
    life.apply(RouteLifecycleEvent(
        "close", T + timedelta(seconds=5), "position_closed", "fixture"))
    assert life.state == "CLOSED"


def test_lifecycle_rejects_protection_without_executed_partial():
    life = RouteLifecycle("ER02", "buy")
    life.apply(RouteLifecycleEvent("c", T, "confirm", "fixture"))
    life.apply(RouteLifecycleEvent("s", T + timedelta(seconds=1), "submit", "fixture"))
    life.apply(RouteLifecycleEvent("f", T + timedelta(seconds=2), "full_fill", "fixture"))
    with pytest.raises(ValueError, match="Invalid ER02 lifecycle transition"):
        life.apply(RouteLifecycleEvent(
            "p", T + timedelta(seconds=3), "protection_requested", "fixture"))
