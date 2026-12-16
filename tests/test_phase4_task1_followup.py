"""Phase 4 Task 1 follow-up: regression tests for the integration findings.

Temporary SQLite databases only; capture stays disabled unless a test builds
its own ``OutcomeCapture`` with an enabled settings snapshot. The production
database, `.env` and MT5 are never touched.
"""
from __future__ import annotations

import calendar
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine

from config import get_settings
from database import models as m
from database.repository import Repository, ensure_schema
from trading import outcomes as oc
from trading import reconciliation_audit as ra
from trading import time_utils as tu
from trading.bars import make_candle

T0 = datetime(2026, 1, 5, 14, 0)
OFFSET = 2.0


@pytest.fixture
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'followup.db'}")
    engine = create_engine(f"sqlite:///{tmp_path / 'followup.db'}", future=True)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as instance:
            yield instance
    finally:
        engine.dispose()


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


def make_signal(repo, *, model="MODEL_1", fingerprint="fp", entry_time=T0,
                entry=1.1000, sl=1.0900, tp=1.1300, asset="EURUSD"):
    sig = m.Signal(
        fingerprint=fingerprint, asset=asset, direction="buy", entry=entry,
        sl=sl, tp=tp, entry_time_utc=entry_time, entry_time_ny=entry_time,
        session_keys=["ny_am"], session_primary="ny_am", liquidity_type="SSL",
        liquidity_price=99.0, purge_grade="HIGH",
        purge_time_ny=entry_time - timedelta(minutes=5), cisd_tf="M5",
        cisd_confirm_time_ny=entry_time - timedelta(minutes=2),
        fvg_direction="bullish", fvg_lower=99.4, fvg_upper=99.9,
        fvg_formation_time_ny=entry_time - timedelta(minutes=1), rr=3.0,
        model=model, setup_id=f"setup-{fingerprint}", model_meta="{}",
        status="APPROVED")
    repo.session.add(sig)
    repo.session.flush()
    return sig


def make_trade(repo, signal, *, status="SENT", reason="", outcome="",
               requested=T0, entry=1.1000, sl=1.0900, tp=1.1300):
    trade = m.Trade(signal_id=signal.id, fingerprint=signal.fingerprint,
                    asset=signal.asset, symbol=signal.asset, direction="buy",
                    entry=entry, sl=sl, tp=tp, lots=0.0, status=status,
                    reason=reason, requested_at_utc=requested, outcome=outcome,
                    pnl_r=0.0)
    repo.session.add(trade)
    repo.session.flush()
    return trade


def deal(ticket, order, position, direction, entry, volume, price,
         msc=None):
    row = {"ticket": str(ticket), "order": str(order), "position": str(position),
           "symbol": "EURUSD", "direction": direction, "entry": entry,
           "volume": volume, "price": price}
    if msc is not None:
        row["broker_time_msc"] = msc
    return row


def put_position(repo, ident, *, state, links, issues=(), deals=None,
                 closing=None, direction="buy"):
    details = {"state": state, "issues": list(issues), "links": dict(links)}
    if deals is not None:
        details["deals"] = list(deals)
        in_volume = sum(d["volume"] for d in deals if d["entry"] == 0)
        out_volume = sum(d["volume"] for d in deals if d["entry"] in (1, 2, 3))
        if state == "OPEN":
            details["last_open"] = {
                "identifier": ident, "ticket": "501", "symbol": "EURUSD",
                "direction": direction, "volume": in_volume - out_volume,
                "price_open": deals[0]["price"],
                "broker_update_msc": wall_msc(T0)}
    if closing is not None:
        details["closing_deal"] = closing
    row = repo.session.get(m.BrokerObservation, ("acct", "position", ident))
    if row is None:
        row = m.BrokerObservation(account_key="acct", kind="position",
                                  record_key=ident)
        repo.session.add(row)
    row.details = details
    row.checked_at_utc = T0 + timedelta(hours=1)
    repo.session.commit()


def put_submission(repo, reference="ref1", *, trade_id=None, deals=()):
    row = repo.session.get(m.BrokerObservation, ("acct", "submission", reference))
    if row is None:
        row = m.BrokerObservation(account_key="acct", kind="submission",
                                  record_key=reference)
        repo.session.add(row)
    row.details = {"state": "FILLED", "issues": [], "trade_id": trade_id,
                   "deals": list(deals)}
    row.checked_at_utc = T0 + timedelta(hours=1)
    repo.session.commit()


def opening(ident, price=1.1000, msc_at=T0 + timedelta(seconds=20), volume=0.10):
    return deal(1, 11, ident, "buy", 0, volume, price, msc=wall_msc(msc_at))


def closing(ident, price=1.1200, msc_at=T0 + timedelta(minutes=2, seconds=30),
            volume=0.10):
    return deal(2, 12, ident, "sell", 1, volume, price, msc=wall_msc(msc_at))


def bar(minutes, *, high=1.1050, low=1.0950):
    when = T0 + timedelta(minutes=minutes)
    return make_candle(when, (high + low) / 2, high, low, (high + low) / 2)


def classifications(report):
    return {f.classification for f in report.findings}


# --------------------------------------------------------------------------- #
# F1 — audit coverage
# --------------------------------------------------------------------------- #
def test_audit_reports_open_outcome_for_unverified_closure(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    put_position(repo, "9001", state="CLOSED", links={"ref1": trade.id},
                 issues=["position_history_incomplete"],
                 deals=[opening("9001"), closing("9001")],
                 closing=closing("9001"))
    row = repo.save_trade_outcome(dict(
        oc.outcome_fields_for_trade(trade, signal, environment="broker"),
        state=oc.STATE_OPEN, account_key="acct", position_identity="9001",
        entry=1.1, risk_points=0.01, path_status=oc.PATH_OPEN))
    repo.session.commit()
    assert row is not None

    report = ra.audit_reconciliation(repo)
    finding = next(f for f in report.findings
                   if f.reason == "open_outcome_for_unverified_closure")
    assert finding.trade_id == trade.id
    assert finding.classification in ("closure_evidence_incomplete",
                                      "outcome_ambiguous_linkage")
    assert finding.evidence["outcome_state"] == oc.STATE_OPEN


def test_audit_reports_unanchored_open_broker_outcome(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    put_position(repo, "9001", state="OPEN", links={"ref1": trade.id},
                 deals=[opening("9001")])
    oc.sync_broker_outcomes(repo)  # no offset: row is created unanchored

    report = ra.audit_reconciliation(repo)
    finding = next(f for f in report.findings
                   if f.reason == "entry_fill_not_anchored")
    assert finding.trade_id == trade.id
    assert finding.classification == "outcome_field_evidence_incomplete"
    assert "entry_fill_time_utc" in finding.evidence["missing"]


# --------------------------------------------------------------------------- #
# F2 — duplicate OPEN claims
# --------------------------------------------------------------------------- #
def test_duplicate_open_claims_create_nothing_ahead_of_evidence(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    put_position(repo, "9001", state="OPEN", links={"ref1": trade.id},
                 deals=[opening("9001", 1.1000)])
    put_position(repo, "9002", state="OPEN", links={"ref2": trade.id},
                 deals=[opening("9002", 1.2000)])

    assert oc.sync_broker_outcomes(repo) == 0
    assert repo.trade_outcomes() == []

    report = ra.audit_reconciliation(repo)
    finding = next(f for f in report.findings
                   if f.reason == "multiple_broker_claims")
    assert finding.classification == "position_linkage_ambiguous"
    assert {p["identifier"] for p in finding.evidence["positions"]} == {"9001", "9002"}


def test_duplicate_open_claims_hold_the_row_without_overwriting_its_entry(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    put_position(repo, "9001", state="OPEN", links={"ref1": trade.id},
                 deals=[opening("9001", 1.1000)])
    assert oc.sync_broker_outcomes(repo) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    entry_before = row.entry
    assert row.position_identity == "9001"

    put_position(repo, "9002", state="OPEN", links={"ref2": trade.id},
                 deals=[opening("9002", 1.2000)])
    assert oc.sync_broker_outcomes(repo) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.entry == entry_before                 # never the other claimant's
    assert row.position_identity == "9001"
    assert row.path_status == oc.PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_AMBIGUOUS_CLAIMS
    assert oc.observe_candles(repo, "EURUSD", [bar(0)]) == 0  # held for review
    assert oc.sync_broker_outcomes(repo) == 0                  # idempotent hold

    report = ra.audit_reconciliation(repo)
    finding = next(f for f in report.findings
                   if f.reason == "multiple_broker_claims")
    assert finding.classification == "outcome_ambiguous_linkage"
    assert finding.trade_id == trade.id


def test_a_different_sole_claimant_is_not_silently_accepted(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    put_position(repo, "9001", state="OPEN", links={"ref1": trade.id},
                 deals=[opening("9001", 1.1000)])
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.position_identity == "9001" and row.entry == pytest.approx(1.1)

    # The original position disappears; a different position now claims the
    # trade alone. It must not take over the row's entry or identity.
    repo.session.delete(repo.session.get(
        m.BrokerObservation, ("acct", "position", "9001")))
    repo.session.commit()
    put_position(repo, "9002", state="OPEN", links={"ref2": trade.id},
                 deals=[opening("9002", 1.2000)])
    assert oc.sync_broker_outcomes(repo) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.entry == pytest.approx(1.1)          # not 1.2
    assert row.position_identity == "9001"
    assert row.path_status == oc.PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_AMBIGUOUS_CLAIMS


def test_ambiguity_clears_when_the_competing_position_disappears(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    put_position(repo, "9001", state="OPEN", links={"ref1": trade.id},
                 deals=[opening("9001")])
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.entry_fill_time_utc == T0 + timedelta(seconds=20)

    put_position(repo, "9002", state="OPEN", links={"ref2": trade.id},
                 deals=[opening("9002", 1.2)])
    oc.sync_broker_outcomes(repo)
    assert repo.trade_outcome_for_trade(trade.id).path_reason \
        == oc.PATH_REASON_AMBIGUOUS_CLAIMS

    repo.session.delete(repo.session.get(
        m.BrokerObservation, ("acct", "position", "9002")))
    repo.session.commit()
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.path_reason == "" and row.path_status == oc.PATH_OPEN
    assert row.entry_fill_time_utc == T0 + timedelta(seconds=20)


# --------------------------------------------------------------------------- #
# F3 — independent failure logging
# --------------------------------------------------------------------------- #
def test_capture_failure_logging_does_not_commit_caller_work(repo, monkeypatch):
    pending = m.Signal(
        fingerprint="pending", asset="EURUSD", direction="buy", entry=1.1,
        sl=1.09, tp=1.13, entry_time_utc=T0, entry_time_ny=T0,
        session_keys=["ny_am"], session_primary="ny_am", rr=3.0,
        model="MODEL_1", model_meta="{}", status="APPROVED")
    repo.session.add(pending)                        # deliberately unflushed

    def explode(*args, **kwargs):
        raise RuntimeError("capture storage down")

    monkeypatch.setattr(oc, "sync_paper_outcomes", explode)
    capture = oc.OutcomeCapture(
        repo, replace(get_settings(), trade_outcome_capture_enabled=True))
    assert capture.sync_paper(asset="EURUSD") == 0
    repo.session.rollback()                          # caller work is discarded

    with Repository(settings=repo.settings,
                    engine=repo.session.get_bind()) as reader:
        assert reader.session.query(m.Signal).filter_by(
            fingerprint="pending").count() == 0
        assert any("capture skipped" in row.message
                   for row in reader.recent_events())


# --------------------------------------------------------------------------- #
# F4 — broker bar indexing
# --------------------------------------------------------------------------- #
def test_broker_bar_indices_start_at_zero(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    put_position(repo, "9001", state="OPEN", links={"ref1": trade.id},
                 deals=[opening("9001", msc_at=T0 + timedelta(seconds=20))])
    oc.sync_broker_outcomes(repo)
    assert oc.observe_candles(repo, "EURUSD", [bar(0, high=1.11, low=1.09)]) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.bars_to_mfe == 0 and row.bars_to_mae == 0
    assert row.bars_to_mfe is not None and row.bars_to_mfe >= 0


# --------------------------------------------------------------------------- #
# F5 / F6 / F10 — classification, timestamp consistency, plan counting
# --------------------------------------------------------------------------- #
def test_paper_attempt_never_becomes_a_broker_outcome(repo):
    verify_offset()
    signal = make_signal(repo, model="MODEL_2")
    trade = make_trade(repo, signal, status="SKIPPED",
                       reason="model2_paper_forward_test_no_broker_order")
    put_position(repo, "9001", state="CLOSED", links={"ref1": trade.id},
                 deals=[opening("9001"), closing("9001")],
                 closing=closing("9001"))

    assert oc.sync_broker_outcomes(repo) == 0
    assert repo.trade_outcomes() == []

    report = ra.backfill_historical_outcomes(repo)
    reasons = report.skipped_reasons
    assert reasons.get("not_an_execution_attempt", 0) >= 1
    assert report.eligible == 0


def test_exit_time_mismatch_is_reported(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    put_position(repo, "9001", state="CLOSED", links={"ref1": trade.id},
                 deals=[opening("9001"), closing("9001")],
                 closing=closing("9001"))
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    row.exit_time_utc = row.exit_time_utc + timedelta(minutes=1)
    repo.session.commit()

    report = ra.audit_reconciliation(repo)
    finding = next(f for f in report.findings if f.reason == "exit_time_mismatch")
    assert finding.classification == "outcome_field_evidence_incomplete"


def test_backfill_does_not_plan_one_trade_twice(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    put_position(repo, "9001", state="CLOSED", links={"ref1": trade.id},
                 deals=[opening("9001"), closing("9001")],
                 closing=closing("9001"))
    put_position(repo, "9002", state="OPEN", links={"ref2": trade.id},
                 deals=[opening("9002", 1.2)])

    report = ra.backfill_historical_outcomes(repo)
    assert report.eligible == 0
    assert report.skipped_reasons.get("ambiguous_linkage") == 2
    assert not any(item.status == "planned" for item in report.items)


# --------------------------------------------------------------------------- #
# F8 — configured offset, exit-before-entry, zero-finding lifecycle agreement
# --------------------------------------------------------------------------- #
def test_configured_offset_is_recorded_as_the_source(repo, monkeypatch):
    monkeypatch.setattr(tu, "configured_server_utc_offset", lambda: 3.0)
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    fill = deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                msc=wall_msc(T0 + timedelta(seconds=20), offset=3.0))
    put_position(repo, "9001", state="OPEN", links={"ref1": trade.id},
                 deals=[fill])
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.broker_offset_hours == 3.0
    assert row.broker_offset_source == "configured"
    assert row.entry_fill_time_utc == T0 + timedelta(seconds=20)


def test_exit_before_entry_is_refused(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    early = closing("9001", msc_at=T0 - timedelta(minutes=5))
    put_position(repo, "9001", state="CLOSED", links={"ref1": trade.id},
                 deals=[opening("9001"), early], closing=early)
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == oc.STATE_CLOSED
    assert row.exit_fill_time_utc is None and row.exit_time_utc is None
    assert row.path_status == oc.PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_EXIT_BEFORE_ENTRY


def test_a_valid_lifecycle_produces_a_zero_finding_audit(repo):
    verify_offset()
    # Paper: settled and finalized; broker: uniquely evidenced closure, synced.
    paper_signal = make_signal(repo, model="MODEL_3", fingerprint="paper")
    paper = make_trade(repo, paper_signal, status="SKIPPED",
                       reason="model3_paper_forward_test_no_broker_order",
                       outcome="WIN")
    paper.exit_price, paper.exit_time_utc = 1.13, T0 + timedelta(minutes=3)
    paper.pnl_r, paper.bars_held = 2.0, 3
    repo.session.commit()
    oc.sync_paper_outcomes(repo)
    oc.finalize_paper_trade(repo, paper)

    signal = make_signal(repo, fingerprint="broker")
    trade = make_trade(repo, signal)
    entry, exit_ = opening("9001"), closing("9001")
    put_submission(repo, "ref1", trade_id=trade.id, deals=[entry])
    put_position(repo, "9001", state="CLOSED", links={"ref1": trade.id},
                 deals=[entry, exit_], closing=exit_)
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == oc.STATE_CLOSED
    assert row.path_reason == oc.PATH_REASON_HISTORICAL  # no bars observed

    report = ra.audit_reconciliation(repo)
    assert report.ok, [f.as_dict() for f in report.findings]


def test_sync_and_audit_disagree_only_when_the_stored_evidence_drifts(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    entry, exit_ = opening("9001"), closing("9001")
    put_submission(repo, "ref1", trade_id=trade.id, deals=[entry])
    put_position(repo, "9001", state="CLOSED", links={"ref1": trade.id},
                 deals=[entry, exit_], closing=exit_)
    oc.sync_broker_outcomes(repo)
    assert not any(f.trade_id == trade.id
                   for f in ra.audit_reconciliation(repo).findings)

    row = repo.trade_outcome_for_trade(trade.id)
    row.pnl_r = row.pnl_r + 0.5
    repo.session.commit()
    findings = [f for f in ra.audit_reconciliation(repo).findings
                if f.trade_id == trade.id]
    assert findings and any(f.classification == "closed_outcome_contradicted"
                            for f in findings)
