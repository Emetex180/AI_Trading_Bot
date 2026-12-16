"""Phase 4 A2: forward outcome capture, MFE/MAE tracking and normalizer parity.

All fixtures are temporary SQLite databases; the production database and the
scanner's MT5 terminal are never touched. Capture is off unless a test turns it
on, which is also the production default.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, inspect, text

from config import get_settings, reload_settings
from database import models as m
from database.models import Base
from database.repository import Repository, ensure_schema
from trading import intelligence as intel
from trading import outcomes
from trading.bars import make_candle
from trading.outcomes import (PATH_COMPLETE, PATH_INCOMPLETE, PATH_OPEN,
                              STATE_CLOSED, STATE_OPEN, ExcursionState,
                              OutcomeCapture, excursion_r, measure_excursions,
                              observe_candles, sync_broker_outcomes,
                              sync_paper_outcomes, finalize_paper_trade)

T0 = datetime(2026, 1, 5, 14, 0)          # signal entry time
EXIT = datetime(2026, 1, 5, 15, 30)


# --------------------------------------------------------------------------- #
# Fixtures and builders
# --------------------------------------------------------------------------- #
@pytest.fixture
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'outcomes.db'}")
    engine = create_engine(f"sqlite:///{tmp_path / 'outcomes.db'}", future=True)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as instance:
            yield instance
    finally:
        engine.dispose()


def settings_with_capture(enabled: bool = True):
    return replace(get_settings(), trade_outcome_capture_enabled=enabled)


def make_signal(repo, *, model="MODEL_3", asset="EURUSD", session="ny_am",
                direction="buy", entry=100.0, sl=98.0, tp=104.0,
                fingerprint="fp-1", entry_time=T0, meta=None):
    sig = m.Signal(
        fingerprint=fingerprint, asset=asset, direction=direction,
        entry=entry, sl=sl, tp=tp, entry_time_utc=entry_time,
        entry_time_ny=entry_time, session_keys=[session] if session else [],
        session_primary=session, liquidity_type="SSL", liquidity_price=99.0,
        purge_grade="HIGH", purge_time_ny=entry_time - timedelta(minutes=5),
        cisd_tf="M5", cisd_confirm_time_ny=entry_time - timedelta(minutes=2),
        fvg_direction="bullish", fvg_lower=99.4, fvg_upper=99.9,
        fvg_formation_time_ny=entry_time - timedelta(minutes=1),
        rr=2.0, model=model, setup_id=f"setup-{fingerprint}",
        model_meta=json.dumps(meta or {}, sort_keys=True),
        status="APPROVED")
    repo.session.add(sig)
    repo.session.flush()
    return sig


def make_trade(repo, signal, *, status="SKIPPED",
               reason="model3_paper_forward_test_no_broker_order",
               outcome="OPEN", direction="buy", entry=100.0, sl=98.0, tp=104.0):
    trade = m.Trade(signal_id=signal.id, fingerprint=signal.fingerprint,
                    asset=signal.asset, symbol=signal.asset,
                    direction=direction, entry=entry, sl=sl, tp=tp, lots=0.0,
                    status=status, reason=reason, requested_at_utc=T0,
                    outcome=outcome, pnl_r=0.0)
    repo.session.add(trade)
    repo.session.flush()
    return trade


def settle_trade(repo, trade, *, outcome="WIN", exit_price=104.0,
                 exit_time=None, pnl_r=2.0, bars_held=5):
    trade.outcome = outcome
    trade.exit_price = exit_price
    trade.exit_time_utc = exit_time or T0 + timedelta(minutes=bars_held)
    trade.pnl_r = pnl_r
    trade.bars_held = bars_held
    repo.session.commit()
    return trade


def candle(minutes, *, high, low, open_=100.0, close=100.0, start=T0):
    return make_candle(start + timedelta(minutes=minutes), open_, high, low, close)


def deal(ticket, order, position, direction, entry, volume, price,
         symbol="EURUSD", msc=1767620000000, money=None):
    row = {"ticket": str(ticket), "order": str(order), "position": str(position),
           "symbol": symbol, "direction": direction, "entry": entry,
           "volume": volume, "price": price, "broker_time_msc": msc}
    if money is not None:
        row.update(money)
    return row


def _upsert_observation(repo, account, kind, record_key, details, checked_at=EXIT):
    row = repo.session.get(m.BrokerObservation, (account, kind, record_key))
    if row is None:
        row = m.BrokerObservation(account_key=account, kind=kind,
                                  record_key=record_key)
        repo.session.add(row)
    row.details = details
    row.checked_at_utc = checked_at
    repo.session.commit()


def seed_position(repo, *, position="9001", account="acct", state="CLOSED",
                  links="auto", issues=(), deals=None, closing=None,
                  last_open_volume="auto", symbol="EURUSD", direction="buy",
                  checked_at=EXIT):
    details = {"state": state, "issues": list(issues),
               "links": links if links != "auto" else {}}
    if deals is not None:
        details["deals"] = list(deals)
        if last_open_volume == "auto":
            in_volume = sum(d["volume"] for d in deals if d["entry"] == 0)
            out_volume = sum(d["volume"] for d in deals if d["entry"] in (1, 2, 3))
            last_open_volume = in_volume - out_volume
        if last_open_volume is not None and state == "OPEN":
            details["last_open"] = {
                "identifier": position, "ticket": "501", "symbol": symbol,
                "direction": direction, "volume": last_open_volume,
                "price_open": (deals[0]["price"] if deals else 0.0),
                "broker_update_msc": 1767620000000}
    if closing is not None:
        details["closing_deal"] = closing
    _upsert_observation(repo, account, "position", position, details,
                        checked_at)
    return details


def seed_submission(repo, *, reference="ref1", account="acct", state="FILLED",
                    deals=(), issues=(), checked_at=EXIT):
    _upsert_observation(repo, account, "submission", reference, {
        "state": state, "issues": list(issues), "deals": list(deals)},
        checked_at)


def seed_broker_trade(repo, *, model="MODEL_1", asset="EURUSD", direction="buy",
                      entry=1.1000, sl=1.0900, tp=1.1300, fingerprint="bfp",
                      status="SENT"):
    signal = make_signal(repo, model=model, asset=asset, direction=direction,
                         entry=entry, sl=sl, tp=tp, fingerprint=fingerprint)
    trade = make_trade(repo, signal, status=status, reason="", outcome="",
                       direction=direction, entry=entry, sl=sl, tp=tp)
    trade.symbol = asset
    return signal, trade


# --------------------------------------------------------------------------- #
# Excursion measurement
# --------------------------------------------------------------------------- #
def test_long_mfe_and_mae_are_measured_independently():
    bars = [candle(1, high=102.0, low=99.0), candle(2, high=103.0, low=97.0),
            candle(3, high=101.0, low=95.0)]
    state = measure_excursions("buy", 100.0, T0, bars)

    assert state.mfe_price == 103.0 and state.bars_to_mfe == 2
    assert state.mae_price == 95.0 and state.bars_to_mae == 3
    assert excursion_r("buy", 100.0, state.mfe_price, state.mae_price, 2.0) \
        == pytest.approx((1.5, 2.5))


def test_short_mfe_and_mae_are_the_mirror_image():
    bars = [candle(1, high=101.0, low=98.0), candle(2, high=99.0, low=96.0),
            candle(3, high=102.0, low=94.0)]
    state = measure_excursions("sell", 100.0, T0, bars)

    assert state.mfe_price == 94.0 and state.bars_to_mfe == 3   # favourable = lower
    assert state.mae_price == 102.0 and state.bars_to_mae == 3  # adverse = higher
    assert excursion_r("sell", 100.0, state.mfe_price, state.mae_price, 2.0) \
        == pytest.approx((3.0, 1.0))


def test_missing_or_non_positive_risk_leaves_r_unset():
    assert excursion_r("buy", 100.0, 103.0, 96.0, None) == (None, None)
    assert excursion_r("buy", 100.0, 103.0, 96.0, 0.0) == (None, None)
    assert excursion_r("holding", 100.0, 103.0, 96.0, 2.0) == (None, None)


def test_entry_bar_and_earlier_bars_are_not_eligible():
    state = ExcursionState(direction="buy", entry=100.0, entry_time=T0)
    assert state.observe(candle(0, high=150.0, low=50.0)) is False
    assert state.observe(candle(-1, high=150.0, low=50.0)) is False
    assert state.mfe_price is None and state.bars == 0

    assert state.observe(candle(1, high=101.0, low=99.0)) is True
    assert state.mfe_price == 101.0 and state.mae_price == 99.0


def test_duplicate_and_out_of_order_bars_are_idempotent():
    state = ExcursionState(direction="buy", entry=100.0, entry_time=T0)
    state.observe(candle(1, high=101.0, low=99.0))
    state.observe(candle(2, high=102.0, low=98.0))
    snapshot = (state.mfe_price, state.mae_price, state.bars,
                state.last_bar_utc, state.gap_bars)

    assert state.observe(candle(2, high=130.0, low=70.0)) is False  # duplicate
    assert state.observe(candle(1, high=130.0, low=70.0)) is False  # out of order
    assert (state.mfe_price, state.mae_price, state.bars,
            state.last_bar_utc, state.gap_bars) == snapshot


def test_missing_bars_are_counted_and_invalid_prices_do_not_advance():
    state = ExcursionState(direction="buy", entry=100.0, entry_time=T0)
    state.observe(candle(3, high=101.0, low=99.0))
    assert state.gap_bars == 2          # minutes 1 and 2 were never seen
    assert state.bars == 1

    bad = candle(4, high=99.0, low=101.0)   # inverted high/low: invalid evidence
    assert state.observe(bad) is False
    assert state.last_bar_utc == T0 + timedelta(minutes=3)

    state.observe(candle(5, high=102.0, low=99.0))
    assert state.gap_bars == 3          # minute 4 remains missing


# --------------------------------------------------------------------------- #
# Paper capture
# --------------------------------------------------------------------------- #
def test_paper_outcome_preserves_strategy_metadata(repo):
    meta = {"version": "2.1", "purge_open": 98.5, "purge_high": 99.2,
            "purge_low": 98.1, "cisd_timeframe": "M15"}
    signal = make_signal(repo, model="MODEL_2", meta=meta)
    trade = make_trade(repo, signal,
                       reason="model2_paper_forward_test_no_broker_order")
    assert sync_paper_outcomes(repo) == 1

    row = repo.trade_outcome_for_trade(trade.id)
    assert row.environment == "paper" and row.state == STATE_OPEN
    assert row.fingerprint == signal.fingerprint
    assert row.model == "MODEL_2" and row.strategy_version == "2.1"
    assert row.asset == "EURUSD" and row.session_key == "ny_am"
    assert row.liquidity_type == "SSL" and row.liquidity_price == 99.0
    assert row.purge_grade == "HIGH"
    assert row.purge_candle_time_ny == signal.purge_time_ny
    assert row.purge_candle_open == 98.5 and row.purge_candle_high == 99.2
    assert row.purge_candle_low == 98.1
    assert row.cisd_tf == "M5"
    assert row.cisd_confirm_time_ny == signal.cisd_confirm_time_ny
    assert row.fvg_direction == "bullish" and row.fvg_lower == 99.4
    assert row.model_meta == signal.model_meta
    assert row.order_time_utc == trade.requested_at_utc
    assert row.entry_time_utc == signal.entry_time_utc
    assert row.risk_points == pytest.approx(2.0)


def test_paper_settlement_finalizes_and_marks_a_complete_path(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    sync_paper_outcomes(repo)

    # Three eligible closed bars, the last one being the exit bar.
    bars = [candle(1, high=101.0, low=99.0), candle(2, high=102.5, low=98.5),
            candle(3, high=100.5, low=97.5)]
    assert observe_candles(repo, "EURUSD", bars) == 3
    settle_trade(repo, trade, outcome="LOSS", exit_price=98.0,
                 exit_time=bars[-1].t_utc, pnl_r=-1.0, bars_held=3)
    assert finalize_paper_trade(repo, trade) is True

    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == STATE_CLOSED and row.outcome == "LOSS"
    assert row.exit_time_utc == bars[-1].t_utc
    assert row.path_status == PATH_COMPLETE
    assert row.path_bars == 3 and row.path_gap_bars == 0
    assert row.mfe_price == 102.5 and row.mae_price == 97.5
    assert row.mfe_r == pytest.approx(1.25) and row.mae_r == pytest.approx(1.25)
    assert row.finalized_at_utc is not None


def test_paper_finalize_is_idempotent(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    sync_paper_outcomes(repo)
    settle_trade(repo, trade, outcome="WIN", exit_price=104.0)
    assert finalize_paper_trade(repo, trade) is True
    row = repo.trade_outcome_for_trade(trade.id)
    first = (row.state, row.outcome, row.pnl_r, row.finalized_at_utc)

    assert finalize_paper_trade(repo, trade) is False
    repo.session.expire_all()
    row = repo.trade_outcome_for_trade(trade.id)
    assert (row.state, row.outcome, row.pnl_r, row.finalized_at_utc) == first
    assert len(repo.trade_outcomes()) == 1


def test_settled_paper_trade_recovers_with_an_incomplete_path(repo):
    """A trade that settled before capture existed is recorded, not re-measured."""
    signal = make_signal(repo, model="MODEL_2")
    trade = make_trade(repo, signal,
                       reason="model2_paper_forward_test_no_broker_order",
                       outcome="WIN")
    settle_trade(repo, trade, outcome="WIN", exit_price=104.0, pnl_r=2.0)

    assert sync_paper_outcomes(repo) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == STATE_CLOSED and row.outcome == "WIN"
    assert row.pnl_r == 2.0 and row.exit_price == 104.0
    assert row.path_status == PATH_INCOMPLETE
    assert row.mfe_price is None and row.path_bars == 0


def test_all_three_models_are_captured(repo):
    sig3 = make_signal(repo, model="MODEL_3", fingerprint="fp3")
    make_trade(repo, sig3)
    sig2 = make_signal(repo, model="MODEL_2", fingerprint="fp2")
    make_trade(repo, sig2, reason="model2_paper_forward_test_no_broker_order")
    # Model 1 is broker-executed: a verified position proves the outcome.
    sig1 = make_signal(repo, model="MODEL_1", fingerprint="fp1",
                       direction="sell", entry=1.10, sl=1.11, tp=1.07)
    trade1 = make_trade(repo, sig1, status="SENT", reason="", outcome="",
                        direction="sell", entry=1.10, sl=1.11, tp=1.07)
    deals = [deal(1, 11, "9001", "sell", 0, 0.10, 1.1000)]
    seed_position(repo, state="CLOSED", links={"ref1": trade1.id},
                  deals=deals + [deal(2, 12, "9001", "buy", 1, 0.10, 1.0800)],
                  closing=deal(2, 12, "9001", "buy", 1, 0.10, 1.0800))
    sync_broker_outcomes(repo)

    sync_paper_outcomes(repo)
    rows = {row.model: row for row in repo.trade_outcomes()}
    assert set(rows) == {"MODEL_1", "MODEL_2", "MODEL_3"}
    assert rows["MODEL_1"].environment == "broker"
    assert rows["MODEL_2"].environment == rows["MODEL_3"].environment == "paper"


# --------------------------------------------------------------------------- #
# Broker confirmation and finalization
# --------------------------------------------------------------------------- #
def test_accepted_order_without_a_position_creates_nothing(repo):
    signal, trade = seed_broker_trade(repo)
    for state in ("FILLED", "PLACED"):
        seed_submission(repo, state=state, deals=[
            deal(1, 11, "9001", "buy", 0, 0.10, 1.1000)])
        _upsert_observation(repo, "acct", "order", "11", {
            "state": state, "submission_references": ["ref1"], "issues": []})

    assert sync_broker_outcomes(repo) == 0
    assert repo.trade_outcomes() == []


def test_confirmed_open_position_creates_an_open_outcome_with_vwap(repo):
    signal, trade = seed_broker_trade(repo)
    deals = [deal(1, 11, "9001", "buy", 0, 0.06, 1.1000, msc=1767620001000),
             deal(2, 12, "9001", "buy", 0, 0.04, 1.1025, msc=1767620002000)]
    seed_position(repo, state="OPEN", links={"ref1": trade.id}, deals=deals)
    seed_submission(repo, deals=deals)

    assert sync_broker_outcomes(repo) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == STATE_OPEN and row.environment == "broker"
    assert row.entry == pytest.approx((1.10 * 0.06 + 1.1025 * 0.04) / 0.10)
    assert row.risk_points == pytest.approx(0.01)
    assert row.entry_fill_msc == 1767620001000
    assert row.account_key == "acct" and row.position_identity == "9001"
    assert row.path_status == PATH_OPEN
    assert row.exit_price is None and row.pnl_r == 0.0


def test_open_position_with_unproven_evidence_creates_nothing(repo):
    signal, trade = seed_broker_trade(repo)
    # Reported open volume does not reconcile with the opening fills.
    seed_position(repo, state="OPEN", links={"ref1": trade.id},
                  deals=[deal(1, 11, "9001", "buy", 0, 0.10, 1.1000)],
                  last_open_volume=0.20)
    assert sync_broker_outcomes(repo) == 0
    assert repo.trade_outcomes() == []

    # No persisted deals at all (the older evidence generation): no outcome.
    seed_position(repo, position="9002", state="OPEN", links={"ref2": trade.id})
    assert sync_broker_outcomes(repo) == 0


def test_fully_verified_close_finalizes_with_exact_fields(repo):
    signal, trade = seed_broker_trade(repo)
    money = {"profit": 2.0, "commission": -0.1, "swap": 0.0, "fee": -0.05}
    in_fills = [deal(1, 11, "9001", "buy", 0, 0.06, 1.1000,
                     msc=1767620001000, money=money),
                deal(2, 12, "9001", "buy", 0, 0.04, 1.1025,
                     msc=1767620002000, money=money)]
    out_fills = [deal(3, 13, "9001", "sell", 1, 0.10, 1.1210,
                      msc=1767620060000, money=money)]
    seed_position(repo, state="CLOSED", links={"ref1": trade.id},
                  deals=in_fills + out_fills, closing=out_fills[0])
    seed_submission(repo, deals=in_fills)

    assert sync_broker_outcomes(repo) == 1
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == STATE_CLOSED
    assert row.entry == pytest.approx((1.10 * 0.06 + 1.1025 * 0.04) / 0.10)
    assert row.exit_price == pytest.approx(1.1210)
    assert row.pnl_r == pytest.approx(2.0, abs=1e-9)
    assert row.outcome == "WIN"
    # Three deals each reported the same money: totals are summed verbatim.
    assert row.money_profit == pytest.approx(6.0)
    assert row.money_commission == pytest.approx(-0.3)
    assert row.money_swap == pytest.approx(0.0)
    assert row.money_fee == pytest.approx(-0.15)
    assert row.entry_fill_msc == 1767620001000
    assert row.exit_fill_msc == 1767620060000
    assert row.exit_time_utc is None           # broker clock never converted
    assert row.path_status == PATH_INCOMPLETE  # close bar is unknowable


def test_partial_close_and_contradictory_evidence_never_fabricate(repo):
    signal, trade = seed_broker_trade(repo)
    # Opening volume exceeds the closing volume: an unpersisted partial close.
    seed_position(repo, state="CLOSED", links={"ref1": trade.id},
                  deals=[deal(1, 11, "9001", "buy", 0, 0.10, 1.1000),
                         deal(2, 12, "9001", "sell", 1, 0.05, 1.1200)])
    assert sync_broker_outcomes(repo) == 0
    assert repo.trade_outcomes() == []

    # Contradictory direction on an opening fill.
    seed_position(repo, position="9002", state="CLOSED",
                  links={"ref2": trade.id},
                  deals=[deal(3, 13, "9002", "sell", 0, 0.10, 1.1000),
                         deal(4, 14, "9002", "buy", 1, 0.10, 1.1200)])
    assert sync_broker_outcomes(repo) == 0


def test_issues_and_duplicate_claims_leave_an_open_outcome_open(repo):
    signal, trade = seed_broker_trade(repo)
    seed_position(repo, state="OPEN", links={"ref1": trade.id},
                  deals=[deal(1, 11, "9001", "buy", 0, 0.10, 1.1000)])
    assert sync_broker_outcomes(repo) == 1
    assert repo.trade_outcome_for_trade(trade.id).state == STATE_OPEN

    # A closed position with outstanding issues proves nothing.
    seed_position(repo, state="CLOSED", links={"ref1": trade.id},
                  issues=["position_history_incomplete"],
                  deals=[deal(1, 11, "9001", "buy", 0, 0.10, 1.1000),
                         deal(2, 12, "9001", "sell", 1, 0.10, 1.1200)])
    assert sync_broker_outcomes(repo) == 0
    assert repo.trade_outcome_for_trade(trade.id).state == STATE_OPEN

    # Two independently consistent closures claiming one trade: neither wins.
    seed_position(repo, position="9003", state="CLOSED",
                  links={"ref9": trade.id},
                  deals=[deal(5, 15, "9003", "buy", 0, 0.10, 1.1000),
                         deal(6, 16, "9003", "sell", 1, 0.10, 1.1200)])
    seed_position(repo, state="CLOSED", links={"ref1": trade.id},
                  deals=[deal(1, 11, "9001", "buy", 0, 0.10, 1.1000),
                         deal(2, 12, "9001", "sell", 1, 0.10, 1.1200)])
    assert sync_broker_outcomes(repo) == 0
    assert repo.trade_outcome_for_trade(trade.id).state == STATE_OPEN


def test_broker_sync_is_idempotent_and_one_row_per_trade(repo):
    signal, trade = seed_broker_trade(repo)
    deals = [deal(1, 11, "9001", "buy", 0, 0.10, 1.1000),
             deal(2, 12, "9001", "sell", 1, 0.10, 1.1200)]
    seed_position(repo, state="CLOSED", links={"ref1": trade.id}, deals=deals)
    assert sync_broker_outcomes(repo) == 1
    assert sync_broker_outcomes(repo) == 0      # already finalized
    assert len(repo.trade_outcomes()) == 1

    with pytest.raises(Exception):
        repo.session.add(m.TradeOutcome(
            environment="broker", trade_id=trade.id, fingerprint="dup",
            asset="EURUSD", direction="buy", entry=1.1, sl=1.09, tp=1.13,
            entry_time_utc=T0))
        repo.session.commit()
    repo.session.rollback()


# --------------------------------------------------------------------------- #
# Independent trackers, restart and failure isolation
# --------------------------------------------------------------------------- #
def test_overlapping_trades_on_one_asset_have_independent_trackers(repo):
    first_sig = make_signal(repo, model="MODEL_3", fingerprint="fp-a")
    first = make_trade(repo, first_sig,
                       reason="model3_paper_forward_test_no_broker_order")
    second_sig = make_signal(repo, model="MODEL_2", fingerprint="fp-b",
                             direction="sell", entry=100.0, sl=102.0, tp=96.0,
                             entry_time=T0 + timedelta(minutes=2))
    second = make_trade(repo, second_sig,
                        reason="model2_paper_forward_test_no_broker_order",
                        direction="sell", entry=100.0, sl=102.0, tp=96.0)
    sync_paper_outcomes(repo)

    # The first trade is eligible from minute 1; the second only after minute 2.
    observe_candles(repo, "EURUSD", [candle(1, high=103.0, low=97.0),
                                     candle(2, high=104.0, low=95.0)])
    a = repo.trade_outcome_for_trade(first.id)
    b = repo.trade_outcome_for_trade(second.id)
    assert (a.mfe_price, a.mae_price) == (104.0, 95.0)
    assert (a.bars_to_mfe, a.bars_to_mae) == (2, 2)
    assert b.mfe_price is None and b.mae_price is None  # no eligible bar yet
    assert b.path_bars == 0


def test_restart_resumes_from_the_checkpoint_and_marks_gaps(repo):
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    sync_paper_outcomes(repo)
    observe_candles(repo, "EURUSD", [candle(1, high=101.0, low=99.0),
                                     candle(2, high=102.0, low=98.0)])

    # A fresh Repository (new session, as after a restart) continues from the
    # persisted checkpoint; minute 3 was missed while offline.
    reloaded = Repository(settings=repo.settings,
                          engine=repo.session.get_bind())
    try:
        row = reloaded.trade_outcome_for_trade(trade.id)
        assert row.path_bars == 2 and row.path_gap_bars == 0
        assert row.path_last_bar_utc == T0 + timedelta(minutes=2)
        observe_candles(reloaded, "EURUSD", [candle(4, high=103.0, low=99.5)])
        reloaded.session.expire_all()
        row = reloaded.trade_outcome_for_trade(trade.id)
        assert row.path_bars == 3 and row.path_gap_bars == 1
        assert row.path_status == PATH_INCOMPLETE
        assert row.path_last_bar_utc == T0 + timedelta(minutes=4)
    finally:
        reloaded.close()


def test_capture_is_off_by_default_and_noop_when_disabled(repo, monkeypatch):
    monkeypatch.delenv("TRADE_OUTCOME_CAPTURE_ENABLED", raising=False)
    reload_settings()
    assert get_settings().trade_outcome_capture_enabled is False

    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    settle_trade(repo, trade, outcome="WIN")
    capture = OutcomeCapture(repo, settings_with_capture(False))
    assert capture.sync_paper(asset="EURUSD") == 0
    assert capture.sync_broker() == 0
    assert capture.observe("EURUSD", [candle(1, high=101.0, low=99.0)]) == 0
    assert repo.trade_outcomes() == []


def test_capture_failure_is_contained_and_logged(repo, monkeypatch):
    signal = make_signal(repo)
    make_trade(repo, signal)
    repo.session.commit()  # no caller write lock while capture logs

    def explode(*args, **kwargs):
        raise RuntimeError("capture storage down")

    monkeypatch.setattr(outcomes, "sync_paper_outcomes", explode)
    capture = OutcomeCapture(repo, settings_with_capture(True))
    assert capture.sync_paper(asset="EURUSD") == 0     # swallowed, not raised
    # Failure logging is committed on its own session, so a later reader (not
    # this still-open transaction) is the one that must see it.
    with Repository(settings=repo.settings,
                    engine=repo.session.get_bind()) as reader:
        assert any("capture skipped" in row.message
                   for row in reader.recent_events())


def test_paper_settlement_survives_a_broken_capture(repo, monkeypatch):
    """Settlement must complete even when the capture hook itself fails."""
    from trading.asset_manager import Asset
    from trading.model3_paper import Model3PaperScanner

    def explode(*args, **kwargs):
        raise RuntimeError("capture down")

    monkeypatch.setattr(outcomes, "finalize_paper_trade", explode)
    signal = make_signal(repo)
    trade = make_trade(repo, signal)
    asset = Asset(name="EURUSD", broker_symbol="EURUSD", enabled=True,
                  digits=5, overrides={})
    scanner = Model3PaperScanner(asset, settings=settings_with_capture(True),
                                 repo=repo)
    assert [t.id for t, _ in scanner._paper_positions] == [trade.id]

    scanner._settle_paper_positions(candle(1, high=105.0, low=99.0))

    repo.session.expire_all()
    settled = repo.recent_trades()[0]
    assert settled.outcome == "WIN"                 # settlement was not blocked
    assert settled.exit_price == pytest.approx(104.0)
    assert repo.trade_outcomes() == []              # capture failed, harmlessly
    assert any("capture skipped" in row.message for row in repo.recent_events())


# --------------------------------------------------------------------------- #
# Phase 2 normalizer integration
# --------------------------------------------------------------------------- #
def test_paper_normalizer_prefers_a_finalized_outcome(repo):
    signal = make_signal(repo, model="MODEL_3")
    trade = make_trade(repo, signal)
    sync_paper_outcomes(repo)
    settle_trade(repo, trade, outcome="WIN", exit_price=104.0, pnl_r=2.0)
    finalize_paper_trade(repo, trade)

    row = repo.trade_outcome_for_trade(trade.id)
    row.pnl_r = 2.75          # deliberately different from the trade row
    row.session_key = "ny_pm"
    repo.session.commit()

    result = intel.paper_closed_trades(repo)
    assert len(result.records) == 1
    assert result.records[0].pnl_r == 2.75
    assert result.records[0].session_key == "ny_pm"


def test_broker_normalizer_prefers_a_finalized_outcome(repo):
    signal, trade = seed_broker_trade(repo)
    deals = [deal(1, 11, "9001", "buy", 0, 0.10, 1.1000),
             deal(2, 12, "9001", "sell", 1, 0.10, 1.1200)]
    seed_position(repo, state="CLOSED", links={"ref1": trade.id}, deals=deals)
    sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.pnl_r == pytest.approx(2.0)
    row.pnl_r = 9.5           # sentinel: proves which source was used
    repo.session.commit()

    result = intel.broker_closed_trades(repo)
    assert [record.pnl_r for record in result.records] == [9.5]


def test_legacy_reconstruction_parity_when_no_outcome_exists(repo):
    signal, trade = seed_broker_trade(repo)
    deals = [deal(1, 11, "9001", "buy", 0, 0.10, 1.1000),
             deal(2, 12, "9001", "sell", 1, 0.10, 1.1200)]
    seed_position(repo, state="CLOSED", links={"ref1": trade.id}, deals=deals)

    legacy = intel.broker_closed_trades(repo)
    assert len(legacy.records) == 1          # fallback path unchanged

    sync_broker_outcomes(repo)
    captured = intel.broker_closed_trades(repo)
    assert captured.considered == legacy.considered == 1
    assert captured.exclusions == legacy.exclusions
    assert [r.pnl_r for r in captured.records] == [r.pnl_r for r in legacy.records]
    assert captured.records[0].entry_time == legacy.records[0].entry_time
    assert captured.records[0].session_key == legacy.records[0].session_key
    assert captured.records[0].model == legacy.records[0].model


def test_paper_normalizer_parity_and_no_double_count(repo):
    signal = make_signal(repo, model="MODEL_2")
    trade = make_trade(repo, signal,
                       reason="model2_paper_forward_test_no_broker_order")
    settle_trade(repo, trade, outcome="WIN", pnl_r=2.0)
    legacy = intel.paper_closed_trades(repo)
    assert len(legacy.records) == 1

    sync_paper_outcomes(repo)   # settled trade -> CLOSED outcome
    captured = intel.paper_closed_trades(repo)
    assert captured.considered == legacy.considered == 1
    assert len(captured.records) == 1
    assert captured.records[0].pnl_r == legacy.records[0].pnl_r == 2.0
    assert captured.records[0].model == legacy.records[0].model
    assert captured.records[0].environment == "paper"


# --------------------------------------------------------------------------- #
# Backtest excursions
# --------------------------------------------------------------------------- #
def test_backtest_simulation_records_excursions_and_path():
    from backtesting.engine import simulate

    class _Signal:
        asset = "EURUSD"
        direction = "buy"
        entry = 100.0
        sl = 96.0
        tp = 104.0
        rr = 1.0
        entry_time_utc = T0

    following = [candle(1, high=101.0, low=99.0),
                 candle(2, high=102.0, low=97.0),
                 candle(3, high=104.0, low=98.5)]
    trade = simulate(_Signal(), following, 100)

    assert trade.outcome == "WIN" and trade.exit_price == 104.0
    assert trade.mfe_price == 104.0 and trade.mae_price == 97.0
    assert trade.mfe_r == pytest.approx(1.0)
    assert trade.mae_r == pytest.approx(0.75)
    assert trade.bars_to_mfe == 3 and trade.bars_to_mae == 2
    path = json.loads(trade.path_json)
    assert path == [[1.0, 1.0, 1.0], [2.0, 2.0, 3.0], [3.0, 4.0, 3.0]]


def test_backtest_short_excursions_are_mirrored():
    from backtesting.engine import simulate

    class _Signal:
        asset = "EURUSD"
        direction = "sell"
        entry = 100.0
        sl = 102.0
        tp = 96.0
        rr = 2.0
        entry_time_utc = T0

    following = [candle(1, high=101.0, low=99.0),
                 candle(2, high=101.5, low=96.0)]
    trade = simulate(_Signal(), following, 100)
    assert trade.outcome == "WIN"
    assert trade.mfe_price == 96.0 and trade.mae_price == 101.5
    assert trade.mfe_r == pytest.approx(2.0)
    assert trade.mae_r == pytest.approx(0.75)


def test_backtest_excursions_persist_through_repository_and_attribution(repo):
    from backtesting.engine import simulate

    class _Signal:
        asset = "EURUSD"
        direction = "buy"
        entry = 100.0
        sl = 98.0
        tp = 104.0
        rr = 2.0
        entry_time_utc = T0

    trade = simulate(_Signal(), [candle(1, high=103.0, low=99.0)], 100)
    backtest = repo.save_backtest(
        name="attributed", asset="EURUSD", symbol="EURUSD",
        start_utc=T0, end_utc=T0 + timedelta(minutes=60),
        params={"model": "MODEL_1"}, summary={"n_trades": 1},
        trades=[trade.as_db_dict()])
    stored = repo.backtest_trades(backtest.id)[0]
    assert stored.mfe_price == 103.0 and stored.mae_price == 99.0
    assert stored.mfe_r == pytest.approx(1.5)
    assert stored.mae_r == pytest.approx(0.5)
    assert json.loads(stored.path_json) == [[1.0, 3.0, 1.0]]
    assert backtest.model == "MODEL_1"


# --------------------------------------------------------------------------- #
# A2 schema upgrade from an A1-shaped database
# --------------------------------------------------------------------------- #
A2_COLUMNS = ("state", "trade_id", "account_key", "position_identity",
              "order_time_utc", "entry_fill_msc", "exit_fill_msc",
              "risk_points", "money_profit", "money_commission",
              "money_swap", "money_fee", "mfe_price", "mae_price", "mfe_r",
              "mae_r", "bars_to_mfe", "bars_to_mae", "path_status",
              "path_last_bar_utc", "path_bars", "path_gap_bars",
              "finalized_at_utc")


A1_TRADE_OUTCOMES_DDL = """
CREATE TABLE trade_outcomes (
    id INTEGER NOT NULL,
    environment VARCHAR(16) NOT NULL,
    fingerprint VARCHAR(64) NOT NULL,
    setup_id VARCHAR(64) NOT NULL,
    signal_id INTEGER,
    backtest_id INTEGER,
    backtest_trade_id INTEGER,
    asset VARCHAR(64) NOT NULL,
    direction VARCHAR(8) NOT NULL,
    model VARCHAR(16) NOT NULL,
    strategy_version VARCHAR(32) NOT NULL,
    session_key VARCHAR(32) NOT NULL,
    session_keys JSON NOT NULL,
    liquidity_type VARCHAR(32) NOT NULL,
    liquidity_price FLOAT,
    purge_grade VARCHAR(16) NOT NULL,
    purge_candle_time_ny DATETIME,
    purge_candle_open FLOAT,
    purge_candle_high FLOAT,
    purge_candle_low FLOAT,
    cisd_tf VARCHAR(8) NOT NULL,
    cisd_confirm_time_ny DATETIME,
    fvg_direction VARCHAR(16) NOT NULL,
    fvg_lower FLOAT,
    fvg_upper FLOAT,
    fvg_formation_time_ny DATETIME,
    model_meta TEXT DEFAULT '{}' NOT NULL,
    entry FLOAT NOT NULL,
    sl FLOAT NOT NULL,
    tp FLOAT NOT NULL,
    rr FLOAT DEFAULT '0' NOT NULL,
    entry_time_utc DATETIME NOT NULL,
    exit_price FLOAT,
    exit_time_utc DATETIME,
    outcome VARCHAR(16) NOT NULL,
    pnl_r FLOAT DEFAULT '0' NOT NULL,
    bars_held INTEGER DEFAULT '0' NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(signal_id) REFERENCES signals (id),
    FOREIGN KEY(backtest_id) REFERENCES backtests (id),
    FOREIGN KEY(backtest_trade_id) REFERENCES backtest_trades (id)
)
"""


def test_a2_upgrade_of_an_a1_database_is_additive_idempotent_and_matches_fresh(
        tmp_path):
    import shutil

    source = tmp_path / "a1.db"
    engine = create_engine(f"sqlite:///{source}", future=True)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE trade_outcomes"))
        conn.execute(text(A1_TRADE_OUTCOMES_DDL))
        conn.execute(text(
            "INSERT INTO trade_outcomes (id, environment, fingerprint, setup_id,"
            " asset, direction, model, strategy_version, session_key,"
            " session_keys, liquidity_type, purge_grade, cisd_tf, fvg_direction,"
            " model_meta, entry, sl, tp, rr, entry_time_utc, outcome, pnl_r,"
            " bars_held, created_at) VALUES (7, 'paper', 'fp', 'setup',"
            " 'EURUSD', 'buy', 'MODEL_2', '2.1', 'ny_am', '[]', 'SSL', 'HIGH',"
            " 'M5', 'bullish', '{}', 1.1, 1.09, 1.13, 2.0,"
            " '2026-01-05 14:00:00', 'OPEN', 0, 0, '2026-01-05 14:00:00')"))
    engine.dispose()

    upgraded_path = tmp_path / "upgraded.db"
    shutil.copyfile(source, upgraded_path)
    upgraded = create_engine(f"sqlite:///{upgraded_path}", future=True)
    fresh = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}", future=True)
    try:
        ensure_schema(upgraded)
        ensure_schema(upgraded)
        ensure_schema(fresh)

        columns = {c["name"] for c in inspect(upgraded).get_columns("trade_outcomes")}
        assert set(A2_COLUMNS) <= columns
        with upgraded.connect() as conn:
            row = dict(conn.execute(text(
                "SELECT * FROM trade_outcomes WHERE id = 7")).one()._mapping)
        assert row["fingerprint"] == "fp" and row["model"] == "MODEL_2"
        assert row["state"] == "" and row["path_bars"] == 0  # A1 row: no lifecycle
        assert row["trade_id"] is None and row["mfe_price"] is None

        def shape(eng):
            inspector = inspect(eng)
            cols = {c["name"]: (str(c["type"]), bool(c["nullable"]),
                                c["default"], bool(c["primary_key"]))
                    for c in inspector.get_columns("trade_outcomes")}
            indexes = sorted((i["name"], tuple(i["column_names"]), bool(i["unique"]))
                             for i in inspector.get_indexes("trade_outcomes"))
            return cols, indexes

        assert shape(upgraded) == shape(fresh)
    finally:
        upgraded.dispose()
        fresh.dispose()
