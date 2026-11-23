"""Active simplified Model 2: session M15 purge -> M5 CISD -> M1 FVG."""
from dataclasses import replace
from datetime import datetime, timedelta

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


def _engine(*, quote_entries=False):
    settings = replace(get_settings(), model_2_enabled=True, auto_trading=False)
    return SimplifiedModel2Strategy(
        ASSET, settings=settings, quote_entries=quote_entries)


def _c(at, o, h, l, close):
    return make_candle(at, o, h, l, close, 1)


def _level(kind, price, *, session_date="2026-09-01", trading_date="2026-09-01"):
    key = "m2_ny_am"
    return SessionLiquidity(
        kind, price, key, "NY AM", session_date, trading_date,
        datetime.fromisoformat(session_date + "T11:00:00"))


def _drive(direction):
    engine = _engine()
    origin = _level("SESSION_LOW" if direction == "buy" else "SESSION_HIGH", 100)
    target = _level("SESSION_HIGH" if direction == "buy" else "SESSION_LOW",
                    110 if direction == "buy" else 90,
                    session_date="2026-08-31", trading_date="2026-08-31")
    engine._eligible_levels = lambda _as_of: (origin, target)
    start = datetime(2026, 9, 2, 14, 0)  # 10:00 NY, approved NY AM session
    if direction == "buy":
        purge = _c(start, 102, 103, 99, 101)
        cisd = _c(start + timedelta(minutes=15), 101, 103, 100.5, 102.5)
        gap_rows = [
            _c(start + timedelta(minutes=20), 102, 102, 101.5, 101.8),
            _c(start + timedelta(minutes=21), 101.8, 103, 101.7, 102.8),
            _c(start + timedelta(minutes=22), 102.8, 103.2, 102.5, 103),
        ]
        entry = _c(start + timedelta(minutes=23), 103, 103.1, 102.4, 102.8)
    else:
        purge = _c(start, 98, 101, 97, 99)
        cisd = _c(start + timedelta(minutes=15), 99, 99.5, 97, 97.5)
        gap_rows = [
            _c(start + timedelta(minutes=20), 98.5, 99, 98, 98.2),
            _c(start + timedelta(minutes=21), 98.2, 98.3, 96.8, 97),
            _c(start + timedelta(minutes=22), 97, 97.5, 96.5, 96.8),
        ]
        entry = _c(start + timedelta(minutes=23), 96.8, 97.6, 96.7, 97.4)

    engine._on_closed_m15(purge)
    assert engine.setup is not None and engine.setup.phase == "WAITING_FOR_CISD"
    engine._on_closed_m5(cisd)
    assert engine.setup.phase == "WAITING_FOR_FVG"
    engine.m1.extend(gap_rows)
    assert engine._on_closed_m1(gap_rows[-1]) == []
    assert engine.setup.phase == "WAITING_FOR_ENTRY"
    signals = engine._on_closed_m1(entry)
    assert len(signals) == 1
    return signals[0], purge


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
    signal, purge = _drive(direction)
    assert signal.direction == direction
    assert signal.model == "MODEL_2"
    assert signal.status == "APPROVED" and signal.risk_approved
    assert signal.sl == (purge.low if direction == "buy" else purge.high)
    assert signal.tp == (110 if direction == "buy" else 90)
    assert signal.entry == (102.5 if direction == "buy" else 97.5)
    assert signal.fvg_direction == ("bullish" if direction == "buy" else "bearish")
    assert signal.cisd_tf == "M5"


def test_public_feed_runs_the_complete_M15_M5_M1_sequence():
    engine = _engine()
    origin = _level("SESSION_LOW", 100)
    target = _level("SESSION_HIGH", 110, session_date="2026-08-31",
                    trading_date="2026-08-31")
    engine._eligible_levels = lambda _as_of: (origin, target)
    start = datetime(2026, 9, 2, 14)
    purge_rows = []
    for i in range(15):
        purge_rows.append(_c(
            start + timedelta(minutes=i), 102 if i == 0 else 101.5,
            103, 99 if i == 5 else 100.5, 101 if i == 14 else 101.5))
    cisd_rows = []
    for i in range(5):
        cisd_rows.append(_c(
            start + timedelta(minutes=15 + i), 101 if i == 0 else 102,
            103, 100.5, 102.5 if i == 4 else 102))
    fvg_and_entry = [
        _c(start + timedelta(minutes=20), 102, 102, 101.5, 101.8),
        _c(start + timedelta(minutes=21), 101.8, 103, 101.7, 102.8),
        _c(start + timedelta(minutes=22), 102.8, 103.2, 102.5, 103),
        _c(start + timedelta(minutes=23), 103, 103.1, 102.4, 102.8),
    ]
    signals = []
    for candle in (*purge_rows, *cisd_rows, *fvg_and_entry):
        signals.extend(engine.feed(candle))
    assert len(signals) == 1
    assert signals[0].entry == 102.5
    assert signals[0].sl == 99
    assert signals[0].tp == 110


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


def test_wrong_first_M15_purge_polarity_consumes_level_without_setup():
    engine = _engine()
    origin = _level("SESSION_LOW", 100)
    target = _level("SESSION_HIGH", 110, session_date="2026-08-31",
                    trading_date="2026-08-31")
    engine._eligible_levels = lambda _as_of: (origin, target)
    # Purges a low but closes bullish: no relabeling to a later candle.
    engine._on_closed_m15(_c(datetime(2026, 9, 2, 14), 101, 103, 99, 102))
    assert engine.setup is None
    assert origin.identity in engine._consumed


def test_native_quote_entry_uses_ask_for_buy_and_bid_for_sell():
    signal, _ = _drive("buy")
    assert signal.entry == 102.5
    # The closed-bar test above establishes the geometry; quote-side behavior is
    # isolated here by preparing a fresh engine through the same sequence.
    engine = _engine(quote_entries=True)
    origin = _level("SESSION_LOW", 100)
    target = _level("SESSION_HIGH", 110, session_date="2026-08-31",
                    trading_date="2026-08-31")
    engine._eligible_levels = lambda _as_of: (origin, target)
    start = datetime(2026, 9, 2, 14)
    engine._on_closed_m15(_c(start, 102, 103, 99, 101))
    engine._on_closed_m5(_c(start + timedelta(minutes=15), 101, 103, 100.5, 102.5))
    rows = [
        _c(start + timedelta(minutes=20), 102, 102, 101.5, 101.8),
        _c(start + timedelta(minutes=21), 101.8, 103, 101.7, 102.8),
        _c(start + timedelta(minutes=22), 102.8, 103.2, 102.5, 103),
    ]
    engine.m1.extend(rows)
    engine._on_closed_m1(rows[-1])
    assert engine.feed_quote(t_utc=start + timedelta(minutes=23),
                             bid=102.4, ask=102.6) == []
    signals = engine.feed_quote(t_utc=start + timedelta(minutes=23, seconds=1),
                                bid=102.4, ask=102.5)
    assert len(signals) == 1 and signals[0].entry == 102.5


def test_production_release_remains_separately_blocked():
    assert production_blockers() == ("simplified_model2_production_release_not_granted",)
    assert get_settings().auto_trading is False
