"""Model 3 — H1 liquidity purge → M5 CISD → M1 FVG.

Synthetic, closed-candle tests only. No MT5 terminal, network, real account, or
broker order is touched.
"""
from dataclasses import replace
from datetime import timedelta

import pytest

from config import get_settings, model_enabled
from trading import time_utils as tu
from trading.asset_manager import Asset
from trading.model2_simple import SimplifiedModel2Strategy
from trading.bars import make_candle
from trading.model3 import (
    CISD_CONFIRMED, FVG_FOUND, LIQUIDITY_PURGED, NO_SETUP,
    RETRACE_CONFIRMED, TRADE_CONFIRMED, WAITING_FOR_FVG_RETRACE,
    Model3Strategy,
)
from trading.model3_paper import Model3PaperExecutor, Model3PaperScanner
from trading.strategy import ICTStrategy

from test_model2 import _repo
from test_strategy import build_buy_scenario, build_sell_scenario


_ALL_SESSIONS = "asian_range,london_open,ny_am,ny_lunch,ny_pm"


def _asset(name="M3TEST"):
    return Asset(
        name=name, broker_symbol=name, enabled=True, digits=2,
        overrides={
            "min_history_h1": "5",
            "valid_entry_sessions": _ALL_SESSIONS,
        },
    )


def _engine(name="M3TEST", **overrides):
    asset = _asset(name)
    asset.overrides.update({key: str(value) for key, value in overrides.items()})
    return Model3Strategy(asset)


def _run(engine, warm, feed):
    engine.warm(warm)
    signals = []
    states = []
    for candle in feed:
        signals.extend(engine.feed(candle))
        state = engine.state("buy") if any(s.direction == "buy" for s in signals) \
            or engine.state("buy") != NO_SETUP else engine.state("sell")
        if not states or states[-1] != state:
            states.append(state)
    return signals, states


def _approved(signals, direction):
    return [s for s in signals
            if s.model == "MODEL_3" and s.direction == direction
            and s.status == "APPROVED"]


def test_h1_sell_side_purge_bullish_m5_cisd_and_bullish_m1_fvg_entry():
    """SSL purge creates BUY; M5 confirmation and bullish M1 FVG follow in order."""
    engine = _engine()
    warm, feed = build_buy_scenario(fvg_at=(9, 10))
    engine.warm(warm)

    seen = []
    signals = []
    for candle in feed:
        signals.extend(engine.feed(candle))
        state = engine.state("buy")
        if not seen or seen[-1] != state:
            seen.append(state)

    assert seen == [
        LIQUIDITY_PURGED,
        CISD_CONFIRMED,
        FVG_FOUND,
        WAITING_FOR_FVG_RETRACE,
        RETRACE_CONFIRMED,
        TRADE_CONFIRMED,
    ]
    sig = _approved(signals, "buy")[0]
    assert sig.liquidity_type == "PDL"
    assert sig.liquidity_price == pytest.approx(100.0)
    assert sig.cisd_tf == "M5"
    assert sig.fvg_direction == "bullish"
    assert sig.cisd_confirm_time_ny < sig.fvg_formation_time_ny < sig.entry_time_ny


def test_h1_buy_side_purge_bearish_m5_cisd_and_bearish_m1_fvg_entry():
    """BSL purge creates SELL; M5 confirmation and bearish M1 FVG follow in order."""
    engine = _engine()
    warm, feed = build_sell_scenario(fvg_at=(9, 10))
    engine.warm(warm)

    seen = []
    signals = []
    for candle in feed:
        signals.extend(engine.feed(candle))
        state = engine.state("sell")
        if not seen or seen[-1] != state:
            seen.append(state)

    assert seen == [
        LIQUIDITY_PURGED,
        CISD_CONFIRMED,
        FVG_FOUND,
        WAITING_FOR_FVG_RETRACE,
        RETRACE_CONFIRMED,
        TRADE_CONFIRMED,
    ]
    sig = _approved(signals, "sell")[0]
    assert sig.liquidity_type == "PDH"
    assert sig.liquidity_price == pytest.approx(100.0)
    assert sig.cisd_tf == "M5"
    assert sig.fvg_direction == "bearish"
    assert sig.cisd_confirm_time_ny < sig.fvg_formation_time_ny < sig.entry_time_ny


def test_no_entry_without_preceding_m5_cisd():
    """An M1 FVG-shaped move cannot skip the required M5 CISD stage."""
    engine = _engine()
    warm, feed = build_buy_scenario(fvg_at=(9, 10))
    engine.warm(warm)

    # Remove the first post-purge M5 reclaim: every constituent minute stays
    # wholly above the swept PDL, so cisd.confirm() cannot return a candle.
    level = 100.0
    for candle in feed[:5]:
        candle.open = 100.6
        candle.high = 100.9
        candle.low = 100.4
        candle.close = 100.7
        assert candle.low > level

    signals = []
    for candle in feed:
        signals.extend(engine.feed(candle))

    assert _approved(signals, "buy") == []
    assert engine.state("buy") == LIQUIDITY_PURGED


def test_stop_uses_actual_h1_liquidity_taking_candle_for_buy_and_sell():
    buy = _engine("M3BUY")
    warm, feed = build_buy_scenario()
    buy_signals, _ = _run(buy, warm, feed)
    buy_sig = _approved(buy_signals, "buy")[0]
    # The H1 purge candle's low is 99.6. The order is buffered below it.
    assert buy_sig.structure_extreme_price == pytest.approx(99.6)
    assert buy_sig.sl < 99.6
    assert buy_sig.structure_time_ny == buy_sig.purge_time_ny

    sell = _engine("M3SELL")
    warm, feed = build_sell_scenario()
    sell_signals, _ = _run(sell, warm, feed)
    sell_sig = _approved(sell_signals, "sell")[0]
    # The H1 purge candle's high is 100.4. The order is buffered above it.
    assert sell_sig.structure_extreme_price == pytest.approx(100.4)
    assert sell_sig.sl > 100.4
    assert sell_sig.structure_time_ny == sell_sig.purge_time_ny


def test_take_profit_is_nearest_relevant_liquidity_pool():
    buy = _engine("M3BUYTP")
    warm, feed = build_buy_scenario()
    signals, _ = _run(buy, warm, feed)
    sig = _approved(signals, "buy")[0]
    assert sig.target_kind == "PDH"
    assert sig.target_price == pytest.approx(108.0)
    assert sig.entry < sig.tp < sig.target_price

    sell = _engine("M3SELLTP")
    warm, feed = build_sell_scenario()
    signals, _ = _run(sell, warm, feed)
    sig = _approved(signals, "sell")[0]
    assert sig.target_price == pytest.approx(90.0)
    assert sig.target_price < sig.tp < sig.entry


def test_model3_state_and_signal_namespace_are_independent_of_models_1_and_2():
    cfg = replace(get_settings(), model_2_enabled=True, model_3_enabled=True)
    asset = _asset("INDEPENDENT")
    model1 = ICTStrategy(asset, settings=cfg)
    model2 = SimplifiedModel2Strategy(asset, settings=cfg)
    model3 = Model3Strategy(asset, settings=cfg)

    warm, feed = build_buy_scenario(fvg_at=(9, 10))
    model3.warm(warm)
    signals = []
    for candle in feed:
        signals.extend(model3.feed(candle))

    assert _approved(signals, "buy")
    assert all(signal.model == "MODEL_3" for signal in signals)
    assert model3.stream is not model1.stream
    assert model3.stream is not model2.stream
    assert model1.states() == {"buy": NO_SETUP, "sell": NO_SETUP}
    assert model2.pending_setups == 0
    assert len(model1.stream.m1) == len(model2.stream.m1) == 0


def test_model3_uses_existing_utc_ny_and_closed_candle_aggregation():
    engine = _engine()
    warm, feed = build_buy_scenario(fvg_at=(9, 10))
    engine.warm(warm)
    for candle in feed:
        engine.feed(candle)

    assert engine.stream.h1()
    assert engine.stream.m5()
    for candle in engine.stream.h1()[-3:] + engine.stream.m5()[-3:]:
        assert candle.t_utc.tzinfo is None
        assert candle.t_ny.tzinfo is None
        assert candle.t_ny == tu.utc_to_ny(candle.t_utc)
    assert all(c.t_utc.minute % 5 == 0 for c in engine.stream.m5())
    assert all(c.t_utc.minute == 0 for c in engine.stream.h1())


def test_model3_disabled_by_default_and_independently_enableable():
    cfg = get_settings()
    assert model_enabled(cfg, "MODEL_1") is True
    assert model_enabled(cfg, "MODEL_3") is False
    enabled = replace(cfg, model_3_enabled=True)
    assert model_enabled(enabled, "MODEL_3") is True
    assert model_enabled(enabled, "MODEL_2") is cfg.model_2_enabled


def test_model3_paper_executor_never_reaches_broker_order_send():
    engine = _engine("M3PAPER")
    warm, feed = build_buy_scenario()
    signals, _ = _run(engine, warm, feed)
    sig = _approved(signals, "buy")[0]

    executor = Model3PaperExecutor(
        settings=replace(get_settings(), model_3_enabled=True,
                         auto_trading=True, auto_trading_override=True))
    result = executor.execute(sig, symbol="M3PAPER", equity=100_000)

    assert result.status == "SKIPPED"
    assert result.reason == "model3_paper_forward_test_no_broker_order"
    with pytest.raises(AssertionError):
        executor._order_send("M3PAPER", sig, 1.0)


def test_fvg_formed_before_cisd_close_is_not_eligible():
    engine = _engine()
    warm, feed = build_buy_scenario(fvg_at=(9, 10))
    engine.warm(warm)

    # Drive to the purge, then inject a bullish three-candle pattern whose third
    # candle opens before the confirming M5 bucket has closed. It is visible in
    # M1 history but cannot advance the FVG stage.
    pre = feed[:3]
    pre[0].high, pre[2].low = 100.2, 100.4
    for candle in pre:
        engine.feed(candle)
    assert engine.state("buy") == LIQUIDITY_PURGED

    for candle in feed[3:6]:
        engine.feed(candle)
    assert engine.state("buy") == CISD_CONFIRMED
    episode = engine._episodes["buy"]
    assert episode.cisd_close_utc == feed[4].t_utc + timedelta(minutes=1)
    assert episode.fvg is None


@pytest.mark.parametrize("direction,builder", [
    ("buy", build_buy_scenario),
    ("sell", build_sell_scenario),
])
def test_model3_paper_trade_records_closed_candle_outcome(direction, builder):
    engine = _engine(f"M3PAPER-{direction}")
    warm, feed = builder()
    signals, _ = _run(engine, warm, feed)
    signal = _approved(signals, direction)[0]

    repo = _repo()
    scanner = Model3PaperScanner(
        _asset(signal.asset),
        settings=replace(get_settings(), model_3_enabled=True),
        repo=repo)
    assert scanner._on_signal(signal)
    assert repo.recent_trades()[0].outcome == "OPEN"

    stamp = signal.entry_time_utc + timedelta(minutes=1)
    if direction == "buy":
        candle = make_candle(stamp, signal.entry, signal.tp + 1.0,
                             signal.entry - 0.01, signal.tp)
    else:
        candle = make_candle(stamp, signal.entry, signal.entry + 0.01,
                             signal.tp - 1.0, signal.tp)
    scanner.step([candle])

    trade = repo.recent_trades()[0]
    assert trade.status == "SKIPPED"  # broker safety and paper outcome are separate
    assert trade.outcome == "WIN"
    assert trade.exit_price == pytest.approx(signal.tp)
    assert trade.exit_time_utc == stamp
    assert trade.pnl_r == pytest.approx(signal.rr)
    stats = repo.model_performance("MODEL_3")
    assert stats["paper_open"] == 0
    assert stats["paper_wins"] == 1
    assert stats["paper_losses"] == 0
    assert stats["paper_win_rate"] == 1.0
    assert stats["paper_total_r"] == pytest.approx(signal.rr)


def test_model3_paper_trade_is_conservative_when_sl_and_tp_touch_same_m1():
    engine = _engine("M3PAPER-BOTH")
    warm, feed = build_buy_scenario()
    signals, _ = _run(engine, warm, feed)
    signal = _approved(signals, "buy")[0]
    repo = _repo()
    scanner = Model3PaperScanner(
        _asset(signal.asset),
        settings=replace(get_settings(), model_3_enabled=True),
        repo=repo)
    assert scanner._on_signal(signal)

    stamp = signal.entry_time_utc + timedelta(minutes=1)
    scanner.step([make_candle(stamp, signal.entry, signal.tp + 1.0,
                              signal.sl - 1.0, signal.entry)])

    trade = repo.recent_trades()[0]
    assert trade.outcome == "LOSS"
    assert trade.exit_price == pytest.approx(signal.sl)
    assert trade.pnl_r == -1.0


def test_model3_open_paper_trade_is_restored_and_settled_during_warmup():
    engine = _engine("M3PAPER-RESTORE")
    warm, feed = build_buy_scenario()
    signals, _ = _run(engine, warm, feed)
    signal = _approved(signals, "buy")[0]
    repo = _repo()
    settings = replace(get_settings(), model_3_enabled=True)
    first = Model3PaperScanner(_asset(signal.asset), settings=settings, repo=repo)
    assert first._on_signal(signal)

    restarted = Model3PaperScanner(_asset(signal.asset), settings=settings, repo=repo)
    stamp = signal.entry_time_utc + timedelta(minutes=1)
    restarted.warm([make_candle(stamp, signal.entry, signal.tp + 1.0,
                                signal.entry - 0.01, signal.tp)])

    assert repo.recent_trades()[0].outcome == "WIN"
