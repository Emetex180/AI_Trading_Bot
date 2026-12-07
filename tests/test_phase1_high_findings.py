"""Four Phase 1 blocker regressions. Use only fake MT5 and temporary SQLite."""
from datetime import timedelta
from types import SimpleNamespace as Row

import pytest

import run as run_mod
from database import models
from database.repository import Repository
from trading.risk_limits import account_key

from test_broker_reconciliation import OPENED, broker, deal, position
from test_dashboard_operations import _publish, console
from test_execution_trace import scanner, signal
from test_web import _sign_in


def test_rejection_with_deal_ticket_retains_capacity_across_restart(risk_store, broker, monkeypatch):
    terminal, client = broker
    calls = []

    def contradictory(request):
        calls.append(request)
        return Row(retcode=10006, order=101, deal=501)

    monkeypatch.setattr(terminal, "order_send", contradictory)
    live = scanner(risk_store, client, risk_max_open_positions=2)
    first = signal()
    assert live._on_signal(first)
    assert any(event.stage == "EXECUTION_UNCERTAIN" for event in
               risk_store.execution_events(fingerprint=first.fingerprint()))
    with Repository(settings=risk_store.settings) as reopened:
        assert len(reopened.risk_claims()) == 1
        other = scanner(reopened, client)  # Removing the cap must not free the unknown first fill.
        assert other._on_signal(signal(setup_id="second-after-contradiction"))
        assert reopened.recent_trades()[0].reason == "risk_submission_unverified"
    assert len(calls) == 1


@pytest.mark.parametrize("case,settled", [
    ("only-returned-fill", False),
    ("second-position-not-yet-updated", False),
    ("duplicate-deal-ticket", False),
    ("wrong-symbol", False),
    ("wrong-side", False),
    ("same-position-still-short", False),
    ("existing-position-still-short", False),
    ("reversal-still-short", False),
    ("both-fills-reflected", True),
    ("both-fills-in-same-position", True),
    ("both-fills-in-existing-position", True),
    ("both-fills-in-reversal", True),
])
def test_done_requires_full_exact_fill_volume_in_capacity_view(risk_store, broker, monkeypatch, case, settled):
    terminal, client = broker
    live = scanner(risk_store, client, risk_max_open_positions=3)
    monkeypatch.setattr(live.executor.risk, "size_position", lambda *_args: 0.3)
    if case in {"existing-position-still-short", "both-fills-in-existing-position"}:
        terminal.active = [position(201, lots=1.0, when=OPENED - 1)]
    elif case in {"reversal-still-short", "both-fills-in-reversal"}:
        terminal.active = [position(201, side=1, lots=0.25, when=OPENED - 1)]

    def done(request):
        assert request["volume"] == 0.3
        first = deal(501, position=201, lots=0.1)
        second = deal(502, position=202, lots=0.2)
        first_position = position(201, lots=0.1)
        second_position = position(202, ticket=302, lots=0.2)
        terminal.deals = [first, second]
        terminal.active = [first_position, second_position]
        if case == "only-returned-fill":
            terminal.deals = [first]
            terminal.active = [first_position]
        elif case == "second-position-not-yet-updated":
            second_position.time_update_msc = OPENED - 1
        elif case == "duplicate-deal-ticket":
            second.ticket = first.ticket
        elif case == "wrong-symbol":
            second.symbol = "OTHER"
        elif case == "wrong-side":
            second.type = 1
        elif case in {"same-position-still-short", "both-fills-in-same-position"}:
            second.position_id = first.position_id
            terminal.active = [position(201, lots=0.1 if case == "same-position-still-short" else 0.3)]
        elif case in {"existing-position-still-short", "both-fills-in-existing-position"}:
            second.position_id = first.position_id
            terminal.active = [position(201, lots=1.1 if case == "existing-position-still-short" else 1.3)]
        elif case in {"reversal-still-short", "both-fills-in-reversal"}:
            first.entry, second.entry, second.position_id = 1, 2, first.position_id
            terminal.active = [position(201, side=1, lots=0.15) if case == "reversal-still-short"
                               else position(201, lots=0.05)]
        return Row(retcode=10009, order=101, deal=501, volume=0.3)

    monkeypatch.setattr(terminal, "order_send", done)
    assert live._on_signal(signal())
    assert (not risk_store.risk_claims()) is settled


@pytest.mark.parametrize("equity,reason,sent,peak", [
    (850.0, "risk_limit:drawdown", False, 1000.0),
    (900.0, "risk_limit:drawdown", False, 1000.0),
    (float("nan"), "risk_state_unavailable", False, 1000.0),
    (900.01, "broker_rejected:10006", True, 1000.0),
    (1100.0, "broker_rejected:10006", True, 1100.0),
])
def test_final_account_equity_rechecks_drawdown_before_order_send(
        risk_store, broker, monkeypatch, equity, reason, sent, peak):
    terminal, client = broker
    live = scanner(risk_store, client, risk_max_drawdown=100.0,
                   risk_max_open_positions=3, broker_reconciliation_enabled=True)
    calls = []
    reserve = live.executor._reserve

    def reserve_then_move_equity(*args, **kwargs):
        reservation = reserve(*args, **kwargs)
        terminal.account.equity = equity
        return reservation

    def order_send(request):
        calls.append(request)
        return Row(retcode=10006, order=0, deal=0)

    monkeypatch.setattr(live.executor, "_reserve", reserve_then_move_equity)
    monkeypatch.setattr(terminal, "order_send", order_send)
    assert live._on_signal(signal())
    assert len(calls) == int(sent)
    trade = risk_store.recent_trades()[0]
    assert trade.reason == reason
    scope = account_key(terminal.account)
    [prepared] = [event for event in risk_store.execution_events(signal_id=trade.signal_id)
                  if event.stage == "SUBMISSION_PREPARED"]
    anchor = risk_store.session.get(models.BrokerSubmission, prepared.broker_reference)
    assert anchor.account_key == scope and anchor.voided is (not sent)
    assert len(risk_store.broker_submissions(scope)) == int(sent)
    assert risk_store.risk_claims() == []
    assert risk_store.get_risk_state(scope).peak_equity == peak
    if reason == "risk_limit:drawdown":
        assert f"drawdown={1000.0 - equity:g}, limit=100" in risk_store.recent_events_by_source("risk")[0].message


@pytest.mark.parametrize("state,pid,liveness,refused", [
    ("running", 42, True, True),
    ("running", None, None, True),
    ("starting", 42, OSError("probe unavailable"), True),
    ("stopping", 42, True, True),
    ("running", 42, False, False),
    ("stopped", 42, True, False),
])
def test_expired_heartbeat_does_not_free_an_unreleased_terminal(
        console, risk_store, monkeypatch, state, pid, liveness, refused):
    app, jobs, clock = console
    _publish(risk_store, at=clock[0] - timedelta(minutes=2), state=state, pid=pid)
    assert not jobs.engine_lease()["alive"]
    launched = []

    def observe_process(_pid):
        if isinstance(liveness, Exception):
            raise liveness
        return liveness

    monkeypatch.setattr(run_mod, "_pid_is_running", observe_process)
    # Record scheduling without ever constructing any MT5 client.
    monkeypatch.setattr(jobs, "_account_worker", lambda: launched.append(True))
    web = app.test_client()
    _sign_in(web, risk_store)
    result = web.post("/api/account/refresh")
    if jobs._account_thread is not None:
        jobs._account_thread.join(timeout=2)
    assert result.status_code == (409 if refused else 200)
    assert launched == ([] if refused else [True])
    if refused:
        assert result.json["reason"] == "engine_elsewhere"


def test_account_worker_rechecks_terminal_ownership_before_connecting(console, risk_store, monkeypatch):
    _, jobs, clock = console
    _publish(risk_store, at=clock[0] - timedelta(minutes=2), pid=42)
    monkeypatch.setattr(run_mod, "_pid_is_running", lambda _: True)
    attempts = []

    def client_factory(_cfg):
        attempts.append(True)
        raise RuntimeError("test: worker reached client creation")

    monkeypatch.setattr(jobs, "_client_factory", client_factory)
    jobs._account_worker()
    assert not attempts
    assert jobs.account_state()["state"] == "error"
    assert "account refresh not started" in jobs.account_state()["last_error"]
