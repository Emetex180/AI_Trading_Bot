"""Operator dashboard evidence, with temporary SQLite and a fake MT5 owner."""
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import OperationalError

from app.operations import operator_snapshot
from app.web import create_app
from database import models
from database.repository import Repository, ensure_schema
from runner import JobManager
from trading import time_utils as tu

from test_executor import _signal
from test_runner import _env, _FakeClient, _jobs, _wait_for
from test_web import _sign_in

NOW = datetime(2026, 7, 6, 16)
ACCOUNT = "private-account-scope-A"
FOREIGN = "private-account-scope-B"


def _settings(repo, **kwargs):
    defaults = dict(flask_secret_key="offline-console-test", auto_trading=False,
                    auto_trading_override=None, engine_autostart=False,
                    broker_reconciliation_enabled=False, risk_emergency_stop=False,
                    risk_max_daily_loss=125.0, risk_max_weekly_loss=None,
                    risk_max_drawdown=None, risk_max_open_positions=None,
                    risk_max_concurrent_exposure=None, risk_max_trades_per_model=None)
    return replace(repo.settings, **(defaults | kwargs))


def _forbid_mt5(*_args):
    pytest.fail("The dashboard must not obtain an MT5 client")


@pytest.fixture
def console(risk_store, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(tu, "now_utc", lambda: clock[0])
    settings = _settings(risk_store)
    jobs = JobManager(settings, client_factory=_forbid_mt5, repo_factory=lambda: risk_store)
    app = create_app(settings=settings, repository=risk_store, setup_db=False, jobs=jobs)
    return app, jobs, clock


def _publish(repo, *, at=NOW, active=True, lease=5, state="running", account=ACCOUNT,
             available=True, observed=True, reconcile=True, scan=True, **changes):
    publish = dict(limits={"daily_loss": 250.0}, configured_stop=False,
                   reconciliation_enabled=reconcile, poll_seconds=5,
                   expected={"MODEL_1": ["TEST"], "MODEL_2": ["TEST"], "MODEL_3": []},
                   loaded={"MODEL_1": ["TEST"], "MODEL_2": [], "MODEL_3": []})
    if observed:
        publish["terminal"] = {"checked_at_utc": at.isoformat(), "available": available,
                               "trade_allowed": False, "account_key": account}
    if scan:
        publish["scan_completed_at_utc"] = at.isoformat()
    return repo.save_engine_state(instance_id="scanner-separate-process", state=state, active=active,
        started_at_utc=NOW - timedelta(minutes=10), heartbeat_utc=at, lease_seconds=lease,
        price_times={"TEST": (at - timedelta(minutes=1)).isoformat()}, operator_snapshot=publish,
        assets=["TEST"], setups={"TEST": {"buy": "NO_SETUP"}}, **changes)


def _position(symbol="TEST.m", state="OPEN"):
    return {"state": state, "last_open": {"symbol": symbol, "ticket": "18446744073709551614",
            "direction": "buy", "volume": 0.25}, "links": {},
            "issues": ["position_without_app_trade" if state == "OPEN" else "position_missing_without_close_evidence"]}


def _compare(repo, *, checked_at=NOW, account=ACCOUNT, entries=None, error=""):
    repo.save_broker_observations(checked_at, account=account, entries=entries or {}, error=error)


def _trace(repo, asset, *stages):
    row, trace = repo.start_execution_trace(_signal(asset=asset, setup_id=asset))
    with repo.risk_transaction():
        for item in stages:
            stage, details = item if isinstance(item, tuple) else (item, {})
            repo.append_execution_event(trace, stage, **details)
    return row.id


def _body(client, path="/console/operations"):
    response = client.get(path)
    assert response.status_code == 200
    return response.get_data(as_text=True)


def test_console_panel_is_admin_only_and_is_never_cached(console, risk_store):
    app, _, _ = console
    client = app.test_client()
    assert client.get("/console/operations").status_code in {302, 401}
    _sign_in(client, risk_store, role=models.ROLE_CLIENT)
    assert client.get("/console/operations").status_code == 403
    admin = app.test_client()
    _sign_in(admin, risk_store, username="operator")
    response = admin.get("/console/operations")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert admin.post("/console/operations").status_code == 405
    assert all(name in _body(admin, "/console") for name in (
        'id="operations-card"', 'id="auto-trading-card"', 'id="live-card"', 'id="recent-signals"'))


def test_persisted_stop_limits_breaches_and_capacity_holds_are_distinct(console, risk_store):
    app, _, _ = console
    _publish(risk_store)
    reason = '<img src=x onerror="untrusted">'
    risk_store.activate_emergency_stop(reason, actor_id=1)
    with risk_store.risk_transaction():
        state = risk_store.get_risk_state(ACCOUNT, create=True)
        state.capacity_claim = "a" * 32
        state.claim_at_utc = NOW
    risk_store.log_event("WARN", "risk", "MODEL_1 TEST buy fp: risk_limit:daily_loss (observed 251)")
    risk_store.log_event("WARN", "risk", "Activated stop: risk_limit:not_a_breach")
    client = app.test_client()
    _sign_in(client, risk_store)
    body = _body(client)
    assert "Active · new orders blocked" in body and "&lt;img" in body and reason not in body
    assert "1 submission capacity hold(s)" in body and state.capacity_claim not in body
    assert "Scanner settings" in body and "250.0" in body and "125.0" not in body
    assert "risk_limit:daily_loss (observed 251)" in body and "not_a_breach" not in body
    assert "2026-07-06 12:00 PM NY" in body  # Summer UTC -> NY, not a second conversion.


@pytest.mark.parametrize("lookup,expected", [
    ("active", ("Running", "Connected at last check", "Operational", "Degraded", "Disabled")),
    ("unavailable", ("Running", "MT5 account read unavailable", "Degraded", "Degraded", "Disabled")),
    ("heartbeat_only", ("Running", "Connected at last check", "Degraded", "Degraded", "Disabled")),
    ("sleeping", ("Waiting for session", "Connection evidence stale", "Waiting for session", "Degraded", "Disabled")),
    ("stale", ("Heartbeat stale", "Not monitored", "Not observed", "Not observed", "Not observed")),
    ("stopped", ("Not running", "Not monitored", "Stopped", "Stopped", "Stopped")),
])
def test_model_and_connection_health_require_current_evidence(console, risk_store, lookup, expected):
    _, jobs, _ = console
    opts = {
        "active": {}, "unavailable": {"available": False}, "heartbeat_only": {"scan": False},
        "sleeping": {"active": False, "lease": 300, "at": NOW - timedelta(seconds=90)},
        "stale": {"at": NOW - timedelta(seconds=90)}, "stopped": {"state": "stopped"},
    }
    _publish(risk_store, **opts[lookup])
    view = operator_snapshot(jobs.settings, risk_store, jobs)
    assert (view["scanner"]["label"], view["mt5"]["label"],
            *(model["label"] for model in view["models"])) == expected
    assert view["operational"] == (1 if lookup == "active" else 0)
    assert view["database"]["label"] == "Readable"


def test_future_or_missing_candle_is_not_fresh(console, risk_store):
    _, jobs, _ = console
    _publish(risk_store)
    risk_store.save_engine_state(price_times={"TEST": (NOW + timedelta(hours=1)).isoformat()})
    models_view = operator_snapshot(jobs.settings, risk_store, jobs)["models"]
    assert models_view[0]["label"] == "Degraded"
    assert "Stale or missing M1 data: TEST" in models_view[0]["detail"]


def test_external_older_worker_or_no_account_evidence_is_not_healthy(console, risk_store):
    _, jobs, _ = console
    _publish(risk_store)
    risk_store.save_engine_state(operator_snapshot={})
    view = operator_snapshot(jobs.settings, risk_store, jobs)
    assert view["scanner"]["label"] == "Running"
    assert view["mt5"]["label"] == "Not observed"
    assert view["operational"] == 0 and view["positions"] is None
    assert view["risk"]["source"].startswith("Console settings")


def test_position_table_uses_verified_account_book_and_never_legacy_positions(console, risk_store):
    app, jobs, _ = console
    _publish(risk_store)
    _compare(risk_store, checked_at=NOW - timedelta(seconds=10), account=FOREIGN,
             entries={(FOREIGN, "position", "80"): _position("WRONG-ACCOUNT")})
    _compare(risk_store, entries={(ACCOUNT, "position", "9007199254740997"): _position(),
        (ACCOUNT, "position", "81"): _position("MISSING", "MISSING_UNVERIFIED")})
    view = operator_snapshot(jobs.settings, risk_store, jobs)
    assert [row["symbol"] for row in view["positions"]] == ["TEST.m"]
    assert {row["reference"] for row in view["issues"]} == {"81", "9007199254740997"}
    client = app.test_client()
    _sign_in(client, risk_store)
    body = _body(client)
    assert "Broker snapshot verified" in body and "18446744073709551614" in body
    assert "9007199254740997" in body and "position_missing_without_close_evidence" in body
    assert "WRONG-ACCOUNT" not in body and ACCOUNT not in body and FOREIGN not in body


@pytest.mark.parametrize("condition,expected", [
    ("disconnected", "Broker snapshot unavailable"),
    ("newer_account_failure", "Broker snapshot unavailable"),
    ("stale", "Broker snapshot stale"),
    ("account_switched", "Awaiting matching snapshot"),
    ("prior_session", "Awaiting matching snapshot"),
    ("disabled", "Reconciliation off"),
    ("stopped", "Not monitored"),
])
def test_old_open_rows_never_render_as_positions_when_not_current(console, risk_store, condition, expected):
    _, jobs, _ = console
    stamp = NOW - timedelta(seconds=3)
    opts = {}
    if condition == "stale":
        stamp = NOW - timedelta(seconds=121)
    if condition == "prior_session":
        stamp = NOW - timedelta(minutes=15)
    if condition == "account_switched":
        opts["account"] = FOREIGN
    if condition == "disabled":
        opts["reconcile"] = False
    if condition == "stopped":
        opts["state"] = "stopped"
        jobs.settings.broker_reconciliation_enabled = True
    if condition == "newer_account_failure":
        opts["available"] = False
    _publish(risk_store, **opts)
    _compare(risk_store, checked_at=stamp, entries={(ACCOUNT, "position", "55"): _position()})
    if condition == "disconnected":
        _compare(risk_store, account=None, error="mock disconnect")
    view = operator_snapshot(jobs.settings, risk_store, jobs)
    assert view["broker"]["label"] == expected
    assert view["positions"] is None
    if condition in {"disconnected", "stale", "stopped"}:
        assert view["issues"][0]["issues"] == ["position_without_app_trade"]


def test_empty_verified_book_is_distinct_from_unavailable(console, risk_store):
    app, _, _ = console
    _publish(risk_store)
    _compare(risk_store)
    client = app.test_client()
    _sign_in(client, risk_store)
    assert "No open positions at the last verified broker check." in _body(client)
    _compare(risk_store, checked_at=NOW + timedelta(seconds=1), error="mock unavailable")
    assert "No open positions at the last verified broker check." not in _body(client)


def test_pending_and_failed_views_use_explicit_order_evidence_not_legacy_failed(console, risk_store):
    app, jobs, _ = console
    native = ("ACCEPTED", {"evidence": {"source": "order_send", "retcode": 10010}})
    observed = ("ACCEPTED", {"evidence": {"source": "reconciliation"}})
    prepared = _trace(risk_store, "PREPARING", "SUBMISSION_PREPARED")
    partial = _trace(risk_store, "PARTIAL", "SUBMISSION_PREPARED", native,
                     "TRADE_RECORDED", "ORDER_PARTIAL", "CONFIRMED")
    accepted = _trace(risk_store, "ACCEPTED-ONLY", "SUBMISSION_PREPARED", native, "TRADE_RECORDED")
    uncertain = _trace(risk_store, "TIMEOUT", "SUBMISSION_PREPARED", "ORDER_SUBMITTED",
                       "EXECUTION_UNCERTAIN", "TRADE_RECORDED")
    _trace(risk_store, "APPROVAL-ONLY")
    _trace(risk_store, "STOPPED-PRECALL", "SUBMISSION_PREPARED", "INELIGIBLE")
    _trace(risk_store, "FILLED", "SUBMISSION_PREPARED", "ORDER_FILLED", observed)
    _trace(risk_store, "CANCELLED", "SUBMISSION_PREPARED", native, "ORDER_PARTIAL", "ORDER_CANCELLED")
    _trace(risk_store, "BUILD-ERROR", "SUBMISSION_PREPARED", "EXECUTION_FAILED", "ORDER_UNVERIFIED")
    _trace(risk_store, "REJECTED", "SUBMISSION_PREPARED", "ORDER_SUBMITTED",
           ("EXECUTION_FAILED", {"subject": "broker_rejection", "reason": "broker_rejected:10006"}))
    view = operator_snapshot(jobs.settings, risk_store, jobs)
    assert {row["signal_id"] for row in view["pending"]} == {prepared, partial, accepted, uncertain}
    assert {row["asset"] for row in view["failures"]} == {"BUILD-ERROR", "REJECTED"}
    assert view["positions"] is None
    client = app.test_client()
    _sign_in(client, risk_store)
    body = _body(client)
    assert f'/console/signals/{partial}' in body and "broker_rejected:10006" in body
    assert "pending execution" in body.lower()
    assert "Acceptance does not confirm a position." in body


def test_list_previews_are_bounded(console, risk_store):
    app, _, _ = console
    for i in range(14):
        _trace(risk_store, f"test_attempt_{i}", "SUBMISSION_PREPARED")
    client = app.test_client()
    _sign_in(client, risk_store)
    body = _body(client)
    assert "12+" in body and "Showing the 12 most recent records." in body
    assert "test_attempt_0<" not in body and "test_attempt_13<" in body


def test_partial_db_failure_is_not_a_clean_health_or_empty_execution_list(console, risk_store, monkeypatch):
    app, _, _ = console
    client = app.test_client()
    _sign_in(client, risk_store)

    def unavailable(*_args, **_kwargs):
        raise OperationalError("mock read", {}, RuntimeError("private internal path"))

    monkeypatch.setattr(risk_store, "pending_execution_events", unavailable)
    monkeypatch.setattr(risk_store, "get_emergency_stop", unavailable)
    body = _body(client)
    assert "Some reads unavailable" in body and "Stop status unavailable" in body
    assert "The pending execution list could not be read." in body
    assert "No unresolved order attempts in the execution journal." not in body
    assert "private internal path" not in body


def test_console_account_refresh_does_not_open_terminal_owned_by_external_scanner(console, risk_store):
    app, _, _ = console
    _publish(risk_store, state="starting", lease=300)
    client = app.test_client()
    _sign_in(client, risk_store)
    response = client.post("/api/account/refresh")
    assert response.status_code == 409
    assert response.json["reason"] == "engine_elsewhere"


def test_worker_reports_failed_live_account_read_without_overwriting_cached_balance(tmp_path, monkeypatch):
    settings, maker = _env(tmp_path, monkeypatch)

    class Client(_FakeClient):
        fail_account = False

        def account_info(self):
            if self.fail_account:
                return None
            return SimpleNamespace(login=12, server="mock", currency="USD", balance=750)

    client = Client()
    jobs = _jobs(replace(settings, auto_trading=False, broker_reconciliation_enabled=False,
                         scanner_poll_interval_ms=50), maker, client_factory=lambda _cfg: client)

    def snapshot():
        with maker() as session:
            row = Repository(session=session).load_engine_state()
            return row.operator_snapshot if row is not None else {}

    assert jobs.start_live()["ok"]
    try:
        assert _wait_for(lambda: snapshot().get("scan_completed_at_utc"))
        assert snapshot()["terminal"]["available"] is True
        assert snapshot()["loaded"]["MODEL_1"] == ["TEST"]
        client.fail_account = True
        assert _wait_for(lambda: snapshot().get("terminal", {}).get("available") is False)
        assert jobs.account_state()["balance"] == 750
    finally:
        assert jobs.stop_live()["ok"]


def test_operator_snapshot_migration_preserves_existing_engine_state(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'prior-schema.db'}")
    try:
        ensure_schema(engine)
        with Repository(engine=engine) as repo:
            repo.save_engine_state(state="stopped", assets=["preserved"], heartbeat_utc=NOW)
        with engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE engine_state DROP COLUMN operator_snapshot")
            conn.exec_driver_sql("DROP INDEX ix_execution_events_stage")
        ensure_schema(engine)
        ensure_schema(engine)
        with Repository(engine=engine) as repo:
            row = repo.load_engine_state()
            assert (row.state, row.assets, row.heartbeat_utc, row.operator_snapshot) == ("stopped", ["preserved"], NOW, {})
        assert "ix_execution_events_stage" in {index["name"] for index in inspect(engine).get_indexes("execution_events")}
    finally:
        engine.dispose()
