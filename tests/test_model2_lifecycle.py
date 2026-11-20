"""Model 2 observation/restart/pipeline regressions; network and broker are stubbed.

The legacy close-entry fixtures are now explicit adversarial/display Signals.
They are never returned by the reconstructed engine or allowed into its pipeline.
"""
from dataclasses import replace
from datetime import datetime, timedelta
import json

import pytest

from test_model2 import (ASSET, TUE, _feed, _q, _repo, _settings, _strategy,
                         history, confirmation, ready, mirror)
from trading import time_utils as tu
from trading.executor import Executor
from trading.model2 import MODEL_2, ENTRY_BLOCKED, model_meta
from trading.model2_scanner import Model2Scanner
from trading.signal_engine import Signal
from backtesting.engine import BacktestRunner
from notifications.telegram import TelegramNotifier, SendResult, format_signal_alert


def scanner(repo, **kwargs):
    return Model2Scanner(ASSET, settings=_settings(), repo=repo, **kwargs)


def quote(direction="buy", seconds=2):
    stamp = tu.ny_to_utc(datetime(2026, 1, TUE, 7, 20)) + timedelta(seconds=seconds)
    bid, ask = ((75.1, 75.2) if direction == "buy" else (124.8, 124.9))
    return dict(time_utc=stamp, bid=bid, ask=ask)


def live_ready(direction="buy", target=105):
    engine = ready(direction, target)
    engine.quote_entries = True
    assert _feed(engine, confirmation(direction)) == []
    return engine


def enter_quote(engine, q):
    return engine.feed_quote(t_utc=q["time_utc"], bid=q["bid"], ask=q["ask"])


def example_signal(direction="buy", basis="live_quote"):
    """Explicit synthetic legacy/adversarial payload; NOT an engine result."""
    q = quote(direction)
    return Signal(asset="TEST", direction=direction, model=MODEL_2,
        entry=75 if direction == "buy" else 125,
        sl=59 if direction == "buy" else 141, tp=105 if direction == "buy" else 95,
        entry_time_utc=q["time_utc"], entry_time_ny=tu.utc_to_ny(q["time_utc"]),
        purge_time_ny=datetime(2026, 1, TUE, 7), cisd_tf="M5",
        session_primary="m2_ny_am", session_keys=["m2_ny_am"], digits=2,
        status="APPROVED", risk_approved=True, rr=30/16, setup_id="synthetic-legacy-example",
        model_meta=json.dumps({"entry_basis": basis, "timeframe": "M15", "cisd_timeframe": "M5",
            "cisd_confirmed_at_ny": "2026-01-06T07:20:00", "liquidity_side": "SELLSIDE" if direction == "buy" else "BUYSIDE",
            "liquidity_source_session_label": "Asian", "liquidity_source_date": "2026-01-05",
            "liquidity_level": 60 if direction == "buy" else 140, "purge_candle_high": 80,
            "purge_candle_low": 59.02}))


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_quote_cannot_confirm_and_observation_uses_executable_quote_side(direction):
    engine = ready(direction, 105)
    q = quote(direction)
    assert enter_quote(engine, dict(q, bid=81, ask=81.1)) == []
    assert engine._setups[direction].confirmation is None
    engine = live_ready(direction)
    assert enter_quote(engine, q) == []
    obs = engine.observations(direction)["entry_observation"]
    assert obs["quote_price"] == (q["ask"] if direction == "buy" else q["bid"])
    assert obs["time_utc"] == q["time_utc"].isoformat() and not obs["executable"]
    assert enter_quote(engine, q) == []
    assert engine.state(direction) == ENTRY_BLOCKED


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_quote_spread_or_slippage_can_fail_rr(direction):
    engine = live_ready(direction, target=99)
    q = quote(direction)
    assert enter_quote(engine, q) == []
    entry, sl, tp = (q["ask"], 59, 99) if direction == "buy" else (q["bid"], 141, 101)
    assert not engine.risk.approve(entry, sl, tp, direction).approved
    assert engine.state(direction) == ENTRY_BLOCKED


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_no_quote_after_confirmation_does_not_expire_narrative_or_allow_entry(direction):
    engine = live_ready(direction)
    assert enter_quote(engine, quote(direction, seconds=11)) == []
    assert engine.state(direction) == ENTRY_BLOCKED and engine.pending_setups == 1


@pytest.mark.parametrize("direction", ["buy", "sell"])
@pytest.mark.parametrize("sl", [75, 76, float("nan"), float("inf"), -1])
def test_invalid_sl_rejected_at_entry(direction, sl):
    engine = live_ready(direction)
    stop = sl if direction == "buy" else 200 - sl
    engine._setups[direction].stop_price = stop
    assert enter_quote(engine, quote(direction)) == []
    assert engine._build_signal(engine._setups[direction], confirmation(direction)[-1]) is None
    assert not engine.risk.approve(75 if direction == "buy" else 125, stop, 105 if direction == "buy" else 95, direction).approved


@pytest.mark.parametrize("direction", ["buy", "sell"])
@pytest.mark.parametrize("outcome", ["session_transition", "outside", "confirmed", "deeper"])
def test_restart_never_revives_spent_purge_as_new_entry(direction, outcome):
    repo = _repo()
    first = scanner(repo)
    rows = history(direction, 105)
    if outcome == "outside":
        first.warm(rows[:-15])
        first.step([mirror(_q(TUE, 6, 30, 65, 75, 59, 65), direction)])
    else:
        first.warm(rows)
        if outcome == "session_transition":
            first.expire_at(tu.ny_to_utc(datetime(2026, 1, TUE, 11)))
        elif outcome == "deeper":
            assert first.step(confirmation(direction, l=58)) == 0
        else:
            assert first.step(confirmation(direction)) == 0
    state = json.loads(repo.recent_events_by_source(first._state_source, limit=1)[0].message)
    assert state["version"] == 2 and len(state["consumed"]) == 1
    second = scanner(repo)
    second.warm(rows)
    assert second.step(confirmation(direction)) == 0
    assert second.engine.pending_setups == (0 if outcome == "outside" else 1)
    assert repo.count_signals() == 0 and repo.recent_trades() == []


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_live_scanner_off_persists_observations_but_never_signals_or_orders(direction, monkeypatch):
    repo = _repo()
    sc = scanner(repo, live_quotes=True)
    monkeypatch.setattr(Executor, "_order_send", lambda *a: pytest.fail("real order"))
    sc.warm(history(direction, 105))
    assert sc.step(confirmation(direction)) == 0
    q = quote(direction)
    assert sc.feed_quote(q, now_utc=q["time_utc"]) == 0
    assert sc.engine._setups[direction].confirmation is not None
    assert repo.recent_events_by_source(sc._state_source)
    assert repo.count_signals() == 0 and repo.recent_trades() == []
    assert sc.feed_quote(q, now_utc=q["time_utc"]) == 0
    assert scanner(repo)._on_signal(example_signal(direction)) is False


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_warmup_and_stale_backfill_cannot_execute(direction):
    sc = scanner(_repo(), live_quotes=True)
    sc.warm(history(direction, 105) + confirmation(direction))
    assert sc.engine.pending_setups == 1
    q = quote(direction)
    assert sc.feed_quote(q, now_utc=q["time_utc"]+timedelta(minutes=5)) == 0
    sc.expire_at(q["time_utc"] + timedelta(minutes=5))
    assert sc.engine.pending_setups == 1 and sc.repo.count_signals() == 0


@pytest.mark.parametrize("age", [-1, 30])
def test_future_or_stale_quote_does_not_authorize_entry(age):
    sc = scanner(_repo(), live_quotes=True)
    sc.warm(history(target=105))
    sc.step(confirmation())
    q = quote()
    assert sc.feed_quote(q, now_utc=q["time_utc"] + timedelta(seconds=age)) == 0
    assert sc.engine._setups["buy"].entry_observation == {}
    assert sc.repo.count_signals() == 0


def test_persistence_failure_blocks_pipeline(monkeypatch):
    repo = _repo()
    sc = scanner(repo)
    sc.warm(history()[:-15])
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(repo, "log_event", fail)
    with pytest.raises(OSError, match="disk full"):
        sc.step(history()[-15:])
    assert sc._held and sc.step(confirmation()) == 0
    assert repo.count_signals() == 0 and repo.recent_trades() == []


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_exact_decimal_rr_also_passes_executor_recheck(direction):
    asset = replace(ASSET, digits=4)
    engine = _strategy(asset=asset)
    sc = Model2Scanner(asset, settings=_settings(), repo=_repo(), engine=engine)
    entry, sl, tp = (0.75, 0.59, 0.99) if direction == "buy" else (1.25, 1.41, 1.01)
    assert engine.risk.approve(entry, sl, tp, direction).approved
    assert sc.executor.risk.approve(entry, sl, tp, direction).approved


@pytest.mark.parametrize("direction", ["buy", "sell"])
@pytest.mark.parametrize("delay,reason", [(0, "model2_unresolved_Q03_Q11"), (30, "model2_quote_expired"),
                                         (4 * 3600, "model2_session_expired")])
def test_final_send_checks_quote_age_and_session(direction, delay, reason, monkeypatch):
    signal = example_signal(direction)
    sc = scanner(_repo())
    now = signal.entry_time_utc + timedelta(seconds=delay)
    monkeypatch.setattr(tu, "now_utc", lambda: now)
    monkeypatch.setattr(Executor, "_send", lambda *a: pytest.fail("unresolved route reached send"))
    result = sc.executor._send(signal, "TEST", 1, now)
    assert result.reason == reason


def test_historical_signal_cannot_reach_order_funnel(monkeypatch):
    signal = example_signal(basis="historical_m5_close")
    sc = scanner(_repo())
    monkeypatch.setattr(Executor, "_send", lambda *a: pytest.fail("historical send"))
    assert sc.executor._send(signal, "TEST", 1, signal.entry_time_utc).reason == "model2_requires_live_quote"


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_telegram_legacy_signal_and_channel_identical(direction):
    signal = example_signal(direction)
    text = format_signal_alert(signal)
    assert text.splitlines()[1] == "Model:               MODEL 2"
    assert "M5 CISD" in text and "closed 7:20 AM NY" in text
    assert "Purge (M15)" in text and "Stop anchor:" in text
    assert "FVG" not in text and "trades above" not in text and "trades below" not in text
    chat, channel = [], []
    notifier = TelegramNotifier(settings=_settings(telegram_enabled=True, telegram_bot_token="test",
        telegram_chat_id="chat", telegram_channel_id="channel"),
        transport=lambda body: chat.append(body) or SendResult(True),
        channel_transport=lambda body: channel.append(body) or SendResult(True))
    assert notifier.send_signal(signal).ok
    assert chat == channel == [text]


@pytest.mark.parametrize("direction", ["buy", "sell"])
@pytest.mark.parametrize("exit_kind", ["end", "tp", "sl", "both", "gap"])
def test_backtest_does_not_invent_entries_or_outcomes_for_unresolved_routes(direction, exit_kind):
    runner = BacktestRunner(ASSET, model=MODEL_2,
        strategy_factory=lambda asset: _strategy(asset=asset))
    bars = history(direction) + confirmation(direction)
    if exit_kind != "end":
        hh, mm = (7, 25) if exit_kind == "gap" else (7, 20)
        bar = _q(TUE, hh, mm, 75, 100 if exit_kind in ("tp", "both", "gap") else 80,
                 58 if exit_kind in ("sl", "both") else 65, 75)
        bars.append(mirror(bar, direction))
    summary, trades = runner.run(bars)
    assert runner.strategy._setups[direction].confirmation is not None
    assert summary.n_signals == 0 and trades == []
    assert summary.params["model"] == MODEL_2


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_future_append_cannot_change_prior_confirmation(direction):
    bars = history(direction) + confirmation(direction)
    prefix, longer = _strategy(), _strategy()
    assert _feed(prefix, bars) == []
    assert _feed(longer, bars + [mirror(_q(TUE, 7, 20, 75, 100, 58, 90), direction)]) == []
    assert prefix._setups[direction].confirmation == longer._setups[direction].confirmation
    assert prefix.observations(direction)["observation_id"] == longer.observations(direction)["observation_id"]


def test_runner_existing_poll_routes_closed_cisd_then_quote_to_model2(tmp_path, monkeypatch):
    from test_runner import _env, _jobs, _FakeClient, _FakeMarket, _FakeScanner, _wait_for
    settings, maker = _env(tmp_path, monkeypatch)
    settings = replace(settings, model_2_enabled=True, auto_trading=False,
        auto_trading_override=None, ai_enabled=False, telegram_enabled=False,
        scanner_poll_interval_ms=50, min_rr=1.5, sl_min_offset_ticks=2)
    q = quote()
    monkeypatch.setattr(tu, "now_utc", lambda: q["time_utc"])
    monkeypatch.setattr(tu, "now_ny", lambda: tu.utc_to_ny(q["time_utc"]))
    monkeypatch.setattr(Executor, "_order_send", lambda *a: pytest.fail("live order"))
    class QuoteClient(_FakeClient):
        def symbol_tick(self, symbol):
            self.tick_calls.append(symbol)
            return q
    class Market(_FakeMarket):
        def poll_closed_candles(self, symbol, lookback=3):
            super().poll_closed_candles(symbol, lookback)
            return confirmation()
    built = []
    def factory(asset, cfg, repo, equity):
        sc = Model2Scanner(asset, settings=cfg, repo=repo, live_quotes=True)
        built.append(sc)
        return sc
    client = QuoteClient()
    market = Market(candles=history(target=105))
    jobs = _jobs(settings, maker, assets=(ASSET,), client_factory=lambda s: client,
                 market_factory=lambda c, s: market, model2_scanner_factory=factory)
    try:
        assert jobs.start_live()["ok"]
        assert _wait_for(lambda: built and built[0].engine._setups.get("buy") is not None
                         and built[0].engine._setups["buy"].confirmation is not None)
    finally:
        jobs.stop_live(timeout=5)
    assert len(_FakeScanner.instances) == 1
    assert _FakeScanner.instances[0].steps == market.polls
    assert len(client.tick_calls) == market.polls
    from database.repository import Repository
    with Repository(session=maker()) as repo:
        assert repo.count_signals() == 0 and repo.recent_trades() == []
