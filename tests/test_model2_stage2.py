"""v0.5 Stage 2: confirmed observations and explicit route holds, never fills.

All candles/context are synthetic. No detector, stop/target policy or live
management is inferred from these fixtures. Run via tools/model2_safe_tests.py.
"""
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path

import pytest

from test_model2 import ASSET, _settings, _strategy, _feed, history, confirmation
from test_model2_reconstruction import context
from trading.model2_policy import (
    ENTRY_ROUTES, RULESET, SPEC_SHA256, IMPLEMENTATION_SPEC_VERSION,
    IMPLEMENTATION_SPEC_SHA256, GapEvidence, Model2Policy,
    entry_route_policies, entry_route_policy, execution_blockers,
)

RESEARCH_ROUTES = ("ER01", "ER01b", "ER02", "ER03", "ER04", "ER05", "ER06", "ER07")


def directional_context(direction="buy"):
    ctx = context()
    if direction == "buy":
        return ctx
    gap = ctx.gaps[0]
    return replace(ctx, range_low=200-ctx.range_high, range_high=200-ctx.range_low,
        gaps=(replace(gap, direction="bullish", lower=200-gap.upper,
                      upper=200-gap.lower, associated_open=200-gap.associated_open),))


def observed_engine(direction="buy", **settings):
    engine = _strategy(**settings)
    engine.set_context(directional_context(direction))
    engine.warm(history(direction))
    assert engine.pending_setups == 1
    return engine


def contact(engine, direction, long_price, seconds=1):
    at = engine._as_of_utc + timedelta(seconds=seconds)
    price = long_price if direction == "buy" else 200-long_price
    bid, ask = (price-0.1, price) if direction == "buy" else (price, price+0.1)
    assert engine.feed_quote(t_utc=at, bid=bid, ask=ask) == []
    return engine.observations(direction)["entry_observation"]


@pytest.mark.parametrize("research_id", RESEARCH_ROUTES)
def test_each_family_or_variation_has_explicit_non_executable_requirements(research_id):
    policy = entry_route_policy(research_id)
    assert policy.research_id == research_id
    assert not policy.executable
    assert policy.unresolved_requirements
    assert policy.status == ("excluded" if research_id == "ER06" else "blocked")
    assert bool(policy.confirmed_sequence) == (research_id != "ER06")
    with pytest.raises(FrozenInstanceError):
        policy.status = "enabled"


def test_v05_reference_does_not_migrate_existing_observation_snapshots():
    path = Path(__file__).resolve().parents[1] / (
        "research/model_2_reconstruction/consolidated_specification_v0.5_2026-11-09.md")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == IMPLEMENTATION_SPEC_SHA256
    assert IMPLEMENTATION_SPEC_VERSION == "0.5"
    assert RULESET == "model2-v0.3-observation"
    assert SPEC_SHA256 == "f07f9221ebdf2e71ff464192716127579cc7fccf4747fdf2c0010ec412d83853"
    assert ENTRY_ROUTES == ("purge_open", "directional_fvg", "inversion_fvg", "later_narrative")
    assert tuple(p.research_id for p in entry_route_policies()) == RESEARCH_ROUTES


def test_original_associated_directional_and_inversion_locations_are_not_merged():
    assert [entry_route_policy(r).location for r in RESEARCH_ROUTES[:4]] == [
        "original_P", "associated_D", "confirmed_directional_gap", "validated_opposing_gap"]
    assert entry_route_policy("ER01b").runtime_route is None
    assert "provisional" in entry_route_policy("ER01b").unresolved_requirements[0]
    assert "selected_directional_FVG_confirmed_and_available" in entry_route_policy("ER02").confirmed_sequence
    assert "completed_body_close_beyond_selected_far_G_boundary" in entry_route_policy("ER03").confirmed_sequence
    assert any("A1_A2" in text for text in entry_route_policy("ER02").unresolved_requirements)
    assert any("UD-06" in text for text in entry_route_policy("ER06").unresolved_requirements)
    assert entry_route_policy("ER07").family == "reserved_risk_variation"
    with pytest.raises(ValueError, match="Unknown"):
        entry_route_policy("ANY_confirmation")
    with pytest.raises(ValueError, match="Unknown"):
        Model2Policy.from_settings(_settings(model_2_entry_routes=["personal_support_candle"]), ASSET)


@pytest.mark.parametrize("direction", ["buy", "sell"])
@pytest.mark.parametrize("route", ENTRY_ROUTES)
def test_requested_route_and_master_do_not_override_its_exact_blockers(direction, route):
    engine = observed_engine(direction, model_2_rules_approved=True,
                             model_2_entry_routes=[route], auto_trading_override=True)
    assert _feed(engine, confirmation(direction)) == []
    setup = engine._setups[direction]
    assert setup.confirmation and setup.gap_cleared_at and setup.associated_open_cleared_at
    before = engine.consumption_state()
    obs = engine.observations(direction)
    policies = obs["entry_route_policies"]
    assert len(policies) == 8 and all(not p["executable"] for p in policies)
    assert [p["runtime_route"] for p in policies if p["requested"]] == [route]
    assert all(p["unresolved_requirements"] for p in policies)
    assert obs["implementation_spec_sha256"] == IMPLEMENTATION_SPEC_SHA256
    assert obs["spec_sha256"] == SPEC_SHA256
    assert engine._build_signal(setup, confirmation(direction)[-1]) is None
    assert engine._finish_entry(setup, confirmation(direction)[-1], 75) is None
    assert setup.stop_price is None and setup.destinations  # no fabricated SL or selected TP
    assert engine.consumption_state() == before  # diagnostics do not migrate durable state
    json.dumps(obs, allow_nan=False)
    assert engine.policy.blockers() == execution_blockers()


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_gap_retest_is_not_P_return_and_D_wick_is_not_body_confirmation(direction):
    engine = observed_engine(direction)
    assert _feed(engine, confirmation(direction, o=64, h=66, l=63, cl=66)) == []
    setup = engine._setups[direction]
    assert setup.confirmation and setup.gap_cleared_at is None
    # G=70, D=72 in the long fixture. Equality/wicks do not clear either.
    bars = confirmation(direction, mm=20, o=66, h=73, l=66, cl=70)
    assert _feed(engine, bars[:4]) == []
    assert setup.gap_cleared_at is None and setup.associated_open_cleared_at is None
    assert _feed(engine, bars[4:]) == []
    assert setup.gap_cleared_at is None and setup.associated_open_cleared_at is None
    assert _feed(engine, confirmation(direction, mm=25, o=70, h=73, l=68, cl=71)) == []
    cleared = setup.gap_cleared_at
    assert cleared is not None and setup.associated_open_cleared_at is None
    gap_retest = contact(engine, direction, 69)
    assert gap_retest["inside_opposing_gap"]
    assert not gap_retest["at_purge_open"] and not gap_retest["at_associated_open"]
    at_D = contact(engine, direction, 72)
    assert at_D["at_associated_open"] and not at_D["at_purge_open"]
    assert setup.associated_open_cleared_at is None  # a quote does not close a candle
    at_P = contact(engine, direction, 65)
    assert at_P["at_purge_open"] and not at_P["inside_opposing_gap"]
    assert not at_P["executable"] and setup.gap_cleared_at == cleared
    assert _feed(engine, confirmation(direction, mm=30, o=71, h=74, l=69, cl=74)) == []
    assert setup.associated_open_cleared_at is not None
    assert setup.gap_cleared_at == cleared
    assert engine.entry_blockers(direction)


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_directional_gap_contact_needs_confirmed_available_evidence(direction):
    engine = observed_engine(direction)
    assert _feed(engine, confirmation(direction)) == []
    known = engine._as_of_utc + timedelta(minutes=5)
    lower, upper = (68, 70) if direction == "buy" else (130, 132)
    gap = GapEvidence("bullish" if direction == "buy" else "bearish", lower, upper,
                      known-timedelta(minutes=5), known, "synthetic-directional-evidence")
    ctx = directional_context(direction)
    engine.set_context(replace(ctx, known_at=known, valid_until=known+timedelta(minutes=5),
                               gaps=ctx.gaps+(gap,)))
    unavailable = contact(engine, direction, 69)
    assert unavailable["inside_directional_gaps"] == []
    assert engine.observations(direction)["directional_gap_observations"] == []
    assert _feed(engine, confirmation(direction, mm=20)) == []
    available = contact(engine, direction, 69)
    assert available["inside_opposing_gap"]  # overlapping zones remain separately identified
    assert len(available["inside_directional_gaps"]) == 1
    assert available["inside_directional_gaps"][0]["source"] == gap.source
    assert not available["executable"]
    assert engine.observations(direction)["directional_gap_observations"]
    at = known+timedelta(minutes=5)  # supplied context expiry, not invented narrative expiry
    price = 69 if direction == "buy" else 131
    assert engine.feed_quote(t_utc=at, bid=price, ask=price) == []
    assert engine.observations(direction)["entry_observation"]["inside_directional_gaps"] == []
    assert engine.pending_setups == 1


@pytest.mark.parametrize("kind", ["before_CISD", "wrong_timeframe", "wrong_direction"])
def test_unqualified_directional_evidence_does_not_become_entry_area(kind):
    engine = observed_engine()
    _feed(engine, confirmation())
    confirmed = engine._as_of_utc
    gap = GapEvidence("bullish", 68, 70, confirmed-timedelta(minutes=5), confirmed,
                      "synthetic-unqualified")
    if kind == "before_CISD":
        gap = replace(gap, formed_at=gap.formed_at-timedelta(minutes=5),
                      known_at=gap.known_at-timedelta(minutes=5))
    elif kind == "wrong_timeframe":
        gap = replace(gap, timeframe="M1")
    else:
        gap = replace(gap, direction="bearish")
    engine.set_context(replace(context(), known_at=confirmed, gaps=(gap,)))
    obs = contact(engine, "buy", 69)
    assert obs["inside_directional_gaps"] == []
    assert engine.entry_blockers("buy")


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_G_before_D_observation_and_risk_survive_restart_without_new_authority(direction):
    engine = observed_engine(direction, model_2_entry_routes=list(ENTRY_ROUTES),
                             model_2_rules_approved=True)
    first = confirmation(direction, o=64, h=66, l=63, cl=66)
    second = confirmation(direction, mm=20, o=66, h=73, l=66, cl=71)
    assert _feed(engine, first+second) == []
    engine.reserve_simulated_risk(direction, total="1", amount="0.7")
    snapshot = json.loads(json.dumps(engine.consumption_state()))
    restored = _strategy(model_2_entry_routes=list(ENTRY_ROUTES), model_2_rules_approved=True)
    restored.restore_consumption(snapshot)
    restored.warm(history(direction)+first+second)
    assert restored.consumption_state() == snapshot
    setup = restored._setups[direction]
    assert setup.gap_cleared_at is not None and setup.associated_open_cleared_at is None
    assert not restored.observations(direction)["executable"]
    assert _feed(restored, second) == []
    assert restored.consumption_state() == snapshot
    assert contact(restored, direction, 69)["inside_opposing_gap"]
    assert not restored.observations(direction)["entry_observation"]["at_purge_open"]
    restored.reserve_simulated_risk(direction, total="1", amount="0.3")
    with pytest.raises(ValueError, match="exceeded"):
        restored.reserve_simulated_risk(direction, total="1", amount="0.01")
    assert restored.pending_setups == 1 and restored.entry_blockers(direction)


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_reserved_risk_cannot_be_added_after_daily_objective_or_recycled_after_partial(direction):
    engine = observed_engine(direction)
    _feed(engine, confirmation(direction))
    engine.reserve_simulated_risk(direction, total="1", amount="0.7")
    at = engine._as_of_utc
    assert engine.record_simulated_event(direction, event_id="daily", kind="daily_objective_reached", at_utc=at)
    assert not engine.record_simulated_event(direction, event_id="daily", kind="daily_objective_reached", at_utc=at)
    with pytest.raises(ValueError, match="locked"):
        engine.reserve_simulated_risk(direction, total="1", amount="0.3")
    engine.record_simulated_event(direction, event_id="partial", kind="partial_executed", at_utc=at)
    engine.record_simulated_event(direction, event_id="exit", kind="protective_exit", at_utc=at)
    obs = engine.observations(direction)
    assert obs["locked"] and obs["protection_required"] and obs["stop_price"] is None
    assert obs["risk_budget"]["allocated"] == "0.7"
    assert all(event["source"] == "simulation" for event in obs["events"].values())
    assert len(obs["events"]) == 3
    assert not contact(engine, direction, 65)["executable"]
    assert all(not p["executable"] for p in engine.observations(direction)["entry_route_policies"])


@pytest.mark.parametrize("month,offset", [(1, 5), (7, 4)])
@pytest.mark.parametrize("hour,minute,key", [
    (5, 59, "m2_london"), (6, 0, ""), (7, 0, "m2_ny_am"),
    (16, 59, "m2_ny_pm"), (17, 0, ""), (20, 0, "m2_asian"),
])
def test_stage2_keeps_existing_DST_aware_session_boundaries(month, offset, hour, minute, key):
    from trading import model2_sessions as sessions, time_utils as tu
    ny = datetime(2026, month, 6, hour, minute)
    utc = tu.ny_to_utc(ny)
    assert utc-ny == timedelta(hours=offset)
    assert tu.utc_to_ny(utc) == ny
    assert sessions.session_key_at(ny) == key
    assert all(not p.executable for p in entry_route_policies())


def test_overlapping_originating_levels_hold_original_narrative_instead_of_selecting_winner():
    engine = observed_engine()
    _feed(engine, confirmation())
    original = engine.observations("buy")["observation_id"]
    # Cross multiple unconsumed highs: no furthest/newest or opposite setup default.
    assert _feed(engine, confirmation(mm=20, o=80, h=125, l=79, cl=124)) == []
    assert "competing_purge_levels_Q20" in engine.entry_blockers("buy")
    assert engine.observations("buy")["observation_id"] == original
    assert engine.pending_setups == 1
    assert engine._setups["buy"].stop_price is None


def test_restart_and_repeated_poll_do_not_persist_v05_diagnostics_as_signals():
    from test_model2 import _repo
    from test_model2_lifecycle import scanner, quote
    repo = _repo()
    first = scanner(repo, live_quotes=True)
    first.engine.set_context(context())
    first.warm(history()+confirmation())
    q = quote()
    assert first.feed_quote(q, now_utc=q["time_utc"]) == 0
    events = len(repo.recent_events_by_source(first._state_source, limit=1000))
    assert not first.engine.observations("buy")["entry_route_policies"][0]["executable"]
    first._persist_consumption()
    assert len(repo.recent_events_by_source(first._state_source, limit=1000)) == events
    second = scanner(repo, live_quotes=True)
    second.warm(history()+confirmation())
    assert second.step(confirmation()) == 0
    assert second.feed_quote(q, now_utc=q["time_utc"]) == 0
    assert second.feed_quote(q, now_utc=q["time_utc"]) == 0
    assert len(repo.recent_events_by_source(first._state_source, limit=1000)) == events
    assert repo.count_signals() == 0 and repo.recent_trades() == []
    snapshot = second.engine.consumption_state()
    assert snapshot["version"] == 2 and snapshot["ruleset"] == RULESET
    assert "entry_route_policies" not in snapshot
