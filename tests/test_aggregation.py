"""Task 5 (Phase 2): performance aggregation service.

Synthetic temp-SQLite fixtures (Task 2 seeders). Covers environment
separation, model/asset/session grouping with stored attribution, legacy
backtests, broker money completeness (gross vs net, partial coverage,
partial closes), date filtering, diagnostics and determinism.
"""
from datetime import datetime

import pytest

from database import models as m
from trading import aggregation as agg
from trading import intelligence as intel
from trading.performance import compute_metrics
from test_intelligence import (
    JAN5_14Z, deal, make_backtest, make_paper_trade, make_signal, seed_broker,
)

EXIT = datetime(2026, 1, 5, 15, 30)


def mdeal(ticket, *, position="9001", direction, entry, volume, price,
          profit=None, commission=None, swap=None, fee=None, symbol="EURUSD",
          order="101"):
    """Deal dict for persisted-evidence tests; absent money key when None."""
    record = {"ticket": str(ticket), "order": order, "position": position,
              "symbol": symbol, "direction": direction, "entry": entry,
              "volume": volume, "price": price, "broker_time_msc": 1767620000000}
    for key, value in (("profit", profit), ("commission", commission),
                       ("swap", swap), ("fee", fee)):
        if value is not None:
            record[key] = value
    return record


def attach_deals(repo, deals, position="9001", account="acct"):
    row = repo.session.get(m.BrokerObservation, (account, "position", position))
    details = dict(row.details)
    details["deals"] = deals
    row.details = details
    repo.session.commit()


def settled_paper(repo, *, model="MODEL_3", session="ny_am", asset="EURUSD",
                  outcome="WIN", pnl_r=2.0, fingerprint=None, entry_time=JAN5_14Z,
                  direction="buy"):
    sig = make_signal(repo, model=model, asset=asset, session=session,
                      fingerprint=fingerprint or f"fp-{model}-{asset}-{outcome}-{pnl_r}",
                      entry_time=entry_time, direction=direction)
    trade = make_paper_trade(repo, sig, outcome=outcome, pnl_r=pnl_r,
                             asset=asset, direction=direction)
    repo.session.commit()
    return trade


def group_index(groups):
    return {(g.environment, g.model, g.asset, g.session_key): g for g in groups}


# --------------------------------------------------------------------------- #
# A/C: model groups per environment, never merged
# --------------------------------------------------------------------------- #

def test_model_groups_keep_environments_separate(risk_store):
    settled_paper(risk_store, outcome="WIN", pnl_r=2.0, fingerprint="p1")
    settled_paper(risk_store, outcome="LOSS", pnl_r=-1.0, fingerprint="p2")
    seed_broker(risk_store, model="MODEL_3",
                in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "sell", 1, 0.10, 1.1210))
    make_backtest(risk_store, model="MODEL_3", trades=[
        {"outcome": "WIN", "pnl": 2.5}, {"outcome": "LOSS", "pnl": -1.0}])

    report = agg.build_report(risk_store)
    groups = group_index(report.model_groups)
    assert set(groups) == {("paper", "MODEL_3", None, None),
                           ("broker", "MODEL_3", None, None),
                           ("backtest", "MODEL_3", None, None)}
    assert groups[("paper", "MODEL_3", None, None)].metrics.n_trades == 2
    assert groups[("paper", "MODEL_3", None, None)].metrics.win_rate == 0.5
    assert groups[("paper", "MODEL_3", None, None)].metrics.total_r == 1.0
    assert groups[("broker", "MODEL_3", None, None)].metrics.n_trades == 1
    assert groups[("broker", "MODEL_3", None, None)].metrics.total_r == pytest.approx(2.0, abs=1e-4)
    assert groups[("backtest", "MODEL_3", None, None)].metrics.total_r == 1.5
    # Diagnostics carry every environment's Task 2 accounting.
    assert report.diagnostics.considered_by_environment == {
        "paper": 2, "broker": 1, "backtest": 2}


def test_group_metrics_match_pure_engine(risk_store):
    settled_paper(risk_store, outcome="WIN", pnl_r=2.0, fingerprint="g1")
    settled_paper(risk_store, outcome="LOSS", pnl_r=-1.0, fingerprint="g2")
    settled_paper(risk_store, outcome="WIN", pnl_r=1.0, fingerprint="g3")
    report = agg.build_report(risk_store)
    group = report.model_groups[0]
    expected = compute_metrics(intel.paper_closed_trades(risk_store).records)
    assert group.metrics == expected
    assert group.metrics.profit_factor == 3.0
    assert group.metrics.sample_label == "Insufficient data"


# --------------------------------------------------------------------------- #
# B/C: asset and session groups, stored attribution, missing attribution
# --------------------------------------------------------------------------- #

def test_asset_groups_split_and_missing_asset_counted(risk_store):
    settled_paper(risk_store, model="MODEL_2", asset="EURUSD", pnl_r=2.0, fingerprint="a1")
    settled_paper(risk_store, model="MODEL_2", asset="GBPUSD", outcome="LOSS",
                  pnl_r=-1.0, fingerprint="a2")
    settled_paper(risk_store, model="MODEL_2", asset="", pnl_r=1.0, fingerprint="a3")

    report = agg.build_report(risk_store)
    assets = group_index(report.asset_groups)
    assert assets[("paper", "MODEL_2", "EURUSD", None)].metrics.total_r == 2.0
    assert assets[("paper", "MODEL_2", "GBPUSD", None)].metrics.total_r == -1.0
    assert ("paper", "MODEL_2", "", None) not in assets
    # The asset-less record still counts at model level, and is diagnosed.
    assert report.model_groups[0].metrics.n_trades == 3
    assert report.diagnostics.missing_asset_attribution == 1


def test_session_groups_use_stored_attribution(risk_store):
    # Stored "ny_pm" while the entry time would derive ny_am: stored wins.
    settled_paper(risk_store, session="ny_pm", fingerprint="s1")
    settled_paper(risk_store, session="london_open", fingerprint="s2")
    settled_paper(risk_store, session="", fingerprint="s3")

    report = agg.build_report(risk_store)
    sessions = group_index(report.session_groups)
    assert ("paper", "MODEL_3", None, "ny_pm") in sessions
    assert ("paper", "MODEL_3", None, "london_open") in sessions
    assert ("paper", "MODEL_3", None, "") not in sessions
    assert report.diagnostics.missing_session_attribution == 1
    assert report.model_groups[0].metrics.n_trades == 3


def test_backtest_sessions_follow_engine_derivation(risk_store):
    make_backtest(risk_store, model="MODEL_1", trades=[
        {"outcome": "WIN", "pnl": 1.0,
         "entry_time_utc": datetime(2026, 1, 5, 3, 0)},  # 22:00 EST -> asian
    ])
    report = agg.build_report(risk_store)
    assert ("backtest", "MODEL_1", None, "asian_range") in group_index(report.session_groups)


# --------------------------------------------------------------------------- #
# F: legacy backtests
# --------------------------------------------------------------------------- #

def test_legacy_backtest_visible_but_unattributed(risk_store):
    make_backtest(risk_store, model=None, trades=[{"outcome": "WIN", "pnl": 1.5}])
    make_backtest(risk_store, model="MODEL_1", trades=[{"outcome": "WIN", "pnl": 1.0}])

    report = agg.build_report(risk_store)
    models = {g.model for g in report.model_groups}
    assert models == {"", "MODEL_1"}  # legacy never folded into MODEL_1
    legacy = [g for g in report.model_groups if g.model == ""][0]
    assert legacy.environment == "backtest" and legacy.metrics.n_trades == 1
    assert report.diagnostics.legacy_backtest_records == 1
    assert report.diagnostics.missing_model_attribution == 0


# --------------------------------------------------------------------------- #
# E: broker money
# --------------------------------------------------------------------------- #

def _seed_money_position(repo, *, position="9001", ref="ref1", fingerprint="mfp",
                         in_money=(0.0, -0.7, 0.0, 0.0),
                         out_money=(50.25, -0.7, -1.25, -0.05)):
    in_deal = mdeal(201, position=position, direction="buy", entry=0,
                    volume=0.10, price=1.1010,
                    profit=in_money[0], commission=in_money[1],
                    swap=in_money[2], fee=in_money[3])
    out_deal = mdeal(301, position=position, direction="sell", entry=1,
                     volume=0.10, price=1.1210, order="401",
                     profit=out_money[0], commission=out_money[1],
                     swap=out_money[2], fee=out_money[3])
    seed_broker(repo, in_deals=[in_deal], closing=out_deal, position=position,
                ref=ref, fingerprint=fingerprint)
    attach_deals(repo, [in_deal, out_deal], position=position)
    return in_deal, out_deal


def test_broker_money_complete_gross_vs_net(risk_store):
    _seed_money_position(risk_store)
    report = agg.build_report(risk_store)
    group = group_index(report.model_groups)[("broker", "MODEL_1", None, None)]
    money = group.money
    assert money is not None
    assert money.n_positions == 1 and money.n_positions_total == 1
    assert money.gross_profit == 50.25          # 0.0 (in) + 50.25 (out)
    assert money.commission == -1.4             # both deals charged
    assert money.swap == -1.25
    assert money.fee == -0.05
    assert money.net == 47.55                   # gross after all costs
    assert money.unavailable_reason is None
    assert report.diagnostics.broker_money_complete == 1
    assert report.diagnostics.broker_money_incomplete == 0


def test_broker_money_partial_coverage_disclosed(risk_store):
    _seed_money_position(risk_store)
    # Second position: closing deal lacks the fee field -> money unavailable
    # for that position (never zero-filled, never partially summed).
    in2 = mdeal(202, position="9002", direction="buy", entry=0, volume=0.10,
                price=1.1010, profit=0.0, commission=-0.7, swap=0.0, fee=0.0)
    out2 = mdeal(302, position="9002", direction="sell", entry=1, volume=0.10,
                 price=1.1110, order="402", profit=10.0, commission=-0.7,
                 swap=0.0)  # fee absent
    seed_broker(risk_store, in_deals=[in2], closing=out2, position="9002",
                ref="ref2", fingerprint="mfp2")
    attach_deals(risk_store, [in2, out2], position="9002")

    report = agg.build_report(risk_store)
    group = group_index(report.model_groups)[("broker", "MODEL_1", None, None)]
    assert group.metrics.n_trades == 2  # both positions count in R metrics
    money = group.money
    assert money.n_positions == 1 and money.n_positions_total == 2
    assert money.gross_profit == 50.25  # only the complete position
    assert money.unavailable_reason is not None
    assert "1 of 2" in money.unavailable_reason
    assert report.diagnostics.broker_money_complete == 1
    assert report.diagnostics.broker_money_incomplete == 1


def test_broker_money_absent_reports_none_with_reason(risk_store):
    seed_broker(risk_store,
                in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "sell", 1, 0.10, 1.1210))
    report = agg.build_report(risk_store)
    group = group_index(report.model_groups)[("broker", "MODEL_1", None, None)]
    assert group.metrics.n_trades == 1  # R metrics unaffected
    money = group.money
    assert money.n_positions == 0
    assert money.gross_profit is None and money.net is None
    assert money.unavailable_reason


def test_money_never_reported_for_paper_or_backtest(risk_store):
    settled_paper(risk_store, fingerprint="nomoney1")
    make_backtest(risk_store, model="MODEL_3", trades=[{"outcome": "WIN", "pnl": 2.0}])
    report = agg.build_report(risk_store)
    for group in report.model_groups:
        assert group.money is None


def test_partial_close_with_complete_deals_reconstructs_r_and_money(risk_store):
    in_deal = mdeal(201, direction="buy", entry=0, volume=1.0, price=1.1010,
                    profit=0.0, commission=-1.0, swap=0.0, fee=0.0)
    out1 = mdeal(301, direction="sell", entry=1, volume=0.4, price=1.1110,
                 order="401", profit=4.0, commission=-0.4, swap=0.0, fee=0.0)
    out2 = mdeal(302, direction="sell", entry=1, volume=0.6, price=1.1210,
                 order="402", profit=12.0, commission=-0.6, swap=0.0, fee=0.0)
    seed_broker(risk_store, in_deals=[in_deal], closing=out2)
    attach_deals(risk_store, [in_deal, out1, out2])

    report = agg.build_report(risk_store)
    group = group_index(report.model_groups)[("broker", "MODEL_1", None, None)]
    # Exit VWAP = (0.4*1.1110 + 0.6*1.1210)/1.0 = 1.1170; R = 0.016/0.01 = 1.6
    assert group.metrics.n_trades == 1
    assert group.metrics.total_r == pytest.approx(1.6, abs=1e-4)
    money = group.money
    assert money.gross_profit == 16.0       # 0 + 4 + 12 across ALL deals
    assert money.commission == -2.0
    assert money.net == 14.0


# --------------------------------------------------------------------------- #
# Date filter, diagnostics passthrough, determinism, empty DB
# --------------------------------------------------------------------------- #

def test_date_filter_half_open_on_entry_time(risk_store):
    settled_paper(risk_store, fingerprint="d-before",
                  entry_time=datetime(2026, 1, 1, 14, 0))
    settled_paper(risk_store, fingerprint="d-inside",
                  entry_time=datetime(2026, 1, 5, 14, 0))
    settled_paper(risk_store, fingerprint="d-at-end",
                  entry_time=datetime(2026, 1, 10, 0, 0))

    report = agg.build_report(risk_store, date_from=datetime(2026, 1, 5),
                              date_to=datetime(2026, 1, 10))
    assert report.model_groups[0].metrics.n_trades == 1
    assert report.diagnostics.date_filtered_out == 2
    assert report.diagnostics.records_by_environment["paper"] == 3  # unfiltered
    with pytest.raises(ValueError):
        agg.build_report(risk_store, date_from=datetime(2026, 1, 10),
                         date_to=datetime(2026, 1, 5))


def test_diagnostics_carry_task2_exclusions(risk_store):
    sig = make_signal(risk_store, model="MODEL_3", fingerprint="dx1")
    make_paper_trade(risk_store, sig, outcome="OPEN", pnl_r=0.0)
    sig2 = make_signal(risk_store, model="MODEL_2", fingerprint="dx2")
    make_paper_trade(risk_store, sig2, outcome="", pnl_r=0.0,
                     reason="model2_paper_forward_test_no_broker_order")
    risk_store.session.commit()

    report = agg.build_report(risk_store)
    paper_excl = {e.reason: e.count
                  for e in report.diagnostics.exclusions_by_environment["paper"]}
    assert paper_excl == {"paper_still_open": 1, "paper_not_settled": 1}
    assert report.diagnostics.considered_by_environment["paper"] == 2
    assert report.model_groups == ()


def test_empty_database_report(risk_store):
    report = agg.build_report(risk_store)
    assert report.model_groups == () and report.asset_groups == ()
    assert report.session_groups == ()
    assert report.diagnostics.legacy_backtest_records == 0
    assert report.diagnostics.broker_money_complete == 0


def test_report_is_deterministic(risk_store):
    settled_paper(risk_store, fingerprint="det1")
    _seed_money_position(risk_store)
    assert agg.build_report(risk_store) == agg.build_report(risk_store)
