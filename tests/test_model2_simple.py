"""Active simplified Model 2: session M15 purge -> M5 CISD -> M1 FVG."""
from dataclasses import replace
from datetime import datetime, timedelta

import json

import pytest

from backtesting.model2_simple import SimplifiedModel2BacktestRunner
from config import get_settings
from trading import model2_sessions as m2, sessions as shared, time_utils as tu
from trading.asset_manager import Asset
from trading.bars import make_candle
from trading.model2_simple import (
    ENTRY_TIMEFRAME, PURGE_TIMEFRAME, CISD_TIMEFRAME, SessionLiquidity,
    SimplifiedModel2Strategy, production_blockers,
)

ASSET = Asset(name="XAUUSD", broker_symbol="XAUUSD", enabled=True, digits=2)


START = datetime(2026, 9, 2, 14)  # 10 AM New York


def _engine(*, quote_entries=False, **overrides):
    cfg = replace(get_settings(), model_2_enabled=True, auto_trading=False, min_rr=1.5,
                  max_cisd_candles=8, fvg_wait_m1=90, retrace_wait_m1=90)
    return SimplifiedModel2Strategy(
        ASSET, settings=replace(cfg, **overrides), quote_entries=quote_entries)


def _c(at, o, h, l, close):
    return make_candle(at, o, h, l, close, 1)


def _level(kind, price, *, session_date="2026-09-01", trading_date="2026-09-01"):
    key = "m2_ny_am"
    return SessionLiquidity(
        kind, price, key, "NY AM", session_date, trading_date,
        datetime.fromisoformat(session_date + "T11:00:00"))


def _inventory(engine, direction, target=110, origin=100, day="2026-09-01"):
    levels = (_level("SESSION_LOW" if direction == "buy" else "SESSION_HIGH",
                     origin, session_date=day, trading_date=day),
              _level("SESSION_HIGH" if direction == "buy" else "SESSION_LOW",
                     target if direction == "buy" else 200 - target,
                     session_date="2026-08-31", trading_date="2026-08-31"))
    engine._eligible_levels = lambda now: tuple(
        v for v in levels if v.identity not in engine._consumed and v.formed_at_ny <= now)
    return levels


def _bars(direction="buy", *, start=START, purge_close=102.25, breach=103):
    # The confirmation deliberately closes bearish below P on BUY (mirrored
    # for SELL): a strict directional trade through P, not a body-close rule.
    rows = ([(102, 103, 99 if i == 5 else 100.5, purge_close) for i in range(15)]
            + [(101.5, breach, 100.5, 101)] * 5
            + [(102, 102, 101.5, 101.8), (101.8, 103, 101.7, 102.8),
               (102.8, 103.2, 102.5, 103), (103, 103.1, 102.4, 102.8)])
    if direction == "sell":
        rows = [(200-o, 200-l, 200-h, 200-c) for o, h, l, c in rows]
    return [_c(start + timedelta(minutes=i), *row) for i, row in enumerate(rows)]


def _feed(engine, rows):
    return [s for bar in rows for s in engine.feed(bar)]


def test_simplified_backtest_runner_reuses_existing_engine_with_active_strategy():
    runner = SimplifiedModel2BacktestRunner(ASSET)
    assert isinstance(runner.strategy, SimplifiedModel2Strategy)
    summary, trades = runner.run([])
    assert trades == []
    assert summary.params["model"] == "MODEL_2_SIMPLE"
    assert summary.params["execution_evidence"] == "BAR_ONLY_RESEARCH_SCENARIO"


def test_active_timeframes_are_exactly_M15_M5_M1():
    assert (PURGE_TIMEFRAME, CISD_TIMEFRAME, ENTRY_TIMEFRAME) == ("M15", "M5", "M1")


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_five_rule_sequence_is_direction_symmetric(direction):
    engine = _engine()
    _inventory(engine, direction)
    bars = _bars(direction)
    assert engine.state(direction) == "WAITING_FOR_LIQUIDITY"
    for end, phase in [(15, "LIQUIDITY_PURGED"), (19, "WAITING_FOR_M5_CISD"),
                       (20, "M5_CISD_CONFIRMED"), (22, "WAITING_FOR_M1_FVG"),
                       (23, "WAITING_FOR_FVG_RETRACEMENT")]:
        assert _feed(engine, bars[:end]) == []  # overlapping polls, no early entry
        assert engine.state(direction) == phase
    signal, = engine.feed(bars[-1])
    assert engine.state(direction) == signal.state == "TRADE_EXECUTION"
    assert engine.feed(bars[-1]) == []
    assert signal.direction == direction
    assert signal.model == "MODEL_2"
    assert signal.status == "APPROVED" and signal.risk_approved
    assert signal.sl == (99 if direction == "buy" else 101)
    meta = json.loads(signal.model_meta)
    assert (meta["liquidity_side"], meta["purge_candle_term"]) == (
        ("SSL", "down-close") if direction == "buy" else ("BSL", "up-close"))
    assert signal.tp == (110 if direction == "buy" else 90)
    assert signal.entry == (102.5 if direction == "buy" else 97.5)
    assert signal.fvg_direction == ("bullish" if direction == "buy" else "bearish")
    assert signal.cisd_tf == "M5"


def test_public_feed_runs_the_complete_M15_M5_M1_sequence():
    engine = _engine()
    # Build an actual completed session instead of injecting the origin/target.
    london = tu.ny_to_utc(datetime(2026, 9, 1, 1))
    assert _feed(engine, [_c(london + timedelta(minutes=i), 105, 110, 100, 105)
                          for i in range(300)]) == []
    signal, = _feed(engine, _bars())
    assert signal.liquidity_price == 100
    assert (signal.entry, signal.sl, signal.tp) == (102.5, 99, 110)


def test_session_liquidity_uses_shared_DST_aware_windows_and_complete_sessions():
    engine = _engine()
    day = datetime(2026, 9, 2, 1, 0)  # NY wall clock London open
    for minute in range(5 * 60):
        ny = day + timedelta(minutes=minute)
        utc = tu.ny_to_utc(ny)
        engine.m1.append(_c(utc, 100, 100 + minute / 1000, 99, 100))
    levels = engine._eligible_levels(datetime(2026, 9, 2, 6, 0))
    london = [v for v in levels if v.session_key == "m2_london"
              and v.session_date == "2026-09-02"]
    assert {v.kind for v in london} == {"SESSION_HIGH", "SESSION_LOW"}
    shared_window = shared.SESSION_INDEX["london_open"]
    model2_window = m2.MODEL_2_SESSION_INDEX["m2_london"]
    assert (model2_window.start, model2_window.end) == (
        shared_window.start, shared_window.end)


def test_incomplete_session_does_not_create_liquidity():
    engine = _engine()
    day = datetime(2026, 9, 2, 1, 0)
    for minute in range(5 * 60 - 1):
        ny = day + timedelta(minutes=minute)
        engine.m1.append(_c(tu.ny_to_utc(ny), 100, 101, 99, 100))
    assert not [v for v in engine._eligible_levels(datetime(2026, 9, 2, 6, 0))
                if v.session_key == "m2_london" and v.session_date == "2026-09-02"]


@pytest.mark.parametrize("direction", ["buy", "sell"])
@pytest.mark.parametrize("purge_close", [101, 102])
def test_wrong_first_M15_purge_polarity_or_doji_consumes_level(direction, purge_close):
    engine = _engine()
    origin, _ = _inventory(engine, direction)
    assert _feed(engine, _bars(direction, purge_close=purge_close)[:15]) == []
    assert engine.setup is None and origin.identity in engine._consumed
    assert _feed(engine, _bars(direction, start=START + timedelta(minutes=15))) == []


@pytest.mark.parametrize("direction", ["buy", "sell"])
@pytest.mark.parametrize("extreme", [101.9, 102])
def test_cisd_requires_strict_breach_before_scanning(direction, extreme, monkeypatch):
    engine = _engine()
    _inventory(engine, direction)
    monkeypatch.setattr(engine, "_first_post_cisd_fvg", lambda *_: pytest.fail("premature scan"))
    assert _feed(engine, _bars(direction, breach=extreme)) == []
    assert engine.state(direction) == "WAITING_FOR_M5_CISD"
    assert engine.setup.cisd is engine.setup.fvg is None


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_only_aligned_entirely_post_cisd_pattern_qualifies(direction):
    engine = _engine()
    _inventory(engine, direction)
    assert _feed(engine, _bars(direction)[:20]) == []
    # First post-confirmation candle makes an aligned gap with the last two
    # CISD minutes. The three post-confirmation candles make the *opposite* gap.
    rows = [(105, 105.5, 104.5, 105), (104.5, 105, 103, 103.5), (103, 103.5, 102, 103)]
    for i, (o, h, l, c) in enumerate(rows, 20):
        prices = (o, h, l, c) if direction == "buy" else (200-o, 200-l, 200-h, 200-c)
        assert engine.feed(_c(START + timedelta(minutes=i), *prices)) == []
        assert engine.setup.fvg is None and engine.state(direction) == "WAITING_FOR_M1_FVG"


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_native_quote_requires_later_executable_side_inside_gap(direction):
    engine = _engine(quote_entries=True)
    _inventory(engine, direction)
    assert _feed(engine, _bars(direction)[:23]) == []
    at = engine.setup.fvg.formed_at_utc

    def quote(seconds, bid, ask):
        if direction == "sell":
            bid, ask = 200-ask, 200-bid
        return engine.feed_quote(t_utc=at + timedelta(seconds=seconds), bid=bid, ask=ask)

    assert quote(0, 102.1, 102.2) == []  # formation is not entry
    assert quote(1, 102.4, 102.6) == []  # only non-executable side inside
    assert quote(2, 101.8, 101.9) == []  # entire quote beyond the far edge
    signal, = quote(3, 102.1, 102.2)
    assert signal.entry == pytest.approx(102.2 if direction == "buy" else 97.8)
    assert quote(3, 102.1, 102.2) == []


@pytest.mark.parametrize("direction", ["buy", "sell"])
@pytest.mark.parametrize("target,min_rr,approved", [(107.74, 0.1, False),
                                                   (107.75, 0.1, True), (107.75, 2, False)])
def test_strictest_rr_floor_at_retracement(direction, target, min_rr, approved):
    engine = _engine(min_rr=min_rr)
    _inventory(engine, direction, target)
    signals = _feed(engine, _bars(direction))
    assert bool(signals) is approved
    if approved:
        assert signals[0].rr == 1.50
    assert engine.pending_setups == 0


@pytest.mark.parametrize("settings,expected", [({"max_cisd_candles": 0}, "EXPIRED"),
                                              ({"fvg_wait_m1": 2}, "EXPIRED"),
                                              ({"retrace_wait_m1": 0}, "EXPIRED"),
                                              ({}, "TRADE_EXECUTION")])
def test_fresh_purge_can_trade_after_expiry_or_completion(settings, expected):
    engine = _engine(**settings)
    _inventory(engine, "buy")
    first = _feed(engine, _bars())
    assert len(first) == int(expected == "TRADE_EXECUTION")
    assert engine.pending_setups == 0 and engine.state("buy") == expected
    # Relax only the fixture deadline for the next setup. The same engine must
    # require a different origin and a fresh complete sequence.
    engine.cisd_wait = engine.fvg_wait = engine.retrace_wait = timedelta(minutes=10)
    _inventory(engine, "sell", day="2026-08-28")
    signal, = _feed(engine, _bars("sell", start=START + timedelta(minutes=30)))
    assert signal.direction == "sell"


def test_expired_gap_does_not_trade_even_on_a_later_in_zone_quote():
    engine = _engine(quote_entries=True, retrace_wait_m1=2)
    _inventory(engine, "buy")
    assert _feed(engine, _bars()[:23]) == []
    assert engine.feed_quote(t_utc=START + timedelta(minutes=25, seconds=1),
                             bid=102.1, ask=102.2) == []
    assert engine.state("buy") == "EXPIRED"


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_live_sequence_sends_one_sized_order_through_executor(monkeypatch, direction):
    from test_live_execution_models import ASSET as broker_asset, _fake_mt5, _settings_for_execution
    from test_model2 import _repo
    from trading.model2_live import Model2LiveScanner

    requests = _fake_mt5(monkeypatch)
    repo, cfg = _repo(), _settings_for_execution()
    scanner = Model2LiveScanner(broker_asset, settings=cfg, repo=repo, equity_provider=lambda: 1050)
    _inventory(scanner.engine, direction)
    bars = _bars(direction)
    assert scanner.step(bars[:23]) == 0 and not requests
    at = START + timedelta(minutes=23, seconds=1)
    bid, ask = (102.4, 102.5) if direction == "buy" else (97.5, 97.6)
    quote = {"time_utc": at, "bid": bid, "ask": ask}
    assert scanner.feed_quote(quote, now_utc=at) == 1
    assert scanner.feed_quote(quote, now_utc=at) == 0
    restarted = Model2LiveScanner(broker_asset, settings=cfg, repo=repo, equity_provider=lambda: 1050)
    _inventory(restarted.engine, direction)
    restarted.warm(bars[:23])
    assert restarted.feed_quote(quote, now_utc=at) == 0
    request, = requests
    assert request["symbol"] == broker_asset.broker_symbol
    assert request["volume"] == pytest.approx(3)  # 1% of 1050 / 3.5 risk per lot
    assert (request["price"], request["sl"], request["tp"]) == (
        (102.5, 99, 110) if direction == "buy" else (97.5, 101, 90))
    assert repo.count_signals() == repo.count_trades() == 1


def test_production_release_uses_the_existing_fail_closed_execution_gates():
    assert production_blockers() == ()
    assert get_settings().auto_trading is False
