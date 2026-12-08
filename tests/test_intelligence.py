"""Task 2 (Phase 2): repository read layer / normalization into ClosedTrade.

Synthetic temporary-SQLite fixtures only - never the stale local database.
Covers each environment independently, stored-attribution preservation,
broker reconstruction gates, duplicates, legacy backtests, exclusion
accounting and determinism.
"""
from datetime import datetime, timedelta

import pytest

from database import models as m
from trading import intelligence as intel
from trading.performance import compute_metrics

JAN5_14Z = datetime(2026, 1, 5, 14, 0)   # 09:00 EST -> would derive ny_am
EXIT = datetime(2026, 1, 5, 15, 30)


# --------------------------------------------------------------------------- #
# Builders
# --------------------------------------------------------------------------- #
def make_signal(repo, *, model="MODEL_3", asset="EURUSD", session="ny_am",
                fingerprint="fp", entry_time=JAN5_14Z, direction="buy",
                entry=1.1, sl=1.09, tp=1.13):
    sig = m.Signal(fingerprint=fingerprint, asset=asset, direction=direction,
                   entry=entry, sl=sl, tp=tp, entry_time_utc=entry_time,
                   entry_time_ny=entry_time, session_keys=[session] if session else [],
                   session_primary=session, model=model, status="APPROVED")
    repo.session.add(sig)
    repo.session.flush()
    return sig


def make_paper_trade(repo, signal, *, outcome, pnl_r=0.0, exit_time=EXIT,
                     reason="model3_paper_forward_test_no_broker_order",
                     fingerprint=None, asset="EURUSD", direction="buy"):
    trade = m.Trade(signal_id=signal.id if signal else None,
                    fingerprint=fingerprint or (signal.fingerprint if signal else "fp-x"),
                    asset=asset, symbol=asset, direction=direction, entry=1.1,
                    sl=1.09, tp=1.13, lots=0.0, status="SKIPPED", reason=reason,
                    requested_at_utc=JAN5_14Z, outcome=outcome,
                    exit_price=1.13 if outcome == "WIN" else None,
                    exit_time_utc=exit_time, pnl_r=pnl_r, bars_held=30)
    repo.session.add(trade)
    repo.session.flush()
    return trade


def deal(ticket, order, position, direction, entry, volume, price, symbol="EURUSD"):
    return {"ticket": str(ticket), "order": str(order), "position": str(position),
            "symbol": symbol, "direction": direction, "entry": entry,
            "volume": volume, "price": price, "broker_time_msc": 1767620000000}


def seed_broker(repo, *, model="MODEL_1", session="asian_range", asset="EURUSD",
                direction="buy", entry=1.1, sl=1.09, in_deals=None, closing=None,
                state="CLOSED", issues=(), links="auto", position="9001",
                ref="ref1", account="acct", submission=True, symbol=None,
                last_open_volume="auto", fingerprint="bfp"):
    """Seed signal+trade+position observation (+submission observation)."""
    symbol = symbol or asset
    sig = make_signal(repo, model=model, asset=asset, session=session,
                      direction=direction, entry=entry, sl=sl, tp=entry,
                      fingerprint=fingerprint)
    trade = m.Trade(signal_id=sig.id, fingerprint=fingerprint, asset=asset,
                    symbol=symbol, direction=direction, entry=entry, sl=sl,
                    tp=entry, lots=0.1, status="SENT", reason="",
                    requested_at_utc=JAN5_14Z, outcome="", pnl_r=0.0)
    repo.session.add(trade)
    repo.session.flush()

    if links == "auto":
        links = {ref: trade.id}
    details = {"state": state, "issues": list(issues), "links": links}
    if closing is not None:
        details["closing_deal"] = closing
    if last_open_volume == "auto" and in_deals:
        total_vol = round(sum(d["volume"] for d in in_deals), 10)
        details["last_open"] = {"identifier": position, "ticket": "501",
                                "symbol": symbol, "direction": direction,
                                "volume": total_vol, "price_open": in_deals[0]["price"],
                                "broker_update_msc": 1767620000000}
    elif last_open_volume is not None:
        details["last_open"] = {"identifier": position, "ticket": "501",
                                "symbol": symbol, "direction": direction,
                                "volume": last_open_volume, "price_open": entry,
                                "broker_update_msc": 1767620000000}
    repo.session.add(m.BrokerObservation(
        account_key=account, kind="position", record_key=position,
        checked_at_utc=EXIT, details=details))
    if submission:
        repo.session.add(m.BrokerObservation(
            account_key=account, kind="submission", record_key=ref,
            checked_at_utc=EXIT,
            details={"state": "FILLED", "deals": in_deals or [], "issues": []}))
    repo.session.commit()
    return trade


def make_backtest(repo, *, model="MODEL_2", asset="EURUSD", trades=()):
    params = {} if model is None else {"model": model}
    bt = m.Backtest(name="synthetic", asset=asset, symbol=asset,
                    start_utc=JAN5_14Z, end_utc=EXIT, params_json=params,
                    summary_json={})
    repo.session.add(bt)
    repo.session.flush()
    for spec in trades:
        repo.session.add(m.BacktestTrade(
            backtest_id=bt.id, asset=asset,
            direction=spec.get("direction", "buy"), entry=1.1, sl=1.09, tp=1.13,
            exit_price=spec.get("exit_price", 1.13),
            entry_time_utc=spec.get("entry_time_utc", JAN5_14Z),
            exit_time_utc=spec.get("exit_time_utc", EXIT),
            outcome=spec["outcome"], pnl=spec["pnl"], rr=2.0, bars_held=10))
    repo.session.commit()
    return bt


def assert_invariant(result):
    assert result.considered == len(result.records) + result.excluded_total


# --------------------------------------------------------------------------- #
# Paper
# --------------------------------------------------------------------------- #

def test_paper_reasons_mirror_executors():
    from trading.model2_paper import Model2PaperExecutor
    from trading.model3_paper import Model3PaperExecutor
    assert Model2PaperExecutor.REASON in intel.PAPER_REASONS
    assert Model3PaperExecutor.REASON in intel.PAPER_REASONS


def test_paper_settled_record_preserves_stored_attribution(risk_store):
    # Stored session_primary is "ny_pm" while the entry time would derive
    # ny_am under today's rules: the stored value must win, never re-derived.
    sig = make_signal(risk_store, model="MODEL_3", session="ny_pm")
    make_paper_trade(risk_store, sig, outcome="WIN", pnl_r=2.5)
    risk_store.session.commit()

    result = intel.paper_closed_trades(risk_store)
    assert_invariant(result)
    assert result.environment == intel.ENV_PAPER
    assert result.considered == 1 and len(result.records) == 1
    rec = result.records[0]
    assert rec.pnl_r == 2.5
    assert rec.model == "MODEL_3" and rec.environment == "paper"
    assert rec.session_key == "ny_pm"
    assert rec.entry_time == JAN5_14Z and rec.exit_time == EXIT
    assert rec.asset == "EURUSD" and rec.direction == "buy"


def test_paper_open_and_unsettled_model2_excluded(risk_store):
    sig3 = make_signal(risk_store, model="MODEL_3", fingerprint="fp3")
    sig2 = make_signal(risk_store, model="MODEL_2", fingerprint="fp2")
    make_paper_trade(risk_store, sig3, outcome="OPEN", pnl_r=0.0)
    make_paper_trade(risk_store, sig2, outcome="", pnl_r=0.0,
                     reason="model2_paper_forward_test_no_broker_order")
    risk_store.session.commit()

    result = intel.paper_closed_trades(risk_store)
    assert_invariant(result)
    assert result.records == ()
    assert result.reason_counts == {"paper_still_open": 1, "paper_not_settled": 1}


def test_paper_settled_without_exit_time_is_incomplete(risk_store):
    sig = make_signal(risk_store)
    make_paper_trade(risk_store, sig, outcome="WIN", pnl_r=2.0, exit_time=None)
    risk_store.session.commit()
    result = intel.paper_closed_trades(risk_store)
    assert result.records == ()
    assert result.reason_counts == {"paper_outcome_incomplete": 1}


def test_paper_missing_signal_excluded(risk_store):
    make_paper_trade(risk_store, None, outcome="WIN", pnl_r=1.0)
    risk_store.session.commit()
    result = intel.paper_closed_trades(risk_store)
    assert result.records == ()
    assert result.reason_counts == {"paper_missing_signal": 1}


def test_paper_duplicate_fingerprint_keeps_earliest(risk_store):
    sig = make_signal(risk_store)
    make_paper_trade(risk_store, sig, outcome="WIN", pnl_r=2.0)
    make_paper_trade(risk_store, sig, outcome="WIN", pnl_r=3.0)
    risk_store.session.commit()

    result = intel.paper_closed_trades(risk_store)
    assert_invariant(result)
    assert len(result.records) == 1
    assert result.records[0].pnl_r == 2.0  # earliest trade id wins
    assert result.reason_counts == {"duplicate_paper_record": 1}


def test_paper_model_filter_scopes_and_validates(risk_store):
    sig2 = make_signal(risk_store, model="MODEL_2", fingerprint="m2fp")
    sig3 = make_signal(risk_store, model="MODEL_3", fingerprint="m3fp")
    make_paper_trade(risk_store, sig2, outcome="LOSS", pnl_r=-1.0,
                     reason="model2_paper_forward_test_no_broker_order")
    make_paper_trade(risk_store, sig3, outcome="WIN", pnl_r=2.0)
    risk_store.session.commit()

    only2 = intel.paper_closed_trades(risk_store, model="MODEL_2")
    assert [r.model for r in only2.records] == ["MODEL_2"]
    assert only2.considered == 1  # MODEL_3 row out of scope, not an exclusion
    with pytest.raises(ValueError):
        intel.paper_closed_trades(risk_store, model="MODEL_9")


# --------------------------------------------------------------------------- #
# Broker
# --------------------------------------------------------------------------- #

def test_broker_happy_path_buy_reconstructs_r(risk_store):
    in_deal = deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)
    closing = deal(301, 401, 9001, "sell", 1, 0.10, 1.1210)
    seed_broker(risk_store, in_deals=[in_deal], closing=closing)

    result = intel.broker_closed_trades(risk_store)
    assert_invariant(result)
    assert result.environment == intel.ENV_BROKER
    assert len(result.records) == 1
    rec = result.records[0]
    # risk = |1.1000 - 1.0900| = 0.01; R = (1.1210 - 1.1010) / 0.01 = 2.0
    assert rec.pnl_r == pytest.approx(2.0)
    assert rec.model == "MODEL_1"
    assert rec.session_key == "asian_range"  # stored, would derive ny_am
    assert rec.entry_time == JAN5_14Z
    assert rec.exit_time is None             # broker clock never converted


def test_broker_multiple_entry_fills_use_vwap(risk_store):
    fills = [deal(201, 101, 9001, "buy", 0, 0.06, 1.1000),
             deal(202, 101, 9001, "buy", 0, 0.04, 1.1025)]
    closing = deal(301, 401, 9001, "sell", 1, 0.10, 1.1210)
    seed_broker(risk_store, in_deals=fills, closing=closing)
    rec = intel.broker_closed_trades(risk_store).records[0]
    # VWAP = (0.06*1.1000 + 0.04*1.1025)/0.10 = 1.1010 -> R = 2.0
    assert rec.pnl_r == pytest.approx(2.0)


def test_broker_sell_direction_sign(risk_store):
    sig_trade = seed_broker(
        risk_store, model="MODEL_3", asset="XAUUSD", direction="sell",
        entry=2400.0, sl=2410.0,
        in_deals=[deal(201, 101, 9001, "sell", 0, 0.10, 2399.0, symbol="XAUUSD")],
        closing=deal(301, 401, 9001, "buy", 1, 0.10, 2389.0, symbol="XAUUSD"))
    rec = intel.broker_closed_trades(risk_store).records[0]
    assert rec.pnl_r == pytest.approx(1.0)  # -(2389-2399)/10
    assert rec.direction == "sell" and rec.asset == "XAUUSD"


def test_broker_partial_close_evidence_excluded(risk_store):
    # Only 0.04 of the 0.10 position is in the persisted closing deal: an
    # earlier partial close is not persisted, so volumes disagree -> exclude.
    seed_broker(risk_store,
                in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "sell", 1, 0.04, 1.1210),
                last_open_volume=0.10)
    result = intel.broker_closed_trades(risk_store)
    assert result.records == ()
    assert result.reason_counts == {"partial_close_evidence_incomplete": 1}


@pytest.mark.parametrize("state", ["OPEN", "MISSING_UNVERIFIED"])
def test_broker_not_closed_excluded(risk_store, state):
    seed_broker(risk_store, state=state,
                in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
                closing=None)
    result = intel.broker_closed_trades(risk_store)
    assert result.records == ()
    assert result.reason_counts == {"position_not_closed": 1}


def test_broker_position_with_issues_excluded(risk_store):
    seed_broker(risk_store, issues=["fill_history_incomplete"],
                in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "sell", 1, 0.10, 1.1210))
    result = intel.broker_closed_trades(risk_store)
    assert result.reason_counts == {"position_has_issues": 1}


def test_broker_unlinked_and_multi_linked_excluded(risk_store):
    in_deal = deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)
    closing = deal(301, 401, 9001, "sell", 1, 0.10, 1.1210)
    t1 = seed_broker(risk_store, in_deals=[in_deal], closing=closing, links={})
    seed_broker(risk_store, in_deals=[in_deal], closing=closing,
                links={"ref1": t1.id, "refX": 424242}, position="9002",
                ref="ref2", fingerprint="bfp2")
    result = intel.broker_closed_trades(risk_store)
    assert result.records == ()
    assert result.reason_counts == {"position_not_linked": 1,
                                     "position_multiple_links": 1}


def test_broker_missing_trade_and_missing_signal(risk_store):
    in_deal = deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)
    closing = deal(301, 401, 9001, "sell", 1, 0.10, 1.1210)
    seed_broker(risk_store, in_deals=[in_deal], closing=closing,
                links={"ref1": 999999})  # trade id does not exist
    trade = seed_broker(risk_store, in_deals=[in_deal], closing=closing,
                        position="9002", ref="ref2", fingerprint="bfp2")
    trade.signal_id = None  # orphan the second trade's signal link
    risk_store.session.commit()

    result = intel.broker_closed_trades(risk_store)
    assert result.records == ()
    assert result.reason_counts == {"linked_trade_missing": 1,
                                     "linked_signal_missing": 1}


def test_broker_netting_deal_excluded(risk_store):
    seed_broker(risk_store,
                in_deals=[deal(201, 101, 9001, "buy", 2, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "sell", 1, 0.10, 1.1210))
    result = intel.broker_closed_trades(risk_store)
    assert result.reason_counts == {"netting_deal_evidence": 1}


def test_broker_opening_evidence_missing(risk_store):
    seed_broker(risk_store, submission=False,
                in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "sell", 1, 0.10, 1.1210))
    result = intel.broker_closed_trades(risk_store)
    assert result.reason_counts == {"opening_deals_missing": 1}


def test_broker_direction_mismatch_excluded(risk_store):
    seed_broker(risk_store,
                in_deals=[deal(201, 101, 9001, "sell", 0, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "buy", 1, 0.10, 1.1210))
    result = intel.broker_closed_trades(risk_store)
    assert result.reason_counts == {"deal_evidence_inconsistent": 1}


def test_broker_invalid_risk_geometry_excluded(risk_store):
    seed_broker(risk_store, entry=1.1, sl=1.1,  # zero risk distance
                in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "sell", 1, 0.10, 1.1210))
    result = intel.broker_closed_trades(risk_store)
    assert result.reason_counts == {"invalid_risk_geometry": 1}


def test_broker_duplicate_trade_claim_excluded(risk_store):
    trade = seed_broker(
        risk_store,
        in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
        closing=deal(301, 401, 9001, "sell", 1, 0.10, 1.1210))
    # A second, independently consistent position claiming the same trade.
    risk_store.session.add(m.BrokerObservation(
        account_key="acct", kind="position", record_key="9002",
        checked_at_utc=EXIT,
        details={"state": "CLOSED", "issues": [], "links": {"ref2": trade.id},
                 "closing_deal": deal(302, 402, 9002, "sell", 1, 0.10, 1.1210),
                 "last_open": {"identifier": "9002", "symbol": "EURUSD",
                               "direction": "buy", "volume": 0.10}}))
    risk_store.session.add(m.BrokerObservation(
        account_key="acct", kind="submission", record_key="ref2",
        checked_at_utc=EXIT,
        details={"state": "FILLED", "issues": [],
                 "deals": [deal(202, 102, 9002, "buy", 0, 0.10, 1.1010)]}))
    risk_store.session.commit()

    result = intel.broker_closed_trades(risk_store)
    assert_invariant(result)
    assert result.records == ()
    assert result.reason_counts == {"duplicate_broker_record": 2}


# --------------------------------------------------------------------------- #
# Backtest
# --------------------------------------------------------------------------- #

def test_backtest_records_open_excluded_and_session_derived(risk_store):
    make_backtest(risk_store, model="MODEL_2", trades=[
        {"outcome": "WIN", "pnl": 2.0},
        {"outcome": "LOSS", "pnl": -1.0},
        {"outcome": "OPEN", "pnl": 0.0, "exit_time_utc": None},
    ])
    result = intel.backtest_closed_trades(risk_store, model="MODEL_2")
    assert_invariant(result)
    assert [r.pnl_r for r in result.records] == [2.0, -1.0]
    assert all(r.model == "MODEL_2" and r.environment == "backtest"
               for r in result.records)
    # 14:00Z in January is 09:00 EST -> ny_am (engine-identical derivation).
    assert all(r.session_key == "ny_am" for r in result.records)
    assert result.reason_counts == {"backtest_still_open": 1}


def test_backtest_legacy_unattributed(risk_store):
    make_backtest(risk_store, model=None, trades=[{"outcome": "WIN", "pnl": 1.5}])

    everything = intel.backtest_closed_trades(risk_store)
    assert len(everything.records) == 1
    assert everything.records[0].model == ""  # unattributed, never guessed

    per_model = intel.backtest_closed_trades(risk_store, model="MODEL_1")
    assert per_model.records == ()
    assert per_model.reason_counts == {"backtest_legacy_model_unattributed": 1}
    assert_invariant(per_model)


def test_backtest_inconsistent_and_incomplete_excluded(risk_store):
    make_backtest(risk_store, model="MODEL_1", trades=[
        {"outcome": "WIN", "pnl": -1.0},                            # sign clash
        {"outcome": "LOSS", "pnl": -1.0, "exit_time_utc": None},    # no exit
    ])
    result = intel.backtest_closed_trades(risk_store)
    assert result.records == ()
    assert result.reason_counts == {"backtest_outcome_inconsistent": 1,
                                     "backtest_outcome_incomplete": 1}


def test_backtest_session_derivation_edges(risk_store):
    make_backtest(risk_store, model="MODEL_1", trades=[
        {"outcome": "WIN", "pnl": 1.0,
         "entry_time_utc": datetime(2026, 1, 5, 3, 0)},    # 22:00 EST prev day
        {"outcome": "WIN", "pnl": 1.0,
         "entry_time_utc": datetime(2026, 1, 5, 5, 30)},   # 00:30 EST: no window
    ])
    result = intel.backtest_closed_trades(risk_store)
    assert [r.session_key for r in result.records] == ["asian_range", "outside"]


def test_backtest_unknown_model_rejected(risk_store):
    with pytest.raises(ValueError):
        intel.backtest_closed_trades(risk_store, model="MODEL_9")


# --------------------------------------------------------------------------- #
# Cross-cutting: determinism, invariants, metrics integration
# --------------------------------------------------------------------------- #

def test_all_sources_deterministic_and_accounted(risk_store):
    sig = make_signal(risk_store, model="MODEL_3")
    make_paper_trade(risk_store, sig, outcome="WIN", pnl_r=2.0)
    seed_broker(risk_store,
                in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "sell", 1, 0.10, 1.1210))
    make_backtest(risk_store, trades=[{"outcome": "WIN", "pnl": 1.0}])
    risk_store.session.commit()

    for fn in (intel.paper_closed_trades, intel.broker_closed_trades,
               intel.backtest_closed_trades):
        first, second = fn(risk_store), fn(risk_store)
        assert first == second
        assert_invariant(first)

    paper = intel.paper_closed_trades(risk_store)
    assert paper.environment == "paper"
    assert paper.records[0].environment == "paper"


def test_metrics_integration_smoke(risk_store):
    sig = make_signal(risk_store, model="MODEL_3")
    make_paper_trade(risk_store, sig, outcome="WIN", pnl_r=2.0, fingerprint="a")
    sig2 = make_signal(risk_store, model="MODEL_3", fingerprint="b")
    make_paper_trade(risk_store, sig2, outcome="LOSS", pnl_r=-1.0, fingerprint="b")
    risk_store.session.commit()

    metrics = compute_metrics(intel.paper_closed_trades(risk_store).records)
    assert metrics.n_trades == 2
    assert metrics.win_rate == 0.5
    assert metrics.profit_factor == 2.0
    assert metrics.total_r == 1.0
