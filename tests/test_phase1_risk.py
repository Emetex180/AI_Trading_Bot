"""Phase 1 risk guard tests: temporary SQLite and read/send MT5 doubles only."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace as Row

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError

from config import reload_settings
from database import models
from database.repository import Repository, ensure_schema
from notifications.telegram import SendResult, TelegramNotifier
from runner import (_default_model2_scanner_factory, _default_model3_scanner_factory,
                    _default_scanner_factory)
from trading import mt5_client, time_utils as tu
from trading.executor import EXECUTION_FAILED, EXECUTION_SENT, EXECUTION_SKIPPED
from trading.risk_limits import account_key, ny_period_starts, observe_peak
from test_auto_trading_models import web
from test_executor import _SendingExecutor, _signal
from test_live_execution_models import (_execution_signal, _fake_mt5, _settings_for_execution, ASSET)
from test_runner import _FakeClient, _env, _jobs, _wait_for
from test_web import _sign_in
from app.web import create_app


class Broker:
    def __init__(self):
        self.account = Row(login=123, server="Mock", currency="USD", equity=1000.0)
        self.positions = ()
        self.orders = ()
        self.deals = ()
        self.deal_visible = True

    def account_info(self):
        return self.account

    def open_positions(self):
        return self.positions

    def working_orders(self):
        return self.orders

    def trade_deals(self, start, end):
        return tuple(d for d in self.deals if start <= tu.utc_epoch_to_naive(d.time) <= end)

    def submission_in_capacity_view(self, order, deal, *, symbol, direction, lots, positions_before):
        return ((order, deal) == (101, 102) and self.deal_visible
                and symbol == "TEST" and direction in ("buy", "sell") and lots > 0
                and positions_before == tuple(self.positions))

    def symbol_tick(self, _symbol):
        return {"bid": 100, "ask": 100, "time_utc": tu.now_utc()}

    def profit_at_price(self, side, symbol, volume, price, exit_price):
        # Different contracts deliberately have different account-currency loss
        # per price unit. A sum of lots cannot pass this check.
        multiplier = {"METAL": 25, "TEST": 1}[symbol]
        return volume * multiplier * (exit_price - price) * (1 if side == "buy" else -1)


def deal(stamp, ticket, profit, *, kind=1, commission=0, swap=0, fee=0):
    return Row(ticket=ticket, time=stamp.replace(tzinfo=timezone.utc).timestamp(),
               type=kind, profit=profit, commission=commission, swap=swap, fee=fee)


def executor(store, broker=None, **settings):
    return _SendingExecutor(settings=_settings_for_execution(**settings),
                            repo=store, risk_client=broker)


def send(ex, model="MODEL_1", signal=None):
    return ex.execute(signal or _signal(model=model), symbol="TEST", equity=1000)


@pytest.mark.parametrize("factory,model", [
    (_default_scanner_factory, "MODEL_1"),
    (_default_model2_scanner_factory, "MODEL_2"),
    (_default_model3_scanner_factory, "MODEL_3"),
])
def test_persisted_stop_overrides_runtime_arming_for_all_models(risk_store, monkeypatch,
                                                                factory, model):
    broker_calls = _fake_mt5(monkeypatch)
    settings = _settings_for_execution(db_url=risk_store.settings.db_url)
    before = factory(ASSET, settings, risk_store, lambda: 1000)
    # The stop was initially absent. Mutate it from another session/connection.
    assert before.repo.get_emergency_stop() is None
    with Repository(settings=settings) as other:
        stop = other.activate_emergency_stop("Investigating feed", actor_id=17)
        token = stop.activation_id
    # An already constructed scanner and a scanner with new settings both obey.
    assert before._on_signal(_execution_signal(model, "buy", f"{model}-running"))
    with Repository(settings=settings) as restarted:
        scanner = factory(ASSET, replace(settings, auto_trading=True, auto_trading_override=None),
                          restarted, lambda: 1000)
        assert scanner._on_signal(_execution_signal(model, "sell", f"{model}-restarted"))
        assert {t.reason for t in restarted.recent_trades()} == {"emergency_stop_active"}
        assert restarted.get_emergency_stop().activation_id == token
    assert broker_calls == []


def test_stop_set_after_reservation_still_prevents_dispatch(risk_store, monkeypatch):
    ex = executor(risk_store)
    reserve = ex._reserve

    def activate_after_check(*args):
        result = reserve(*args)
        with Repository(settings=risk_store.settings) as other:
            other.activate_emergency_stop("Stop in dispatch gap", actor_id=1)
        return result

    monkeypatch.setattr(ex, "_reserve", activate_after_check)
    assert send(ex).reason == "emergency_stop_active"
    assert not ex.calls


def test_dispatch_holds_same_sqlite_writer_lock_as_emergency_stop(risk_store, monkeypatch):
    ex = executor(risk_store)
    path = str(risk_store.session.get_bind().url.database)
    submit = ex._order_send
    locks = []

    def could_not_activate_inside_dispatch(*args):
        with closing(sqlite3.connect(path, timeout=0)) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                locks.append(str(exc))
        return submit(*args)

    monkeypatch.setattr(ex, "_order_send", could_not_activate_inside_dispatch)
    assert send(ex).status == EXECUTION_SENT
    assert len(locks) == 1 and "locked" in locks[0]
    with Repository(settings=risk_store.settings) as other:
        other.activate_emergency_stop("Hold next order", actor_id=1)
    assert send(ex).reason == "emergency_stop_active"
    assert len(ex.calls) == 1


def test_audit_commit_failure_cannot_leave_stop_in_partial_state(risk_store):
    stop = risk_store.activate_emergency_stop("Review", actor_id=7)
    token = stop.activation_id

    def bad_commit(*_args):
        raise OperationalError("audit failed", [], RuntimeError("test failure"))

    event.listen(risk_store.session, "before_commit", bad_commit, once=True)
    with pytest.raises(OperationalError):
        risk_store.reset_emergency_stop("Reviewed", actor_id=8, activation_id=token)
    assert risk_store.get_emergency_stop().active
    assert len(risk_store.recent_events_by_source("emergency_stop")) == 1


def test_admin_stop_api_is_audited_and_rejects_stale_reset(risk_store):
    settings = _settings_for_execution(auto_trading_override=None)
    client, _jobs = web(settings, risk_store)
    get_risk = client.get("/api/risk")
    csrf = {"X-CSRF-Token": get_risk.json["csrf_token"]}
    assert get_risk.headers["Cache-Control"] == "no-store"
    activation = {"action": "activate_stop", "reason": "Investigate"}
    assert client.post("/api/risk", json=activation).status_code == 400
    assert client.post("/api/risk", json=activation,
                       headers={**csrf, "Origin": "https://invalid.example"}).status_code == 403
    assert client.post("/api/risk", json={**activation, "reason": " "}, headers=csrf).status_code == 400
    first = client.post("/api/risk", json=activation, headers=csrf).json["risk"]["emergency_stop"]
    assert first["active"] and first["activated_at_utc"].endswith("Z")
    second = client.post("/api/risk", json={**activation, "reason": "Still investigating"},
                         headers=csrf).json["risk"]["emergency_stop"]
    reset = {"action": "reset_stop", "activation_id": first["activation_id"], "reason": "Resolved"}
    assert client.post("/api/risk", json=reset, headers=csrf).status_code == 409
    assert risk_store.get_emergency_stop().active
    assert client.post("/api/auto-trading", json={"enabled": True}).status_code == 200
    assert client.get("/api/status").json["risk"]["held"]
    ex = executor(risk_store)
    assert send(ex).reason == "emergency_stop_active"
    assert not ex.calls
    reset["activation_id"] = second["activation_id"]
    response = client.post("/api/risk", json=reset, headers=csrf)
    assert response.status_code == 200
    assert response.json["risk"]["emergency_stop"]["reset_reason"] == "Resolved"
    assert not response.json["risk"]["held"]
    events = list(reversed(risk_store.recent_events_by_source("emergency_stop")))
    assert [e.message.split()[0] for e in events] == ["Activated", "Activated", "Reset"]
    assert all("admin #" in e.message for e in events)
    assert send(ex).status == EXECUTION_SENT


def test_non_admin_cannot_read_or_change_stop(risk_store):
    app = create_app(settings=_settings_for_execution(), repository=risk_store, setup_db=False)
    with app.test_client() as client:
        assert client.get("/api/risk").status_code in {302, 401}
        _sign_in(client, risk_store, role=models.ROLE_CLIENT)
        assert client.get("/api/risk").status_code == 403
        assert client.post("/api/risk", json={"action": "activate_stop", "reason": "hold"}).status_code == 403
    assert risk_store.get_emergency_stop() is None


def test_config_hold_survives_even_explicit_db_reset(risk_store):
    stop = risk_store.activate_emergency_stop("Manual hold", actor_id=2)
    risk_store.reset_emergency_stop("Manual review", actor_id=2, activation_id=stop.activation_id)
    ex = executor(risk_store, risk_emergency_stop=True)
    assert send(ex).reason == "emergency_stop_configured"
    assert not ex.calls


def test_missing_storage_fails_closed_even_with_no_limits():
    engine = create_engine("sqlite://")  # no risk tables
    try:
        with Repository(engine=engine) as repo:
            ex = executor(repo)
            assert send(ex).reason == "risk_state_unavailable"
            assert not ex.calls
    finally:
        engine.dispose()


def test_reservation_commit_failure_prevents_send(risk_store):
    def bad_commit(*_args):
        raise OperationalError("write failed", [], RuntimeError("test failure"))

    event.listen(risk_store.session, "before_commit", bad_commit, once=True)
    ex = executor(risk_store)
    assert send(ex).reason == "risk_state_unavailable"
    assert not ex.calls
    assert "risk_state_unavailable" in risk_store.recent_events_by_source("risk")[0].message


@pytest.mark.parametrize("key,value", [
    ("RISK_MAX_DAILY_LOSS", "NaN"), ("RISK_MAX_WEEKLY_LOSS", "inf"),
    ("RISK_MAX_DRAWDOWN", "-1"), ("RISK_MAX_CONCURRENT_EXPOSURE", "broken"),
    ("RISK_MAX_OPEN_POSITIONS", "2.5"), ("RISK_MAX_TRADES_PER_MODEL", "0"),
    ("RISK_EMERGENCY_STOP", "ture"),
])
def test_invalid_configuration_is_not_silently_disabled(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key):
        reload_settings()


def test_ny_calendar_boundaries_across_dst():
    # Sunday begins in EST; Monday starts in EDT after a 23-hour day.
    assert ny_period_starts(datetime(2026, 3, 9, 3, 59, 59)) == (
        datetime(2026, 3, 8, 5), datetime(2026, 3, 2, 5))
    assert ny_period_starts(datetime(2026, 3, 9, 4)) == (datetime(2026, 3, 9, 4),) * 2


def test_daily_weekly_limits_include_trading_costs_not_cash_transfers(risk_store, monkeypatch):
    now = datetime(2026, 3, 10, 12)
    monkeypatch.setattr(tu, "now_utc", lambda: now)
    day, week = ny_period_starts(now)
    broker = Broker()
    broker.deals = (deal(week - timedelta(seconds=1), 1, -900),
                    deal(day - timedelta(seconds=1), 2, -80),
                    deal(day, 3, -90, commission=-5, swap=-3, fee=-2),
                    deal(day, 4, 1000, kind=2))  # not trading P/L
    ex = executor(risk_store, broker, risk_max_daily_loss=100, risk_max_weekly_loss=180)
    result = send(ex)
    assert result.reason == "risk_limit:daily_loss,weekly_loss"
    assert result.status == EXECUTION_SKIPPED
    assert not ex.calls
    event = risk_store.recent_events_by_source("risk")[0].message
    assert "daily_loss=100" in event and "weekly_loss=180" in event


def test_drawdown_high_water_is_persistent_and_isolated_by_account(risk_store):
    broker = Broker()
    with risk_store.risk_transaction():
        assert observe_peak(risk_store, broker.account) == 1000
    broker.account.equity = 900
    with Repository(settings=risk_store.settings) as reopened:
        ex = executor(reopened, broker, risk_max_drawdown=100)
        assert send(ex).reason == "risk_limit:drawdown"
        assert not ex.calls
        assert reopened.get_risk_state(account_key(broker.account)).peak_equity == 1000
        broker.account.login = 555
        assert send(ex).status == EXECUTION_SENT
        assert reopened.get_risk_state(account_key(broker.account)).peak_equity == 900


def test_live_worker_samples_drawdown_without_requiring_a_signal(tmp_path, monkeypatch):
    settings, maker = _env(tmp_path, monkeypatch)

    class Terminal(_FakeClient):
        reads = 0

        def account_info(self):
            self.reads += 1
            return Row(login=987, server="Mock", currency="USD",
                       equity=1200 if self.reads == 1 else 900)

    terminal = Terminal()
    jobs = _jobs(replace(settings, risk_max_drawdown=100, model_3_enabled=False,
                         scanner_poll_interval_ms=25), maker, client_factory=lambda _: terminal)
    try:
        assert jobs.start_live()["ok"]
        assert _wait_for(lambda: terminal.reads >= 2)
        with maker() as session:
            repo = Repository(session=session)
            key = account_key(Row(login=987, server="Mock", currency="USD"))
            assert repo.get_risk_state(key).peak_equity == 1200
        assert jobs.live_state()["signals_session"] == 0
    finally:
        jobs.shutdown()


def test_quota_counts_legacy_sends_and_reservations_not_paper_or_other_models(risk_store, monkeypatch):
    today = datetime(2026, 6, 5, 12)
    clock = [today]
    monkeypatch.setattr(tu, "now_utc", lambda: clock[0])
    ex = executor(risk_store, risk_max_trades_per_model=2)
    legacy = _signal(setup_id="legacy")
    sid = risk_store.save_signal(legacy).id
    risk_store.save_trade(ex._result(legacy, "TEST", 1, EXECUTION_SENT, "", today), sid)
    paper = replace(legacy, setup_id="paper-stub")
    paper_id = risk_store.save_signal(paper).id
    risk_store.save_trade(ex._skipped(paper, "TEST", 0, "paper", today), paper_id)
    live = replace(legacy, setup_id="journaled")
    live_id = risk_store.save_signal(live).id
    result = send(ex, signal=live)
    assert result.status == EXECUTION_SENT
    risk_store.save_trade(result, live_id)
    assert risk_store.model_submissions_since("MODEL_1", ny_period_starts(today)[0]) == 2
    with Repository(settings=risk_store.settings) as reopened:
        second = executor(reopened, risk_max_trades_per_model=2)
        assert send(second).reason == "risk_limit:trades_per_model"
        assert send(second, "MODEL_2").status == EXECUTION_SENT
        clock[0] += timedelta(days=1)
        assert send(second).status == EXECUTION_SENT


def test_open_position_cap_includes_working_orders_and_the_proposed_order(risk_store):
    broker = Broker()
    broker.positions = (Row(magic=0),)  # manual positions are still account exposure
    broker.orders = (Row(magic=0),)
    ex = executor(risk_store, broker, risk_max_open_positions=2)
    assert send(ex).reason == "risk_limit:open_positions"
    assert not ex.calls
    broker.orders = ()
    ex._order_send = lambda *args: Row(retcode=10009, order=101, deal=102)
    assert send(ex).status == EXECUTION_SENT
    assert risk_store.risk_claims() == []
    # A DONE + deal alone does not invent or count an additional open position.
    assert broker.positions == (Row(magic=0),)


@pytest.mark.parametrize("direction,sl,tp", [("buy", 98, 104), ("sell", 102, 96)])
def test_exposure_uses_broker_currency_math_and_projected_size(risk_store, direction, sl, tp):
    broker = Broker()
    # Existing loss-to-stop: 0.5 lots * 25 USD/unit * 2 units = 25 USD.
    broker.positions = (Row(type=1, symbol="METAL", volume=0.5, price_current=100, sl=102),)
    signal = _signal(direction=direction, entry=100, sl=sl, tp=tp)
    ex = executor(risk_store, broker, risk_max_concurrent_exposure=34)
    assert send(ex, signal=signal).reason == "risk_limit:concurrent_exposure"
    assert not ex.calls
    assert "concurrent_exposure=35" in risk_store.recent_events_by_source("risk")[0].message
    broker.positions[0].sl = 0  # cannot verify bounded exposure without the stop
    assert send(ex, signal=signal).reason == "risk_state_unavailable"
    assert not ex.calls


@pytest.mark.parametrize("retcode", [None, 10012, 10008, 10010, 10009])
def test_unverified_capacity_holds_after_restart_until_audited_review(risk_store, retcode):
    broker = Broker()
    broker.deal_visible = False
    ex = executor(risk_store, broker, risk_max_open_positions=3)
    ex._order_send = lambda *args: (None if retcode is None else Row(retcode=retcode, order=101, deal=102))
    result = send(ex)
    assert result.status == (EXECUTION_SENT if retcode == 10009 else EXECUTION_FAILED)
    with Repository(settings=risk_store.settings) as reopened:
        # Even removing the opt-in cap doesn't discard the unresolved claim.
        second = executor(reopened)
        assert send(second).reason == "risk_submission_unverified"
        assert not second.calls
        [state] = reopened.risk_claims()
        token = state.capacity_claim
        assert not reopened.acknowledge_risk_claim(token, "Checked terminal", actor_id=3)
        stop = reopened.activate_emergency_stop("Reviewing uncertain order", actor_id=3)
        assert reopened.acknowledge_risk_claim(token, "Verified broker orders and deals", actor_id=3)
        assert reopened.risk_claims() == []
        assert send(second).reason == "emergency_stop_active"
        reopened.reset_emergency_stop("Review complete", actor_id=3, activation_id=stop.activation_id)
        assert send(second).status == EXECUTION_SENT


def test_definitive_rejection_releases_capacity_but_not_the_model_slot(risk_store):
    ex = executor(risk_store, Broker(), risk_max_open_positions=3, risk_max_trades_per_model=1)
    ex._order_send = lambda *args: Row(retcode=10006)
    assert send(ex).reason == "broker_rejected:10006"
    assert risk_store.risk_claims() == []
    assert send(ex).reason == "risk_limit:trades_per_model"


@pytest.mark.parametrize("method,setting", [
    ("positions_get", "risk_max_open_positions"),
    ("orders_get", "risk_max_open_positions"),
    ("history_deals_get", "risk_max_daily_loss"),
    ("order_calc_profit", "risk_max_concurrent_exposure"),
])
def test_mt5_error_is_distinct_from_empty_data(risk_store, monkeypatch, method, setting):
    broker = Broker()
    mt5 = Row(terminal_info=lambda: Row(connected=True),
              account_info=lambda: Row(**vars(broker.account), name="", balance=1000, leverage=30,
                                       margin_free=1000),
              positions_get=lambda: (), orders_get=lambda: (), history_deals_get=lambda *args: (),
              ORDER_TYPE_BUY=0)
    setattr(mt5, method, lambda *args: None)
    monkeypatch.setattr(mt5_client, "_mt5", mt5)
    cfg = _settings_for_execution(**{setting: 10})
    client = mt5_client.MT5Client(cfg)
    monkeypatch.setattr(client, "symbol_tick", broker.symbol_tick)
    ex = _SendingExecutor(settings=cfg, repo=risk_store, risk_client=client)
    assert send(ex).reason == "risk_state_unavailable"
    assert not ex.calls
    assert method in risk_store.recent_events_by_source("risk")[0].message


@pytest.mark.parametrize("entry,updated,verified", [(0, None, False), (0, 4999, False),
                                                   (0, 5000, True), (1, None, True)])
def test_broker_capacity_uses_position_identifier_and_update_time(monkeypatch, entry, updated, verified):
    fill = Row(ticket=17, order=53, position_id=97, time_msc=5000, entry=entry, type=0,
               symbol="TEST", volume=0.3)
    position = Row(identifier=97, ticket=111, time_update_msc=updated, symbol="TEST", volume=0.3, type=0)
    calls = []
    monkeypatch.setattr(mt5_client, "_mt5", Row(
        terminal_info=lambda: Row(connected=True),
        history_deals_get=lambda **kwargs: calls.append(kwargs) or (fill,),
        positions_get=lambda: (position,) if updated is not None else ()))
    terminal = mt5_client.MT5Client(_settings_for_execution())
    assert terminal.submission_in_capacity_view(53, 17, symbol="TEST", direction="buy", lots=0.3,
                                                positions_before=()) is verified
    assert calls == [{"ticket": 53}]


def test_proposed_exposure_uses_adverse_live_quote_and_rejects_stale_quotes(risk_store, monkeypatch):
    now = datetime(2026, 6, 5, 12)
    monkeypatch.setattr(tu, "now_utc", lambda: now)
    broker = Broker()
    quote = {"bid": 101, "ask": 102, "time_utc": now}
    broker.symbol_tick = lambda _symbol: quote
    ex = executor(risk_store, broker, risk_max_concurrent_exposure=19)
    signal = _signal(direction="buy", entry=100, sl=98, tp=104)
    # 5 lots, an ask of 102 and SL 98: $20, not the $10 at the signal's entry.
    assert send(ex, signal=signal).reason == "risk_limit:concurrent_exposure"
    quote["time_utc"] -= timedelta(seconds=11)
    assert send(ex, signal=signal).reason == "risk_state_unavailable"
    assert not ex.calls


def test_account_change_after_preflight_clears_unsubmitted_claim(risk_store, monkeypatch):
    broker = Broker()
    ex = executor(risk_store, broker, risk_max_open_positions=3)
    reserve = ex._reserve

    def switch_account(*args):
        result = reserve(*args)
        broker.account.login += 1
        return result

    monkeypatch.setattr(ex, "_reserve", switch_account)
    assert send(ex).reason == "risk_state_unavailable"
    assert not ex.calls and risk_store.risk_claims() == []


def test_failure_after_send_does_not_erase_the_reservation(risk_store):
    ex = executor(risk_store, Broker(), risk_max_open_positions=3)

    def failed_commit(*_args):
        raise OperationalError("write failed", [], RuntimeError("test failure"))

    def submit(*_args):
        event.listen(risk_store.session, "before_commit", failed_commit, once=True)
        return Row(retcode=10009, order=101, deal=102)

    ex._order_send = submit
    assert send(ex).status == EXECUTION_SENT
    assert len(risk_store.risk_claims()) == 1
    assert send(ex).reason == "risk_submission_unverified"


def test_api_claim_acknowledgement_leaves_stop_active(risk_store):
    ex = executor(risk_store, Broker(), risk_max_open_positions=3)
    ex._order_send = lambda *args: None
    assert send(ex).status == EXECUTION_FAILED
    client, _jobs = web(_settings_for_execution(), risk_store)
    status = client.get("/api/risk").json
    claim = status["risk"]["capacity_claims"][0]["id"]
    headers = {"X-CSRF-Token": status["csrf_token"]}
    ack = {"action": "acknowledge_submission", "claim_id": claim, "reason": "Broker reviewed"}
    assert client.post("/api/risk", json=ack, headers=headers).status_code == 409
    assert client.post("/api/risk", json={"action": "activate_stop", "reason": "Review"},
                       headers=headers).status_code == 200
    result = client.post("/api/risk", json=ack, headers=headers)
    assert result.status_code == 200
    assert result.json["risk"]["emergency_stop"]["active"]
    assert result.json["risk"]["capacity_claims"] == []


def test_disconnected_terminal_prevents_order_even_with_previously_known_equity(risk_store, monkeypatch):
    monkeypatch.setattr(mt5_client, "_mt5", Row(terminal_info=lambda: Row(connected=False)))
    cfg = _settings_for_execution(risk_max_open_positions=1)
    ex = _SendingExecutor(settings=cfg, repo=risk_store, risk_client=mt5_client.MT5Client(cfg))
    assert send(ex).reason == "risk_state_unavailable"
    assert not ex.calls


def test_risk_alerts_opt_in_rate_limited_and_primary_only(risk_store, monkeypatch):
    messages = []
    mirrors = []
    broker = Broker()
    broker.positions = (Row(),)
    ex = executor(risk_store, broker, risk_max_open_positions=1, telegram_enabled=True,
                  telegram_bot_token="fake", telegram_chat_id="operator", telegram_channel_id="public")
    real = TelegramNotifier

    def notifier(**kwargs):
        return real(**kwargs, transport=lambda text: messages.append(text) or SendResult(ok=True),
                    channel_transport=mirrors.append)

    monkeypatch.setattr("notifications.telegram.TelegramNotifier", notifier)
    assert send(ex).reason == "risk_limit:open_positions"
    assert not messages
    ex.settings.risk_telegram_alerts = True
    assert send(ex).reason == send(ex).reason == "risk_limit:open_positions"
    assert len(messages) == 1 and not mirrors
    assert "risk_limit:open_positions" in messages[0] and "TEST" not in messages[0]
    assert len(risk_store.recent_events_by_source("risk")) == 3


def test_additive_schema_preserves_existing_records(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'existing.db'}")
    try:
        existing = [t for t in models.Base.metadata.sorted_tables
                    if t.name not in {"emergency_stop", "risk_state"}]
        models.Base.metadata.create_all(engine, tables=existing)
        with Repository(engine=engine) as repo:
            signal = _signal()
            row = repo.save_signal(signal)
            ex = executor(repo)
            repo.save_trade(ex._skipped(signal, "TEST", 0, "auto_trading_disabled", tu.now_utc()), row.id)
        ensure_schema(engine)
        ensure_schema(engine)
        with Repository(engine=engine) as repo:
            assert repo.count_signals() == repo.count_trades() == 1
            assert repo.recent_trades()[0].reason == "auto_trading_disabled"
            assert repo.get_emergency_stop() is None
            assert repo.risk_claims() == []
    finally:
        engine.dispose()
