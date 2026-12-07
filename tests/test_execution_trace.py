"""Live signal trace, with a fake MT5 terminal and temporary SQLite only."""
from contextlib import closing
from dataclasses import replace
import sqlite3
from types import SimpleNamespace as Row

import pytest
from sqlalchemy import create_engine, inspect

from database import models
from database.repository import Repository, ensure_schema
from scanner import AssetScanner
from trading.model2_live import Model2LiveScanner
from trading.model3_live import Model3LiveScanner
from trading.model3_paper import Model3PaperScanner

from test_broker_reconciliation import (OPENED, attempt, broker, deal, order, poll,
                                        position, register)
from test_executor import _signal
from test_live_execution_models import ASSET, _settings_for_execution

BROKER_ASSET = replace(ASSET, name="TEST", broker_symbol="TEST", spec=replace(ASSET.spec, symbol="TEST"))


def scanner(repo, client, cls=AssetScanner, **kwargs):
    defaults = dict(model_1_enabled=True, broker_reconciliation_enabled=False,
                    risk_emergency_stop=False, risk_telegram_alerts=False,
                    risk_max_daily_loss=None, risk_max_weekly_loss=None, risk_max_drawdown=None,
                    risk_max_open_positions=None, risk_max_concurrent_exposure=None,
                    risk_max_trades_per_model=None)
    instance = cls(BROKER_ASSET, repo=repo, settings=_settings_for_execution(**(defaults | kwargs)),
                   equity_provider=lambda: 1000.0)
    instance.executor.risk_client = client
    return instance


def signal(model="MODEL_1", direction="buy", setup_id="trace-setup", **kwargs):
    prices = {"sl": 98.0, "tp": 104.0} if direction == "buy" else {"sl": 102.0, "tp": 96.0}
    return _signal(model=model, direction=direction, setup_id=setup_id, entry=100.0, **(prices | kwargs))


def stages(repo, sig):
    return [event.stage for event in repo.execution_events(fingerprint=sig.fingerprint())]


@pytest.mark.parametrize("cls,model,direction", [
    (AssetScanner, "MODEL_1", "buy"),
    (Model2LiveScanner, "MODEL_2", "sell"),
    (Model3LiveScanner, "MODEL_3", "buy"),
])
def test_live_scanners_trace_the_native_call_and_preserve_ticket_precision_without_reconciliation(
        risk_store, broker, monkeypatch, cls, model, direction):
    terminal, client = broker
    sig = signal(model, direction)
    observed = []
    path = risk_store.session.get_bind().url.database
    order_id, deal_id = 2**63 + 101, 2**64 - 1

    def reply(request):
        # Another database connection sees the durable preparation, not a
        # fictitious successful send or a committed reply inside order_send.
        with closing(sqlite3.connect(path)) as db:
            observed.append((request["comment"], db.execute(
                "SELECT stage FROM execution_events ORDER BY id").fetchall()))
        return Row(retcode=10009, order=order_id, deal=deal_id)

    def unexpected_account_read():
        pytest.fail("Trace-only operation must not need another account read")

    monkeypatch.setattr(terminal, "order_send", reply)
    monkeypatch.setattr(terminal, "account_info", unexpected_account_read)
    live = scanner(risk_store, client, cls)
    assert live._on_signal(sig)
    assert not live._on_signal(sig)
    assert observed == [(f"ICT {direction} TEST", [(s,) for s in (
        "SIGNAL_GENERATED", "SIGNAL_APPROVED", "RISK_VALIDATED", "SUBMISSION_PREPARED")])]
    [trade] = risk_store.recent_trades()
    events = risk_store.execution_events(signal_id=trade.signal_id)
    assert [e.stage for e in events] == [
        "SIGNAL_GENERATED", "SIGNAL_APPROVED", "RISK_VALIDATED", "SUBMISSION_PREPARED",
        "ELIGIBLE", "ORDER_SUBMITTED", "BROKER_RESPONSE", "ACCEPTED", "TRADE_RECORDED"]
    assert len({e.attempt_id for e in events}) == 1
    assert {(e.model, e.asset, e.direction) for e in events} == {(model, "TEST", direction)}
    assert events[5].occurred_at_utc <= events[6].occurred_at_utc
    reply_evidence = dict(events[6].evidence)
    duration = reply_evidence.pop("response_latency_ns")
    assert type(duration) is int and duration >= 0
    assert reply_evidence == {"source": "order_send", "retcode": 10009,
                              "order_ticket": str(order_id), "deal_ticket": str(deal_id)}
    assert events[-1].evidence == {"trade_id": trade.id, "local_status": "SENT"}
    assert trade.outcome == "" and risk_store.broker_submissions("anything") == []


@pytest.mark.parametrize("retcode,deal_ticket,disposition,reason", [
    (10008, 0, "ACCEPTED", ""),
    (10010, 501, "ACCEPTED", ""),
    (10006, 0, "EXECUTION_FAILED", "broker_rejected:10006"),
    (10006, 501, "EXECUTION_UNCERTAIN", "broker_disposition_unverified:10006"),
    (10012, 0, "EXECUTION_UNCERTAIN", "broker_disposition_unverified:10012"),
    (None, 0, "EXECUTION_UNCERTAIN", "broker_response_missing"),
    ("exception", 0, "EXECUTION_UNCERTAIN", "order_send_error:TimeoutError"),
])
def test_legacy_failed_is_distinct_from_actual_broker_disposition(
        risk_store, broker, monkeypatch, retcode, deal_ticket, disposition, reason):
    terminal, client = broker
    calls = []

    def submit(request):
        calls.append(request)
        if retcode == "exception":
            raise TimeoutError("fake terminal timeout")
        return None if retcode is None else Row(retcode=retcode, order=101, deal=deal_ticket)

    monkeypatch.setattr(terminal, "order_send", submit)
    sig = signal()
    assert scanner(risk_store, client)._on_signal(sig)
    assert len(calls) == 1
    events = risk_store.execution_events(fingerprint=sig.fingerprint())
    assert [e.stage for e in events[-2:]] == [disposition, "TRADE_RECORDED"]
    assert events[-2].reason == reason
    assert "ORDER_SUBMITTED" in stages(risk_store, sig)
    assert ("BROKER_RESPONSE" in stages(risk_store, sig)) == (type(retcode) is int)
    assert not {"CONFIRMED", "POSITION_CLOSED"}.intersection(stages(risk_store, sig))
    assert risk_store.recent_trades()[0].status == "FAILED"


def test_request_construction_failure_is_not_a_submission(risk_store, broker, monkeypatch):
    terminal, client = broker
    live = scanner(risk_store, client)

    def bad_binding(*_args):
        raise AttributeError("invalid fake filling binding")

    monkeypatch.setattr(live.executor, "_filling_mode", bad_binding)
    sig = signal()
    assert live._on_signal(sig)
    events = risk_store.execution_events(fingerprint=sig.fingerprint())
    assert [e.stage for e in events[-3:]] == ["ELIGIBLE", "EXECUTION_FAILED", "TRADE_RECORDED"]
    assert events[-2].reason == "order_send_error:AttributeError"
    assert "ORDER_SUBMITTED" not in stages(risk_store, sig)


def test_rejected_and_model_disabled_signals_do_not_add_legacy_rows(risk_store, broker):
    _, client = broker
    rejected = signal(status="REJECTED", reason="rr_too_low", risk_approved=False)
    assert not scanner(risk_store, client)._on_signal(rejected)
    disabled = signal("MODEL_3", setup_id="disabled")
    assert not scanner(risk_store, client, Model3LiveScanner, model_3_enabled=False)._on_signal(disabled)
    assert risk_store.count_signals() == risk_store.count_trades() == 0
    events = risk_store.execution_events(fingerprint=rejected.fingerprint())
    assert [(e.stage, e.reason) for e in events] == [
        ("SIGNAL_GENERATED", ""), ("SIGNAL_REJECTED", "rr_too_low"), ("INELIGIBLE", "signal_not_approved")]
    assert all(e.signal_id is None for e in events)
    assert stages(risk_store, disabled) == ["SIGNAL_GENERATED", "SIGNAL_APPROVED", "INELIGIBLE"]
    assert risk_store.execution_events(fingerprint="disabled")[-1].reason == "model_disabled"


@pytest.mark.parametrize("switch,geometry,reason,checked", [
    (False, 104.0, "auto_trading_disabled", False),
    (True, 100.5, "risk_recheck:", True),
])
def test_ineligible_attempts_retain_reasons_without_inventing_a_risk_check(
        risk_store, broker, switch, geometry, reason, checked):
    _, client = broker
    sig = signal(tp=geometry)
    assert scanner(risk_store, client, auto_trading_override=switch)._on_signal(sig)
    events = risk_store.execution_events(fingerprint=sig.fingerprint())
    expected = ["SIGNAL_GENERATED", "SIGNAL_APPROVED"] + (["RISK_REJECTED"] if checked else [])
    assert [e.stage for e in events] == expected + ["INELIGIBLE", "TRADE_RECORDED"]
    assert events[-2].reason.startswith(reason)
    assert risk_store.recent_trades()[0].status == "SKIPPED"


def test_stop_armed_after_preparation_never_becomes_submitted(risk_store, broker, monkeypatch):
    _, client = broker
    live = scanner(risk_store, client, broker_reconciliation_enabled=True)
    reserve = live.executor._reserve

    def arm_after_reservation(repo, *args, **kwargs):
        reservation = reserve(repo, *args, **kwargs)
        repo.activate_emergency_stop("test stop during dispatch", actor_id=1)
        return reservation

    monkeypatch.setattr(live.executor, "_reserve", arm_after_reservation)
    sig = signal()
    assert live._on_signal(sig)
    events = risk_store.execution_events(fingerprint=sig.fingerprint())
    assert [e.stage for e in events[-3:]] == ["SUBMISSION_PREPARED", "INELIGIBLE", "TRADE_RECORDED"]
    assert events[-2].reason == "emergency_stop_active"
    assert risk_store.session.get(models.BrokerSubmission, events[-3].broker_reference).voided


def test_failed_durable_preparation_blocks_the_native_call(risk_store, broker, monkeypatch):
    _, client = broker
    append = risk_store.append_execution_event

    def broken_write(trace, stage, **kwargs):
        if stage == "SUBMISSION_PREPARED":
            raise OSError("fake disk state")
        return append(trace, stage, **kwargs)

    monkeypatch.setattr(risk_store, "append_execution_event", broken_write)
    sig = signal()
    assert scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(sig)
    assert stages(risk_store, sig) == ["SIGNAL_GENERATED", "SIGNAL_APPROVED", "RISK_VALIDATED",
                                       "INELIGIBLE", "TRADE_RECORDED"]
    [trade] = risk_store.recent_trades()
    assert trade.reason == "risk_state_unavailable"
    assert risk_store.session.query(models.BrokerSubmission).count() == 0


def test_equity_provider_failure_is_recorded_without_pretending_to_send(risk_store, broker):
    _, client = broker
    live = scanner(risk_store, client)

    def unavailable():
        raise RuntimeError("fake equity service failure")

    live.equity_provider = unavailable
    sig = signal()
    with pytest.raises(RuntimeError, match="fake equity service failure"):
        live._on_signal(sig)
    assert stages(risk_store, sig) == ["SIGNAL_GENERATED", "SIGNAL_APPROVED", "EXECUTION_FAILED"]
    assert risk_store.execution_events(fingerprint=sig.fingerprint())[-1].reason == "before_execution:RuntimeError"
    assert risk_store.count_trades() == 0


def test_exact_reconciliation_confirms_then_closes_without_rewriting_or_repeating(
        risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    monkeypatch.setattr(terminal, "order_send", lambda req: Row(retcode=10009, order=101, deal=501))
    sig = signal()
    assert scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(sig)
    [trade] = risk_store.recent_trades()
    lots = trade.lots
    terminal.orders = [order(lots=lots)]
    assert not poll(risk_store)
    assert stages(risk_store, sig)[-1] == "ORDER_FILLED"
    assert "CONFIRMED" not in stages(risk_store, sig)

    terminal.deals = [deal(lots=lots)]
    terminal.active = [position(lots=lots)]
    assert not poll(risk_store)
    assert stages(risk_store, sig)[-1] == "CONFIRMED"
    confirmed = risk_store.execution_events(fingerprint=sig.fingerprint())[-1]
    assert confirmed.evidence["position_identifier"] == "201"
    assert confirmed.evidence["broker"]["ticket"] == "301"
    assert confirmed.evidence["opening_deal_tickets"] == ["501"]
    assert confirmed.broker_reference

    terminal.active = []
    terminal.connected = False
    before = stages(risk_store, sig)
    assert poll(risk_store)
    assert stages(risk_store, sig) == before
    terminal.connected = True
    assert not poll(risk_store)
    assert stages(risk_store, sig)[-1] == "POSITION_UNVERIFIED"
    assert "POSITION_CLOSED" not in stages(risk_store, sig)

    terminal.deals.append(deal(502, order=401, side=1, entry=1, lots=lots, price=104.08,
                               when=OPENED + 5000))
    with Repository(settings=risk_store.settings) as reopened:
        assert not poll(reopened)
        closed = reopened.execution_events(fingerprint=sig.fingerprint())[-1]
        assert (closed.stage, closed.broker_reference) == ("POSITION_CLOSED", confirmed.broker_reference)
        assert closed.evidence["broker"]["ticket"] == "502"
        assert closed.evidence["broker"]["broker_time_msc"] == OPENED + 5000
        assert closed.evidence["broker"]["price"] == 104.08
        before = stages(reopened, sig)
        assert not poll(reopened)
        assert stages(reopened, sig) == before and before.count("ACCEPTED") == 1
        [original] = reopened.recent_trades()
        assert (original.status, original.outcome, original.exit_price, original.exit_time_utc) == ("SENT", "", None, None)


def test_crash_after_preparation_can_recover_broker_evidence_without_inventing_a_reply(
        risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    requests = []

    def crash(request):
        requests.append(request)
        raise SystemExit("simulated abrupt exit before the response commit")

    monkeypatch.setattr(terminal, "order_send", crash)
    sig = signal()
    with pytest.raises(SystemExit):
        scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(sig)
    assert stages(risk_store, sig)[-1] == "SUBMISSION_PREPARED"
    [request] = requests
    volume = request["volume"]
    terminal.orders = [order(201, lots=volume, comment=request["comment"])]
    terminal.deals = [deal(order=201, lots=volume),
                      deal(502, order=307, side=1, entry=1, lots=volume, when=OPENED + 5000)]
    with Repository(settings=risk_store.settings) as reopened:
        assert not poll(reopened)
        events = reopened.execution_events(fingerprint=sig.fingerprint())
        assert [e.stage for e in events[-4:]] == ["SUBMISSION_PREPARED", "ORDER_FILLED", "ACCEPTED", "POSITION_CLOSED"]
        assert all(e.signal_id == events[0].signal_id for e in events)
        assert events[-2].evidence["source"] == "reconciliation"
        assert events[-1].evidence["broker"]["ticket"] == "502"
        assert not {"ORDER_SUBMITTED", "BROKER_RESPONSE", "CONFIRMED"}.intersection(stages(reopened, sig))
        assert reopened.count_trades() == 0 and len(requests) == 1


def test_conflicting_exact_tickets_do_not_generate_acceptance_or_confirmation(
        risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    monkeypatch.setattr(terminal, "order_send", lambda req: Row(retcode=10012, order=101))
    live = scanner(risk_store, client, broker_reconciliation_enabled=True)
    left, right = signal(setup_id="left"), signal(setup_id="right")
    assert live._on_signal(left) and live._on_signal(right)
    lots = risk_store.recent_trades()[0].lots
    terminal.orders, terminal.deals, terminal.active = [order(lots=lots)], [deal(lots=lots)], [position(lots=lots)]
    assert not poll(risk_store)
    for sig in (left, right):
        assert stages(risk_store, sig)[-1] == "ORDER_UNVERIFIED"
        assert not {"ACCEPTED", "CONFIRMED", "POSITION_CLOSED"}.intersection(stages(risk_store, sig))
        assert risk_store.execution_events(fingerprint=sig.fingerprint())[-1].reason == "ambiguous_broker_identity"


def test_netting_reduction_is_not_a_new_open_position(risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    monkeypatch.setattr(terminal, "order_send", lambda req: Row(retcode=10009, order=102, deal=502))
    sig = signal(direction="sell")
    assert scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(sig)
    lots = risk_store.recent_trades()[0].lots
    terminal.orders = [order(102, side=1, lots=lots)]
    terminal.deals = [deal(order=201, lots=lots + 1, magic=0),
                      deal(502, order=102, side=1, entry=1, lots=lots, when=OPENED + 5000)]
    terminal.active = [position(lots=1, when=OPENED + 5000)]
    assert not poll(risk_store)
    assert stages(risk_store, sig)[-1] == "ORDER_FILLED"
    assert not {"CONFIRMED", "POSITION_CLOSED"}.intersection(stages(risk_store, sig))


def test_partial_reply_and_cancelled_remainder_keep_open_position_separate(risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    monkeypatch.setattr(terminal, "order_send", lambda req: Row(retcode=10010, order=101, deal=501))
    sig = signal()
    assert scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(sig)
    [trade] = risk_store.recent_trades()
    lots = trade.lots
    terminal.working = [order(state=3, lots=lots, remaining=lots - 1)]
    terminal.deals, terminal.active = [deal(lots=1)], [position(lots=1)]
    assert not poll(risk_store)
    assert stages(risk_store, sig)[-2:] == ["ORDER_PARTIAL", "CONFIRMED"]
    terminal.working, terminal.orders = [], [order(state=2, lots=lots)]
    assert not poll(risk_store)
    [cancelled] = [e for e in risk_store.execution_events() if e.stage == "ORDER_CANCELLED"]
    assert cancelled.evidence["deals"][0]["volume"] == 1.0
    assert "POSITION_CLOSED" not in stages(risk_store, sig)
    assert trade.status == "FAILED" and trade.outcome == ""


def test_contradictory_rejection_cannot_become_no_fill_after_an_empty_poll(
        risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    monkeypatch.setattr(terminal, "order_send", lambda req: Row(retcode=10006, order=101, deal=501))
    sig = signal()
    assert scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(sig)
    assert "EXECUTION_UNCERTAIN" in stages(risk_store, sig)
    assert not poll(risk_store)
    events = risk_store.execution_events(fingerprint=sig.fingerprint())
    assert events[-1].stage == "ORDER_UNVERIFIED"
    assert events[-1].reason == "broker_rejection_conflicts_with_order_or_deal"
    assert events[-1].evidence["response_deal_ticket"] == "501"
    assert "EXECUTION_FAILED" not in stages(risk_store, sig)


def test_legacy_trade_save_failure_does_not_erase_durable_broker_reply(risk_store, broker, monkeypatch):
    terminal, client = broker
    monkeypatch.setattr(terminal, "order_send", lambda req: Row(retcode=10009, order=101, deal=501))

    def failed_save(*_args, **_kwargs):
        raise OSError("fake failure saving legacy Trade")

    monkeypatch.setattr(risk_store, "save_trade", failed_save)
    sig = signal()
    with pytest.raises(OSError, match="fake failure saving legacy Trade"):
        scanner(risk_store, client, broker_reconciliation_enabled=True)._on_signal(sig)
    with Repository(settings=risk_store.settings) as reopened:
        assert reopened.count_trades() == 0
        events = reopened.execution_events(fingerprint=sig.fingerprint())
        assert [e.stage for e in events[-3:]] == ["ORDER_SUBMITTED", "BROKER_RESPONSE", "ACCEPTED"]
        assert events[-1].evidence["deal_ticket"] == "501"


def test_additive_upgrade_does_not_backfill_legacy_or_trace_paper_outcomes(tmp_path, broker, poll):
    terminal, client = broker
    engine = create_engine(f"sqlite:///{tmp_path / 'existing.db'}")
    tables_before = [t for t in models.Base.metadata.sorted_tables if t.name != "execution_events"]
    try:
        models.Base.metadata.create_all(engine, tables=tables_before)
        with Repository(engine=engine) as repo:
            sig = repo.save_signal(signal(setup_id="legacy"))
            legacy = repo.save_trade(attempt(fingerprint=sig.fingerprint), signal_id=sig.id)
            register(repo, terminal)  # a Task 2 anchor, but no Task 3 trace
            assert "execution_events" not in inspect(engine).get_table_names()
            ensure_schema(engine)
            ensure_schema(engine)
            terminal.orders, terminal.deals, terminal.active = [order()], [deal()], [position()]
            assert not poll(repo)
            assert repo.execution_events() == [] and repo.count_trades() == 2
            assert (legacy.status, legacy.outcome, legacy.signal_id) == ("SENT", "", sig.id)
            assert scanner(repo, client, Model3PaperScanner)._on_signal(signal("MODEL_3", setup_id="paper"))
            assert repo.recent_trades()[0].outcome == "OPEN"
            assert repo.execution_events() == []
    finally:
        engine.dispose()
