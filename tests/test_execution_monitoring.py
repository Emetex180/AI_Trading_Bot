"""Execution monitoring uses the real journal with a fake MT5 and temporary SQLite."""
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace as Row

import pytest
from sqlalchemy.exc import OperationalError

from database import models, repository as storage
from scanner import AssetScanner
from trading import executor, time_utils as tu
from trading.execution_monitoring import execution_monitoring_report
from trading.model2_live import Model2LiveScanner
from trading.model3_live import Model3LiveScanner

from test_broker_reconciliation import NOW, attempt, broker, deal, order, poll
from test_dashboard_operations import console
from test_execution_trace import scanner, signal
from test_web import _sign_in

PATH = "/api/execution-monitoring"


@pytest.mark.parametrize("cls,model,side,fill_price,bps", [
    (AssetScanner, "MODEL_1", "buy", 100.04, 4),
    (Model2LiveScanner, "MODEL_2", "sell", 99.96, 4),
    (Model3LiveScanner, "MODEL_3", "sell", 100.04, -4),
])
def test_latency_uses_monotonic_clocks_and_slippage_uses_the_exact_sent_price(
        risk_store, broker, monkeypatch, cls, model, side, fill_price, bps):
    terminal, client = broker
    live = scanner(risk_store, client, cls)
    live.executor.spec = replace(live.executor.spec, digits=2)
    wall = [NOW]
    clock = iter((1_025_000_000, 1_032_000_000))
    monkeypatch.setattr(tu, "now_utc", lambda: wall[0])
    monkeypatch.setattr(storage, "monotonic_ns", lambda: 1_000_000_000)
    monkeypatch.setattr(executor, "monotonic_ns", lambda: next(clock))

    def unexpected_read(*_args):
        pytest.fail("monitoring must not add terminal reads")

    def reply(request):
        assert request["price"] == 100.0
        request["price"] = 999.0  # Retain what was sent, not a mutable request after return.
        wall[0] -= timedelta(seconds=1)
        return Row(retcode=10009, order=101, deal=2**64 - 1, price=fill_price, volume=request["volume"])

    for method in ("account_info", "orders_get", "positions_get", "history_deals_get"):
        monkeypatch.setattr(terminal, method, unexpected_read)
    monkeypatch.setattr(terminal, "order_send", reply)
    sig = replace(signal(model, side, tp=105 if side == "buy" else 95), entry=100.004)
    assert live._on_signal(sig)
    trace = {e.stage: e for e in risk_store.execution_events(fingerprint=sig.fingerprint())}
    sent, returned = trace["ORDER_SUBMITTED"], trace["BROKER_RESPONSE"]
    assert sent.occurred_at_utc > returned.occurred_at_utc  # UTC moved backwards mid-call.
    assert sent.evidence == {"requested_price": 100.0, "submission_latency_ns": 25_000_000}
    assert returned.evidence["deal_ticket"] == str(2**64 - 1)
    assert returned.evidence["response_latency_ns"] == 7_000_000
    assert returned.evidence["reported_fill_price"] == fill_price
    assert returned.evidence["reported_fill_volume"] == risk_store.recent_trades()[0].lots
    report = execution_monitoring_report(risk_store, NOW)
    assert report["order_submission_latency_ms"] == {"samples": 1, "mean": 25, "p95": 25}
    assert report["broker_response_latency_ms"] == {"samples": 1, "mean": 7, "p95": 7}
    assert report["slippage_bps"] == {"samples": 1, "mean": bps, "adverse_samples": int(bps > 0),
                                     "reconciled_samples": 0}
    assert report["native_submissions"] == report["filled_attempts"] == report["signals_executed"] == 1
    assert report["execution_success_rate"] == report["signal_to_execution_conversion"] == 1
    assert report["unconfirmed_orders"] == report["rejection_frequency"] == 0
    assert "CONFIRMED" not in trace


@pytest.mark.parametrize("code,ticket,price,volume,outcome,priced", [
    (10008, 0, 100.1, .01, "unconfirmed_orders", False),  # Placed is not filled.
    (10010, 501, 100.1, .01, "filled_attempts", True),  # Positive partial fill.
    (10006, 0, 100.1, .01, "rejected_attempts", False),
    (10006, 501, 100.1, .01, "unconfirmed_orders", False),  # Contradictory reply.
    (10012, 0, 100.1, .01, "unconfirmed_orders", False),  # Broker timeout code.
    (None, 0, 100.1, .01, "unconfirmed_orders", False),  # No native response.
    ("exception", 0, 100.1, .01, "unconfirmed_orders", False),
    (10009, 0, 100.1, .01, "unconfirmed_orders", False),  # No actual fill identity.
    (10009, 501, float("nan"), .01, "filled_attempts", False),
    (10009, 501, float("inf"), .01, "filled_attempts", False),
    (10009, 501, 0.0, .01, "filled_attempts", False),
    (10009, 501, 100.1, 0.0, "filled_attempts", False),
    (10009, 501, 100.1, True, "filled_attempts", False),
])
def test_real_reply_dispositions_and_missing_price_samples(
        risk_store, broker, monkeypatch, code, ticket, price, volume, outcome, priced):
    terminal, client = broker
    monkeypatch.setattr(tu, "now_utc", lambda: NOW)

    def reply(_request):
        if code == "exception":
            raise TimeoutError("mock MT5 binding")
        if code is None:
            return None
        return Row(retcode=code, order=101, deal=ticket, price=price, volume=volume)

    monkeypatch.setattr(terminal, "order_send", reply)
    assert scanner(risk_store, client)._on_signal(signal())
    report = execution_monitoring_report(risk_store, NOW)
    assert report["submitted_attempts"] == report["native_submissions"] == 1
    assert report[outcome] == 1
    assert sum(report[key] for key in ("filled_attempts", "rejected_attempts", "unconfirmed_orders")) == 1
    assert report["rejection_frequency"] == int(outcome == "rejected_attempts")
    assert report["execution_success_rate"] == int(outcome == "filled_attempts")
    assert report["slippage_bps"]["samples"] == int(priced)
    assert report["slippage_bps"]["mean"] == (10 if priced else None)
    assert report["order_submission_latency_ms"]["samples"] == 1
    assert report["broker_response_latency_ms"]["samples"] == int(type(code) is int)
    if code == 10010:
        assert risk_store.recent_trades()[0].status == "FAILED"  # Legacy status is not a metric.


def test_unwitnessed_or_blocked_dispatch_is_not_a_native_submission(risk_store, broker, monkeypatch):
    _, client = broker
    monkeypatch.setattr(tu, "now_utc", lambda: NOW)
    live = scanner(risk_store, client)
    monkeypatch.setattr(live.executor, "_order_send", lambda *_args: Row(retcode=10009, deal=501, price=101))
    assert live._on_signal(signal(setup_id="no-witness"))
    assert not live._on_signal(signal(setup_id="rejected", status="REJECTED", risk_approved=False))
    stopped = scanner(risk_store, client, auto_trading_override=False)
    assert stopped._on_signal(signal(setup_id="blocked"))
    report = execution_monitoring_report(risk_store, NOW)
    assert report["signals_generated"] == 3 and report["prepared_unverified"] == 1
    assert report["native_submissions"] == report["submitted_attempts"] == report["unconfirmed_orders"] == 0
    assert report["execution_success_rate"] is None and report["signal_to_execution_conversion"] == 0
    assert report["order_submission_latency_ms"]["samples"] == report["broker_response_latency_ms"]["samples"] == 0


def test_request_build_failure_after_preparation_is_not_unverified(risk_store, broker, monkeypatch):
    _, client = broker
    monkeypatch.setattr(tu, "now_utc", lambda: NOW)
    live = scanner(risk_store, client)

    def bad_binding(*_args):
        raise AttributeError("fake filling binding")

    monkeypatch.setattr(live.executor, "_filling_mode", bad_binding)
    assert live._on_signal(signal())
    report = execution_monitoring_report(risk_store, NOW)
    assert report["submitted_attempts"] == report["prepared_unverified"] == report["rejected_attempts"] == 0


def test_slippage_uses_exact_weighted_reconciled_deals_without_double_counting(risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    live = scanner(risk_store, client, broker_reconciliation_enabled=True)
    monkeypatch.setattr(live.executor.risk, "size_position", lambda *_args: .4)
    monkeypatch.setattr(terminal, "order_send", lambda _req: Row(retcode=10010, order=101, deal=501,
                                                               price=100.1, volume=.1))
    assert live._on_signal(signal())
    assert execution_monitoring_report(risk_store, NOW)["slippage_bps"]["mean"] == 10
    terminal.orders = [order(lots=.4, state=3, remaining=.1)]
    terminal.deals = [deal(502, lots=.3, price=99.9)]  # The reply's known deal is still absent.
    assert not poll(risk_store)
    assert execution_monitoring_report(risk_store, tu.now_utc())["slippage_bps"]["mean"] == 10
    terminal.orders = [order(lots=.4)]
    assert not poll(risk_store)  # FILLED order, but deal history hasn't caught up.
    assert execution_monitoring_report(risk_store, tu.now_utc())["slippage_bps"]["mean"] == 10
    terminal.deals = [deal(501, lots=.1, price=100.1), deal(502, lots=.3, price=99.9)]
    for _ in range(2):
        assert not poll(risk_store)
    report = execution_monitoring_report(risk_store, tu.now_utc())
    assert report["slippage_bps"] == {"samples": 1, "mean": -5, "adverse_samples": 0, "reconciled_samples": 1}
    assert report["submitted_attempts"] == report["filled_attempts"] == report["signals_executed"] == 1
    assert report["repeat_dispatches"] == 0
    assert all(e.stage != "CONFIRMED" for e in risk_store.execution_events())  # No open-position inference.


def test_reconciliation_recovers_priced_execution_when_native_response_is_missing(risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    requests = []
    monkeypatch.setattr(terminal, "order_send", lambda req: requests.append(req))
    assert scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(signal())
    before = execution_monitoring_report(risk_store, NOW)
    assert before["unconfirmed_orders"] == 1 and before["broker_response_latency_ms"]["samples"] == 0
    [request] = requests
    terminal.orders = [order(comment=request["comment"], lots=request["volume"])]
    terminal.deals = [deal(lots=request["volume"], price=100.25)]
    assert not poll(risk_store)
    after = execution_monitoring_report(risk_store, tu.now_utc())
    assert after["filled_attempts"] == 1 and after["unconfirmed_orders"] == 0
    assert after["broker_response_latency_ms"]["samples"] == 0 and after["slippage_bps"]["mean"] == 25


def test_prepared_crash_recovered_by_exact_reference_adds_no_invented_timings_or_price(
        risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    requests = []

    def crash(request):
        requests.append(request)
        raise SystemExit("mock crash after entering binding")

    monkeypatch.setattr(terminal, "order_send", crash)
    with pytest.raises(SystemExit):
        scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(signal())
    before = execution_monitoring_report(risk_store, NOW)
    assert before["submitted_attempts"] == 0 and before["prepared_unverified"] == 1
    [request] = requests
    terminal.orders = [order(comment=request["comment"], lots=request["volume"])]
    terminal.deals = [deal(lots=request["volume"], price=100.25)]
    assert not poll(risk_store)
    report = execution_monitoring_report(risk_store, tu.now_utc())
    assert report["filled_attempts"] == report["broker_evidence_only"] == report["signals_executed"] == 1
    assert report["submitted_attempts"] == 1 and report["native_submissions"] == report["prepared_unverified"] == 0
    assert report["order_submission_latency_ms"]["samples"] == report["broker_response_latency_ms"]["samples"] == 0
    assert report["slippage_bps"]["samples"] == 0 and report["slippage_bps"]["mean"] is None
    assert risk_store.count_trades() == 0


def test_conflicting_reconciliation_does_not_count_an_immediate_rejection_as_definitive(
        risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    monkeypatch.setattr(terminal, "order_send", lambda _req: Row(retcode=10006, order=101, deal=0))
    assert scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(signal())
    assert execution_monitoring_report(risk_store, NOW)["rejected_attempts"] == 1
    [trade] = risk_store.recent_trades()
    terminal.orders = [order(lots=trade.lots)]
    terminal.deals = [deal(lots=trade.lots, price=100.25)]
    assert not poll(risk_store)
    report = execution_monitoring_report(risk_store, tu.now_utc())
    assert report["native_submissions"] == report["unconfirmed_orders"] == 1
    assert report["filled_attempts"] == report["rejected_attempts"] == report["slippage_bps"]["samples"] == 0


def test_repeated_rejection_flag_without_broker_history_is_not_independent_evidence(
        risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    # The adapter isn't a native-call witness. A later poll without this
    # order in broker history cannot turn that result into one either.
    live = scanner(risk_store, client, broker_reconciliation_enabled=True)
    monkeypatch.setattr(live.executor, "_order_send", lambda *_args, **_kwargs: Row(retcode=10006, order=101, deal=0))
    assert live._on_signal(signal())
    assert not poll(risk_store)
    report = execution_monitoring_report(risk_store, tu.now_utc())
    assert report["prepared_unverified"] == 1
    assert report["submitted_attempts"] == report["rejected_attempts"] == 0
    terminal.orders = [order(state=5, lots=risk_store.recent_trades()[0].lots)]
    assert not poll(risk_store)
    report = execution_monitoring_report(risk_store, tu.now_utc())
    assert report["broker_evidence_only"] == report["rejected_attempts"] == 1
    assert report["native_submissions"] == report["prepared_unverified"] == 0


@pytest.mark.parametrize("status,fully_unfilled,outcome", [
    (2, True, "other_no_fill_attempts"),  # Cancelled, all lots remained.
    (6, True, "other_no_fill_attempts"),  # Expired, all lots remained.
    (2, False, "unconfirmed_orders"),  # Terminal order does not establish an unfilled history.
])
def test_cancelled_or_expired_not_assumed_to_be_a_rejection_or_fill(
        risk_store, broker, poll, monkeypatch, status, fully_unfilled, outcome):
    terminal, client = broker
    monkeypatch.setattr(terminal, "order_send", lambda _req: Row(retcode=10008, order=101, deal=0))
    assert scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(signal())
    [trade] = risk_store.recent_trades()
    terminal.orders = [order(lots=trade.lots, state=status, remaining=trade.lots if fully_unfilled else 0.0)]
    assert not poll(risk_store)
    report = execution_monitoring_report(risk_store, tu.now_utc())
    assert report[outcome] == 1 and report["native_submissions"] == 1
    assert report["filled_attempts"] == report["rejected_attempts"] == 0


def test_ny_day_cohort_dedupes_signals_and_excludes_old_future_and_paper_facts(risk_store, monkeypatch):
    midnight = datetime(2026, 11, 1, 4)  # Fall-back Sunday, 25-hour NY day.
    through = datetime(2026, 11, 2, 4, 59, 59)
    clock = [midnight]
    monkeypatch.setattr(tu, "now_utc", lambda: clock[0])

    def record(at, sig, *, sent=True, fill=False, future_reply=False):
        clock[0] = at
        _, trace = risk_store.start_execution_trace(sig)
        if sent:
            with risk_store.risk_transaction():
                # The original journal knew wall times, not the precise duration or sent price.
                risk_store.append_execution_event(trace, "ORDER_SUBMITTED")
                risk_store.append_execution_event(trace, "ORDER_SUBMITTED")  # Duplicate fact, not another attempt.
                if fill:
                    risk_store.append_execution_event(trace, "BROKER_RESPONSE",
                        occurred_at_utc=through + timedelta(seconds=1) if future_reply else max(midnight, at),
                        evidence={"source": "order_send", "retcode": 10009, "deal_ticket": "501"})

    sig = signal(setup_id="repeat")
    record(midnight - timedelta(microseconds=1), signal(setup_id="previous"), fill=True)
    record(midnight, sig, fill=True)
    record(midnight + timedelta(hours=2), sig)
    record(through, signal(setup_id="still-waiting"), fill=True, future_reply=True)
    record(through, signal(setup_id="not-sent"), sent=False)
    record(through + timedelta(seconds=1), signal(setup_id="future"), fill=True)
    risk_store.save_trade(attempt(fingerprint="paper", outcome="OPEN"))
    report = execution_monitoring_report(risk_store, through)
    assert report["date_ny"] == "2026-11-01" and report["from_utc"] == "2026-11-01T04:00:00Z"
    assert report["signal_attempts"] == 4 and report["signals_generated"] == 3
    assert report["native_submissions"] == 3 and report["repeat_dispatches"] == 1
    assert report["filled_attempts"] == report["signals_executed"] == 1 and report["unconfirmed_orders"] == 2
    assert report["signal_to_execution_conversion"] == report["execution_success_rate"] == pytest.approx(1 / 3)
    assert report["order_submission_latency_ms"]["samples"] == report["broker_response_latency_ms"]["samples"] == 0
    assert report["slippage_bps"]["samples"] == 0


def test_monitoring_api_is_admin_only_read_only_and_no_store(console, risk_store):
    app, _, _ = console
    anonymous = app.test_client()
    assert anonymous.get(PATH).status_code == 401
    customer = app.test_client()
    _sign_in(customer, risk_store, role=models.ROLE_CLIENT)
    assert customer.get(PATH).status_code == 403
    admin = app.test_client()
    _sign_in(admin, risk_store, username="operator")
    response = admin.get(PATH)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    report = response.get_json()
    assert report["available"] and report["signals_generated"] == report["native_submissions"] == 0
    assert report["execution_success_rate"] is report["rejection_frequency"] is report["signal_to_execution_conversion"] is None
    assert report["broker_response_latency_ms"] == {"samples": 0, "mean": None, "p95": None}
    assert admin.post(PATH).status_code == 405
    assert risk_store.execution_events() == [] and risk_store.count_trades() == 0


def test_failed_journal_read_returns_unavailable_not_healthy_zeros(console, risk_store, monkeypatch):
    app, _, _ = console
    client = app.test_client()
    _sign_in(client, risk_store)

    def failed_read(*_args):
        raise OperationalError("read", {}, RuntimeError("fixture journal unreadable"))

    monkeypatch.setattr(risk_store, "execution_monitoring_events", failed_read)
    response = client.get(PATH)
    assert response.status_code == 503 and response.headers["Cache-Control"] == "no-store"
    assert response.get_json() == {"available": False, "reason": "execution_journal_unavailable"}
