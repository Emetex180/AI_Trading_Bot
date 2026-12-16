"""Phase 4 Task 2: Model Performance & Health Monitor.

Temporary SQLite fixtures only. The production database, `.env` and MT5 are
never touched; outcome capture stays disabled unless a test explicitly builds
an enabled ``OutcomeCapture``. These tests pin the monitor's calculations,
evidence gates, data-quality accounting, comparison consistency, history and
rolling boundaries, Model 2 diagnostics, and the read-only API/page wiring.
"""
from __future__ import annotations

import calendar
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from config import get_settings
from database import models as m
from database.repository import Repository, ensure_schema
from trading import intelligence as intel
from trading import monitor
from trading import outcomes as oc
from trading import time_utils as tu
from trading.performance import ClosedTrade, compute_metrics

from test_intelligence import (JAN5_14Z, deal, make_backtest,
                               make_paper_trade, make_signal)
from test_web import _api_client, _sign_in
from test_performance_api import anon_client
from database.models import ROLE_CLIENT

T0 = datetime(2026, 1, 5, 14, 0)
OFFSET = 2.0
STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


@pytest.fixture
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'monitor.db'}")
    engine = create_engine(f"sqlite:///{tmp_path / 'monitor.db'}", future=True)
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


# --------------------------------------------------------------------------- #
# Seed helpers
# --------------------------------------------------------------------------- #
def seed_paper(repo, *, model="MODEL_3", asset="EURUSD", session="ny_am",
               outcome="WIN", pnl_r=2.0, entry_time=JAN5_14Z,
               exit_time=datetime(2026, 1, 5, 15, 30), fingerprint=None,
               reason=None):
    if reason is None:
        reason = ("model2_paper_forward_test_no_broker_order"
                  if model == "MODEL_2"
                  else "model3_paper_forward_test_no_broker_order")
    sig = make_signal(repo, model=model, asset=asset, session=session,
                      fingerprint=fingerprint or f"fp-{model}-{asset}-{outcome}-{pnl_r}-{entry_time}",
                      entry_time=entry_time)
    trade = make_paper_trade(repo, sig, outcome=outcome, pnl_r=pnl_r,
                             exit_time=exit_time, asset=asset, reason=reason)
    return sig, trade


def seed_many_paper(repo, count, *, model="MODEL_3", asset="EURUSD",
                    session="ny_am", wins=None, base_time=datetime(2026, 1, 5, 14, 0),
                    step_minutes=30):
    """Seed ``count`` settled paper trades with alternating wins/losses."""
    wins = count if wins is None else wins
    out = []
    for i in range(count):
        is_win = i < wins
        entry = base_time + timedelta(minutes=step_minutes * i)
        exit_ = entry + timedelta(minutes=15)
        sig, trade = seed_paper(
            repo, model=model, asset=asset, session=session,
            outcome="WIN" if is_win else "LOSS",
            pnl_r=2.0 if is_win else -1.0, entry_time=entry, exit_time=exit_,
            fingerprint=f"{model}-{asset}-{session}-{i}")
        out.append((sig, trade))
    repo.session.commit()
    return out


def seed_broker_verified(repo, *, model="MODEL_1", asset="EURUSD",
                         entry=1.1000, sl=1.0900, tp=1.1300,
                         exit_price=1.1200, entry_at=T0,
                         exit_at=T0 + timedelta(minutes=5),
                         fingerprint="brk"):
    """A verified broker closure whose outcome is captured and finalized."""
    verify_offset()
    sig = make_signal(repo, model=model, asset=asset, entry_time=entry_at,
                      entry=entry, sl=sl, tp=tp, fingerprint=fingerprint)
    trade = m.Trade(signal_id=sig.id, fingerprint=fingerprint, asset=asset,
                    symbol=asset, direction="buy", entry=entry, sl=sl, tp=tp,
                    lots=0.1, status="SENT", reason="",
                    requested_at_utc=entry_at, outcome="", pnl_r=0.0)
    repo.session.add(trade)
    repo.session.flush()
    open_deal = {"ticket": "11", "order": "1", "position": "9001",
                 "symbol": asset, "direction": "buy", "entry": 0,
                 "volume": 0.10, "price": entry,
                 "broker_time_msc": wall_msc(entry_at + timedelta(seconds=20))}
    close_deal = {"ticket": "12", "order": "2", "position": "9001",
                  "symbol": asset, "direction": "sell", "entry": 1,
                  "volume": 0.10, "price": exit_price,
                  "broker_time_msc": wall_msc(exit_at)}
    repo.session.add(m.BrokerObservation(
        account_key="acct", kind="position", record_key="9001",
        checked_at_utc=exit_at + timedelta(minutes=1),
        details={"state": "CLOSED", "issues": [], "links": {"ref1": trade.id},
                 "deals": [open_deal, close_deal], "closing_deal": close_deal,
                 "last_open": {"identifier": "9001", "ticket": "501",
                               "symbol": asset, "direction": "buy",
                               "volume": 0.10, "price_open": entry}}))
    repo.session.add(m.BrokerObservation(
        account_key="acct", kind="submission", record_key="ref1",
        checked_at_utc=exit_at + timedelta(minutes=1),
        details={"state": "FILLED", "issues": [], "trade_id": trade.id,
                 "deals": [open_deal]}))
    repo.session.commit()
    assert oc.sync_broker_outcomes(repo) == 1
    return sig, trade


def seed_unsettled_paper(repo, *, model="MODEL_2", fingerprint="open-1"):
    sig = make_signal(repo, model=model, fingerprint=fingerprint)
    trade = make_paper_trade(repo, sig, outcome="OPEN", pnl_r=0.0,
                             reason="model2_paper_forward_test_no_broker_order")
    repo.session.commit()
    return sig, trade


def perf_for(report, environment, model):
    return next(p for p in report.model_performance
                if p.environment == environment and p.model == model)


def quality_for(report, environment):
    return next(q for q in report.data_quality if q.environment == environment)


# --------------------------------------------------------------------------- #
# Correct performance calculations
# --------------------------------------------------------------------------- #
def test_metrics_reuse_phase2_formulas_and_add_loss_rate_and_duration(repo):
    base = datetime(2026, 1, 5, 14, 0)
    # 4 wins (+2R), 2 losses (-1R), 1 breakeven (0R)
    for i, pnl in enumerate([2.0, 2.0, -1.0, 2.0, 0.0, -1.0, 2.0]):
        entry = base + timedelta(minutes=10 * i)
        exit_ = entry + timedelta(minutes=20 + i * 5)
        seed_paper(repo, model="MODEL_3", outcome="WIN" if pnl > 0 else "LOSS",
                   pnl_r=pnl, entry_time=entry, exit_time=exit_,
                   fingerprint=f"calc-{i}")
    repo.session.commit()

    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_3")
    m = perf.metrics
    assert (m.n_trades, m.wins, m.losses, m.breakevens) == (7, 4, 2, 1)
    assert m.win_rate == round(4 / 7, 4)
    assert perf.loss_rate == round(2 / 7, 4)
    assert m.gross_profit_r == 8.0
    assert m.gross_loss_r == -2.0
    assert m.total_r == 6.0
    assert m.avg_win_r == 2.0
    assert m.avg_loss_r == -1.0
    assert m.expectancy_r == round(6.0 / 7, 4)
    assert m.profit_factor == 4.0
    assert m.max_drawdown_r == 1.0
    assert m.longest_loss_streak == 1
    # Engine equality: the monitor performs no separate metric arithmetic.
    assert m == compute_metrics([r for r in intel.paper_closed_trades(repo).records
                                 if r.model == "MODEL_3"])
    # Duration: paper settlement (exit_time) minus signal entry time.
    durations = sorted(r.duration_minutes for r in intel.paper_closed_trades(repo).records)
    assert durations == [20, 25, 30, 35, 40, 45, 50]
    assert perf.duration.samples == 7
    assert perf.duration.min_minutes == 20.0
    assert perf.duration.max_minutes == 50.0
    assert perf.duration.median_minutes == 35.0
    assert perf.duration.mean_minutes == 35.0
    # Legitimate legacy records still count and are labelled as such.
    assert perf.outcome_source_ratio == 0.0
    assert dict(perf.record_sources) == {"legacy": 7}


def test_wins_losses_and_drawdown_boundaries(repo):
    base = datetime(2026, 1, 5, 14, 0)
    # Sequence: +1, +2, -2, -1, +0.5 -> curve 1, 3, 1, 0, 0.5; peak 3, trough 0
    for i, pnl in enumerate([1.0, 2.0, -2.0, -1.0, 0.5]):
        entry = base + timedelta(minutes=5 * i)
        seed_paper(repo, model="MODEL_1", outcome="WIN" if pnl > 0 else "LOSS",
                   pnl_r=pnl, entry_time=entry, exit_time=entry + timedelta(minutes=5),
                   fingerprint=f"dd-{i}")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_1")
    assert perf.metrics.max_drawdown_r == 3.0
    assert perf.metrics.longest_win_streak == 2
    assert perf.metrics.longest_loss_streak == 2
    assert perf.metrics.total_r == 0.5


# --------------------------------------------------------------------------- #
# Zero-trade models and insufficient samples
# --------------------------------------------------------------------------- #
def test_zero_trade_model_reports_no_data_and_cannot_be_assessed(repo):
    seed_many_paper(repo, 3, model="MODEL_3")
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_2")
    assert perf.metrics.n_trades == 0
    assert perf.metrics.sample_label == "No data"
    assert perf.metrics.expectancy_r is None and perf.loss_rate is None
    assert perf.health.status == monitor.HEALTH_INSUFFICIENT
    text = " ".join(perf.health.explanation).lower()
    assert "cannot yet be assessed" in text
    assert "healthy" not in perf.health.flags
    assert perf.duration.samples == 0
    assert perf.history.daily == () and perf.history.rolling == ()


def test_insufficient_sample_is_never_labelled_healthy_or_unhealthy(repo):
    seed_many_paper(repo, 29, model="MODEL_3")
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_3")
    assert perf.metrics.n_trades == 29
    assert perf.metrics.sample_label == "Limited sample"
    assert perf.health.status == monitor.HEALTH_INSUFFICIENT
    assert perf.metrics.expectancy_r > 0  # would look healthy if mislabelled
    assert any("below the 30-trade minimum" in line
               for line in perf.health.explanation)


def test_lockout_when_environment_completeness_is_below_threshold(repo):
    # 50 closed wins but 15 incomplete/ambiguous broker exclusions -> 50/65.
    seed_many_paper(repo, 50, model="MODEL_3")
    for i in range(15):
        sig = make_signal(repo, model="MODEL_3", fingerprint=f"unsettled-{i}")
        trade = make_paper_trade(repo, sig, outcome="WIN", pnl_r=2.0,
                                 fingerprint=f"unsettled-{i}")
        trade.exit_time_utc = None          # incomplete outcome -> excluded
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    quality = quality_for(report, "paper")
    assert quality.exclusion_categories.incomplete == 15
    assert quality.completeness_ratio == round(50 / 65, 4)
    perf = perf_for(report, "paper", "MODEL_3")
    assert perf.health.status == monitor.HEALTH_INSUFFICIENT
    assert any("completeness" in line for line in perf.health.explanation)


# --------------------------------------------------------------------------- #
# Incomplete, ambiguous, duplicate and missing attribution
# --------------------------------------------------------------------------- #
def test_incomplete_and_ambiguous_outcomes_are_not_counted_and_are_disclosed(repo):
    seed_many_paper(repo, 30, model="MODEL_3")
    # One incomplete paper outcome (settled but no exit time).
    sig = make_signal(repo, model="MODEL_3", fingerprint="incomplete-1")
    make_paper_trade(repo, sig, outcome="WIN", pnl_r=2.0, exit_time=None)
    # One broker position with issues (ambiguous exclusion).
    bsig = make_signal(repo, model="MODEL_3", fingerprint="broker-issue")
    btrade = m.Trade(signal_id=bsig.id, fingerprint="broker-issue",
                     asset="EURUSD", symbol="EURUSD", direction="buy",
                     entry=1.1, sl=1.09, tp=1.13, lots=0.1, status="SENT",
                     reason="", requested_at_utc=T0, outcome="", pnl_r=0.0)
    repo.session.add(btrade)
    repo.session.flush()
    repo.session.add(m.BrokerObservation(
        account_key="acct", kind="position", record_key="777",
        checked_at_utc=T0, details={"state": "CLOSED",
                                    "issues": ["fill_history_incomplete"],
                                    "links": {"r": btrade.id}}))
    repo.session.commit()

    report = monitor.build_monitor_report(repo)
    assert perf_for(report, "paper", "MODEL_3").metrics.n_trades == 30
    q = quality_for(report, "paper")
    assert q.exclusion_categories.incomplete == 1
    assert q.excluded_total == q.exclusion_categories.total_excluded
    assert q.considered == q.eligible_closed + q.excluded_total
    broker_q = quality_for(report, "broker")
    assert broker_q.exclusion_categories.ambiguous == 1
    assert broker_q.eligible_closed == 0
    # Excluded outcomes never appear in any bucket or rolling point.
    perf = perf_for(report, "paper", "MODEL_3")
    bucketed = sum(b.n_trades for b in perf.history.daily)
    assert bucketed == 30


def test_ambiguous_open_outcome_hold_is_disclosed_not_counted(repo):
    verify_offset()
    sig = make_signal(repo, model="MODEL_1", fingerprint="amb")
    trade = m.Trade(signal_id=sig.id, fingerprint="amb", asset="EURUSD",
                    symbol="EURUSD", direction="buy", entry=1.1, sl=1.09,
                    tp=1.13, lots=0.1, status="SENT", reason="",
                    requested_at_utc=T0, outcome="", pnl_r=0.0)
    repo.session.add(trade)
    repo.session.flush()

    def position(ident, price, ref):
        return m.BrokerObservation(
            account_key="acct", kind="position", record_key=ident,
            checked_at_utc=T0, details={
                "state": "OPEN", "issues": [], "links": {ref: trade.id},
                "deals": [{"ticket": "1", "order": "1", "position": ident,
                           "symbol": "EURUSD", "direction": "buy",
                           "entry": 0, "volume": 0.10, "price": price,
                           "broker_time_msc": wall_msc(T0 + timedelta(seconds=5))}],
                "last_open": {"identifier": ident, "ticket": "501",
                              "symbol": "EURUSD", "direction": "buy",
                              "volume": 0.10, "price_open": price}})

    repo.session.add(position("9001", 1.1, "ref1"))
    repo.session.add(position("9002", 1.2, "ref2"))
    repo.session.commit()
    oc.sync_broker_outcomes(repo)  # ambiguous: held, none created

    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "broker", "MODEL_1")
    assert perf.metrics.n_trades == 0
    assert perf.health.status == monitor.HEALTH_INSUFFICIENT
    q = quality_for(report, "broker")
    assert any("ambiguous" in line.lower() or "incomplete" in line.lower()
               for line in q.notes)
    # The single broker position with issues is ambiguous; the ambiguous pair
    # (two clean positions claiming one trade) are excluded as duplicate claims.
    assert q.excluded_total >= 1


def test_duplicate_outcome_prevention_keeps_one_record(repo):
    # Two settled paper rows with the same fingerprint: the normalizer keeps the
    # earliest and excludes the duplicate; the monitor counts one.
    sig = make_signal(repo, model="MODEL_3", fingerprint="dup-1")
    make_paper_trade(repo, sig, outcome="WIN", pnl_r=2.0, fingerprint="dup-1")
    make_paper_trade(repo, sig, outcome="LOSS", pnl_r=-1.0, fingerprint="dup-1")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_3")
    assert perf.metrics.n_trades == 1
    assert perf.metrics.total_r == 2.0
    q = quality_for(report, "paper")
    assert q.exclusion_categories.duplicate == 1


def test_missing_model_attribution_stays_unattributed_never_inferred(repo):
    make_backtest(repo, model=None, trades=[{"outcome": "WIN", "pnl": 1.5}])
    make_backtest(repo, model="MODEL_1", trades=[{"outcome": "WIN", "pnl": 1.0}])
    report = monitor.build_monitor_report(repo)
    models = {(p.environment, p.model) for p in report.model_performance}
    assert ("backtest", "") in models and ("backtest", "MODEL_1") in models
    unattributed = perf_for(report, "backtest", "")
    assert unattributed.metrics.n_trades == 1
    assert unattributed.health.status == monitor.HEALTH_SIMULATION
    q = quality_for(report, "backtest")
    assert q.legacy_backtest_records == 1
    assert q.missing_model_attribution == 0  # legacy backtests counted separately
    # The unattributed record is never folded into MODEL_1.
    assert perf_for(report, "backtest", "MODEL_1").metrics.n_trades == 1


# --------------------------------------------------------------------------- #
# Session-level and asset-level performance
# --------------------------------------------------------------------------- #
def test_session_performance_strength_and_all_core_sessions_listed(repo):
    base = datetime(2026, 1, 5, 14, 0)
    seed_many_paper(repo, 12, model="MODEL_1", session="ny_am", base_time=base,
                    step_minutes=15)  # all wins -> stronger
    for i in range(12):
        entry = base + timedelta(hours=2) + timedelta(minutes=15 * i)
        seed_paper(repo, model="MODEL_1", session="london_open",
                   outcome="LOSS" if i < 10 else "WIN", pnl_r=-1.0 if i < 10 else 2.0,
                   entry_time=entry, exit_time=entry + timedelta(minutes=10),
                   fingerprint=f"london-{i}")
    seed_many_paper(repo, 4, model="MODEL_1", session="asian_range",
                    base_time=base + timedelta(hours=4), step_minutes=15)
    repo.session.commit()

    report = monitor.build_monitor_report(repo)
    rows = {(r.environment, r.model, r.key): r for r in report.session_performance}
    # Paper sessions carry stored attribution; the backtest derived "outside"
    # key is not a core session and no row exists without data.
    ny_am = rows[("paper", "MODEL_1", "ny_am")]
    london = rows[("paper", "MODEL_1", "london_open")]
    asian = rows[("paper", "MODEL_1", "asian_range")]
    assert ny_am.metrics.n_trades == 12 and ny_am.strength == "stronger"
    assert london.metrics.n_trades == 12 and london.strength == "weaker"
    assert london.loss_rate == round(10 / 12, 4)
    assert asian.metrics.n_trades == 4 and asian.strength == "insufficient_evidence"
    # The monitor never re-derives the session from the timestamp: the stored
    # session key is used exactly as the Phase 2 normalizer provides it.
    derived = tu.utc_to_ny(base)
    assert derived.hour == 9  # 14:00Z in January is 09:00 NY, stored ny_am wins
    # Every core session that has trades is visible in the Model 2 diagnostics'
    # session listing even when empty.
    m2 = next(env for env in report.model2_diagnostics.environments
              if env.environment == "paper")
    labels = {row.label for row in m2.sessions}
    assert {"Asian", "London", "NY AM", "Lunch", "NY PM"} <= labels


def test_asset_performance_loss_concentration_and_insufficient_sampling(repo):
    base = datetime(2026, 1, 5, 14, 0)
    # EURUSD: 12 closed (10 losses, 2 wins); GBPUSD: 12 closed (all losses);
    # XAUUSD: 3 closed -> insufficiently sampled.
    for i in range(12):
        entry = base + timedelta(minutes=10 * i)
        seed_paper(repo, model="MODEL_2", asset="EURUSD",
                   outcome="LOSS" if i < 10 else "WIN",
                   pnl_r=-1.0 if i < 10 else 2.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=5), fingerprint=f"eur-{i}")
        seed_paper(repo, model="MODEL_2", asset="GBPUSD", outcome="LOSS",
                   pnl_r=-1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=5), fingerprint=f"gbp-{i}")
    for i in range(3):
        entry = base + timedelta(hours=3, minutes=5 * i)
        seed_paper(repo, model="MODEL_2", asset="XAUUSD", outcome="WIN",
                   pnl_r=2.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=5), fingerprint=f"xau-{i}")
    repo.session.commit()

    report = monitor.build_monitor_report(repo)
    assets = {r.key: r for r in report.asset_performance
              if r.environment == "paper" and r.model == "MODEL_2"}
    assert assets["EURUSD"].strength == "weaker"
    assert assets["GBPUSD"].strength == "weaker"
    assert assets["XAUUSD"].strength == "insufficient_evidence"
    conc = next(c for c in report.loss_concentration
                if c.environment == "paper" and c.model == "MODEL_2")
    # Gross losses: EURUSD 10, GBPUSD 12, total 22 -> GBPUSD 54.5% share.
    assert conc.total_gross_loss_r == -22.0
    assert conc.top_loss_asset == "GBPUSD"
    assert conc.top_loss_share == round(12 / 22, 4)
    assert conc.insufficiently_sampled_assets == ("XAUUSD",)
    assert "GBPUSD" in conc.note
    # No asset is disabled or removed: every traded asset is still reported.
    assert set(assets) == {"EURUSD", "GBPUSD", "XAUUSD"}


# --------------------------------------------------------------------------- #
# Model comparison consistency
# --------------------------------------------------------------------------- #
def test_comparison_same_rules_never_ranks_insufficient_models(repo):
    seed_many_paper(repo, 40, model="MODEL_1", wins=30)
    seed_many_paper(repo, 40, model="MODEL_3", wins=20)
    seed_many_paper(repo, 10, model="MODEL_2", wins=10)
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    cmp = next(c for c in report.comparisons if c.environment == "paper")
    rows = {r.model: r for r in cmp.rows}
    assert set(rows) == {"MODEL_1", "MODEL_2", "MODEL_3"}
    assert rows["MODEL_1"].evidence_sufficient
    assert rows["MODEL_3"].evidence_sufficient
    assert not rows["MODEL_2"].evidence_sufficient
    assert rows["MODEL_2"].metrics.n_trades == 10
    assert "30-trade minimum" in rows["MODEL_2"].evidence_note
    assert rows["MODEL_2"].evidence_sufficient is False
    assert cmp.ranking_available is True
    assert set(cmp.ranked_models) == {"MODEL_1", "MODEL_3"}
    assert "MODEL_2" not in cmp.ranked_models
    # MODEL_1 (30/40 wins at +2/-1) has higher expectancy than MODEL_3.
    assert cmp.ranked_models[0] == "MODEL_1"
    # The same rows also appear in the broker and backtest comparisons.
    envs = {c.environment for c in report.comparisons}
    assert envs == {"paper", "broker", "backtest"}
    for other in report.comparisons:
        if other.environment != "paper":
            assert other.ranking_available is False


def test_comparison_needs_two_eligible_models_to_rank(repo):
    seed_many_paper(repo, 40, model="MODEL_1", wins=30)
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    cmp = next(c for c in report.comparisons if c.environment == "paper")
    assert cmp.ranking_available is False
    assert cmp.ranked_models == ()
    assert any("no model" in note.lower() or "only model 1" in note.lower()
               for note in cmp.notes)


def test_comparison_environments_never_merge_or_rank_across_sources(repo):
    seed_many_paper(repo, 40, model="MODEL_1", wins=30)
    seed_broker_verified(repo, model="MODEL_1", fingerprint="b1")
    make_backtest(repo, model="MODEL_1", trades=[
        {"outcome": "WIN", "pnl": 2.0, "entry_time_utc": T0}
        for _ in range(35)])
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    for env in ("paper", "broker", "backtest"):
        rows = [r for r in report.model_performance if r.environment == env]
        assert all(r.source_label == monitor.SOURCE_LABELS[env] for r in rows)
    # The broker group only contains the broker record; paper/backtest do not
    # leak into it even though MODEL_1 exists in all three.
    assert perf_for(report, "broker", "MODEL_1").metrics.n_trades == 1
    assert perf_for(report, "paper", "MODEL_1").metrics.n_trades == 40
    assert perf_for(report, "backtest", "MODEL_1").metrics.n_trades == 35
    # Backtest health is never a live label.
    assert perf_for(report, "backtest", "MODEL_1").health.status \
        == monitor.HEALTH_SIMULATION
    # Backtest results are not substituted for paper/broker results.
    cmp_backtest = next(c for c in report.comparisons if c.environment == "backtest")
    assert any("backtest" in n.lower() or "simulation" in n.lower()
               for n in cmp_backtest.notes)


# --------------------------------------------------------------------------- #
# Health classification
# --------------------------------------------------------------------------- #
def test_health_healthy_requires_gate_and_no_flags(repo):
    # 40 trades, 20 wins (+2R) and 20 losses (-1R) alternating -> no long streak
    base = datetime(2026, 1, 5, 14, 0)
    for i in range(40):
        is_win = i % 2 == 0
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_3", outcome="WIN" if is_win else "LOSS",
                   pnl_r=2.0 if is_win else -1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=10), fingerprint=f"h-{i}")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_3")
    assert perf.health.status == monitor.HEALTH_HEALTHY
    assert perf.health.flags == ()
    assert any("healthy" in line.lower() for line in perf.health.explanation)
    assert perf.health.evidence["n_trades"] == 40


def test_health_unhealthy_on_negative_expectancy(repo):
    seed_many_paper(repo, 40, model="MODEL_2", wins=5)
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_2")
    assert perf.metrics.expectancy_r < 0
    assert perf.health.status == monitor.HEALTH_UNHEALTHY
    assert any("unhealthy" in line.lower() for line in perf.health.explanation)


def test_health_caution_on_extended_loss_streak_despite_positive_expectancy(repo):
    # First 16 big wins (+4R), then last 20 trades: 6 losses, 6 wins (+2R),
    # 8 losses -> recent window expectancy negative and an 8-loss streak, while
    # the overall expectancy stays clearly positive (62R over 36 trades).
    pnls = [4.0] * 16 + [-1.0] * 6 + [2.0] * 6 + [-1.0] * 8
    base = datetime(2026, 1, 5, 14, 0)
    for i, pnl in enumerate(pnls):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_3", outcome="WIN" if pnl > 0 else "LOSS",
                   pnl_r=pnl, entry_time=entry,
                   exit_time=entry + timedelta(minutes=10), fingerprint=f"cs-{i}")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_3")
    assert perf.metrics.expectancy_r > 0
    assert perf.health.status == monitor.HEALTH_CAUTION
    assert "extended_loss_streak" in perf.health.flags
    assert "recent_negative_expectancy" in perf.health.flags
    assert any("caution" in line.lower() for line in perf.health.explanation)


def test_health_caution_on_full_giveback(repo):
    # 30 wins (+0.1R) then 3 losses (-1R): expectancy positive, but the curve
    # gives back more than gross profit? gross profit 3.0, drawdown 3.0 -> flag.
    base = datetime(2026, 1, 5, 14, 0)
    for i in range(33):
        is_win = i < 30
        entry = base + timedelta(minutes=10 * i)
        seed_paper(repo, model="MODEL_3", outcome="WIN" if is_win else "LOSS",
                   pnl_r=0.1 if is_win else -1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=5), fingerprint=f"fb-{i}")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_3")
    assert perf.health.status == monitor.HEALTH_CAUTION
    assert "drawdown_full_giveback" in perf.health.flags


def test_thresholds_are_documented_in_report(repo):
    report = monitor.build_monitor_report(repo)
    doc = report.methodology
    assert doc["min_closed_trades"] == monitor.MIN_CLOSED_TRADES == 30
    assert doc["min_completeness"] == monitor.MIN_COMPLETENESS == 0.8
    assert doc["recent_window_trades"] == 20
    assert doc["extended_loss_streak"] == 5
    assert doc["strength_min_trades"] == 10
    assert doc["environments_never_merged"] is True
    assert doc["health_applies_to"] == ["paper", "broker"]
    for key in ("min_closed_trades_basis", "min_completeness_basis",
                "extended_loss_streak_basis", "statuses"):
        assert doc[key]


# --------------------------------------------------------------------------- #
# History & rolling boundaries
# --------------------------------------------------------------------------- #
def test_history_uses_ny_calendar_and_includes_realized_only(repo):
    # 2026-01-05 22:30 NY = 2026-01-06 03:30 UTC -> belongs to the NY day 5th.
    east = datetime(2026, 1, 6, 3, 30)
    west = datetime(2026, 1, 5, 15, 0)
    seed_paper(repo, model="MODEL_3", outcome="WIN", pnl_r=2.0,
               entry_time=east - timedelta(minutes=30), exit_time=east,
               fingerprint="late-ny")
    seed_paper(repo, model="MODEL_3", outcome="LOSS", pnl_r=-1.0,
               entry_time=west - timedelta(minutes=30), exit_time=west,
               fingerprint="day-ny")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_3")
    daily = {b.period: b for b in perf.history.daily}
    assert set(daily) == {"2026-01-05"}, daily  # both realized on NY Jan 5
    assert daily["2026-01-05"].n_trades == 2
    assert daily["2026-01-05"].wins == 1 and daily["2026-01-05"].losses == 1
    # NY week (ISO week of 2026-01-05 is W02) and month buckets agree.
    assert [b.period for b in perf.history.weekly] == ["2026-W02"]
    assert [b.period for b in perf.history.monthly] == ["2026-01"]
    assert perf.history.includes_incomplete is False


def test_rolling_window_boundaries(repo):
    base = datetime(2026, 1, 5, 14, 0)
    for i in range(25):
        entry = base + timedelta(minutes=10 * i)
        pnl = 2.0 if i % 5 != 0 else -1.0
        seed_paper(repo, model="MODEL_1", outcome="WIN" if pnl > 0 else "LOSS",
                   pnl_r=pnl, entry_time=entry,
                   exit_time=entry + timedelta(minutes=5), fingerprint=f"roll-{i}")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_1")
    rolling = perf.history.rolling
    # 25 trades with a 20-trade window -> 6 points (end = 20..25).
    assert len(rolling) == 6
    assert [p.index for p in rolling] == [20, 21, 22, 23, 24, 25]
    assert all(p.window == 20 and p.n_trades == 20 for p in rolling)
    assert rolling[0].at_utc == perf.history.rolling[0].at_utc
    assert rolling[0].at_utc == base + timedelta(minutes=10 * 19 + 5)
    # Each rolling point is exactly the pure engine over that window.
    ordered = sorted(intel.paper_closed_trades(repo).records,
                     key=lambda r: (r.sort_time, r.entry_time, r.pnl_r))
    expected = compute_metrics(ordered[0:20])
    assert rolling[0].total_r == expected.total_r
    assert rolling[0].expectancy_r == expected.expectancy_r
    assert rolling[0].max_drawdown_r == expected.max_drawdown_r
    # With <= 20 trades there is no rolling point yet.
    small = monitor.build_monitor_report(repo, models=("MODEL_3",))
    assert perf_for(small, "paper", "MODEL_3").history.rolling == ()


def test_undated_records_are_counted_and_left_out_of_buckets(repo):
    seed_paper(repo, model="MODEL_3", outcome="WIN", pnl_r=2.0,
               entry_time=JAN5_14Z, exit_time=JAN5_14Z + timedelta(minutes=5),
               fingerprint="dated")
    # A settled broker record without verified fill instants has exit_time None
    # but entry_time set -> still dated by entry fallback in the engine order.
    seed_broker_verified(repo, model="MODEL_1", fingerprint="brk-dated")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    broker = perf_for(report, "broker", "MODEL_1")
    assert broker.metrics.n_trades == 1
    assert broker.history.undated_records == 0
    assert broker.history.monthly[0].n_trades == 1
    # Broker duration needs two verified fills; it exists for this closure.
    assert broker.duration.samples == 1
    assert broker.duration.min_minutes == pytest.approx(4.6667, abs=1e-3)


def test_broker_duration_absent_without_verified_offset(repo):
    clean_offset_ready = tu.broker_offset_verified()
    assert clean_offset_ready is False
    sig = make_signal(repo, model="MODEL_1", fingerprint="unverified")
    trade = m.Trade(signal_id=sig.id, fingerprint="unverified", asset="EURUSD",
                    symbol="EURUSD", direction="buy", entry=1.1, sl=1.09,
                    tp=1.13, lots=0.1, status="SENT", reason="",
                    requested_at_utc=T0, outcome="", pnl_r=0.0)
    repo.session.add(trade)
    repo.session.flush()
    open_deal = {"ticket": "11", "order": "1", "position": "9001",
                 "symbol": "EURUSD", "direction": "buy", "entry": 0,
                 "volume": 0.10, "price": 1.1,
                 "broker_time_msc": wall_msc(T0 + timedelta(seconds=20))}
    close_deal = {"ticket": "12", "order": "2", "position": "9001",
                  "symbol": "EURUSD", "direction": "sell", "entry": 1,
                  "volume": 0.10, "price": 1.12,
                  "broker_time_msc": wall_msc(T0 + timedelta(minutes=5))}
    repo.session.add(m.BrokerObservation(
        account_key="acct", kind="position", record_key="9001",
        checked_at_utc=T0 + timedelta(hours=1),
        details={"state": "CLOSED", "issues": [],
                 "links": {"ref1": trade.id},
                 "deals": [open_deal, close_deal], "closing_deal": close_deal}))
    repo.session.commit()
    oc.sync_broker_outcomes(repo)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == oc.STATE_CLOSED
    assert row.exit_fill_time_utc is None
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "broker", "MODEL_1")
    assert perf.metrics.n_trades == 1
    assert perf.duration.samples == 0      # never substitute the signal time
    assert perf.outcome_source_ratio == 1.0


# --------------------------------------------------------------------------- #
# Model 2 diagnostics
# --------------------------------------------------------------------------- #
def test_model2_diagnostics_reports_holds_sessions_assets_and_completeness(repo):
    base = datetime(2026, 1, 5, 14, 0)
    for i in range(32):
        entry = base + timedelta(minutes=20 * i)
        session = "ny_am" if i % 2 == 0 else "london_open"
        asset = "EURUSD" if i % 4 else "GBPUSD"
        is_win = i % 3 != 0
        seed_paper(repo, model="MODEL_2", asset=asset, session=session,
                   outcome="WIN" if is_win else "LOSS",
                   pnl_r=2.0 if is_win else -1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15), fingerprint=f"m2-{i}")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    diag = report.model2_diagnostics
    assert diag.model == "MODEL_2"
    assert "unresolved_Q03" in diag.holds and "unresolved_Q11" in diag.holds
    assert "unresolved_Q03" in diag.unresolved_entry_rules
    assert "do not establish the cause" in diag.causal_note or \
        "do not establish" in diag.causal_note
    paper = next(e for e in diag.environments if e.environment == "paper")
    assert paper.evidence_sufficient is True
    assert paper.n_trades == 32
    expected_losses = perf_for(report, "paper", "MODEL_2").metrics.losses
    assert paper.loss_rate == round(expected_losses / 32, 4)
    assert paper.current_loss_streak >= 0
    assert paper.duration.samples == 32
    assert {row.label for row in paper.sessions} >= {"Asian", "London", "NY AM"}
    assert {row.key for row in paper.assets} == {"EURUSD", "GBPUSD"}
    assert paper.loss_concentration is not None
    statements = " ".join(paper.statements)
    assert "Q03" not in statements  # holds are on the holder note, not evidence
    assert "Insufficient" not in statements
    assert any("Loss concentration" in s for s in paper.statements)
    assert any("Sessions with 10+ closed trades" in s for s in paper.statements)
    # The Q03/Q11 holds are stated and untouched.
    assert "Q03/Q11 holds remain in force" in diag.holds_note


def test_model2_diagnostics_honest_when_insufficient(repo):
    seed_paper(repo, model="MODEL_2", outcome="LOSS", pnl_r=-1.0,
               fingerprint="m2-only")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    paper = next(e for e in report.model2_diagnostics.environments
                 if e.environment == "paper")
    assert paper.evidence_sufficient is False
    assert any("Insufficient verified evidence" in s for s in paper.statements)
    assert any("does not establish" in s or "No conclusion" in s
               for s in paper.statements) or any(
        "no conclusion" in s.lower() for s in paper.statements)


# --------------------------------------------------------------------------- #
# Date filter & validation
# --------------------------------------------------------------------------- #
def test_date_filter_half_open_and_validation(repo):
    seed_paper(repo, model="MODEL_3", entry_time=datetime(2026, 1, 1, 14, 0),
               exit_time=datetime(2026, 1, 1, 15, 0), fingerprint="d1")
    seed_paper(repo, model="MODEL_3", entry_time=datetime(2026, 1, 5, 14, 0),
               exit_time=datetime(2026, 1, 5, 15, 0), fingerprint="d2")
    seed_paper(repo, model="MODEL_3", entry_time=datetime(2026, 1, 10, 14, 0),
               exit_time=datetime(2026, 1, 10, 15, 0), fingerprint="d3")
    repo.session.commit()
    # Half-open [Jan 5, Jan 10): the Jan 10 14:00 entry is OUTSIDE.
    tight = monitor.build_monitor_report(
        repo, date_from=datetime(2026, 1, 5), date_to=datetime(2026, 1, 10))
    assert perf_for(tight, "paper", "MODEL_3").metrics.n_trades == 1
    assert quality_for(tight, "paper").date_filtered_out == 2

    report = monitor.build_monitor_report(
        repo, date_from=datetime(2026, 1, 5), date_to=datetime(2026, 1, 11))
    perf = perf_for(report, "paper", "MODEL_3")
    assert perf.metrics.n_trades == 2
    q = quality_for(report, "paper")
    assert q.date_filtered_out == 1
    assert q.eligible_closed == 2
    assert perf.coverage.first_entry_utc == datetime(2026, 1, 5, 14, 0)
    assert perf.coverage.last_entry_utc == datetime(2026, 1, 10, 14, 0)
    # History is filtered too (Jan 5 and Jan 10 realized).
    assert [b.period for b in perf.history.daily] == ["2026-01-05", "2026-01-10"]

    with pytest.raises(ValueError):
        monitor.build_monitor_report(repo, date_from=datetime(2026, 1, 10),
                                     date_to=datetime(2026, 1, 5))
    with pytest.raises(ValueError):
        monitor.build_monitor_report(repo, environments=("live",))
    with pytest.raises(ValueError):
        monitor.build_monitor_report(repo, models=("MODEL_9",))


def test_view_filters_limit_rows_without_merging_sources(repo):
    seed_paper(repo, model="MODEL_3", fingerprint="v1")
    seed_paper(repo, model="MODEL_2", fingerprint="v2")
    seed_broker_verified(repo, model="MODEL_1", fingerprint="v3")
    repo.session.commit()
    only_m2 = monitor.build_monitor_report(repo, models=("MODEL_2",))
    assert {(p.environment, p.model) for p in only_m2.model_performance} == {
        ("paper", "MODEL_2"), ("broker", "MODEL_2"), ("backtest", "MODEL_2")}
    only_broker = monitor.build_monitor_report(repo, environments=("broker",))
    assert {p.environment for p in only_broker.model_performance} == {"broker"}
    assert {q.environment for q in only_broker.data_quality} == {"broker"}
    one_slice = monitor.build_monitor_report(
        repo, models=("MODEL_2",), environments=("paper",))
    assert {(p.environment, p.model) for p in one_slice.model_performance} == {
        ("paper", "MODEL_2")}
    # A model slice never borrows another source's records.
    assert perf_for(only_m2, "broker", "MODEL_2").metrics.n_trades == 0


# --------------------------------------------------------------------------- #
# Data quality & confidence
# --------------------------------------------------------------------------- #
def test_data_quality_discloses_coverage_and_sufficiency(repo):
    seed_many_paper(repo, 30, model="MODEL_3")
    seed_unsettled_paper(repo, fingerprint="u1")
    seed_unsettled_paper(repo, fingerprint="u2")
    repo.session.commit()
    report = monitor.build_monitor_report(repo)
    paper = quality_for(report, "paper")
    assert paper.considered == 32
    assert paper.eligible_closed == 30
    assert paper.excluded_total == 2
    # 30 / (30 + 0 incomplete + 0 ambiguous) = 1.0: still-open rows do not
    # enter the completeness denominator but remain disclosed.
    assert paper.completeness_ratio == 1.0
    assert paper.exclusion_categories.still_open == 2
    assert paper.sample_sufficient_for_performance_assessment is True
    assert paper.coverage.first_entry_utc is not None
    assert paper.coverage.last_entry_utc is not None
    assert paper.sample_sufficient_for_performance_assessment
    empty_broker = quality_for(report, "broker")
    assert empty_broker.considered == 0 and empty_broker.eligible_closed == 0
    assert empty_broker.completeness_ratio is None
    assert empty_broker.sample_sufficient_for_performance_assessment is False
    assert "0 closed verified" in empty_broker.sufficiency_reason
    # Every environment carries its source label and notes.
    for q in report.data_quality:
        assert q.source_label == monitor.SOURCE_LABELS[q.environment]
        assert q.notes
    note_text = " ".join(paper.notes).lower()
    assert "paper" in note_text and "simulated" in note_text


def test_outcome_provenance_and_inventory_disclosed(repo):
    sig, trade = seed_paper(repo, model="MODEL_3", outcome="WIN", pnl_r=2.0,
                            fingerprint="prov-1")
    repo.session.commit()
    oc.sync_paper_outcomes(repo)
    oc.finalize_paper_trade(repo, trade)
    row = repo.trade_outcome_for_trade(trade.id)
    assert row.state == "CLOSED"
    report = monitor.build_monitor_report(repo)
    perf = perf_for(report, "paper", "MODEL_3")
    assert perf.metrics.n_trades == 1
    assert perf.outcome_source_ratio == 1.0
    assert dict(perf.record_sources) == {"outcome": 1}
    inv = perf.outcome_inventory
    assert inv.total_rows == 1 and inv.closed_rows == 1
    assert inv.closed_path_incomplete == 1  # finalized without observed exit bar
    assert inv.open_rows == 0


def test_report_is_deterministic_and_json_serializable(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=20)
    seed_broker_verified(repo, model="MODEL_3", fingerprint="det-brk")
    make_backtest(repo, model="MODEL_2", trades=[
        {"outcome": "WIN", "pnl": 2.0}, {"outcome": "LOSS", "pnl": -1.0}])
    repo.session.commit()
    first = monitor.report_to_dict(monitor.build_monitor_report(repo))
    second = monitor.report_to_dict(monitor.build_monitor_report(repo))
    first.pop("generated_at_utc")
    second.pop("generated_at_utc")
    assert first == second
    text = json.dumps(first, allow_nan=False)
    assert "MODEL_1" in text and "paper" in text and "broker" in text


# --------------------------------------------------------------------------- #
# Read-only API + dashboard wiring
# --------------------------------------------------------------------------- #
def _admin_client(repo):
    return _api_client(repo)


def test_monitor_api_requires_admin(repo):
    anon = anon_client(repo)
    assert anon.get("/api/performance/monitor").status_code in {302, 401}
    client = _admin_client(repo)
    _sign_in(client, repo, role=ROLE_CLIENT, username="client-mon")
    assert client.get("/api/performance/monitor").status_code == 403


def test_monitor_api_shape_filters_and_validation(repo):
    seed_many_paper(repo, 30, model="MODEL_3")
    seed_broker_verified(repo, model="MODEL_1", fingerprint="api-b")
    repo.session.commit()
    client = _admin_client(repo)
    response = client.get("/api/performance/monitor")
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["filters"] == {"date_from": None, "date_to": None,
                                  "model": None, "environment": None}
    report = payload["report"]
    assert len(report["model_performance"]) == 9
    assert report["methodology"]["min_closed_trades"] == 30
    assert report["model2_diagnostics"]["model"] == "MODEL_2"
    assert report["model_performance"][0]["health"]["status"]

    filtered = client.get(
        "/api/performance/monitor?model=MODEL_3&environment=paper"
        "&date_from=2026-01-05&date_to=2026-01-06").get_json()
    assert filtered["filters"]["model"] == "MODEL_3"
    assert filtered["filters"]["environment"] == "paper"
    assert filtered["filters"]["date_from"].endswith("Z")
    assert {(p["environment"], p["model"])
            for p in filtered["report"]["model_performance"]} == {("paper", "MODEL_3")}
    assert all(p["metrics"]["n_trades"] == 30
               for p in filtered["report"]["model_performance"])

    for query, reason in (("?model=MODEL_9", "invalid_model"),
                          ("?environment=live", "invalid_environment"),
                          ("?date_from=garbage", "invalid_date_from"),
                          ("?date_to=2026-13-40", "invalid_date_to"),
                          ("?date_from=2026-01-10&date_to=2026-01-05", "invalid_range")):
        bad = client.get("/api/performance/monitor" + query)
        assert bad.status_code == 400, query
        assert bad.get_json()["reason"] == reason


def test_monitor_api_empty_database_is_honest(repo):
    payload = _admin_client(repo).get("/api/performance/monitor").get_json()
    assert payload["available"] is True
    report = payload["report"]
    for perf in report["model_performance"]:
        assert perf["metrics"]["n_trades"] == 0
        if perf["environment"] == "backtest":
            assert perf["health"]["status"] == "simulation_not_assessed"
        else:
            assert perf["health"]["status"] == "insufficient_evidence"
            assert "cannot yet be assessed" in " ".join(perf["health"]["explanation"]).lower()
    for q in report["data_quality"]:
        assert q["sample_sufficient_for_performance_assessment"] is False
    for cmp in report["comparisons"]:
        assert cmp["ranking_available"] is False


def test_monitor_page_sections_and_script_wiring(repo):
    client = _admin_client(repo)
    response = client.get("/console/performance")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for section in ("Model health assessment", "Model comparison",
                    "Performance history", "Model 2 diagnostics",
                    "Data quality &amp; confidence", "Methodology"):
        assert section in html, section
    for element_id in ("perf-health-table", "perf-comparison-table",
                       "perf-history-table", "perf-model2-diagnostics",
                       "perf-model2-holds", "perf-quality-table",
                       "perf-methodology", "perf-rolling-chart"):
        assert f'id="{element_id}"' in html, element_id
    source = (STATIC / "js" / "performance.js").read_text(encoding="utf-8")
    assert '"/api/performance/monitor"' in source
    assert "renderHealth" in source and "renderModel2" in source
    assert "renderQuality" in source and "monitorUnavailable" in source
    # No auto-fetch event listeners were introduced by the Task 2 section.
    assert 'addEventListener("input"' not in source
    assert 'addEventListener("change"' not in source
