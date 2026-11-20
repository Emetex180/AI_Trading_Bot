"""v0.3 evidence-derived observations; no executable route while Q03/Q11 are open."""
from dataclasses import replace
from datetime import date, datetime, timedelta
import json

import pytest

from test_model2 import (ASSET, MON, TUE, _settings, _strategy, _feed, _session,
                         _q, history, confirmation, ready, mirror)
from trading import model2_sessions as m2, time_utils as tu
from trading.model2 import ENTRY_BLOCKED, INVALIDATED, Model2Strategy
from trading.model2_policy import (ENTRY_ROUTES, SPEC_SHA256, GapEvidence,
                                   Model2Context, Model2Policy, execution_blockers)


def context(*, lower=68, upper=70, associated=72, timeframe="M5"):
    known = tu.ny_to_utc(datetime(2026, 1, TUE, 6, 55))
    gap = GapEvidence("bearish", lower, upper, known - timedelta(minutes=5),
                      known, "synthetic-Q12-evidence", timeframe, associated)
    return Model2Context("TEST", known, known + timedelta(days=1), "synthetic-context",
                         50, 110, (gap,))


@pytest.mark.parametrize("direction", ["buy", "sell"])
@pytest.mark.parametrize("route", ENTRY_ROUTES)
def test_unresolved_routes_cannot_be_enabled_by_configuration(direction, route):
    engine = ready(direction, model_2_entry_routes=[route], model_2_rules_approved=True)
    assert _feed(engine, confirmation(direction)) == []
    assert engine._setups[direction].confirmation is not None  # positive control
    assert engine.state(direction) == ENTRY_BLOCKED
    assert {"unresolved_Q03", "unresolved_Q11"} <= set(engine.entry_blockers(direction))
    setup = engine._setups[direction]
    assert engine._build_signal(setup, confirmation(direction)[-1]) is None
    assert engine._finish_entry(setup, confirmation(direction)[-1], 75) is None
    assert engine.pending_setups == 1


def test_prior_days_and_asian_trading_day_are_not_calendar_lookback():
    engine = _strategy(model_2_lookback_days=99)
    assert engine._pool_days(date(2026, 1, 5)) == [date(2026, 1, 5), date(2026, 1, 2), date(2026, 1, 1), date(2025, 12, 31)]
    assert m2.previous_trading_days(date(2026, 1, 6)) == [date(2026, 1, 5), date(2026, 1, 2), date(2026, 1, 1)]
    assert m2.trading_day_for_session(date(2026, 1, 8), "m2_asian") == date(2026, 1, 9)
    assert m2.trading_day_for_session(date(2026, 1, 9), "m2_asian") is None  # no invented Monday roll
    with pytest.raises(ValueError):
        m2.previous_trading_days(date(2026, 1, 5), days=())


def test_friday_complete_levels_survive_to_monday():
    engine = _strategy()
    engine.warm(_session(2, "01:00", "06:00", base=100, high=120, low=80))
    assert {level.price for level in engine.session_levels(datetime(2026, 1, 5, 7))} == {80, 120}


def test_asian_source_identity_is_preserved_but_trade_day_is_separate():
    engine = ready()
    level = engine._setups["buy"].level
    assert level.source_date == "2026-01-05"
    assert level.trading_date == "2026-01-06"
    assert level.identity == "2026-01-05/m2_asian/SESSION_LOW"
    assert all(level.trading_date == "2026-01-05" for level in engine._setups["buy"].destinations)


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_current_day_only_destination_cannot_frame_a_setup(direction):
    rows = history(direction)
    # Only the completed Asian session (current trading day), followed by purge.
    engine = _strategy()
    engine.warm(rows[-255:])
    assert engine.pending_setups == 0
    assert engine.state(direction) == INVALIDATED


@pytest.mark.parametrize("direction", ["buy", "sell"])
@pytest.mark.parametrize("last_close", [65, 66])
def test_wrong_first_purge_body_cannot_be_replaced_by_later_candle(direction, last_close):
    rows = history()
    for index in range(-14, -10):
        rows[index] = replace(rows[index], open=last_close, close=last_close, high=last_close+1, low=last_close-1)
    engine = _strategy()
    assert _feed(engine, [mirror(row, direction) for row in rows]) == []
    assert engine.pending_setups == 0 and engine.state(direction) == INVALIDATED
    assert _feed(engine, confirmation(direction)) == []
    assert engine.pending_setups == 0


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_m5_purge_does_not_wait_for_m15_close(direction):
    rows = history(direction)
    engine = _strategy()
    engine.warm(rows[:-15])
    assert _feed(engine, rows[-15:-11]) == []
    assert engine.pending_setups == 0
    assert _feed(engine, rows[-11:-10]) == []
    setup = engine._setups[direction]
    assert setup.purge_close_utc == tu.ny_to_utc(datetime(2026, 1, TUE, 7, 5))
    assert setup.purge_open == (65 if direction == "buy" else 135)
    assert _feed(engine, confirmation(direction, mm=5)) == []
    assert setup.confirmation is not None


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_cisd_is_original_open_not_session_reclaim_and_needs_no_resweep(direction):
    engine = ready(direction)
    assert _feed(engine, confirmation(direction, o=59.8, h=64, l=59.5, cl=64)) == []
    assert engine._setups[direction].confirmation is None  # reclaims 60, not 65
    assert _feed(engine, confirmation(direction, mm=20, o=66, h=70, l=66, cl=69)) == []
    assert engine._setups[direction].confirmation is not None  # does not re-sweep 60


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_later_deeper_extreme_does_not_rebase_first_open_or_invent_stop(direction):
    engine = ready(direction)
    setup = engine._setups[direction]
    original = (setup.purge_open, setup.purge_time_utc, setup.purge_low, setup.purge_high)
    assert _feed(engine, confirmation(direction, o=58, l=56, h=75, cl=75)) == []
    assert (setup.purge_open, setup.purge_time_utc, setup.purge_low, setup.purge_high) == original
    assert (setup.observed_low if direction == "buy" else setup.observed_high) == (56 if direction == "buy" else 144)
    assert setup.stop_price is None


def test_gap_and_associated_open_clearance_are_separate_observations():
    engine = _strategy()
    engine.set_context(context())
    engine.warm(history())
    _feed(engine, confirmation(o=64, l=63, h=66, cl=66))
    setup = engine._setups["buy"]
    assert setup.confirmation is not None and setup.gap_cleared_at is None
    _feed(engine, confirmation(mm=20, o=66, l=66, h=71, cl=71))
    assert setup.gap_cleared_at is not None and setup.associated_open_cleared_at is None
    _feed(engine, confirmation(mm=25, o=71, l=70, h=74, cl=74))
    assert setup.associated_open_cleared_at is not None
    assert setup.confirmation.t_utc == tu.ny_to_utc(datetime(2026, 1, TUE, 7, 15))
    assert engine.observations("buy")["executable"] is False


def test_same_close_can_clear_all_references_without_extra_candle():
    engine = _strategy()
    engine.set_context(context(lower=61, upper=63, associated=64))
    engine.warm(history())
    assert _feed(engine, confirmation()) == []
    setup = engine._setups["buy"]
    expected = setup.confirmation.t_utc + timedelta(minutes=5)
    assert setup.gap_cleared_at == setup.associated_open_cleared_at == expected


@pytest.mark.parametrize("wrong", ["missing", "M1", "future"])
def test_missing_wrong_timeframe_or_future_gap_is_not_pre_purge_evidence(wrong):
    engine = _strategy()
    if wrong != "missing":
        ctx = context(timeframe="M1" if wrong == "M1" else "M5")
        if wrong == "future":
            ctx = replace(ctx, known_at=ctx.known_at + timedelta(hours=1), valid_until=ctx.valid_until + timedelta(hours=1))
        engine.set_context(ctx)
    engine.warm(history())
    _feed(engine, confirmation())
    assert engine._setups["buy"].confirmation is not None
    assert "missing_opposing_M5_gap_R14" in engine.entry_blockers("buy")


def test_old_gap_not_automatically_rejected_by_invented_seven_bar_limit():
    ctx = context()
    gap = replace(ctx.gaps[0], formed_at=ctx.gaps[0].formed_at-timedelta(hours=1), known_at=ctx.gaps[0].known_at-timedelta(hours=1))
    engine = _strategy()
    engine.set_context(replace(ctx, gaps=(gap,)))
    engine.warm(history())
    assert engine._setups["buy"].opposing_gap == gap  # observation, not Q12 approval
    assert engine.entry_blockers("buy")


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_cross_session_confirmation_and_fresh_retracement_observation(direction):
    rows = history(direction)
    delta = timedelta(hours=9, minutes=45)  # first purge at 16:45 NY
    rows[-15:] = [replace(row, t_utc=row.t_utc+delta, t_ny=row.t_ny+delta) for row in rows[-15:]]
    engine = _strategy(max_cisd_candles=1)
    engine.warm(rows)
    engine.expire_at(tu.ny_to_utc(datetime(2026, 1, TUE, 20)))
    assert _feed(engine, confirmation(direction, hh=17, mm=0)) == []
    setup = engine._setups[direction]
    assert setup.confirmation is not None
    at = tu.ny_to_utc(datetime(2026, 1, TUE, 20))
    bid, ask = (64.9, 65) if direction == "buy" else (135, 135.1)
    assert engine.feed_quote(t_utc=at, bid=bid, ask=ask) == []
    assert setup.entry_observation["entry_session"] == "m2_asian"
    assert setup.entry_observation["in_session"] and setup.entry_observation["at_purge_open"]
    assert not setup.entry_observation["executable"]


def test_context_range_location_and_expiry_do_not_authorize_entry():
    engine = _strategy()
    engine.set_context(context())
    engine.warm(history() + confirmation())
    at = engine._as_of_utc + timedelta(seconds=1)
    assert engine.feed_quote(t_utc=at, bid=74.9, ask=75) == []
    assert engine.observations("buy")["entry_observation"]["correct_range_half"] is True
    assert context().location("buy", 80) is None
    assert not context().available("TEST", context().valid_until)
    with pytest.raises(ValueError):
        engine.set_context(replace(context(), asset="OTHER"))


def test_policy_resolution_is_model2_only_and_unknown_route_fails_closed():
    cfg = _settings(asset_env={"ASSET_TEST_MODEL_2_ENTRY_ROUTES": "purge_open"})
    assert Model2Policy.from_settings(cfg, ASSET).requested_routes == ("purge_open",)
    assert Model2Policy.from_settings(cfg, replace(ASSET, overrides={"model_2_entry_routes": "inversion_fvg"})).requested_routes == ("inversion_fvg",)
    assert cfg.model_2_entry_routes == [] and not cfg.auto_trading
    with pytest.raises(ValueError):
        Model2Strategy(ASSET, settings=_settings(model_2_entry_routes=["invented"]))
    assert execution_blockers()


def test_evidence_availability_and_geometry_validation():
    gap = context().gaps[0]
    with pytest.raises(ValueError):
        replace(gap, known_at=gap.formed_at)
    with pytest.raises(ValueError):
        replace(gap, upper=gap.lower)
    with pytest.raises(ValueError):
        replace(context(), known_at=gap.known_at-timedelta(minutes=1))
    with pytest.raises(ValueError):
        replace(context(), range_high=None)


def test_observations_are_json_safe_and_reference_frozen_spec():
    engine = ready()
    _feed(engine, confirmation())
    obs = engine.observations("buy")
    assert obs["spec_sha256"] == SPEC_SHA256
    assert obs["purge_open"] == 65 and obs["stop_price"] is None
    json.dumps(obs, allow_nan=False)
    assert not obs["executable"]
