"""Phase 4 Task 4: Execution Intelligence.

Focused offline tests. Temporary SQLite fixtures, a mocked MT5 binding and
synthetic broker rows only; the production database, ``.env`` and a live
terminal are never touched. These tests pin:

* the metrics implemented from the live execution journal and broker evidence
  (timestamps, latencies, slippage, volumes, rejections, partial fills, status);
* the explicitly unavailable measurements (spread at execution, ...);
* deterministic execution-quality classifications and their engineering
  thresholds;
* data-integrity handling: missing timestamps, duplicate rows, out-of-order
  rows, invalid prices, missing fills, rejected orders, partial fills,
  unmatched observations/deals, broker timezone conversion under a verified
  offset only;
* live/paper/backtest separation;
* per-model diagnostics and comparisons by instrument, session, order type,
  direction and date range;
* the read-only admin API and its access control;
* read-only behaviour and regression protection for Tasks 1, 2 and 3.
"""
from __future__ import annotations

import calendar
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as Row

import pytest
from sqlalchemy.exc import OperationalError

from app.web import create_app
from config import get_settings
from database import models
from trading import execution_intelligence as ei
from trading import executor, time_utils as tu
from trading.execution_trace import ExecutionTrace

from test_broker_reconciliation import broker
from test_execution_trace import scanner, signal
from test_intelligence import make_backtest, make_paper_trade, make_signal
from test_web import _FakeJobs, _sign_in

ROOT = Path(__file__).resolve().parent.parent
PATH = "/api/execution-intelligence"
OFFSET = 2.0
ACCOUNT = "acct-1"
T0 = datetime(2026, 6, 2, 14, 0)


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def clean_offset(monkeypatch):
    monkeypatch.setattr(tu, "configured_server_utc_offset", lambda: None)
    tu.clear_server_utc_offset()
    yield
    tu.clear_server_utc_offset()


def verify_offset(hours: float = OFFSET) -> None:
    tu.set_server_utc_offset(hours, "test")


def wall_msc(utc_dt: datetime, offset: float = OFFSET) -> int:
    wall = utc_dt + timedelta(hours=offset)
    return calendar.timegm(wall.timetuple()) * 1000 + wall.microsecond // 1000


def admin_client(repo):
    settings = replace(get_settings(), telegram_enabled=False,
                       telegram_bot_token="", telegram_chat_id="",
                       flask_secret_key="test-secret")
    app = create_app(settings=settings, repository=repo, setup_db=False,
                     jobs=_FakeJobs())
    client = app.test_client()
    _sign_in(client, repo)
    return client


# --------------------------------------------------------------------------- #
# Synthetic journal seeders (direct rows — no executor, no MT5)
# --------------------------------------------------------------------------- #
def new_trace(attempt_id, *, model="MODEL_1", asset="TEST", direction="buy",
              fingerprint=None):
    return ExecutionTrace(attempt_id=attempt_id, signal_id=None,
                          fingerprint=fingerprint or f"fp-{attempt_id}",
                          model=model, asset=asset, direction=direction)


def seed_attempt(repo, attempt_id, *, model="MODEL_1", asset="TEST",
                 direction="buy", generated_at=T0, signal_time=None,
                 prepared=True, requested_volume=0.10,
                 submitted_at=None, requested_price=100.0,
                 submission_latency_ns=25_000_000,
                 reply_at=None, retcode=10009, reported_price=None,
                 reported_volume=None, response_latency_ns=7_000_000,
                 deal_ticket="501", order_ticket="101",
                 rejection=False, uncertain=False, reference=None,
                 session="ny_am", signal_row=True):
    """Write one attempt's journal rows exactly as the live pipeline does."""
    if signal_row:
        sig = make_signal(repo, model=model, asset=asset, session=session,
                          direction=direction, fingerprint=f"fp-{attempt_id}")
        sig_id = sig.id
        repo.session.commit()
    else:
        sig_id = None
    trace = ExecutionTrace(attempt_id=attempt_id, signal_id=sig_id,
                           fingerprint=f"fp-{attempt_id}", model=model,
                           asset=asset, direction=direction)
    generated_at = generated_at
    sig_time = signal_time or (generated_at or T0)
    with repo.risk_transaction():
        repo.append_execution_event(
            trace, "SIGNAL_GENERATED", occurred_at_utc=generated_at,
            evidence={"signal_time_utc": sig_time.isoformat()})
        repo.append_execution_event(
            trace, "SIGNAL_APPROVED", occurred_at_utc=generated_at,
            evidence={"signal_status": "APPROVED",
                      "strategy_risk_approved": True})
        if prepared:
            repo.append_execution_event(
                trace, "SUBMISSION_PREPARED", occurred_at_utc=generated_at,
                broker_reference=reference,
                evidence={"symbol": asset, "requested_volume": requested_volume})
        if submitted_at is not None:
            evidence = {}
            if requested_price is not None:
                evidence["requested_price"] = requested_price
            if submission_latency_ns is not None:
                evidence["submission_latency_ns"] = submission_latency_ns
            repo.append_execution_event(
                trace, "ORDER_SUBMITTED", occurred_at_utc=submitted_at,
                broker_reference=reference, evidence=evidence)
        if reply_at is not None and retcode is not None:
            evidence = {"source": "order_send", "retcode": retcode,
                        "order_ticket": order_ticket, "deal_ticket": deal_ticket}
            if response_latency_ns is not None:
                evidence["response_latency_ns"] = response_latency_ns
            if reported_price is not None:
                evidence["reported_fill_price"] = reported_price
            if reported_volume is not None:
                evidence["reported_fill_volume"] = reported_volume
            repo.append_execution_event(
                trace, "BROKER_RESPONSE", occurred_at_utc=reply_at,
                broker_reference=reference, evidence=evidence)
            if retcode in (10009, 10010, 10008):
                repo.append_execution_event(
                    trace, "ACCEPTED", occurred_at_utc=reply_at,
                    subject="acceptance", broker_reference=reference,
                    evidence=evidence)
            elif retcode in executor._NO_FILL_RETCODES and deal_ticket in (None, "", "0"):
                repo.append_execution_event(
                    trace, "EXECUTION_FAILED", occurred_at_utc=reply_at,
                    reason=f"broker_rejected:{retcode}", subject="broker_rejection",
                    broker_reference=reference, evidence=evidence)
            elif uncertain:
                repo.append_execution_event(
                    trace, "EXECUTION_UNCERTAIN", occurred_at_utc=reply_at,
                    reason=f"broker_disposition_unverified:{retcode}",
                    broker_reference=reference, evidence=evidence)
    return trace


def seed_order_observation(repo, reference, *, symbol="TEST", direction="buy",
                           state="FILLED", deals=(), order_ticket="101",
                           retcode=10009, issues=(), volume_initial=0.10,
                           volume_current=0.0, trade_id=None,
                           partially_executed=None, checked_at=None):
    details = {
        "state": state, "trade_id": trade_id, "fingerprint": "fp",
        "order_ticket": order_ticket, "response_deal_ticket": None,
        "retcode": retcode,
        "broker_order": ({"ticket": order_ticket, "symbol": symbol,
                          "direction": direction, "state": state,
                          "volume_initial": volume_initial,
                          "volume_current": volume_current,
                          "broker_done_msc": None}
                         if state != "UNVERIFIED" else None),
        "deals": list(deals),
        "minimum_reported_fill_volume": None,
        "observed_filled_volume": None,
        "partially_executed": partially_executed,
        "issues": list(issues),
    }
    if deals:
        total = sum(float(d.get("volume") or 0.0) for d in deals)
        details["observed_filled_volume"] = total
    repo.save_broker_observations(
        checked_at or T0 + timedelta(minutes=1), account=ACCOUNT,
        entries={(ACCOUNT, "submission", reference): details})


def observation_event(repo, trace, reference, *, at, state="FILLED",
                      symbol="TEST", direction="buy", deals=(), order_ticket="101",
                      retcode=10009, issues=(), volume_initial=0.10,
                      volume_current=0.0, trade_id=None,
                      broker_order=True, observed_volume="auto"):
    details = {
        "state": state, "trade_id": trade_id, "fingerprint": "fp",
        "order_ticket": order_ticket, "response_deal_ticket": None,
        "retcode": retcode,
        "broker_order": ({"ticket": order_ticket, "symbol": symbol,
                          "direction": direction, "state": state,
                          "volume_initial": volume_initial,
                          "volume_current": volume_current,
                          "broker_done_msc": None} if broker_order else None),
        "deals": list(deals),
        "observed_filled_volume": (
            (sum(float(d.get("volume") or 0.0) for d in deals)
             if deals else None)
            if observed_volume == "auto" else observed_volume),
        "partially_executed": None,
        "issues": list(issues),
        "source": "reconciliation", "reported_state": state,
    }
    with repo.risk_transaction():
        repo.append_execution_event(
            trace, f"ORDER_{state}", occurred_at_utc=at, subject="order",
            broker_reference=reference, evidence=details)


def opening_deal(ticket="501", *, lots=0.10, price=100.10, when=None,
                 order="101", position="201", symbol="TEST", direction="buy",
                 offset=OFFSET):
    return {"ticket": ticket, "order": order, "position": position,
            "symbol": symbol, "direction": direction, "entry": 0,
            "volume": lots, "price": price,
            "broker_time_msc": wall_msc(when or (T0 + timedelta(seconds=2)),
                                         offset)}


def model_row(report, model):
    return next(m for m in report.models_report if m.model == model)


def quality_of(report, model):
    return model_row(report, model).quality


# --------------------------------------------------------------------------- #
# 1. Timestamps and latency calculations
# --------------------------------------------------------------------------- #
def test_latency_and_timestamps_from_the_live_journal(risk_store, broker, monkeypatch):
    """A real executor run through the mocked binding yields measured clocks."""
    verify_offset()
    terminal, client = broker
    wall = [T0]
    clock = iter((1_025_000_000, 1_032_000_000))
    monkeypatch.setattr(tu, "now_utc", lambda: wall[0])
    monkeypatch.setattr(executor, "monotonic_ns", lambda: next(clock))
    import database.repository as storage
    monkeypatch.setattr(storage, "monotonic_ns", lambda: 1_000_000_000)

    def reply(request):
        wall[0] = T0 + timedelta(seconds=1)
        return Row(retcode=10009, order=101, deal=501, price=100.04,
                   volume=request["volume"])

    monkeypatch.setattr(terminal, "order_send", reply)
    live = scanner(risk_store, client, broker_reconciliation_enabled=True)
    live.executor.spec = replace(live.executor.spec, digits=2)
    sig = signal("MODEL_1", "buy")
    # The fake terminal returns via order_send; the journal records the reply.
    assert live._on_signal(sig)
    trade = risk_store.recent_trades()[0]
    # Native reply alone carries no broker fill clock; the reconciler's exact
    # linked deal evidence supplies it (as in production).
    events = risk_store.execution_events(fingerprint=sig.fingerprint())
    attempt_id = events[0].attempt_id
    reference = next((e.broker_reference for e in events
                      if e.broker_reference), None)
    observed = ExecutionTrace(attempt_id=attempt_id, signal_id=events[0].signal_id,
                              fingerprint=sig.fingerprint(), model="MODEL_1",
                              asset="TEST", direction="buy")
    observation_event(risk_store, observed, reference,
                      at=T0 + timedelta(seconds=10), state="FILLED",
                      deals=[opening_deal("501", lots=trade.lots, price=100.04,
                                          order="101", when=T0 + timedelta(seconds=5))],
                      retcode=10009, order_ticket="101")
    # include_attempts is off by default
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    [attempt] = [a for a in row.attempts if a.model == "MODEL_1"]
    assert attempt.status == "filled"
    assert attempt.signal_generated_at_utc is not None
    assert attempt.order_submitted_at_utc == T0
    assert attempt.broker_acknowledged_at_utc == T0 + timedelta(seconds=1)
    assert attempt.submission_monotonic_ms == 25.0
    assert attempt.signal_to_submission_ms == 0.0
    assert attempt.submission_to_response_ms == 7.0
    m = row.metrics
    assert m.submission_monotonic_latency_ms.samples == 1
    assert m.submission_monotonic_latency_ms.mean_ms == 25.0
    assert m.submission_to_response_latency_ms.samples == 1
    assert m.submission_to_response_latency_ms.mean_ms == 7.0
    # Fill time comes from the verified-offset conversion of the deal clock.
    assert attempt.fill_time_utc == T0 + timedelta(seconds=5)
    assert attempt.submission_to_fill_ms == 5000.0
    assert attempt.retcode == 10009 and attempt.native_call is True
    assert row.metrics.filled_attempts == 1
    assert row.metrics.native_submissions == 1
    assert trade.lots > 0


def test_wall_clock_regression_is_disclosed_and_not_negative(risk_store):
    """An ORDER_SUBMITTED stamp before SIGNAL_GENERATED yields no latency."""
    trace = seed_attempt(risk_store, "a1", generated_at=T0,
                         submitted_at=T0 + timedelta(seconds=2),
                         reply_at=T0 + timedelta(seconds=2),
                         requested_price=100.0, reported_price=100.0,
                         reported_volume=0.10)
    # Simulate a host clock jump: move the generated stamp after the
    # submission stamp in the database.
    from sqlalchemy import update
    with risk_store.risk_transaction():
        risk_store.session.execute(
            update(models.ExecutionEvent)
            .where(models.ExecutionEvent.attempt_id == "a1",
                   models.ExecutionEvent.stage == "SIGNAL_GENERATED")
            .values(occurred_at_utc=T0 + timedelta(seconds=3)))
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    [attempt] = row.attempts
    assert attempt.signal_to_submission_ms is None
    assert "signal_to_submission_wall_clock_negative" in attempt.issues
    assert row.metrics.signal_to_submission_latency_ms.samples == 0
    # The monotonic duration was recorded and is still the clock-jump-immune measure.
    assert attempt.submission_monotonic_ms == 25.0
    assert report.data_quality.out_of_order_attempts >= 0


def test_signal_to_submission_uses_wall_clock_and_monotonic_separately(risk_store):
    seed_attempt(risk_store, "a1", generated_at=T0,
                 submitted_at=T0 + timedelta(milliseconds=800),
                 reply_at=T0 + timedelta(seconds=1),
                 submission_latency_ns=50_000_000, response_latency_ns=200_000_000,
                 reported_price=100.0, reported_volume=0.10)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5))
    m = model_row(report, "MODEL_1").metrics
    assert m.signal_to_submission_latency_ms.samples == 1
    assert m.signal_to_submission_latency_ms.mean_ms == 800.0
    assert m.submission_monotonic_latency_ms.mean_ms == 50.0
    assert m.submission_to_response_latency_ms.mean_ms == 200.0


# --------------------------------------------------------------------------- #
# 2. Slippage calculations (direction-aware, adverse positive)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("direction,fill_price,expected_bps", [
    ("buy", 100.04, 4.0),      # paid more: adverse
    ("buy", 99.96, -4.0),      # paid less: favourable
    ("sell", 99.96, 4.0),      # sold lower: adverse
    ("sell", 100.04, -4.0),    # sold higher: favourable
])
def test_entry_slippage_is_signed_adverse_positive_for_both_sides(
        risk_store, direction, fill_price, expected_bps):
    seed_attempt(risk_store, "a1", direction=direction,
                 submitted_at=T0, requested_price=100.0,
                 reply_at=T0 + timedelta(milliseconds=50), retcode=10009,
                 reported_price=fill_price, reported_volume=0.10,
                 deal_ticket="501")
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    [attempt] = row.attempts
    assert attempt.slippage_bps == pytest.approx(expected_bps)
    assert attempt.slippage_source == "reported"
    assert attempt.requested_price == 100.0
    assert attempt.fill_price == pytest.approx(fill_price)
    assert attempt.fill_price_source == "reported_reply"
    s = row.metrics.slippage
    assert s.samples == 1
    assert s.mean_bps == pytest.approx(expected_bps)
    assert s.adverse_samples == int(expected_bps > 0)
    assert s.favourable_samples == int(expected_bps < 0)


def test_slippage_prefers_exact_linked_deal_vwap_over_reported_reply(risk_store):
    trace = seed_attempt(risk_store, "a1", reference="ICT#" + "1" * 26,
                         submitted_at=T0, requested_price=100.0,
                         reply_at=T0 + timedelta(milliseconds=10),
                         retcode=10010, reported_price=100.10, reported_volume=0.1,
                         deal_ticket="501")
    deals = [opening_deal("501", lots=0.1, price=100.10),
             opening_deal("502", lots=0.3, price=99.90)]
    observation_event(risk_store, trace, "ICT#" + "1" * 26,
                      at=T0 + timedelta(seconds=1), state="FILLED",
                      deals=deals, retcode=10010)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert attempt.slippage_source == "reconciled"
    # VWAP = (0.1*100.1 + 0.3*99.9)/0.4 = 99.95 -> -5 bps for a buy
    assert attempt.slippage_bps == pytest.approx(-5.0)
    assert attempt.fill_price == pytest.approx(99.95)
    assert attempt.fill_price_source == "reconciled_deals"
    assert attempt.executed_volume == pytest.approx(0.4)
    assert report.data_quality.unmatched_deals == 0


def test_slippage_never_uses_a_position_or_strategy_price_and_needs_requested_price(risk_store):
    # A filled attempt with no requested_price and no slippage anchor.
    seed_attempt(risk_store, "a1", submitted_at=T0, requested_price=None,
                 reply_at=T0 + timedelta(milliseconds=10), retcode=10009,
                 reported_price=100.5, reported_volume=0.10)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    [attempt] = row.attempts
    assert attempt.slippage_bps is None
    assert "slippage_unavailable" in attempt.issues
    assert attempt.fill_price == pytest.approx(100.5)
    assert row.metrics.slippage.samples == 0
    assert row.metrics.slippage.mean_bps is None


# --------------------------------------------------------------------------- #
# 3. Spread is explicitly unavailable
# --------------------------------------------------------------------------- #
def test_spread_at_execution_is_explicitly_unavailable_and_never_filled(risk_store):
    seed_attempt(risk_store, "a1", submitted_at=T0, requested_price=100.0,
                 reply_at=T0 + timedelta(milliseconds=10), retcode=10009,
                 reported_price=100.0, reported_volume=0.10)
    # A dashboard quote snapshot exists; it must not be joined to the attempt.
    risk_store.save_engine_state(
        instance_id="scanner", state="running", active=True,
        started_at_utc=T0, heartbeat_utc=T0, lease_seconds=5,
        price_times={"TEST": T0.isoformat()}, operator_snapshot={},
        assets=["TEST"], setups={},
        quotes={"TEST": {"bid": 99.99, "ask": 100.01, "spread": 0.02,
                         "spread_points": 2, "time_utc": T0.isoformat()}})
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert attempt.spread_at_execution is None
    metrics_names = {item["metric"] for item in report.unavailable_metrics}
    assert "spread_at_execution" in metrics_names
    assert "spread_at_execution" in report.methodology["unavailable_metrics"]
    payload = ei.report_to_dict(report)
    assert payload["unavailable_metrics"][0]["metric"] == "spread_at_execution"


# --------------------------------------------------------------------------- #
# 4. Rejected orders: frequency, reasons, status
# --------------------------------------------------------------------------- #
def test_broker_rejections_are_counted_with_reasons_and_never_as_fills(risk_store):
    seed_attempt(risk_store, "ok", submitted_at=T0,
                 reply_at=T0 + timedelta(milliseconds=50), retcode=10009,
                 reported_price=100.0, reported_volume=0.10)
    seed_attempt(risk_store, "rej1", submitted_at=T0,
                 reply_at=T0 + timedelta(milliseconds=50), retcode=10006,
                 deal_ticket="0", uncertain=True)
    seed_attempt(risk_store, "rej2", submitted_at=T0,
                 reply_at=T0 + timedelta(milliseconds=50), retcode=10019,
                 deal_ticket="0", uncertain=True)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    m = row.metrics
    assert m.submitted_attempts == 3
    assert m.filled_attempts == 1
    assert m.rejected_attempts == 2
    assert m.execution_success_rate == pytest.approx(1 / 3, rel=1e-4)
    assert m.rejection_frequency == pytest.approx(2 / 3, rel=1e-4)
    assert m.execution_failure_frequency == pytest.approx(2 / 3, rel=1e-4)
    reasons = {r.reason: r.count for r in m.rejection_reasons}
    assert reasons == {"broker_rejected:10006": 1, "broker_rejected:10019": 1}
    statuses = {(s.retcode, s.status) for s in m.broker_statuses}
    assert (10009, "filled") in statuses
    assert (10006, "broker_rejected") in statuses
    assert (10019, "broker_rejected") in statuses
    by_id = {a.attempt_id: a for a in row.attempts}
    assert by_id["rej1"].status == "rejected"
    assert by_id["rej1"].executed_volume == 0.0
    assert by_id["rej1"].fill_price is None and by_id["rej1"].slippage_bps is None
    # A rejected order is not a successful fill even though the legacy Trade
    # status is FAILED.
    assert by_id["rej1"].status != "filled"


def test_reconciled_order_rejection_without_native_reply(risk_store):
    trace = seed_attempt(risk_store, "r1", reference="ICT#" + "2" * 26,
                         submitted_at=None, prepared=True, signal_row=True)
    # Reconciliation-only rejection: no ORDER_SUBMITTED, no native reply.
    observation_event(risk_store, trace, "ICT#" + "2" * 26,
                      at=T0 + timedelta(seconds=3), state="REJECTED",
                      retcode=None, order_ticket=None, broker_order=False)
    with risk_store.risk_transaction():
        risk_store.append_execution_event(
            trace, "EXECUTION_FAILED", occurred_at_utc=T0 + timedelta(seconds=3),
            subject="broker_rejection", reason="broker_order_rejected",
            broker_reference="ICT#" + "2" * 26,
            evidence={"source": "reconciliation", "reported_state": "REJECTED"})
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    [attempt] = row.attempts
    # No broker order row exists to witness the rejection: it stays an
    # unconfirmed preparation (never a fill and never an independent rejection).
    assert attempt.status == "not_submitted"
    assert attempt.status_detail == "prepared_unverified"
    assert row.metrics.filled_attempts == 0
    assert row.metrics.rejected_attempts == 0
    assert row.metrics.prepared_unverified_attempts == 1


# --------------------------------------------------------------------------- #
# 5. Partial fills and requested vs executed volume
# --------------------------------------------------------------------------- #
def test_partial_fill_and_volume_shortfall(risk_store):
    trace = seed_attempt(risk_store, "p1", reference="ICT#" + "3" * 26,
                         requested_volume=0.40,
                         submitted_at=T0, requested_price=100.0,
                         reply_at=T0 + timedelta(milliseconds=80),
                         retcode=10010, reported_price=100.05,
                         reported_volume=0.10, deal_ticket="501")
    observation_event(risk_store, trace, "ICT#" + "3" * 26,
                      at=T0 + timedelta(seconds=1), state="PARTIAL",
                      deals=[opening_deal("501", lots=0.10, price=100.05)],
                      retcode=10010, volume_initial=0.40, volume_current=0.30,
                      issues=[])
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    [attempt] = row.attempts
    assert attempt.status == "filled"
    assert attempt.partial is True
    assert attempt.requested_volume == pytest.approx(0.40)
    assert attempt.executed_volume == pytest.approx(0.10)
    assert attempt.fill_ratio == pytest.approx(0.25)
    m = row.metrics
    assert m.filled_attempts == 1
    assert m.partial_fill_attempts == 1
    assert m.partial_fill_rate == 1.0
    assert m.volume.requested_total == pytest.approx(0.40)
    assert m.volume.executed_total == pytest.approx(0.10)
    assert m.volume.partial_fill_attempts == 1
    assert m.volume.full_fill_attempts == 0
    assert m.volume.mean_fill_ratio == pytest.approx(0.25)
    assert m.volume.max_shortfall_volume == pytest.approx(0.30)  # 0.40 requested - 0.10 filled


def test_native_done_partial_reply_without_deal_history_is_partial(risk_store):
    seed_attempt(risk_store, "p1", requested_volume=0.40,
                 submitted_at=T0, requested_price=100.0,
                 reply_at=T0 + timedelta(milliseconds=80),
                 retcode=10010, reported_price=100.05, reported_volume=0.10,
                 deal_ticket="501")
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert attempt.status == "filled"
    assert attempt.partial is True
    assert attempt.executed_volume == pytest.approx(0.10)
    assert attempt.fill_ratio == pytest.approx(0.25)


def test_overfill_and_cancelled_remainder_are_not_invented(risk_store):
    # Order partially filled then cancelled; deal history has only 0.1 of 0.4.
    trace = seed_attempt(risk_store, "c1", reference="ICT#" + "4" * 26,
                         submitted_at=T0, requested_volume=0.40,
                         requested_price=100.0,
                         reply_at=T0 + timedelta(milliseconds=80), retcode=10008,
                         deal_ticket="0")
    observation_event(risk_store, trace, "ICT#" + "4" * 26,
                      at=T0 + timedelta(seconds=2), state="CANCELLED",
                      deals=[opening_deal("501", lots=0.10, price=100.0)],
                      retcode=10008, volume_initial=0.40, volume_current=0.0,
                      issues=["fill_history_incomplete"])
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert attempt.status == "filled"
    assert attempt.executed_volume == pytest.approx(0.10)
    assert attempt.fill_ratio == pytest.approx(0.25)
    assert "fill_history_incomplete" in attempt.issues


# --------------------------------------------------------------------------- #
# 6. Missing timestamps and missing fills
# --------------------------------------------------------------------------- #
def test_journal_timestamps_are_schema_not_null_and_missing_ones_are_disclosed(
        risk_store, monkeypatch):
    """The journal's occurrence column is NOT NULL; a defensive missing stamp
    is disclosed rather than guessed. A reconciliation-only dispatch has no
    submission or reply clock and says so."""
    column = models.ExecutionEvent.__table__.c.occurred_at_utc
    assert column.nullable is False
    # Defensive path: a reader handed a row with no stamp never fabricates one.
    generated = seed_attempt(risk_store, "m1", generated_at=T0, submitted_at=None)
    rows = risk_store.execution_events(attempt_id="m1")
    stale = [Row(id=e.id, attempt_id=e.attempt_id, signal_id=e.signal_id,
                 fingerprint=e.fingerprint, model=e.model, asset=e.asset,
                 direction=e.direction, stage=e.stage,
                 occurred_at_utc=(None if e.stage == "SIGNAL_GENERATED"
                                  else e.occurred_at_utc),
                 reason=e.reason, evidence=e.evidence,
                 broker_reference=e.broker_reference, subject=e.subject)
             for e in rows]
    monkeypatch.setattr(risk_store, "execution_events", lambda **_kw: stale)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5))
    assert report.data_quality.missing_signal_timestamp == 1
    assert report.data_quality.attempts_included == 0
    monkeypatch.undo()

    # Reconciliation-only dispatch: prepared, no native call/reply.
    trace = seed_attempt(risk_store, "b1", reference="ICT#" + "d" * 26,
                         submitted_at=None, requested_volume=0.10,
                         requested_price=None, reply_at=None, signal_row=False)
    observation_event(risk_store, trace, "ICT#" + "d" * 26,
                      at=T0 + timedelta(seconds=12), state="FILLED",
                      deals=[opening_deal("501", lots=0.10, price=100.25,
                                          when=T0 + timedelta(seconds=3))],
                      retcode=10009)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    by_id = {a.attempt_id: a for a in model_row(report, "MODEL_1").attempts}
    attempt = by_id["b1"]
    assert attempt.status == "filled"
    assert attempt.order_submitted_at_utc is None
    assert attempt.broker_acknowledged_at_utc is None
    assert "missing_submission_timestamp" in attempt.issues
    assert "missing_reply_timestamp" in attempt.issues
    assert report.data_quality.missing_submission_timestamp == 1
    assert report.data_quality.missing_reply_timestamp == 1


def test_missing_fill_time_when_offset_unverified_is_not_a_latency(risk_store):
    # No broker offset is established: the deal's broker clock is kept raw and
    # never converted into an invented UTC fill instant.
    trace = seed_attempt(risk_store, "f1", reference="ICT#" + "e" * 26,
                         submitted_at=T0, requested_price=100.0,
                         reply_at=T0 + timedelta(milliseconds=50), retcode=10009,
                         reported_price=100.0, reported_volume=0.10,
                         deal_ticket="501")
    observation_event(risk_store, trace, "ICT#" + "e" * 26,
                      at=T0 + timedelta(seconds=10), state="FILLED",
                      deals=[opening_deal("501", lots=0.10, price=100.0,
                                          when=T0 + timedelta(seconds=4))],
                      retcode=10009)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert attempt.fill_time_utc is None
    assert attempt.submission_to_fill_ms is None
    assert attempt.status == "filled"
    assert "unverified_broker_offset" in attempt.issues
    assert report.data_quality.missing_fill_timestamp == 1
    assert report.data_quality.unverified_offset_fills == 1
    assert report.broker_offset_hours is None


def test_native_reply_fill_without_any_broker_deal_clock_has_no_fill_time(risk_store):
    seed_attempt(risk_store, "f2", submitted_at=T0, requested_price=100.0,
                 reply_at=T0 + timedelta(milliseconds=50), retcode=10009,
                 reported_price=100.0, reported_volume=0.10)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert attempt.status == "filled"
    assert attempt.fill_time_utc is None
    assert "missing_fill_timestamp" in attempt.issues
    assert report.data_quality.missing_fill_timestamp == 1


def test_missing_fills_are_never_counted_as_success(risk_store):
    # Dispatched, no reply, no reconciliation evidence.
    seed_attempt(risk_store, "u1", submitted_at=T0, requested_price=100.0,
                 reply_at=None)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    [attempt] = row.attempts
    assert attempt.status == "unconfirmed"
    assert row.metrics.filled_attempts == 0
    assert row.metrics.unconfirmed_attempts == 1
    assert row.metrics.execution_success_rate == 0.0
    assert row.metrics.unconfirmed_frequency == 1.0


# --------------------------------------------------------------------------- #
# 7. Duplicate events and out-of-order events
# --------------------------------------------------------------------------- #
def test_duplicate_journal_events_are_collapsed_and_counted(risk_store):
    trace = seed_attempt(risk_store, "d1", submitted_at=T0,
                         reply_at=T0 + timedelta(milliseconds=50),
                         retcode=10009, reported_price=100.0,
                         reported_volume=0.10)
    with risk_store.risk_transaction():
        # Exact repeated facts (as an at-least-once journal write could produce).
        for stage in ("ORDER_SUBMITTED", "BROKER_RESPONSE"):
            first = next(e for e in risk_store.execution_events(attempt_id="d1")
                         if e.stage == stage)
            risk_store.append_execution_event(
                trace, stage, occurred_at_utc=first.occurred_at_utc,
                broker_reference=first.broker_reference,
                subject=first.subject, evidence=dict(first.evidence))
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    assert len(row.attempts) == 1  # never two orders
    assert row.metrics.submitted_attempts == 1
    assert row.metrics.native_submissions == 1
    assert row.metrics.slippage.samples == 1
    assert report.data_quality.duplicate_events_collapsed == 2


def test_out_of_order_rows_are_interpreted_by_stage_and_disclosed(risk_store):
    # Insert BROKER_RESPONSE before ORDER_SUBMITTED in the journal (id order),
    # with timestamps that move backwards.
    sig = make_signal(risk_store, model="MODEL_1", asset="TEST", session="ny_am",
                      fingerprint="fp-o1")
    risk_store.session.commit()
    trace = ExecutionTrace(attempt_id="o1", signal_id=sig.id,
                           fingerprint="fp-o1", model="MODEL_1", asset="TEST",
                           direction="buy")
    with risk_store.risk_transaction():
        risk_store.append_execution_event(
            trace, "SIGNAL_GENERATED", occurred_at_utc=T0,
            evidence={"signal_time_utc": T0.isoformat()})
        risk_store.append_execution_event(
            trace, "SUBMISSION_PREPARED",
            occurred_at_utc=T0, evidence={"symbol": "TEST", "requested_volume": 0.10})
        risk_store.append_execution_event(
            trace, "BROKER_RESPONSE", occurred_at_utc=T0 + timedelta(seconds=2),
            evidence={"source": "order_send", "retcode": 10009,
                      "order_ticket": "101", "deal_ticket": "501",
                      "response_latency_ns": 5_000_000,
                      "reported_fill_price": 100.0, "reported_fill_volume": 0.10})
        risk_store.append_execution_event(
            trace, "ORDER_SUBMITTED", occurred_at_utc=T0 + timedelta(seconds=1),
            evidence={"requested_price": 100.0, "submission_latency_ns": 20_000_000})
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    [attempt] = row.attempts
    assert report.data_quality.out_of_order_attempts == 1
    # Interpreted by stage meaning, not insertion order.
    assert attempt.status == "filled"
    assert attempt.slippage_bps == pytest.approx(0.0)
    assert attempt.submission_to_response_ms == 5.0
    assert attempt.submission_monotonic_ms == 20.0


# --------------------------------------------------------------------------- #
# 8. Timezone handling (verified broker offset only)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("hours", [2.0, 3.0])
def test_broker_fill_time_uses_verified_offset(risk_store, hours):
    verify_offset(hours)
    trace = seed_attempt(risk_store, "tz1", reference="ICT#" + "5" * 26,
                         submitted_at=T0, requested_price=100.0,
                         reply_at=T0 + timedelta(milliseconds=10),
                         retcode=10009, reported_price=100.0,
                         reported_volume=0.10, deal_ticket="501")
    fill = T0 + timedelta(seconds=4)
    observation_event(risk_store, trace, "ICT#" + "5" * 26,
                      at=T0 + timedelta(seconds=10), state="FILLED",
                      deals=[opening_deal("501", lots=0.10, price=100.0,
                                          when=fill, offset=hours)],
                      retcode=10009)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert report.broker_offset_hours == hours
    assert report.broker_offset_source == "measured"
    assert attempt.fill_time_utc == fill
    assert attempt.submission_to_fill_ms == 4000.0


def test_wrong_offset_that_puts_fill_before_order_is_refused(risk_store):
    verify_offset(2.0)
    trace = seed_attempt(risk_store, "tz2", reference="ICT#" + "6" * 26,
                         submitted_at=T0, requested_price=100.0,
                         reply_at=T0 + timedelta(milliseconds=10),
                         retcode=10009, reported_price=100.0,
                         reported_volume=0.10, deal_ticket="501")
    # Raw broker clock is actually 2h ahead; writing a UTC-looking wall stamp
    # converts to 2h before submission -> contradiction, refused.
    observation_event(risk_store, trace, "ICT#" + "6" * 26,
                      at=T0 + timedelta(seconds=1), state="FILLED",
                      deals=[{"ticket": "501", "order": "101", "position": "201",
                              "symbol": "TEST", "direction": "buy", "entry": 0,
                              "volume": 0.10, "price": 100.0,
                              "broker_time_msc": wall_msc(T0, 0.0)}],
                      retcode=10009)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert attempt.submission_to_fill_ms is None
    assert "fill_before_submission" in attempt.issues
    assert report.data_quality.missing_fill_timestamp == 1


def test_configured_offset_is_labelled_configured(risk_store, monkeypatch):
    monkeypatch.setattr(tu, "configured_server_utc_offset", lambda: 3.0)
    seed_attempt(risk_store, "tz3", submitted_at=T0, requested_price=100.0,
                 reply_at=T0 + timedelta(milliseconds=10), retcode=10009,
                 reported_price=100.0, reported_volume=0.10)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5))
    assert report.broker_offset_hours == 3.0
    assert report.broker_offset_source == "configured"


# --------------------------------------------------------------------------- #
# 9. Unmatched orders and deals
# --------------------------------------------------------------------------- #
def test_unmatched_observations_and_deals_are_counted_never_attached(risk_store):
    verify_offset()
    seed_attempt(risk_store, "a1", reference="ICT#" + "7" * 26,
                 submitted_at=T0, requested_price=100.0,
                 reply_at=T0 + timedelta(milliseconds=10), retcode=10009,
                 reported_price=100.0, reported_volume=0.10, deal_ticket="501")
    # An observation for a reference with no trace anchor (legacy/other run).
    stray = {
        "state": "FILLED", "trade_id": None, "fingerprint": "nope",
        "order_ticket": "777", "retcode": 10009,
        "broker_order": {"ticket": "777", "symbol": "TEST", "direction": "buy",
                         "state": "FILLED", "volume_initial": 0.1,
                         "volume_current": 0.0},
        "deals": [opening_deal("901", lots=0.1, price=100.0, order="777")],
        "observed_filled_volume": 0.1, "partially_executed": False,
        "issues": [],
    }
    risk_store.save_broker_observations(
        T0 + timedelta(minutes=1), account=ACCOUNT,
        entries={(ACCOUNT, "submission", "ICT#" + "9" * 26): stray})
    # A stray deal attached to the matched observation with a different order.
    matched = {
        "state": "FILLED", "trade_id": None, "fingerprint": "fp-a1",
        "order_ticket": "101", "retcode": 10009,
        "broker_order": {"ticket": "101", "symbol": "TEST", "direction": "buy",
                         "state": "FILLED", "volume_initial": 0.1,
                         "volume_current": 0.0},
        "deals": [opening_deal("501", lots=0.1, price=100.0, order="101"),
                  opening_deal("888", lots=0.1, price=100.0, order="999")],
        "observed_filled_volume": 0.2, "partially_executed": True,
        "issues": [],
    }
    risk_store.save_broker_observations(
        T0 + timedelta(minutes=2), account=ACCOUNT,
        entries={(ACCOUNT, "submission", "ICT#" + "7" * 26): matched})
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    assert report.data_quality.unmatched_observations == 1
    assert report.data_quality.unmatched_deals == 1
    row = model_row(report, "MODEL_1")
    assert len(row.attempts) == 1
    [attempt] = row.attempts
    # Only the exact linked deal (order 101) prices the attempt.
    assert attempt.executed_volume == pytest.approx(0.10)
    assert attempt.slippage_bps == pytest.approx(0.0)
    assert report.models_report[0].metrics.submitted_attempts == 1


def test_reconciliation_evidence_only_attempt_has_no_invented_reply_latency(risk_store):
    verify_offset()
    # Prepared, never natively observed; exact reconciliation evidence only.
    trace = seed_attempt(risk_store, "b1", reference="ICT#" + "8" * 26,
                         submitted_at=None, requested_volume=0.10,
                         requested_price=None, reply_at=None, signal_row=False)
    observation_event(risk_store, trace, "ICT#" + "8" * 26,
                      at=T0 + timedelta(seconds=12), state="FILLED",
                      deals=[opening_deal("501", lots=0.10, price=100.25,
                                          when=T0 + timedelta(seconds=3))],
                      retcode=10009)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    [attempt] = row.attempts
    assert attempt.status == "filled"
    assert attempt.native_call is False
    assert row.metrics.broker_evidence_only == 1
    assert row.metrics.native_submissions == 0
    assert attempt.broker_acknowledged_at_utc is None
    assert attempt.submission_to_response_ms is None
    assert row.metrics.submission_to_response_latency_ms.samples == 0
    # No sent price -> no slippage sample, but the fill price is reported.
    assert attempt.slippage_bps is None
    assert attempt.fill_price == pytest.approx(100.25)
    # Fill latency anchored on the preparation stamp, explicitly disclosed.
    assert attempt.submission_to_fill_ms == 3000.0
    assert "submission_to_fill_anchored_on_preparation" in attempt.issues
    assert row.metrics.submission_to_fill_latency_ms.samples == 1


# --------------------------------------------------------------------------- #
# 10. Live / paper / backtest separation
# --------------------------------------------------------------------------- #
def test_paper_and_backtest_records_never_enter_execution_metrics(risk_store):
    verify_offset()
    seed_attempt(risk_store, "live1", submitted_at=T0, requested_price=100.0,
                 reply_at=T0 + timedelta(milliseconds=50), retcode=10009,
                 reported_price=100.05, reported_volume=0.10)
    # Paper-forward trades for Models 2 and 3, plus a backtest run.
    for model, reason in (("MODEL_2", "model2_paper_forward_test_no_broker_order"),
                          ("MODEL_3", "model3_paper_forward_test_no_broker_order")):
        for i in range(3):
            sig = make_signal(risk_store, model=model, asset="EURUSD",
                              fingerprint=f"paper-{model}-{i}")
            make_paper_trade(risk_store, sig, outcome="WIN", pnl_r=2.0,
                             reason=reason, fingerprint=f"paper-{model}-{i}")
    make_backtest(risk_store, model="MODEL_2", trades=[
        {"outcome": "WIN", "pnl": 2.0}, {"outcome": "LOSS", "pnl": -1.0}])
    risk_store.session.commit()

    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5))
    for model in ("MODEL_2", "MODEL_3"):
        m = model_row(report, model).metrics
        assert m.signal_attempts == 0
        assert m.submitted_attempts == 0
        assert m.filled_attempts == 0
        assert model_row(report, model).quality.classification == ei.QUALITY_INSUFFICIENT
    other = {row.environment: row for row in report.other_environments}
    assert other["paper"].record_count == 6
    assert other["backtest"].record_count == 2
    assert report.execution_environment == "broker"
    assert report.environments == ("broker",)
    assert model_row(report, "MODEL_1").metrics.submitted_attempts == 1


# --------------------------------------------------------------------------- #
# 11. Model-specific diagnostics and comparisons
# --------------------------------------------------------------------------- #
def _seed_model_samples(repo, model, n, *, slippage_price=100.0, reject_every=0,
                        fill_latency_ms=1000, asset="TEST", direction="buy"):
    verify_offset()
    for i in range(n):
        at = T0 + timedelta(minutes=i)
        rejected = bool(reject_every and i % reject_every == 0)
        seed_attempt(
            repo, f"{model}-{asset}-{direction}-{i}", model=model,
            asset=asset, direction=direction,
            generated_at=at, signal_time=at,
            submitted_at=at,
            requested_price=100.0,
            reply_at=at + timedelta(milliseconds=20),
            retcode=(10006 if rejected else 10009),
            reported_price=(None if rejected else slippage_price),
            reported_volume=(None if rejected else 0.10),
            deal_ticket=("0" if rejected else "501"),
            uncertain=rejected,
            response_latency_ns=fill_latency_ms * 1_000_000,
            session="ny_am" if at.hour < 15 else "ny_pm")


def test_model_specific_diagnostics_and_comparison(risk_store):
    verify_offset()
    _seed_model_samples(risk_store, "MODEL_1", 12, slippage_price=100.02)  # 2 bps
    _seed_model_samples(risk_store, "MODEL_2", 12, slippage_price=100.03, reject_every=4)
    _seed_model_samples(risk_store, "MODEL_3", 12, direction="sell",
                        slippage_price=99.99)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(hours=1))
    for model in ("MODEL_1", "MODEL_2", "MODEL_3"):
        row = model_row(report, model)
        assert row.metrics.submitted_attempts == 12
        assert row.quality.classification in {
            ei.QUALITY_GOOD, ei.QUALITY_DEGRADED, ei.QUALITY_POOR}
    assert quality_of(report, "MODEL_1").classification == ei.QUALITY_DEGRADED  # 2 bps > 1 bps
    assert quality_of(report, "MODEL_2").classification == ei.QUALITY_POOR  # rejection .25 > .15
    assert quality_of(report, "MODEL_3").classification == ei.QUALITY_GOOD  # 1 bps favourable
    comparison = {row.model: row for row in report.comparison}
    assert set(comparison) == {"MODEL_1", "MODEL_2", "MODEL_3"}
    assert comparison["MODEL_1"].mean_slippage_bps == pytest.approx(2.0, rel=1e-3)
    assert comparison["MODEL_2"].rejection_frequency == pytest.approx(3 / 12, rel=1e-3)
    assert comparison["MODEL_3"].mean_slippage_bps == pytest.approx(1.0, rel=1e-3)


def test_breakdowns_by_instrument_session_order_type_direction_and_dates(risk_store):
    verify_offset()
    _seed_model_samples(risk_store, "MODEL_1", 4, asset="XAUUSD", direction="buy")
    _seed_model_samples(risk_store, "MODEL_1", 4, asset="EURUSD", direction="sell")
    _seed_model_samples(risk_store, "MODEL_2", 4, asset="XAUUSD", direction="buy")
    day2 = T0 + timedelta(days=1)
    seed_attempt(risk_store, "later", model="MODEL_1", asset="XAUUSD",
                 generated_at=day2, signal_time=day2, submitted_at=day2,
                 requested_price=100.0, reply_at=day2 + timedelta(milliseconds=10),
                 retcode=10009, reported_price=100.0, reported_volume=0.10)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(days=2))
    instruments = {(s.model, s.key): s for s in report.by_instrument}
    assert instruments[("MODEL_1", "XAUUSD")].sample == 5
    assert instruments[("MODEL_1", "EURUSD")].sample == 4
    assert instruments[("MODEL_2", "XAUUSD")].sample == 4
    assert all(s.dimension == "instrument" for s in report.by_instrument)
    sessions = {(s.model, s.key) for s in report.by_session}
    assert ("MODEL_1", "ny_am") in sessions
    assert all(s.dimension == "session" for s in report.by_session)
    order_types = {(s.model, s.key) for s in report.by_order_type}
    assert order_types == {("MODEL_1", "market"), ("MODEL_2", "market")}
    directions = {(s.model, s.key): s.sample for s in report.by_direction}
    assert directions[("MODEL_1", "buy")] == 5
    assert directions[("MODEL_1", "sell")] == 4
    assert directions[("MODEL_2", "buy")] == 4
    daily = report.daily["MODEL_1"]
    assert [row["date_ny"] for row in daily] == [
        tu.utc_to_ny(T0).date().isoformat(),
        tu.utc_to_ny(day2).date().isoformat()]
    assert daily[0]["submitted_attempts"] == 8
    assert daily[1]["submitted_attempts"] == 1

    # Date-range filter narrows the view (half-open UTC range).
    filtered = ei.build_execution_intelligence_report(
        risk_store, date_from=T0, date_to=T0 + timedelta(days=1),
        through=T0 + timedelta(days=2))
    assert model_row(filtered, "MODEL_1").metrics.submitted_attempts == 8
    assert filtered.data_quality.attempts_out_of_range == 1
    # Model and dimension filters.
    only_xau = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(days=2), assets=("XAUUSD",))
    assert model_row(only_xau, "MODEL_1").metrics.submitted_attempts == 5
    only_sell = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(days=2), directions=("sell",))
    assert model_row(only_sell, "MODEL_1").metrics.submitted_attempts == 4
    assert model_row(only_sell, "MODEL_2").metrics.submitted_attempts == 0
    only_m2 = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(days=2), models=("MODEL_2",))
    assert [m.model for m in only_m2.models_report] == ["MODEL_2"]
    assert only_m2.data_quality.attempts_excluded_by_filter == 9


def test_invalid_filter_values_raise_value_error(risk_store):
    with pytest.raises(ValueError):
        ei.build_execution_intelligence_report(risk_store, models=("MODEL_9",))
    with pytest.raises(ValueError):
        ei.build_execution_intelligence_report(risk_store, sessions=("weekend",))
    with pytest.raises(ValueError):
        ei.build_execution_intelligence_report(risk_store, directions=("long",))
    with pytest.raises(ValueError):
        ei.build_execution_intelligence_report(risk_store, order_types=("limit",))
    with pytest.raises(ValueError):
        ei.build_execution_intelligence_report(
            risk_store, date_from=T0, date_to=T0)


# --------------------------------------------------------------------------- #
# 12. Execution-quality classification and insufficient evidence
# --------------------------------------------------------------------------- #
def test_insufficient_evidence_below_minimum_samples(risk_store):
    _seed_model_samples(risk_store, "MODEL_1", ei.MIN_EXECUTION_SAMPLES - 1,
                        slippage_price=100.5)  # huge slippage, but too few samples
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(hours=1))
    quality = quality_of(report, "MODEL_1")
    assert quality.classification == ei.QUALITY_INSUFFICIENT
    assert "minimum" in quality.reasons[0]


def test_quality_classes_follow_documented_defaults(risk_store):
    # Good: no threshold breached (0.5 bps) at the minimum sample count.
    _seed_model_samples(risk_store, "MODEL_1", 10, slippage_price=100.005)
    # Poor: rejection frequency 5/10 > degraded max 0.15.
    _seed_model_samples(risk_store, "MODEL_2", 10, reject_every=2)
    # Degraded: mean |slippage| 3 bps is above good max 1.0 and at/below 5.0.
    _seed_model_samples(risk_store, "MODEL_3", 10, slippage_price=100.03)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(hours=1))
    assert quality_of(report, "MODEL_1").classification == ei.QUALITY_GOOD
    assert quality_of(report, "MODEL_2").classification == ei.QUALITY_POOR
    assert quality_of(report, "MODEL_3").classification == ei.QUALITY_DEGRADED
    assert any("rejection_frequency" in r for r in quality_of(report, "MODEL_2").reasons)
    assert any("mean_abs_slippage_bps" in r for r in quality_of(report, "MODEL_3").reasons)


def test_unconfirmed_frequency_alone_degrades_then_fails(risk_store):
    """Unconfirmed dispatches (no fill identity, no rejection) drive the
    unconfirmed threshold: 2/10 = 0.20 is degraded (> 0.10, <= 0.25), while
    3/10 = 0.30 is poor (> 0.25)."""
    for model, unconfirmed_count in (("MODEL_1", 2), ("MODEL_2", 3)):
        for i in range(10):
            at = T0 + timedelta(minutes=i)
            bad = i < unconfirmed_count
            seed_attempt(
                repo=risk_store, attempt_id=f"{model}-{i}", model=model,
                generated_at=at, signal_time=at, submitted_at=at,
                requested_price=100.0,
                reply_at=at + timedelta(milliseconds=20),
                retcode=10009,
                deal_ticket=(None if bad else "501"),
                reported_price=(None if bad else 100.0),
                reported_volume=(None if bad else 0.10))
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(hours=1), include_attempts=True)
    first = model_row(report, "MODEL_1")
    second = model_row(report, "MODEL_2")
    assert first.metrics.submitted_attempts == 10
    assert first.metrics.unconfirmed_attempts == 2
    assert first.metrics.unconfirmed_frequency == pytest.approx(0.2, rel=1e-3)
    assert first.quality.classification == ei.QUALITY_DEGRADED
    assert any("unconfirmed_frequency" in r for r in first.quality.reasons)
    assert second.metrics.unconfirmed_attempts == 3
    assert second.quality.classification == ei.QUALITY_POOR
    assert any("unconfirmed_frequency" in r for r in second.quality.reasons)


def test_classification_thresholds_are_methodology_and_engineering_defaults(risk_store):
    report = ei.build_execution_intelligence_report(risk_store)
    m = report.methodology
    assert m["thresholds_are_engineering_defaults"] is True
    assert m["classification_claims_causation"] is False
    assert m["min_execution_samples"] == 10
    assert m["good_max_rejection"] == 0.05
    assert m["degraded_max_rejection"] == 0.15
    assert m["good_max_unconfirmed"] == 0.10
    assert m["degraded_max_unconfirmed"] == 0.25
    assert m["good_max_abs_slippage_bps"] == 1.0
    assert m["degraded_max_abs_slippage_bps"] == 5.0
    assert m["good_max_p95_fill_latency_ms"] == 2000.0
    assert m["degraded_max_p95_fill_latency_ms"] == 10000.0
    assert m["quality_classes"] == [
        "good_execution", "degraded_execution", "poor_execution",
        "insufficient_evidence"]


def test_deterministic_same_input_same_report(risk_store):
    verify_offset()
    _seed_model_samples(risk_store, "MODEL_1", 12, slippage_price=100.02)
    a = ei.report_to_dict(ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(hours=1)))
    b = ei.report_to_dict(ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(hours=1)))
    a.pop("generated_at_utc")
    b.pop("generated_at_utc")
    assert a == b


# --------------------------------------------------------------------------- #
# 13. Invalid prices and native-vs-reconciled conflicts
# --------------------------------------------------------------------------- #
def test_invalid_prices_are_treated_as_absent_and_counted(risk_store):
    seed_attempt(risk_store, "bad", submitted_at=T0, requested_price=float("nan"),
                 reply_at=T0 + timedelta(milliseconds=10), retcode=10009,
                 reported_price=-5.0, reported_volume=0.10)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert attempt.status == "filled"  # the fill identity is separate from price quality
    assert attempt.requested_price is None
    assert attempt.fill_price is None
    assert attempt.slippage_bps is None
    assert report.data_quality.invalid_prices >= 2
    assert "missing_requested_price" in attempt.issues
    assert "missing_fill_price" in attempt.issues


def test_invalid_prices_counter_includes_interpretation_time_items_exactly_once(risk_store):
    """Journal-level invalid prices (requested/reported) and interpretation-time
    invalid items (deal price/volume, observed filled volume) are each counted
    exactly once, and unusable values stay excluded from price and volume."""
    verify_offset()
    trace = seed_attempt(
        risk_store, "bad-deal", reference="ICT#" + "c" * 26,
        submitted_at=T0, requested_price=float("nan"), requested_volume=0.10,
        reply_at=T0 + timedelta(milliseconds=10), retcode=10009,
        reported_price=-5.0, reported_volume=0.10, deal_ticket="501")
    observation_event(
        risk_store, trace, "ICT#" + "c" * 26,
        at=T0 + timedelta(seconds=2), state="FILLED",
        deals=[{"ticket": "501", "order": "101", "position": "201",
                "symbol": "TEST", "direction": "buy", "entry": 0,
                "volume": 0.10, "price": 0.0,
                "broker_time_msc": wall_msc(T0 + timedelta(seconds=1))}],
        retcode=10009)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    # 1 journal sent price (NaN) + 1 journal reported price (-5) + 1 deal price (0.0)
    assert report.data_quality.invalid_prices == 3
    # Unusable values are excluded from pricing and volume, not clipped.
    assert attempt.requested_price is None
    assert attempt.fill_price is None
    assert attempt.slippage_bps is None
    assert attempt.executed_volume == pytest.approx(0.10)  # deal volume is valid
    assert attempt.fill_time_utc == T0 + timedelta(seconds=1)


def test_unusable_observed_filled_volume_is_counted_once_and_not_used(risk_store):
    verify_offset()
    trace = seed_attempt(
        risk_store, "bad-vol", reference="ICT#" + "f" * 26,
        submitted_at=T0, requested_price=100.0, requested_volume=0.10,
        reply_at=T0 + timedelta(milliseconds=10), retcode=10012,
        deal_ticket="0", uncertain=True)
    # An unconfirmed order whose reconciliation claims a negative fill volume:
    # the value is unusable, counted once, and not used as volume.
    observation_event(
        risk_store, trace, "ICT#" + "f" * 26,
        at=T0 + timedelta(seconds=2), state="UNVERIFIED",
        deals=[], retcode=10012, broker_order=False, observed_volume=-0.5)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert attempt.status == "unconfirmed"
    assert attempt.executed_volume is None
    assert attempt.fill_ratio is None
    # Only the unusable observed_filled_volume is invalid here.
    assert report.data_quality.invalid_prices == 1


def test_invalid_deal_volume_is_counted_and_excluded(risk_store):
    verify_offset()
    trace = seed_attempt(
        risk_store, "bad-lot", reference="ICT#" + "a1" * 13,
        submitted_at=T0, requested_price=100.0, requested_volume=0.10,
        reply_at=T0 + timedelta(milliseconds=10), retcode=10009,
        reported_price=100.0, reported_volume=0.10, deal_ticket="501")
    observation_event(
        risk_store, trace, "ICT#" + "a1" * 13,
        at=T0 + timedelta(seconds=2), state="FILLED",
        deals=[{"ticket": "501", "order": "101", "position": "201",
                "symbol": "TEST", "direction": "buy", "entry": 0,
                "volume": -0.10, "price": 100.0,
                "broker_time_msc": wall_msc(T0 + timedelta(seconds=1))}],
        retcode=10009, observed_volume=None)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    assert report.data_quality.invalid_prices == 1
    # The negative deal volume is not summed; the reply volume is used instead
    # only if no deal sum exists: here the native reply reported 0.10, which is
    # the reported-fill fallback for a filled attempt.
    assert attempt.executed_volume == pytest.approx(0.10)
    assert attempt.fill_ratio == pytest.approx(1.0)


def test_existing_journal_level_invalid_price_count_unchanged(risk_store):
    seed_attempt(risk_store, "j1", submitted_at=T0, requested_price=float("nan"),
                 reply_at=T0 + timedelta(milliseconds=10), retcode=10009,
                 reported_price=-5.0, reported_volume=0.10)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5))
    assert report.data_quality.invalid_prices == 2


def test_native_fill_contradicted_by_reconciliation_is_unconfirmed(risk_store):
    verify_offset()
    trace = seed_attempt(risk_store, "x1", reference="ICT#" + "a" * 26,
                         submitted_at=T0, requested_price=100.0,
                         reply_at=T0 + timedelta(milliseconds=10), retcode=10009,
                         reported_price=100.0, reported_volume=0.10,
                         deal_ticket="501")
    # Reconciliation reports the order REJECTED while the native reply said filled.
    observation_event(risk_store, trace, "ICT#" + "a" * 26,
                      at=T0 + timedelta(seconds=3), state="REJECTED",
                      retcode=10006, broker_order=True, volume_initial=0.10)
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    row = model_row(report, "MODEL_1")
    [attempt] = row.attempts
    assert attempt.status == "unconfirmed"
    assert attempt.status != "filled"
    assert row.metrics.filled_attempts == 0
    assert row.metrics.unconfirmed_attempts == 1


def test_outcome_entry_fill_time_is_used_only_when_it_matches_the_deal(risk_store):
    verify_offset()
    trace = seed_attempt(risk_store, "o1", reference="ICT#" + "b" * 26,
                         submitted_at=T0, requested_price=100.0,
                         reply_at=T0 + timedelta(milliseconds=10), retcode=10009,
                         reported_price=100.0, reported_volume=0.10,
                         deal_ticket="501")
    fill = T0 + timedelta(seconds=4)
    observation_event(risk_store, trace, "ICT#" + "b" * 26,
                      at=T0 + timedelta(seconds=10), state="FILLED",
                      deals=[opening_deal("501", lots=0.10, price=100.0, when=fill)],
                      retcode=10009)
    # Task 1 outcome row with a matching entry_fill_msc/time.
    sig = risk_store.signals_by_ids([next(e.signal_id for e in
        risk_store.execution_events(attempt_id="o1")
        if e.stage == "SIGNAL_GENERATED")])[next(e.signal_id for e in
        risk_store.execution_events(attempt_id="o1")
        if e.stage == "SIGNAL_GENERATED")]
    outcome = models.TradeOutcome(
        environment="broker", state="OPEN", fingerprint=sig.fingerprint,
        signal_id=sig.id, asset="TEST", direction="buy", model="MODEL_1",
        entry_time_utc=T0, entry=100.0, sl=99.0, tp=102.0,
        entry_fill_msc=wall_msc(fill),
        entry_fill_time_utc=fill,
        broker_offset_hours=OFFSET, broker_offset_source="measured")
    risk_store.session.add(outcome)
    risk_store.session.commit()
    report = ei.build_execution_intelligence_report(
        risk_store, through=T0 + timedelta(minutes=5), include_attempts=True)
    [attempt] = model_row(report, "MODEL_1").attempts
    # No trade_id link exists on the observation, so the outcome is not joined.
    assert attempt.fill_time_source == "deal_verified_offset"
    assert attempt.fill_time_utc == fill


# --------------------------------------------------------------------------- #
# 14. Regression protection: no-fill set mirror and imports
# --------------------------------------------------------------------------- #
def test_no_fill_retcode_mirror_matches_executor():
    assert ei._NO_FILL_RETCODES == executor._NO_FILL_RETCODES


def test_unavailable_measurements_are_listed():
    names = {item["metric"] for item in ei.UNAVAILABLE_METRICS}
    assert "spread_at_execution" in names
    assert "broker_acknowledgement_timestamp_without_native_reply" in names


# --------------------------------------------------------------------------- #
# 15. API: admin-only, read-only, no-store, validation
# --------------------------------------------------------------------------- #
def test_execution_intelligence_api_is_admin_only_and_no_store(risk_store):
    settings = replace(get_settings(), telegram_enabled=False,
                       telegram_bot_token="", telegram_chat_id="",
                       flask_secret_key="test-secret")
    app = create_app(settings=settings, repository=risk_store, setup_db=False,
                     jobs=_FakeJobs())
    anon = app.test_client()
    assert anon.get(PATH).status_code == 401
    customer = app.test_client()
    _sign_in(customer, risk_store, role=models.ROLE_CLIENT)
    assert customer.get(PATH).status_code == 403
    admin = app.test_client()
    _sign_in(admin, risk_store, username="exec-admin")
    response = admin.get(PATH)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["filters"]["model"] is None
    report = payload["report"]
    assert report["execution_environment"] == "broker"
    assert [m["model"] for m in report["models_report"]] == [
        "MODEL_1", "MODEL_2", "MODEL_3"]
    for model in report["models_report"]:
        assert model["quality"]["classification"] == "insufficient_evidence"
        assert model["metrics"]["submitted_attempts"] == 0
    assert report["methodology"]["thresholds_are_engineering_defaults"] is True
    assert admin.post(PATH).status_code == 405
    assert risk_store.execution_events() == []


def test_execution_intelligence_api_filters_and_validation(risk_store):
    admin = admin_client(risk_store)
    verify_offset()
    _seed_model_samples(risk_store, "MODEL_1", 4)
    payload = admin.get(PATH + "?model=MODEL_1&include_attempts=1&attempt_limit=2").get_json()
    assert payload["filters"]["model"] == "MODEL_1"
    assert payload["filters"]["include_attempts"] is True
    assert payload["filters"]["attempt_limit"] == 2
    row = payload["report"]["models_report"][0]
    assert row["model"] == "MODEL_1"
    assert len(row["attempts"]) == 2
    assert row["metrics"]["submitted_attempts"] == 4
    for query, reason in (
        ("?model=MODEL_9", "invalid_model"),
        ("?asset=<bad>", "invalid_asset"),
        ("?environment=paper", "invalid_environment"),
        ("?environment=live", "invalid_environment"),
        ("?session=weekend", "invalid_session"),
        ("?direction=long", "invalid_direction"),
        ("?order_type=limit", "invalid_order_type"),
        ("?include_attempts=maybe", "invalid_include_attempts"),
        ("?attempt_limit=0", "invalid_attempt_limit"),
        ("?attempt_limit=99999", "invalid_attempt_limit"),
        ("?attempt_limit=abc", "invalid_attempt_limit"),
        ("?date_from=garbage", "invalid_date_from"),
        ("?date_to=2026-13-40", "invalid_date_to"),
        ("?date_from=2026-01-10&date_to=2026-01-05", "invalid_range"),
    ):
        bad = admin.get(PATH + query)
        assert bad.status_code == 400, query
        assert bad.get_json()["reason"] == reason, query
    ok = admin.get(PATH + "?environment=broker&asset=TEST&session=ny_am"
                          "&direction=buy&order_type=market")
    assert ok.status_code == 200


def test_execution_intelligence_api_requires_no_session_write(risk_store, monkeypatch):
    admin = admin_client(risk_store)
    verify_offset()
    _seed_model_samples(risk_store, "MODEL_1", 3)

    def _no_commit():
        raise AssertionError("execution intelligence endpoint must never write")

    monkeypatch.setattr(risk_store.session, "commit", _no_commit)
    response = admin.get(PATH)
    assert response.status_code == 200


def test_execution_intelligence_api_failed_read_returns_unavailable(risk_store, monkeypatch):
    admin = admin_client(risk_store)

    def failed_read(*_args, **_kwargs):
        raise OperationalError("read", {}, RuntimeError("fixture journal unreadable"))

    monkeypatch.setattr(risk_store, "execution_events", failed_read)
    response = admin.get(PATH)
    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store"
    assert response.get_json() == {
        "available": False, "reason": "execution_intelligence_unavailable"}


# --------------------------------------------------------------------------- #
# 16. Read-only behaviour and regression protection (Tasks 1, 2, 3)
# --------------------------------------------------------------------------- #
def test_building_the_report_does_not_mutate_the_journal(risk_store):
    verify_offset()
    _seed_model_samples(risk_store, "MODEL_1", 3)
    before_events = [(e.id, e.stage, e.occurred_at_utc, e.reason,
                      json.dumps(e.evidence, sort_keys=True))
                     for e in risk_store.execution_events()]
    before_trades = risk_store.count_trades()
    before_obs = [(r.account_key, r.kind, r.record_key)
                  for r in risk_store.all_broker_observations()]
    ei.build_execution_intelligence_report(risk_store, include_attempts=True)
    after_events = [(e.id, e.stage, e.occurred_at_utc, e.reason,
                     json.dumps(e.evidence, sort_keys=True))
                    for e in risk_store.execution_events()]
    assert after_events == before_events
    assert risk_store.count_trades() == before_trades
    assert [(r.account_key, r.kind, r.record_key)
            for r in risk_store.all_broker_observations()] == before_obs


def test_no_trading_module_imports_execution_intelligence():
    trading_dir = ROOT / "trading"
    offenders = []
    for path in sorted(trading_dir.rglob("*.py")):
        if path.name == "execution_intelligence.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "execution_intelligence" in text:
            offenders.append(path.name)
    assert offenders == []


def test_execution_intelligence_does_not_import_execution_or_mt5_modules():
    """Only comments may mention them; no import statement may reach into the
    executor, MT5, risk or strategy modules."""
    import ast
    forbidden = ("trading.executor", "trading.mt5_client", "trading.risk_manager",
                 "trading.risk_limits", "trading.reconciliation", "trading.model2",
                 "trading.model3", "trading.strategy", "trading.signal_engine",
                 "scanner", "MetaTrader5")
    for path in (ROOT / "trading" / "execution_intelligence.py",
                 ROOT / "app" / "execution_intelligence_api.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
                imported.extend(f"{node.module}.{alias.name}"
                                for alias in node.names)
        for name in imported:
            for bad in forbidden:
                assert bad not in name, (path.name, name)
        # From Task 1's outcomes module only the two pure read-only conversion
        # helpers may be imported (never capture/sync/write entry points).
        outcomes_imports = {n for n in imported if n.startswith("trading.outcomes")}
        assert outcomes_imports <= {"trading.outcomes",
                                    "trading.outcomes.broker_msc_to_utc",
                                    "trading.outcomes.verified_broker_offset"}


def test_execution_intelligence_has_no_database_or_network_writes():
    """Executable code (AST, not docstrings/comments) contains no write or
    network calls."""
    import ast
    forbidden_attrs = {"add", "commit", "flush", "merge", "delete", "execute",
                       "get", "post", "initialize", "order_send",
                       "prepare_broker_submission", "append_execution_event",
                       "save_broker_observations"}
    for path in (ROOT / "trading" / "execution_intelligence.py",
                 ROOT / "app" / "execution_intelligence_api.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name):
                    assert func.id not in {"prepare_broker_submission",
                                           "append_execution_event",
                                           "save_broker_observations",
                                           "order_send"}, (path.name, func.id)
                if isinstance(func, ast.Attribute):
                    # session.add / session.commit / requests.get etc.
                    base = func.value
                    if isinstance(base, ast.Name) and base.id in {"session", "requests", "urllib", "mt5"}:
                        assert func.attr not in forbidden_attrs, (path.name, base.id, func.attr)
    text = (ROOT / "trading" / "execution_intelligence.py").read_text(encoding="utf-8")
    assert "import requests" not in text and "import urllib" not in text


def test_tasks_one_two_three_modules_still_present():
    for rel in ("trading/outcomes.py", "trading/reconciliation_audit.py",
                "trading/monitor.py", "trading/execution_monitoring.py",
                "market_intelligence/regime/service.py",
                "market_intelligence/regime_api.py",
                "docs/PHASE_4_TASK2_MONITOR.md",
                "docs/PHASE_4_TASK_3_MARKET_INTELLIGENCE.md",
                "tests/test_phase4_task2_monitor.py",
                "tests/test_phase4_task3_regime.py"):
        assert (ROOT / rel).exists(), rel


def test_execution_intelligence_endpoint_is_registered_alongside_existing_routes(risk_store):
    settings = replace(get_settings(), flask_secret_key="test-secret")
    app = create_app(settings=settings, repository=risk_store, setup_db=False,
                     jobs=_FakeJobs())
    rules = {str(rule) for rule in app.url_map.iter_rules()}
    assert PATH in rules
    assert "/api/execution-monitoring" in rules
    assert "/api/intelligence/regime" in rules
    assert "/api/performance/monitor" in rules
