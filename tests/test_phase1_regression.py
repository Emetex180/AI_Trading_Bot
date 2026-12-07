"""Cross-layer Phase 1 regression with fake MT5 and separate SQLite sessions."""
from dataclasses import replace
from datetime import timedelta

import pytest

from app.web import create_app
from database.repository import Repository
from runner import JobManager
from scanner import AssetScanner
from trading import time_utils as tu
from trading.executor import Executor
from trading.model2_live import Model2LiveScanner
from trading.model3_live import Model3LiveScanner
from trading.risk_limits import account_key

from test_broker_reconciliation import NOW, OPENED, broker, deal, order, poll, position
from test_dashboard_operations import _forbid_mt5, _settings
from test_execution_trace import scanner, signal
from test_runner import _env, _FakeScanner, _jobs, _wait_for
from test_web import _sign_in


@pytest.mark.parametrize("cls,model,direction,side", [
    (AssetScanner, "MODEL_1", "buy", 0),
    (Model2LiveScanner, "MODEL_2", "sell", 1),
    (Model3LiveScanner, "MODEL_3", "buy", 0),
])
def test_timed_out_signal_restarts_and_reconciles_through_console_and_metrics(
        risk_store, broker, poll, monkeypatch, cls, model, direction, side):
    terminal, client = broker
    requests = []

    def lost_reply(request):
        requests.append(dict(request))
        raise TimeoutError("fixture: reply lost after dispatch")

    monkeypatch.setattr(terminal, "order_send", lost_reply)
    sig = replace(signal(model, direction), entry_time_utc=NOW)
    live = scanner(risk_store, client, cls, broker_reconciliation_enabled=True)
    assert type(live.executor) is Executor
    assert live._on_signal(sig)
    [request] = requests
    assert (request["symbol"], request["type"]) == ("TEST", side)
    assert (request["price"], request["sl"], request["tp"]) == (sig.entry, sig.sl, sig.tp)
    [original] = risk_store.recent_trades()
    assert original.status == "FAILED" and original.reason == "order_send_error:TimeoutError"

    engine = risk_store.session.get_bind()
    with (Repository(settings=risk_store.settings, engine=engine) as restarted,
          Repository(settings=risk_store.settings, engine=engine) as reader):
        # Fresh scanner and repository, with no preexisting in-memory seen set.
        handled_again = scanner(restarted, client, cls, broker_reconciliation_enabled=True)._on_signal(sig)
        assert len(requests) == 1, "The same fingerprint reached the native binding after restart"
        assert not handled_again
        assert restarted.count_trades() == restarted.count_signals() == 1
        before = restarted.execution_events(signal_id=original.signal_id)
        assert [e.stage for e in before][-3:] == ["ORDER_SUBMITTED", "EXECUTION_UNCERTAIN", "TRADE_RECORDED"]

        cfg = _settings(reader, broker_reconciliation_enabled=True)
        jobs = JobManager(cfg, client_factory=_forbid_mt5, repo_factory=lambda: reader)
        web = create_app(settings=cfg, repository=reader, setup_db=False, jobs=jobs).test_client()
        _sign_in(web, reader)
        account = account_key(terminal.account)

        def publish(*, available=True):
            now = tu.now_utc()
            restarted.save_engine_state(instance_id="fixture-owner", state="running", active=True,
                started_at_utc=NOW - timedelta(minutes=1), heartbeat_utc=now, lease_seconds=10,
                operator_snapshot={"reconciliation_enabled": True, "terminal": {
                    "available": available, "account_key": account, "checked_at_utc": now.isoformat()}})

        def console_panel():
            response = web.get("/console/operations")
            assert response.status_code == 200
            return response.get_data(as_text=True)

        def metrics():
            response = web.get("/api/execution-monitoring")
            assert response.status_code == 200
            view = response.get_json()
            assert view["signal_attempts"] == view["native_submissions"] == 1
            assert view["repeat_dispatches"] == view["rejected_attempts"] == 0
            assert view["broker_response_latency_ms"]["samples"] == 0
            return view

        publish()
        panel = console_panel()
        assert "Dispatch outcome uncertain" in panel and "Awaiting matching snapshot" in panel
        assert "No open positions at the last verified broker check" not in panel
        view = metrics()
        assert view["unconfirmed_orders"] == 1 and view["filled_attempts"] == 0

        # The owner learns the exact order and deal from the prepared comment.
        # The current position ticket (not the order ticket) exceeds JS precision.
        ticket = 2**64 - 1
        lots = request["volume"]
        terminal.orders = [order(comment=request["comment"], lots=lots, side=side)]
        terminal.deals = [deal(lots=lots, side=side, price=100.2 if side == 0 else 99.8)]
        terminal.active = [position(ticket=ticket, lots=lots, side=side)]
        assert not poll(restarted)
        panel = console_panel()
        assert "Broker snapshot verified" in panel and str(ticket) in panel
        assert "Dispatch outcome uncertain" not in panel
        view = metrics()
        assert view["unconfirmed_orders"] == 0 and view["filled_attempts"] == 1
        assert view["execution_success_rate"] == view["signal_to_execution_conversion"] == 1
        assert view["slippage_bps"]["mean"] == 20
        assert restarted.execution_events(signal_id=original.signal_id)[-1].stage == "CONFIRMED"

        terminal.connected, terminal.active = False, []
        assert poll(restarted)
        publish(available=False)
        panel = console_panel()
        assert "MT5 account read unavailable" in panel and "Broker snapshot unavailable" in panel
        assert str(ticket) not in panel and "No open positions at the last verified broker check" not in panel
        assert restarted.execution_events(signal_id=original.signal_id)[-1].stage == "CONFIRMED"
        assert metrics()["filled_attempts"] == 1  # Verified historical fill, not open-position proof.

        terminal.connected = True
        terminal.deals.append(deal(502, order=901, side=1 - side, entry=1, lots=lots, price=101.0,
                                   when=OPENED + 5000, magic=0))
        assert not poll(restarted)
        publish()
        panel = console_panel()
        assert "Broker snapshot verified" in panel and str(ticket) not in panel
        assert "No open positions at the last verified broker check" in panel
        events = restarted.execution_events(signal_id=original.signal_id)
        assert [e.id for e in events[:len(before)]] == [e.id for e in before]
        assert events[-1].stage == "POSITION_CLOSED"
        assert events[-1].evidence["broker"]["ticket"] == "502"
        assert events[-1].evidence["broker"]["broker_time_msc"] == OPENED + 5000
        assert not poll(restarted)
        assert [e.id for e in restarted.execution_events(signal_id=original.signal_id)] == [e.id for e in events]
        [retained] = restarted.recent_trades()
        assert (retained.id, retained.status, retained.outcome, retained.exit_price, retained.exit_time_utc) == (
            original.id, "FAILED", "", None, None)
        assert metrics()["filled_attempts"] == 1 and len(requests) == 1


def test_live_fingerprint_reserved_before_the_first_scanner_can_dispatch(risk_store, broker, monkeypatch):
    terminal, client = broker
    calls = []
    monkeypatch.setattr(terminal, "order_send", lambda request: calls.append(request))
    first = scanner(risk_store, client)
    sig = signal()
    engine = risk_store.session.get_bind()
    with Repository(settings=risk_store.settings, engine=engine) as separate:
        overlapping = scanner(separate, client)

        def equity_after_second_scanner():
            # The first admission is durable, but there is no completed trade
            # and the native binding hasn't run yet for either scanner.
            assert calls == [] and separate.count_trades() == 0
            assert not overlapping._on_signal(sig)
            return 1000.0

        first.equity_provider = equity_after_second_scanner
        assert first._on_signal(sig)
        assert len(calls) == separate.count_trades() == separate.count_signals() == 1
        assert len({event.attempt_id for event in separate.execution_events()}) == 1


def test_worker_scan_failure_reaches_a_separate_console(tmp_path, monkeypatch):
    cfg, maker = _env(tmp_path, monkeypatch)
    cfg = replace(cfg, auto_trading=False, auto_trading_override=None, model_1_enabled=True,
                  model_2_enabled=False, model_3_enabled=False, broker_reconciliation_enabled=False)

    def fail_scan(*_args):
        raise RuntimeError("fixture: scanner poll failed")

    monkeypatch.setattr(_FakeScanner, "feed_new", fail_scan)
    owner = _jobs(cfg, maker)
    try:
        assert owner.start_live()["ok"]
        with maker() as session:
            repo = Repository(session=session, settings=cfg)
            assert _wait_for(lambda: (state := repo.load_engine_state()) is not None and state.state == "error")
            state = repo.load_engine_state()
            assert not state.active and state.lease_seconds == 0
            events = repo.recent_events_by_source("scanner", limit=10)
            assert any(e.level == "ERROR" and e.event_time_utc is not None
                       and "RuntimeError: fixture: scanner poll failed" in e.message for e in events)
            settings = _settings(repo)
            console = JobManager(settings, client_factory=_forbid_mt5, repo_factory=lambda: repo)
            web = create_app(settings=settings, repository=repo, setup_db=False, jobs=console).test_client()
            _sign_in(web, repo)
            panel = web.get("/console/operations")
            assert panel.status_code == 200
            assert "The scanner reported a run error." in panel.get_data(as_text=True)
            assert "0 of 3 verified operational" in panel.get_data(as_text=True)
    finally:
        owner.shutdown(timeout=5)
