"""Phase 4 A3: reconciliation integrity audit and strict historical backfill.

Temporary SQLite fixtures only. The backfill is exercised with ``apply=True``
on fixtures; production is never migrated or written, and no CLI exposes the
write path.
"""
from __future__ import annotations

import calendar
import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine

from config import get_settings
from database import models as m
from database.repository import Repository, ensure_schema
from trading import intelligence as intel
from trading import outcomes as oc
from trading import reconciliation_audit as ra
from trading import time_utils as tu
from trading.reconciliation_audit import (audit_reconciliation,
                                           backfill_historical_outcomes)

T0 = datetime(2026, 1, 5, 14, 0)
OFFSET = 2.0


# --------------------------------------------------------------------------- #
# Fixtures and builders
# --------------------------------------------------------------------------- #
@pytest.fixture
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'audit.db'}")
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}", future=True)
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


def make_signal(repo, *, model="MODEL_1", fingerprint="fp-audit",
                entry_time=T0, entry=1.1000, sl=1.0900, tp=1.1300):
    sig = m.Signal(
        fingerprint=fingerprint, asset="EURUSD", direction="buy",
        entry=entry, sl=sl, tp=tp, entry_time_utc=entry_time,
        entry_time_ny=entry_time, session_keys=["ny_am"],
        session_primary="ny_am", liquidity_type="SSL", liquidity_price=99.0,
        purge_grade="HIGH", purge_time_ny=entry_time - timedelta(minutes=5),
        cisd_tf="M5", cisd_confirm_time_ny=entry_time - timedelta(minutes=2),
        fvg_direction="bullish", fvg_lower=99.4, fvg_upper=99.9,
        fvg_formation_time_ny=entry_time - timedelta(minutes=1),
        rr=3.0, model=model, setup_id=f"setup-{fingerprint}",
        model_meta="{}", status="APPROVED")
    repo.session.add(sig)
    repo.session.flush()
    return sig


def make_trade(repo, signal, *, status="SENT", reason="", outcome="",
               requested=T0, direction="buy", entry=1.1000, sl=1.0900,
               tp=1.1300):
    trade = m.Trade(signal_id=signal.id, fingerprint=signal.fingerprint,
                    asset=signal.asset, symbol=signal.asset,
                    direction=direction, entry=entry, sl=sl, tp=tp, lots=0.0,
                    status=status, reason=reason, requested_at_utc=requested,
                    outcome=outcome, pnl_r=0.0)
    repo.session.add(trade)
    repo.session.flush()
    return trade


def make_paper_trade(repo, *, outcome="OPEN", exit_price=104.0,
                     exit_time=T0 + timedelta(minutes=3), pnl_r=2.0,
                     fingerprint="fp-paper"):
    signal = make_signal(repo, model="MODEL_3", fingerprint=fingerprint,
                         entry=100.0, sl=98.0, tp=104.0)
    trade = make_trade(repo, signal, status="SKIPPED",
                       reason="model3_paper_forward_test_no_broker_order",
                       outcome=outcome, direction="buy", entry=100.0, sl=98.0,
                       tp=104.0)
    if outcome in ("WIN", "LOSS"):
        trade.exit_price, trade.exit_time_utc = exit_price, exit_time
        trade.pnl_r, trade.bars_held = pnl_r, 3
    repo.session.commit()
    return signal, trade


def deal(ticket, order, position, direction, entry, volume, price,
         symbol="EURUSD", msc=None, money=None):
    row = {"ticket": str(ticket), "order": str(order), "position": str(position),
           "symbol": symbol, "direction": direction, "entry": entry,
           "volume": volume, "price": price}
    if msc is not None:
        row["broker_time_msc"] = msc
    if money is not None:
        row.update(money)
    return row


def opening(position, trade, *, msc_at=T0 + timedelta(seconds=20),
            price=1.1000, volume=0.10):
    return deal(1, 11, position, trade.direction, 0, volume, price,
                msc=wall_msc(msc_at))


def closing(position, trade, *, msc_at=T0 + timedelta(minutes=2, seconds=30),
            price=1.1200, volume=0.10):
    direction = "sell" if trade.direction == "buy" else "buy"
    return deal(2, 12, position, direction, 1, volume, price,
                msc=wall_msc(msc_at))


def put_observation(repo, kind, record_key, details, account="acct"):
    row = repo.session.get(m.BrokerObservation, (account, kind, record_key))
    if row is None:
        row = m.BrokerObservation(account_key=account, kind=kind,
                                  record_key=record_key)
        repo.session.add(row)
    row.details = details
    row.checked_at_utc = T0 + timedelta(hours=1)
    repo.session.commit()


def seed_position(repo, *, ident="9001", state="CLOSED", links=None, issues=(),
                  deals=None, closing_deal=None, last_open_volume="auto",
                  direction="buy", symbol="EURUSD", account="acct"):
    details = {"state": state, "issues": list(issues),
               "links": links if links is not None else {}}
    if deals is not None:
        details["deals"] = list(deals)
        if last_open_volume == "auto":
            in_volume = sum(d["volume"] for d in deals if d["entry"] == 0)
            out_volume = sum(d["volume"] for d in deals if d["entry"] in (1, 2, 3))
            last_open_volume = in_volume - out_volume
        if last_open_volume is not None and state == "OPEN":
            details["last_open"] = {
                "identifier": ident, "ticket": "501", "symbol": symbol,
                "direction": direction, "volume": last_open_volume,
                "price_open": deals[0]["price"], "broker_update_msc": wall_msc(T0)}
    if closing_deal is not None:
        details["closing_deal"] = closing_deal
    put_observation(repo, "position", ident, details, account)


def seed_submission(repo, *, reference="ref1", details=None, account="acct"):
    put_observation(repo, "submission", reference,
                    details if details is not None else {"state": "FILLED",
                                                         "deals": [],
                                                         "trade_id": None},
                    account)


def seed_closed(repo, trade, *, ident="9001", links=None):
    entry = opening(ident, trade)
    exit_ = closing(ident, trade)
    seed_position(repo, ident=ident, state="CLOSED",
                  links=links if links is not None else {"ref1": trade.id},
                  deals=[entry, exit_], closing_deal=exit_)
    return entry, exit_


def seed_open(repo, trade, *, ident="9001", links=None):
    entry = opening(ident, trade)
    seed_position(repo, ident=ident, state="OPEN",
                  links=links if links is not None else {"ref1": trade.id},
                  deals=[entry])
    return entry


def manual_outcome(repo, trade, signal, *, state=oc.STATE_OPEN, **overrides):
    fields = oc.outcome_fields_for_trade(trade, signal,
                                         environment=intel.ENV_BROKER)
    fields.update(state=state, account_key="acct",
                  position_identity="9001",
                  entry=1.1000, risk_points=0.01)
    fields.update(overrides)
    row = repo.save_trade_outcome(fields)
    repo.session.commit()
    return row


def classifications(report):
    return {finding.classification for finding in report.findings}


# --------------------------------------------------------------------------- #
# Audit: every required discrepancy class
# --------------------------------------------------------------------------- #
def test_confirmed_open_position_without_outcome_is_reported(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_open(repo, trade)

    report = audit_reconciliation(repo)
    assert "confirmed_position_without_outcome" in classifications(report)
    finding = next(f for f in report.findings
                   if f.classification == "confirmed_position_without_outcome")
    assert finding.trade_id == trade.id
    assert finding.position_identifier == "9001"
    assert finding.account_key == "acct"


def test_verified_closure_without_outcome_is_reported(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_closed(repo, trade)

    report = audit_reconciliation(repo)
    assert "closed_trade_without_outcome" in classifications(report)


def test_verified_closure_left_open_is_reported(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_open(repo, trade)
    oc.sync_broker_outcomes(repo)
    assert repo.trade_outcome_for_trade(trade.id).state == oc.STATE_OPEN

    seed_closed(repo, trade)
    report = audit_reconciliation(repo)
    assert "outcome_not_finalized_for_verified_close" in classifications(report)


def test_closed_outcome_contradicted_by_current_open_position(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_closed(repo, trade)
    oc.sync_broker_outcomes(repo)
    assert repo.trade_outcome_for_trade(trade.id).state == oc.STATE_CLOSED

    seed_open(repo, trade)
    report = audit_reconciliation(repo)
    finding = next(f for f in report.findings
                   if f.classification == "closed_outcome_contradicted")
    assert finding.reason == "position_currently_open"


def test_closed_outcome_with_tampered_fields_is_contradicted(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_closed(repo, trade)
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    row.pnl_r = row.pnl_r + 1.0
    repo.session.commit()

    report = audit_reconciliation(repo)
    finding = next(f for f in report.findings
                   if f.classification == "closed_outcome_contradicted")
    assert finding.reason == "stored_fields_disagree"
    assert "pnl_r_mismatch" in finding.evidence["problems"]


def test_open_outcome_without_a_position_is_reported(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    manual_outcome(repo, trade, signal, state=oc.STATE_OPEN)

    report = audit_reconciliation(repo)
    assert "open_outcome_without_position" in classifications(report)


def test_closed_outcome_with_ambiguous_position_links_is_reported(repo):
    signal = make_signal(repo)
    other_signal = make_signal(repo, fingerprint="other")
    other = make_trade(repo, other_signal)
    trade = make_trade(repo, signal)
    manual_outcome(repo, trade, signal, state=oc.STATE_CLOSED, exit_price=1.12,
                   pnl_r=2.0)
    seed_position(repo, ident="9001", state="CLOSED",
                  links={"ref1": trade.id, "ref2": other.id},
                  deals=[opening("9001", trade), closing("9001", trade)],
                  closing_deal=closing("9001", trade))

    report = audit_reconciliation(repo)
    finding = next(f for f in report.findings
                   if f.classification == "outcome_ambiguous_linkage")
    assert finding.reason == "position_multiple_links"


def test_ambiguous_position_without_outcome_is_reported_as_linkage(repo):
    signal = make_signal(repo)
    other_signal = make_signal(repo, fingerprint="other")
    other = make_trade(repo, other_signal)
    trade = make_trade(repo, signal)
    seed_position(repo, ident="9001", state="CLOSED",
                  links={"ref1": trade.id, "ref2": other.id},
                  deals=[opening("9001", trade), closing("9001", trade)],
                  closing_deal=closing("9001", trade))

    report = audit_reconciliation(repo)
    assert "position_linkage_ambiguous" in classifications(report)


def test_incomplete_closure_on_a_closed_outcome_is_reported(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_closed(repo, trade)
    oc.sync_broker_outcomes(repo)
    assert repo.trade_outcome_for_trade(trade.id).state == oc.STATE_CLOSED

    # The broker only shows a half-close: the closure is no longer provable.
    entry = opening("9001", trade)
    half = closing("9001", trade, volume=0.05)
    seed_position(repo, ident="9001", state="CLOSED",
                  links={"ref1": trade.id}, deals=[entry, half],
                  closing_deal=half)
    report = audit_reconciliation(repo)
    finding = next(f for f in report.findings
                   if f.classification == "closure_evidence_incomplete")
    assert finding.reason == "partial_close_evidence_incomplete"


def test_submission_linkage_inconsistencies_are_reported(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_submission(repo, reference="orphan",
                    details={"state": "FILLED", "trade_id": None,
                             "deals": [deal(9, 9, "1", "buy", 0, 0.1, 1.1)]})
    seed_submission(repo, reference="a", details={"state": "FILLED",
                                                  "trade_id": trade.id})
    seed_submission(repo, reference="b", details={"state": "FILLED",
                                                  "trade_id": trade.id})
    seed_position(repo, ident="9001", state="OPEN", links={"missing_ref": trade.id},
                  deals=[opening("9001", trade)])

    report = audit_reconciliation(repo)
    reasons = {finding.reason for finding in report.findings
               if finding.classification == "submission_link_inconsistency"}
    assert {"filled_submission_without_trade", "multiple_submissions_for_trade",
            "linked_submission_missing"} <= reasons


def test_duplicate_and_conflicting_deals_are_reported(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    one = opening("9001", trade)
    conflicting = dict(one, price=1.1005)
    exit_ = closing("9001", trade)
    seed_position(repo, ident="9001", state="CLOSED",
                  links={"ref1": trade.id},
                  deals=[one, conflicting, exit_],
                  closing_deal=deal(77, 17, "9001", "sell", 1, 0.1, 1.12,
                                    msc=wall_msc(T0 + timedelta(minutes=3))))

    report = audit_reconciliation(repo)
    reasons = {finding.reason for finding in report.findings
               if finding.classification == "duplicate_or_conflicting_deals"}
    assert "conflicting_duplicate_ticket" in reasons
    assert "closing_deal_not_in_deals" in reasons


def test_outcome_field_and_linkage_gaps_are_reported(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    manual_outcome(repo, trade, signal, state=oc.STATE_CLOSED,
                   exit_price=1.12, pnl_r=2.0)
    orphan = repo.save_trade_outcome(dict(
        environment=intel.ENV_BROKER, state=oc.STATE_OPEN, fingerprint="orphan",
        asset="EURUSD", direction="buy", entry=1.1, sl=1.09, tp=1.13,
        entry_time_utc=T0, path_status=oc.PATH_OPEN))
    repo.session.commit()
    assert orphan is not None

    report = audit_reconciliation(repo)
    field = [f for f in report.findings
             if f.classification == "outcome_field_evidence_incomplete"]
    assert any("entry_fill_time_utc" in f.evidence.get("missing", [])
               for f in field)
    assert "outcome_missing_trade_or_signal" in classifications(report)


def test_audit_is_read_only(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_closed(repo, trade)
    oc.sync_broker_outcomes(repo)
    seed_submission(repo, reference="orphan",
                    details={"state": "FILLED", "trade_id": None, "deals": []})

    def snapshot():
        outcomes = [(row.id, row.state, row.path_status, row.pnl_r,
                     row.finalized_at_utc)
                    for row in repo.trade_outcomes()]
        observations = [(row.account_key, row.kind, row.record_key,
                         json.dumps(row.details, sort_keys=True),
                         row.checked_at_utc)
                        for row in repo.all_broker_observations()]
        events = repo.session.query(m.SystemEvent).count()
        return outcomes, observations, events

    before = snapshot()
    report = audit_reconciliation(repo)
    assert report.findings
    assert snapshot() == before


# --------------------------------------------------------------------------- #
# Backfill: dry run, apply, idempotency and refusals
# --------------------------------------------------------------------------- #
def test_dry_run_reports_eligibility_without_writing(repo):
    signal, trade = make_paper_trade(repo, outcome="WIN")
    report = backfill_historical_outcomes(repo)
    assert report.applied is False
    assert report.eligible == 1
    assert report.backfilled == 0
    assert report.items[0].status == "planned"
    assert repo.trade_outcomes() == []
    assert report.as_dict()["counts"]["eligible"] == 1


def test_paper_backfill_copies_settlement_and_leaves_path_historical(repo):
    signal, trade = make_paper_trade(repo, outcome="WIN")
    report = backfill_historical_outcomes(repo, apply=True)
    assert report.backfilled == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.environment == intel.ENV_PAPER and row.state == oc.STATE_CLOSED
    assert row.model == "MODEL_3" and row.strategy_version == ""
    assert row.entry == pytest.approx(100.0) and row.sl == pytest.approx(98.0)
    assert row.exit_price == pytest.approx(104.0)
    assert row.exit_time_utc == trade.exit_time_utc
    assert row.pnl_r == pytest.approx(2.0)
    assert row.bars_held == 3
    assert row.outcome == "WIN"
    assert row.path_status == oc.PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_HISTORICAL
    assert row.path_json is None


def test_broker_closure_backfill_copies_verified_evidence(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_closed(repo, trade)
    report = backfill_historical_outcomes(repo, apply=True)
    assert report.backfilled == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.environment == intel.ENV_BROKER and row.state == oc.STATE_CLOSED
    assert row.entry == pytest.approx(1.1000)
    assert row.exit_price == pytest.approx(1.1200)
    assert row.pnl_r == pytest.approx(2.0)
    assert row.entry_fill_msc == wall_msc(T0 + timedelta(seconds=20))
    assert row.entry_fill_time_utc == T0 + timedelta(seconds=20)
    assert row.exit_fill_time_utc == T0 + timedelta(minutes=2, seconds=30)
    assert row.exit_time_utc == T0 + timedelta(minutes=2, seconds=30)
    assert row.broker_offset_hours == OFFSET
    assert row.broker_offset_source == "measured"
    assert row.path_status == oc.PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_HISTORICAL
    assert row.model == signal.model


def test_broker_open_backfill_anchors_on_the_actual_fill(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_open(repo, trade)
    report = backfill_historical_outcomes(repo, apply=True)
    assert report.backfilled == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == oc.STATE_OPEN
    assert row.entry_fill_time_utc == T0 + timedelta(seconds=20)
    assert row.path_status == oc.PATH_OPEN and row.path_reason == ""


def test_backfill_is_idempotent(repo):
    signal, trade = make_paper_trade(repo, outcome="WIN")
    assert backfill_historical_outcomes(repo, apply=True).backfilled == 1
    second = backfill_historical_outcomes(repo, apply=True)
    assert second.backfilled == 0
    assert second.eligible == 0
    assert second.skipped_reasons.get("already_recorded") == 1
    assert len(repo.trade_outcomes()) == 1


def test_ambiguous_and_incomplete_evidence_is_skipped_with_a_reason(repo):
    verify_offset()
    signal = make_signal(repo, fingerprint="ambiguous")
    other_signal = make_signal(repo, fingerprint="other")
    other = make_trade(repo, other_signal)
    trade = make_trade(repo, signal)
    seed_position(repo, ident="9001", state="CLOSED",
                  links={"ref1": trade.id, "ref2": other.id},
                  deals=[opening("9001", trade), closing("9001", trade)],
                  closing_deal=closing("9001", trade))

    ambiguous_signal = make_signal(repo, fingerprint="partial")
    ambiguous = make_trade(repo, ambiguous_signal)
    entry = opening("9002", ambiguous)
    half = closing("9002", ambiguous, volume=0.05)
    seed_position(repo, ident="9002", state="CLOSED",
                  links={"ref2": ambiguous.id}, deals=[entry, half],
                  closing_deal=half)

    report = backfill_historical_outcomes(repo)
    assert report.counts["ambiguous"] >= 1
    assert report.counts["incomplete"] >= 1
    assert report.skipped_reasons.get("ambiguous_linkage", 0) >= 1
    assert report.skipped_reasons.get("incomplete_evidence", 0) >= 1
    assert repo.trade_outcomes() == []


def test_unsettled_and_incomplete_paper_items_are_skipped(repo):
    _sig, open_trade = make_paper_trade(repo, outcome="OPEN",
                                        fingerprint="open")
    _sig2, partial = make_paper_trade(repo, outcome="WIN", fingerprint="partial")
    partial.exit_price = None
    repo.session.commit()

    report = backfill_historical_outcomes(repo)
    reasons = report.skipped_reasons
    assert reasons.get("not_settled", 0) == 1
    assert reasons.get("incomplete_settlement", 0) == 1
    assert report.eligible == 0


def test_unproven_broker_closure_is_not_backfilled(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_position(repo, ident="9001", state="CLOSED",
                  links={"ref1": trade.id},
                  issues=["position_history_incomplete"],
                  deals=[opening("9001", trade), closing("9001", trade)],
                  closing_deal=closing("9001", trade))

    report = backfill_historical_outcomes(repo)
    assert report.eligible == 0
    assert report.skipped_reasons.get("position_has_issues") == 1


def test_attribution_is_never_invented(repo):
    signal = make_signal(repo, model="", fingerprint="unattributed")
    trade = make_trade(repo, signal)
    seed_closed(repo, trade)
    backfill_historical_outcomes(repo, apply=True)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.model == "" and row.strategy_version == ""


def test_broker_outcomes_requiring_investigation_are_counted(repo):
    verify_offset()
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    seed_closed(repo, trade)
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    row.pnl_r = row.pnl_r + 1.0
    repo.session.commit()

    report = backfill_historical_outcomes(repo)
    payload = report.as_dict()
    assert payload["broker_outcomes_requiring_investigation"] >= 1
    assert any(item["classification"] == "closed_outcome_contradicted"
               for item in payload["audit"]["findings"])


def test_report_payload_is_json_serialisable(repo):
    signal, trade = make_paper_trade(repo, outcome="WIN")
    payload = backfill_historical_outcomes(repo).as_dict()
    json.dumps(payload, allow_nan=False)
    assert payload["applied"] is False
    assert payload["items"][0]["source"] == "paper_trade"
