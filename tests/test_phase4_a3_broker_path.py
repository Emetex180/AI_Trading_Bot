"""Phase 4 A3: broker fill-time anchoring and MFE/MAE path boundaries.

Every fixture is a temporary SQLite database; the production database, the
`.env` file and the MT5 terminal are never touched. The broker offset is
injected per-test through ``time_utils`` so no discovery or configuration is
read from the host.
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
from trading import outcomes as oc
from trading import time_utils as tu
from trading.bars import make_candle
from trading.outcomes import (PATH_COMPLETE, PATH_INCOMPLETE, PATH_OPEN,
                              STATE_CLOSED, STATE_OPEN)

T0 = datetime(2026, 1, 5, 14, 0)          # signal entry / order request time
OFFSET = 2.0                              # broker wall clock is UTC + 2h


# --------------------------------------------------------------------------- #
# Fixtures and builders
# --------------------------------------------------------------------------- #
@pytest.fixture
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'a3.db'}")
    engine = create_engine(f"sqlite:///{tmp_path / 'a3.db'}", future=True)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as instance:
            yield instance
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def clean_offset(monkeypatch):
    """Never read the host's pinned offset; each test opts in explicitly."""
    monkeypatch.setattr(tu, "configured_server_utc_offset", lambda: None)
    tu.clear_server_utc_offset()
    yield
    tu.clear_server_utc_offset()


def verify_offset(hours: float = OFFSET) -> None:
    tu.set_server_utc_offset(hours, "test")


def wall_msc(utc_dt: datetime, offset: float = OFFSET) -> int:
    """The broker's ``time_msc`` for an instant: wall clock read as UTC."""
    wall = utc_dt + timedelta(hours=offset)
    return calendar.timegm(wall.timetuple()) * 1000 + wall.microsecond // 1000


def make_signal(repo, *, model="MODEL_1", asset="EURUSD", direction="buy",
                entry=1.1000, sl=1.0900, tp=1.1300, fingerprint="fp-a3",
                entry_time=T0, meta=None):
    sig = m.Signal(
        fingerprint=fingerprint, asset=asset, direction=direction,
        entry=entry, sl=sl, tp=tp, entry_time_utc=entry_time,
        entry_time_ny=entry_time, session_keys=["ny_am"],
        session_primary="ny_am", liquidity_type="SSL", liquidity_price=99.0,
        purge_grade="HIGH", purge_time_ny=entry_time - timedelta(minutes=5),
        cisd_tf="M5", cisd_confirm_time_ny=entry_time - timedelta(minutes=2),
        fvg_direction="bullish", fvg_lower=99.4, fvg_upper=99.9,
        fvg_formation_time_ny=entry_time - timedelta(minutes=1),
        rr=3.0, model=model, setup_id=f"setup-{fingerprint}",
        model_meta=json.dumps(meta or {}, sort_keys=True),
        status="APPROVED")
    repo.session.add(sig)
    repo.session.flush()
    return sig


def make_broker_trade(repo, *, direction="buy", entry=1.1000, sl=1.0900,
                      tp=1.1300, status="SENT", requested=T0,
                      fingerprint="fp-a3"):
    signal = make_signal(repo, direction=direction, entry=entry, sl=sl, tp=tp,
                         fingerprint=fingerprint)
    trade = m.Trade(signal_id=signal.id, fingerprint=signal.fingerprint,
                    asset=signal.asset, symbol=signal.asset,
                    direction=direction, entry=entry, sl=sl, tp=tp, lots=0.0,
                    status=status, reason="", requested_at_utc=requested,
                    outcome="", pnl_r=0.0)
    repo.session.add(trade)
    repo.session.flush()
    return signal, trade


def make_paper_trade(repo, *, outcome="OPEN", entry=100.0, sl=98.0, tp=104.0,
                     entry_time=T0, model="MODEL_3"):
    signal = make_signal(repo, model=model, entry=entry, sl=sl, tp=tp,
                         entry_time=entry_time, fingerprint="fp-paper-a3")
    trade = m.Trade(signal_id=signal.id, fingerprint=signal.fingerprint,
                    asset=signal.asset, symbol=signal.asset, direction="buy",
                    entry=entry, sl=sl, tp=tp, lots=0.0, status="SKIPPED",
                    reason="model3_paper_forward_test_no_broker_order",
                    requested_at_utc=entry_time, outcome=outcome, pnl_r=0.0)
    repo.session.add(trade)
    repo.session.flush()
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


def position(repo, *, ident="9001", state="OPEN", links=None, issues=(),
             deals=None, closing=None, last_open_volume="auto", direction="buy",
             symbol="EURUSD", checked_at=T0 + timedelta(hours=1)):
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
                "price_open": deals[0]["price"] if deals else 0.0,
                "broker_update_msc": wall_msc(T0)}
    if closing is not None:
        details["closing_deal"] = closing
    row = repo.session.get(m.BrokerObservation, ("acct", "position", ident))
    if row is None:
        row = m.BrokerObservation(account_key="acct", kind="position",
                                  record_key=ident)
        repo.session.add(row)
    row.details = details
    row.checked_at_utc = checked_at
    repo.session.commit()
    return details


def bar(minutes, *, high=1.1050, low=1.0950, start=T0):
    when = start + timedelta(minutes=minutes)
    return make_candle(when, (high + low) / 2, high, low, (high + low) / 2)


def open_position(repo, trade, *, ident="9001", fills=None, last_open_volume="auto"):
    """Seed a clean OPEN position with its opening deals, then sync it."""
    fills = fills or [deal(1, 11, ident, trade.direction, 0, 0.10, trade.entry,
                           msc=wall_msc(T0 + timedelta(seconds=20)))]
    position(repo, ident=ident, state="OPEN", links={"ref1": trade.id},
             deals=fills, last_open_volume=last_open_volume)
    oc.sync_broker_outcomes(repo)
    return repo.trade_outcome_for_trade(trade.id)


# --------------------------------------------------------------------------- #
# Conversion
# --------------------------------------------------------------------------- #
def test_msc_is_read_as_a_wall_clock_and_shifted_to_utc():
    at = T0 + timedelta(seconds=20)
    msc = wall_msc(at)
    assert oc.broker_msc_to_utc(msc, OFFSET) == at
    assert oc.broker_msc_to_utc(msc, 0.0) == at + timedelta(hours=OFFSET)
    assert oc.broker_msc_to_utc(None, OFFSET) is None
    assert oc.broker_msc_to_utc(msc, None) is None
    assert oc.broker_msc_to_utc(str(msc), OFFSET) is None


def test_unverified_offset_never_anchors_a_fill(repo):
    signal, trade = make_broker_trade(repo)
    fills = [deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                  msc=wall_msc(T0 + timedelta(seconds=20)))]
    position(repo, state="OPEN", links={"ref1": trade.id}, deals=fills)

    assert oc.sync_broker_outcomes(repo) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == STATE_OPEN
    assert row.entry_time_utc == signal.entry_time_utc  # signal time preserved
    assert row.entry_fill_time_utc is None              # never substituted
    assert row.entry_fill_msc == fills[0]["broker_time_msc"]
    assert row.broker_offset_hours is None and row.broker_offset_source is None
    assert row.path_reason == oc.PATH_REASON_UNVERIFIED_OFFSET

    # ... and an unanchored row is never tracked from the signal clock.
    assert oc.observe_candles(repo, "EURUSD", [bar(1, high=1.2, low=1.0)]) == 0
    assert repo.trade_outcome_for_trade(trade.id).path_bars == 0


def test_entry_fill_before_the_order_is_refused(repo):
    verify_offset()
    signal, trade = make_broker_trade(repo)
    # The converted fill would be 30 minutes before the order was requested.
    fills = [deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                  msc=wall_msc(T0 - timedelta(minutes=30)))]
    position(repo, state="OPEN", links={"ref1": trade.id}, deals=fills)

    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.entry_fill_time_utc is None
    assert row.broker_offset_hours == OFFSET
    assert row.path_reason == oc.PATH_REASON_ENTRY_BEFORE_ORDER


def test_long_and_short_fill_anchors_are_independent(repo):
    verify_offset()
    for direction, entry, sl, tp in (("buy", 1.1000, 1.0900, 1.1300),
                                     ("sell", 1.1000, 1.1100, 1.0700)):
        _sig, trade = make_broker_trade(repo, direction=direction, entry=entry,
                                        sl=sl, tp=tp,
                                        fingerprint=f"sell-{direction}")
        open_position(repo, trade, ident=f"9-{direction}")
        row = repo.trade_outcome_for_trade(trade.id)
        assert row.entry_fill_time_utc == T0 + timedelta(seconds=20)
        assert row.risk_points == pytest.approx(abs(entry - sl))


# --------------------------------------------------------------------------- #
# First eligible / last eligible bar
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("seconds,first_minute", [
    (0, 0),      # fill exactly on the boundary: that bar closed after it
    (20, 0),     # mid-bar fill: the containing bar closes after the fill
    (59, 0),
])
def test_first_eligible_bar_is_the_bar_that_closes_after_the_fill(
        repo, seconds, first_minute):
    verify_offset()
    _signal, trade = make_broker_trade(repo)
    fills = [deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                  msc=wall_msc(T0 + timedelta(seconds=seconds)))]
    position(repo, state="OPEN", links={"ref1": trade.id}, deals=fills)
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert oc.expected_first_bar(row) == T0 + timedelta(minutes=first_minute)

    # A bar closing exactly at the fill is excluded; the next one is applied.
    assert oc.observe_candles(repo, "EURUSD", [bar(-1, high=9.0, low=1.0)]) == 0
    assert oc.observe_candles(repo, "EURUSD", [bar(0, high=1.11, low=1.09)]) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.path_first_bar_utc == T0
    assert row.mfe_price == 1.11


def test_detection_lag_bars_after_the_exit_are_dropped_at_finalization(repo):
    verify_offset()
    _signal, trade = make_broker_trade(repo)
    entry = deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                 msc=wall_msc(T0 + timedelta(seconds=20)))
    open_position(repo, trade, fills=[entry])
    # Observed while the position still looked open: one extreme after the
    # actual close at 14:02:30 exists and must be removed on finalization.
    oc.observe_candles(repo, "EURUSD", [
        bar(0, high=1.105, low=1.095),
        bar(1, high=1.106, low=1.094),
        bar(2, high=1.300, low=1.095),   # closes after the exit: ineligible
        bar(3, high=1.400, low=1.095),   # detected late: ineligible
    ])
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.mfe_price == 1.400  # before correction: post-exit evidence

    closing = deal(2, 12, "9001", "sell", 1, 0.10, 1.1200,
                   msc=wall_msc(T0 + timedelta(minutes=2, seconds=30)))
    position(repo, state="CLOSED", links={"ref1": trade.id},
             deals=[entry, closing], closing=closing)
    assert oc.sync_broker_outcomes(repo) == 1

    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == STATE_CLOSED
    assert row.entry_fill_time_utc == T0 + timedelta(seconds=20)
    assert row.exit_fill_time_utc == T0 + timedelta(minutes=2, seconds=30)
    assert row.exit_time_utc == T0 + timedelta(minutes=2, seconds=30)
    assert row.path_status == PATH_COMPLETE
    assert row.path_reason == oc.PATH_REASON_COMPLETE
    assert row.path_bars == 2                     # 14:00 and 14:01 only
    assert row.path_first_bar_utc == T0
    assert row.path_last_bar_utc == T0 + timedelta(minutes=1)
    assert row.mfe_price == 1.106                 # 1.300 / 1.400 were dropped
    assert row.mae_price == 1.094
    assert row.mfe_r == pytest.approx((1.106 - 1.100) / 0.01, abs=1e-9)
    # The raw history retained only the eligible bars.
    raw = json.loads(row.path_json)
    assert [item[0] for item in raw] == [
        T0.isoformat(), (T0 + timedelta(minutes=1)).isoformat()]


def test_unverified_exit_boundary_stays_explicitly_incomplete(repo):
    verify_offset()
    _signal, trade = make_broker_trade(repo)
    entry = deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                 msc=wall_msc(T0 + timedelta(seconds=20)))
    open_position(repo, trade, fills=[entry])
    oc.observe_candles(repo, "EURUSD", [bar(0, high=1.105, low=1.095)])
    closing = deal(2, 12, "9001", "sell", 1, 0.10, 1.1200)  # no broker_time_msc
    position(repo, state="CLOSED", links={"ref1": trade.id},
             deals=[entry, closing], closing=closing)
    oc.sync_broker_outcomes(repo)

    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == STATE_CLOSED
    assert row.exit_fill_time_utc is None and row.exit_time_utc is None
    assert row.path_status == PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_MISSING_EXIT
    assert row.exit_time_utc is None  # never the signal's entry time
    assert row.exit_price == pytest.approx(1.1200)  # evidence still recorded


def test_a_missing_bar_makes_the_path_incomplete(repo):
    verify_offset()
    _signal, trade = make_broker_trade(repo)
    entry = deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                 msc=wall_msc(T0 + timedelta(seconds=20)))
    open_position(repo, trade, fills=[entry])
    oc.observe_candles(repo, "EURUSD", [bar(0, high=1.105, low=1.095),
                                        bar(2, high=1.106, low=1.094)])
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.path_gap_bars == 1
    assert row.path_status == PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_MISSING_BARS

    closing = deal(2, 12, "9001", "sell", 1, 0.10, 1.1200,
                   msc=wall_msc(T0 + timedelta(minutes=3, seconds=30)))
    position(repo, state="CLOSED", links={"ref1": trade.id},
             deals=[entry, closing], closing=closing)
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.path_status == PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_MISSING_BARS


def test_finalization_without_observed_history_is_historical(repo):
    verify_offset()
    _signal, trade = make_broker_trade(repo)
    entry = deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                 msc=wall_msc(T0 + timedelta(seconds=20)))
    closing = deal(2, 12, "9001", "sell", 1, 0.10, 1.1200,
                   msc=wall_msc(T0 + timedelta(minutes=2, seconds=30)))
    position(repo, state="CLOSED", links={"ref1": trade.id},
             deals=[entry, closing], closing=closing)
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == STATE_CLOSED
    assert row.path_status == PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_HISTORICAL
    assert row.mfe_price is None and row.mfe_r is None


# --------------------------------------------------------------------------- #
# Re-anchoring existing OPEN rows
# --------------------------------------------------------------------------- #
def test_open_row_is_anchored_once_the_offset_is_verified(repo):
    _signal, trade = make_broker_trade(repo)
    fills = [deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                  msc=wall_msc(T0 + timedelta(seconds=20)))]
    position(repo, state="OPEN", links={"ref1": trade.id}, deals=fills)
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.entry_fill_time_utc is None

    verify_offset()
    assert oc.sync_broker_outcomes(repo) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.entry_fill_time_utc == T0 + timedelta(seconds=20)
    assert row.broker_offset_hours == OFFSET
    assert row.broker_offset_source == "measured"
    assert row.path_reason == ""
    assert oc.observe_candles(repo, "EURUSD", [bar(0, high=1.105, low=1.095)]) == 1

    # Once a bar is observed the anchor is frozen, even if the offset changes.
    tu.set_server_utc_offset(3.0, "test")
    assert oc.sync_broker_outcomes(repo) == 0
    assert repo.trade_outcome_for_trade(trade.id).entry_fill_time_utc \
        == T0 + timedelta(seconds=20)


def test_legacy_unanchored_tracking_is_marked_but_never_rewritten(repo):
    signal, trade = make_broker_trade(repo)
    fills = [deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                  msc=wall_msc(T0 + timedelta(seconds=20)))]
    fields = oc.outcome_fields_for_trade(trade, signal,
                                         environment="broker")
    fields.update(state=STATE_OPEN, entry=1.1, risk_points=0.01,
                  path_bars=2, path_gap_bars=0,
                  path_first_bar_utc=T0, path_last_bar_utc=T0 + timedelta(minutes=1),
                  mfe_price=1.108, mae_price=1.094, mfe_r=0.8, mae_r=0.6,
                  path_reason="")
    row = repo.save_trade_outcome(fields)
    repo.session.commit()
    position(repo, state="OPEN", links={"ref1": trade.id}, deals=fills)

    assert oc.sync_broker_outcomes(repo) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.path_status == PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_UNANCHORED
    assert row.entry_fill_time_utc is None            # never back-filled
    assert row.mfe_price == 1.108 and row.mae_price == 1.094  # untouched
    assert row.path_bars == 2


def test_finalized_results_are_never_rewritten(repo):
    verify_offset()
    _signal, trade = make_broker_trade(repo)
    entry = deal(1, 11, "9001", "buy", 0, 0.10, 1.1000,
                 msc=wall_msc(T0 + timedelta(seconds=20)))
    closing = deal(2, 12, "9001", "sell", 1, 0.10, 1.1200,
                   msc=wall_msc(T0 + timedelta(minutes=2, seconds=30)))
    position(repo, state="CLOSED", links={"ref1": trade.id},
             deals=[entry, closing], closing=closing)
    assert oc.sync_broker_outcomes(repo) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    snapshot = (row.finalized_at_utc, row.path_status, row.path_reason,
                row.pnl_r, row.exit_fill_time_utc)
    assert oc.sync_broker_outcomes(repo) == 0
    row = repo.trade_outcome_for_trade(trade.id)
    assert (row.finalized_at_utc, row.path_status, row.path_reason,
            row.pnl_r, row.exit_fill_time_utc) == snapshot


# --------------------------------------------------------------------------- #
# Paper path boundaries stay anchored on the settlement bar
# --------------------------------------------------------------------------- #
def test_paper_path_is_complete_when_the_settlement_bar_was_observed(repo):
    signal, trade = make_paper_trade(repo)
    oc.sync_paper_outcomes(repo)
    assert oc.observe_candles(repo, "EURUSD", [
        bar(1, high=101.0, low=99.0), bar(2, high=102.0, low=98.0),
        bar(3, high=103.0, low=97.0)]) == 3
    trade.outcome, trade.exit_price = "WIN", 104.0
    trade.exit_time_utc, trade.pnl_r, trade.bars_held = (
        T0 + timedelta(minutes=3), 2.0, 3)
    repo.session.commit()
    assert oc.finalize_paper_trade(repo, trade) is True
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.path_status == PATH_COMPLETE
    assert row.path_reason == oc.PATH_REASON_COMPLETE


def test_paper_path_starting_late_is_incomplete(repo):
    _signal, trade = make_paper_trade(repo)
    oc.sync_paper_outcomes(repo)
    oc.observe_candles(repo, "EURUSD", [bar(2, high=102.0, low=98.0),
                                        bar(3, high=103.0, low=97.0)])
    trade.outcome, trade.exit_price = "WIN", 104.0
    trade.exit_time_utc, trade.pnl_r, trade.bars_held = (
        T0 + timedelta(minutes=3), 2.0, 3)
    repo.session.commit()
    oc.finalize_paper_trade(repo, trade)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.path_status == PATH_INCOMPLETE
    assert row.path_reason == oc.PATH_REASON_MISSING_BARS
    assert row.path_gap_bars == 1
