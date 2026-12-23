"""Phase 4 Task 6: Strategy Evaluation Lab — focused offline tests.

Admin-gated, GET-only, read-only against existing trading evidence. Temp
SQLite only, synthetic candles/exports, no MT5, no network. Covers:

1. Model 1, 2 and 3 separation.
2. Outcome calculation correctness.
3. Instrument comparisons.
4. Session comparisons.
5. Long versus short comparisons.
6. Regime matching and no-lookahead.
7. Stale and missing regime data.
8. Execution evidence separation.
9. Historical period comparisons.
10. Small sample handling.
11. Statistical calculation correctness.
12. Evidence traceability.
13. Invalid filter handling.
14. API authentication.
15. Read-only guarantees.
16. Cache correctness.
17. Empty database handling.
18. Missing and incomplete data.
"""
from __future__ import annotations

import ast
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from app.web import create_app
from config import get_settings
from database import models
from database.repository import Repository, ensure_schema, get_engine
from market_intelligence.evaluation import contracts as C
from market_intelligence.evaluation import engine as ev
from market_intelligence.evaluation import stats
from test_intelligence import make_backtest, make_paper_trade, make_signal
from test_phase4_task2_monitor import seed_many_paper, seed_paper
from test_phase4_task3_regime import (alternating, trend_rows,
                                      write_dedicated_dataset)
from test_phase4_task4_execution_intelligence import (T0 as EXEC_T0,
                                                      seed_attempt,
                                                      verify_offset)
from test_phase4_task5_research_agent import _seed_many_broker
from test_web import _FakeJobs, _sign_in

ROOT = Path(__file__).resolve().parent.parent
PATH = "/api/strategy-evaluation"


@pytest.fixture
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'eval.db'}")
    engine = get_engine(settings)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as instance:
            yield instance
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _clean_eval_state(monkeypatch, tmp_path):
    ev.clear_cache()
    monkeypatch.setattr("trading.time_utils.configured_server_utc_offset",
                        lambda: None)
    empty = tmp_path / "no_real_history"
    empty.mkdir(exist_ok=True)
    monkeypatch.setattr(ev, "DEFAULT_DATA_ROOT", empty)
    from trading import time_utils as tu
    tu.clear_server_utc_offset()
    yield
    ev.clear_cache()
    tu.clear_server_utc_offset()


def _settings():
    return replace(get_settings(), telegram_enabled=False,
                   telegram_bot_token="", telegram_chat_id="",
                   flask_secret_key="test-secret")


def admin_client(repo):
    app = create_app(settings=_settings(), repository=repo, setup_db=False,
                     jobs=_FakeJobs())
    client = app.test_client()
    _sign_in(client, repo)
    return client


def _findings(report, **match):
    out = []
    for finding in report["findings"]:
        if all(finding.get(k) == v for k, v in match.items()):
            out.append(finding)
    return out


def _evaluation(report, env, model, dimension):
    return report["evaluations"][env][model][dimension]


def _dataset(root: Path, asset="XAUUSD", days=4, kind="trend"):
    start = datetime(2026, 9, 1, 0, 0)
    if kind == "trend":
        rows = trend_rows(1440 * days, 0.05, 0.05)
    elif kind == "alternating":
        rows = alternating(1440 * days, 0.5, 0.2)
    else:
        rows = trend_rows(1440 * days, 0.05, 0.05)
    write_dedicated_dataset(root, asset, rows, start=start)
    return start


def _seed_broker_direction(repo, *, model="MODEL_1", asset="EURUSD",
                           direction="buy", n=12, win=True, base=None,
                           entry=1.10, sl=1.09):
    """Seed ``n`` verified broker closures in one direction."""
    from test_phase4_task2_monitor import wall_msc
    from trading import outcomes as oc
    verify_offset(2.0)
    base = base or EXEC_T0
    exit_price = (entry + 0.02) if (direction == "buy") == win \
        else (entry - 0.02)
    for i in range(n):
        entry_at = base + timedelta(minutes=3 * i)
        exit_at = entry_at + timedelta(minutes=2)
        ident = f"{direction}-{i}-{asset}"
        ref = f"bref-{direction}-{i}-{asset}"
        fingerprint = f"brk-{model}-{direction}-{asset}-{i}"
        sig = make_signal(repo, model=model, asset=asset, direction=direction,
                          entry_time=entry_at, entry=entry, sl=sl, tp=entry,
                          fingerprint=fingerprint)
        trade = models.Trade(signal_id=sig.id, fingerprint=fingerprint,
                             asset=asset, symbol=asset, direction=direction,
                             entry=entry, sl=sl, tp=entry, lots=0.1,
                             status="SENT", reason="",
                             requested_at_utc=entry_at, outcome="", pnl_r=0.0)
        repo.session.add(trade)
        repo.session.flush()
        opposite = "sell" if direction == "buy" else "buy"
        open_deal = {"ticket": str(1000 + i), "order": str(2000 + i),
                     "position": ident, "symbol": asset,
                     "direction": direction, "entry": 0, "volume": 0.10,
                     "price": entry,
                     "broker_time_msc": wall_msc(
                         entry_at + timedelta(seconds=20))}
        close_deal = {"ticket": str(3000 + i), "order": str(4000 + i),
                      "position": ident, "symbol": asset,
                      "direction": opposite, "entry": 1, "volume": 0.10,
                      "price": exit_price,
                      "broker_time_msc": wall_msc(exit_at)}
        repo.session.add(models.BrokerObservation(
            account_key="acct", kind="position", record_key=ident,
            checked_at_utc=exit_at + timedelta(minutes=1),
            details={"state": "CLOSED", "issues": [],
                     "links": {ref: trade.id},
                     "deals": [open_deal, close_deal],
                     "closing_deal": close_deal,
                     "last_open": {"identifier": ident, "ticket": "501",
                                   "symbol": asset, "direction": direction,
                                   "volume": 0.10, "price_open": entry}}))
        repo.session.add(models.BrokerObservation(
            account_key="acct", kind="submission", record_key=ref,
            checked_at_utc=exit_at + timedelta(minutes=1),
            details={"state": "FILLED", "issues": [], "trade_id": trade.id,
                     "deals": [open_deal]}))
    repo.session.commit()
    return oc.sync_broker_outcomes(repo)


# --------------------------------------------------------------------------- #
# 1. Model 1, 2 and 3 separation
# --------------------------------------------------------------------------- #
def test_models_are_evaluated_independently_never_merged(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=28)
    seed_many_paper(repo, 35, model="MODEL_2", wins=10)
    seed_many_paper(repo, 35, model="MODEL_3", wins=20)
    repo.session.commit()

    report = ev.build_evaluation_report(
        repo, environments=("paper",), include_execution=False, use_cache=False)

    assert report["models_examined"] == ["MODEL_1", "MODEL_2", "MODEL_3"]
    m1 = _evaluation(report, "paper", "MODEL_1", "model")["metrics"]["metrics"]
    m2 = _evaluation(report, "paper", "MODEL_2", "model")["metrics"]["metrics"]
    m3 = _evaluation(report, "paper", "MODEL_3", "model")["metrics"]["metrics"]
    assert m1["wins"] == 28 and m2["wins"] == 10 and m3["wins"] == 20
    assert m1["expectancy_r"] > 0 > m2["expectancy_r"]
    # Each model's evaluation cites only its own evidence section.
    for model in ("MODEL_1", "MODEL_2", "MODEL_3"):
        for dimension, result in report["evaluations"]["paper"][model].items():
            for finding in result["findings"]:
                assert finding["model"] == model
                assert any(f"evaluations:paper:{model}:" in ref
                           or f"sample_sizes:paper:{model}" in ref
                           or ref.startswith("data_quality:")
                           for ref in finding["evidence_refs"])
    # A model filter excludes the other models entirely.
    only = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_2",),
        include_execution=False, use_cache=False)
    assert list(only["evaluations"]["paper"]) == ["MODEL_2"]
    assert all(f["model"] in (None, "MODEL_2") for f in only["findings"])


def test_environments_are_never_merged(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=28)
    make_backtest(repo, model="MODEL_1", trades=[
        {"outcome": "WIN", "pnl": 2.0},
        {"outcome": "LOSS", "pnl": -1.0},
    ])
    repo.session.commit()

    report = ev.build_evaluation_report(
        repo, models=("MODEL_1",), include_execution=False, use_cache=False)
    assert report["environments_examined"] == ["paper", "broker", "backtest"]
    paper_n = _evaluation(report, "paper", "MODEL_1", "model")[
        "metrics"]["verified_closed_trades"]
    backtest_n = _evaluation(report, "backtest", "MODEL_1", "model")[
        "metrics"]["verified_closed_trades"]
    broker_n = _evaluation(report, "broker", "MODEL_1", "model")[
        "metrics"]["verified_closed_trades"]
    assert (paper_n, backtest_n, broker_n) == (35, 2, 0)
    # Backtest is labelled as simulation, never as live performance.
    assert any("simulation" in f["observation"].lower()
               for f in _findings(report, environment="backtest",
                                  dimension="data_quality"))
    # Environment filter excludes the others.
    only = ev.build_evaluation_report(
        repo, environments=("paper",), include_execution=False,
        use_cache=False)
    assert only["environments_examined"] == ["paper"]
    assert "broker" not in only["evaluations"]


# --------------------------------------------------------------------------- #
# 2. Outcome calculation correctness
# --------------------------------------------------------------------------- #
def test_outcome_metrics_match_the_task1_task2_definitions(repo):
    base = datetime(2026, 1, 5, 14, 0)
    # 4 wins (+2R), 2 losses (-1R), 1 breakeven (0R)
    for i, pnl in enumerate([2.0, 2.0, -1.0, 2.0, 0.0, -1.0, 2.0]):
        entry = base + timedelta(minutes=10 * i)
        seed_paper(repo, model="MODEL_3", outcome="WIN" if pnl > 0 else "LOSS",
                   pnl_r=pnl, entry_time=entry,
                   exit_time=entry + timedelta(minutes=20),
                   fingerprint=f"calc-{i}")
    repo.session.commit()

    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_3",),
        include_execution=False, use_cache=False)
    values = _evaluation(report, "paper", "MODEL_3", "model")[
        "metrics"]["metrics"]
    assert (values["n_trades"], values["wins"], values["losses"],
            values["breakevens"]) == (7, 4, 2, 1)
    assert values["win_rate"] == round(4 / 7, 4)
    assert values["total_r"] == 6.0
    assert values["expectancy_r"] == round(6.0 / 7, 4)
    assert values["avg_win_r"] == 2.0
    assert values["avg_loss_r"] == -1.0
    assert values["profit_factor"] == 4.0
    assert values["longest_loss_streak"] == 1
    assert values["max_drawdown_r"] == 1.0
    # Reuse equality: identical to the Task 2 monitor for the same slice.
    from trading import monitor as mon
    monitor = mon.build_monitor_report(repo, environments=("paper",),
                                       models=("MODEL_3",))
    perf = next(p for p in monitor.model_performance
                if p.environment == "paper" and p.model == "MODEL_3")
    assert perf.metrics.n_trades == values["n_trades"]
    assert perf.metrics.expectancy_r == values["expectancy_r"]


def test_open_skipped_and_incomplete_attempts_are_not_counted(repo):
    seed_paper(repo, model="MODEL_2", outcome="WIN", pnl_r=2.0,
               fingerprint="good-1")
    # An OPEN paper attempt is never a closed outcome.
    sig = make_signal(repo, model="MODEL_2", fingerprint="open-1")
    make_paper_trade(repo, sig, outcome="OPEN", pnl_r=0.0,
                     reason="model2_paper_forward_test_no_broker_order")
    # A SKIPPED alert-only trade is out of scope.
    sig2 = make_signal(repo, model="MODEL_2", fingerprint="skip-1")
    make_paper_trade(repo, sig2, outcome="", pnl_r=0.0, reason="alert_only")
    repo.session.commit()

    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_2",),
        include_execution=False, use_cache=False)
    values = _evaluation(report, "paper", "MODEL_2", "model")[
        "metrics"]["metrics"]
    assert values["n_trades"] == 1
    assert values["wins"] == 1
    assert any(f["classification"] == C.DATA_QUALITY_WARNING
               and "excluded" in f["observation"]
               for f in report["findings"])


# --------------------------------------------------------------------------- #
# 3. Instrument comparisons
# --------------------------------------------------------------------------- #
def _seed_by_asset(repo, *, model="MODEL_1", asset, n, win, session="ny_am",
                   base=datetime(2026, 1, 5, 14, 0), step=30):
    for i in range(n):
        entry = base + timedelta(minutes=step * i)
        seed_paper(repo, model=model, asset=asset, session=session,
                   outcome="WIN" if win else "LOSS",
                   pnl_r=2.0 if win else -1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15),
                   fingerprint=f"{model}-{asset}-{session}-{win}-{i}-{base}")


def test_instrument_evaluation_identifies_slices_and_differences(repo):
    _seed_by_asset(repo, asset="EURUSD", n=15, win=True)
    _seed_by_asset(repo, asset="GBPUSD", n=15, win=False)
    _seed_by_asset(repo, asset="USDJPY", n=3, win=True)
    repo.session.commit()

    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "instrument")
    slices = dim["metrics"]["slices"]
    assert slices["EURUSD"]["strength"] == "stronger"
    assert slices["GBPUSD"]["strength"] == "weaker"
    assert slices["USDJPY"]["strength"] == "insufficient_evidence"
    assert slices["USDJPY"]["n_trades"] == 3
    # The EURUSD vs GBPUSD difference is statistically significant.
    pair = next(p for p in dim["metrics"]["pairwise_comparisons"]
                if {p["a"], p["b"]} == {"EURUSD", "GBPUSD"})
    assert pair["significant_realised_r"] is True
    assert pair["permutation"]["p_value_holm"] < 0.05
    assert pair["mean_diff_r"] == 3.0
    # USDJPY below the breakdown floor gets an insufficient-evidence finding.
    assert any(f["classification"] == C.INSUFFICIENT_EVIDENCE
               and "USDJPY" in f["observation"]
               for f in dim["findings"])


def test_instrument_difference_is_not_declared_significant_for_small_samples(repo):
    # Two instruments with only 4 trades each: no comparison is concluded.
    _seed_by_asset(repo, asset="EURUSD", n=4, win=True)
    _seed_by_asset(repo, asset="GBPUSD", n=4, win=False)
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "instrument")
    assert dim["metrics"]["pairwise_comparisons"] == []
    assert any("not concluded" in f["observation"] for f in dim["findings"])


# --------------------------------------------------------------------------- #
# 4. Session comparisons
# --------------------------------------------------------------------------- #
def test_session_evaluation_uses_stored_session_attribution(repo):
    _seed_by_asset(repo, asset="EURUSD", n=15, win=True, session="ny_am")
    _seed_by_asset(repo, asset="EURUSD", n=15, win=False, session="ny_pm")
    _seed_by_asset(repo, asset="EURUSD", n=2, win=True, session="ny_lunch")
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "session")
    slices = dim["metrics"]["slices"]
    assert slices["ny_am"]["label"] == "NY AM"
    assert slices["ny_am"]["strength"] == "stronger"
    assert slices["ny_pm"]["label"] == "NY PM"
    assert slices["ny_pm"]["strength"] == "weaker"
    assert slices["ny_lunch"]["strength"] == "insufficient_evidence"
    pair = next(p for p in dim["metrics"]["pairwise_comparisons"]
                if {p["a"], p["b"]} == {"ny_am", "ny_pm"})
    assert pair["significant_realised_r"] is True
    # Session boundaries come from the existing definitions, never invented.
    assert set(slices).issubset({w.key for w in
                                 __import__("trading.sessions",
                                            fromlist=["CORE_SESSIONS"]).CORE_SESSIONS})


def test_model2_session_keys_map_to_existing_shared_windows(repo):
    # Model 2 stores its own key namespace; the session filter accepts both.
    _seed_by_asset(repo, model="MODEL_2", asset="EURUSD", n=15, win=True,
                   session="m2_ny_am")
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_2",), session="ny_am",
        include_execution=False, use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_2", "session")
    assert dim["metrics"]["slices"]["m2_ny_am"]["n_trades"] == 15
    assert dim["metrics"]["slices"]["m2_ny_am"]["label"] == "NY AM"


# --------------------------------------------------------------------------- #
# 5. Long versus short comparisons
# --------------------------------------------------------------------------- #
def test_long_versus_short_comparison_uses_verified_evidence(repo):
    assert _seed_broker_direction(repo, direction="buy", n=15, win=True) == 15
    assert _seed_broker_direction(repo, direction="sell", n=15, win=False) == 15
    report = ev.build_evaluation_report(
        repo, environments=("broker",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    dim = _evaluation(report, "broker", "MODEL_1", "direction")
    slices = dim["metrics"]["slices"]
    assert slices["buy"]["label"] == "Long (buy)"
    assert slices["sell"]["label"] == "Short (sell)"
    assert slices["buy"]["strength"] == "stronger"
    assert slices["sell"]["strength"] == "weaker"
    pair = dim["metrics"]["pairwise_comparisons"][0]
    assert pair["significant_realised_r"] is True
    assert pair["permutation"]["p_value_holm"] < 0.05
    assert dim["metrics"]["direction_floor_met"] is True


def test_long_versus_short_not_compared_when_one_side_is_small(repo):
    _seed_by_asset(repo, asset="EURUSD", n=35, win=True, session="ny_am")
    # All 35 are 'buy' (make_signal default direction).
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "direction")
    assert dim["metrics"]["long_trades"] == 35
    assert dim["metrics"]["short_trades"] == 0
    assert dim["metrics"]["pairwise_comparisons"] == []
    assert any(f["classification"] == C.INSUFFICIENT_EVIDENCE
               and "not concluded" in f["observation"]
               for f in dim["findings"])


# --------------------------------------------------------------------------- #
# 6. Regime matching and no-lookahead
# --------------------------------------------------------------------------- #
def _seed_regime_trades(repo, root, *, asset="XAUUSD", model="MODEL_1",
                        count=14, base=datetime(2026, 9, 2, 9, 0),
                        step_minutes=20, win_every=3):
    _dataset(root, asset, days=4, kind="trend")
    for i in range(count):
        entry = base + timedelta(minutes=step_minutes * i)
        seed_paper(repo, model=model, asset=asset,
                   outcome="WIN" if i % win_every else "LOSS",
                   pnl_r=2.0 if i % win_every else -1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15),
                   fingerprint=f"regime-{model}-{asset}-{i}")
    repo.session.commit()


def test_regime_match_is_causal_and_fresh(tmp_path, repo):
    root = tmp_path / "history"
    root.mkdir()
    _seed_regime_trades(repo, root)
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "regime")
    metrics = dim["metrics"]
    assert metrics["regime_status"] == "analysed"
    assert metrics["matched_trades"] == 14
    assert metrics["unmatched_trades"] == 0
    assert metrics["matching_rule"]["lookahead"] is False
    # Trending bars also produce directional slices.
    assert any(key.startswith("trending") for key in metrics["slices"])
    regime_findings = [f for f in dim["findings"]
                       if f["dimension"] == "regime"]
    assert regime_findings
    assert any("no look-ahead" in l.lower() or "look-ahead" in l.lower()
               for l in dim["limitations"])
    assert all("regime" in ref for ref in
               [r for f in regime_findings for r in f["evidence_refs"]
                if r.startswith("evaluations:")])


def test_regime_match_never_uses_a_bar_closing_after_entry(tmp_path, repo):
    """No look-ahead: a bar closing after the entry is never consulted."""
    from market_intelligence.research.engine import _RegimeTimeline
    timeline = _RegimeTimeline(
        "XAUUSD", "M15",
        [{"t_utc": datetime(2026, 9, 2, 9, 0), "regime": "trending",
          "direction": "up", "volatility_label": "normal"},
         {"t_utc": datetime(2026, 9, 2, 9, 15), "regime": "ranging",
          "direction": None, "volatility_label": "normal"}],
        truncated=False)
    # 09:10 is before the first bar closes (09:15): outside coverage.
    status, regime, _ = timeline.match(datetime(2026, 9, 2, 9, 10))
    assert (status, regime) == ("outside_coverage", None)
    # At exactly the bar close (09:15) the first bar is eligible.
    status, regime, _ = timeline.match(datetime(2026, 9, 2, 9, 15))
    assert (status, regime) == ("matched", "trending")
    # At 09:30 the second bar (closing 09:30) is eligible; the first is not
    # used past the stale limit.
    status, regime, _ = timeline.match(datetime(2026, 9, 2, 9, 30))
    assert (status, regime) == ("matched", "ranging")


def test_regime_directional_slices_split_trending_up_and_down(tmp_path, repo):
    root = tmp_path / "history"
    root.mkdir()
    _dataset(root, "XAUUSD", days=4, kind="trend")
    # The trend_rows fixture trends upward; a downward fixture is separate.
    base = datetime(2026, 9, 2, 9, 0)
    for i in range(14):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="XAUUSD",
                   outcome="WIN" if i % 3 else "LOSS",
                   pnl_r=2.0 if i % 3 else -1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15),
                   fingerprint=f"dir-reg-{i}")
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    slices = _evaluation(report, "paper", "MODEL_1", "regime")[
        "metrics"]["slices"]
    assert "trending_up" in slices or "trending_down" in slices


# --------------------------------------------------------------------------- #
# 7. Stale and missing regime data
# --------------------------------------------------------------------------- #
def test_stale_regime_bars_are_refused_not_used_as_evidence(tmp_path, repo):
    root = tmp_path / "history"
    root.mkdir()
    _dataset(root, "XAUUSD", days=4, kind="trend")
    # Data ends 2026-09-04; trades are in October: no fresh bar.
    base = datetime(2026, 10, 5, 9, 0)
    for i in range(14):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="XAUUSD", outcome="LOSS",
                   pnl_r=-1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15),
                   fingerprint=f"stale-{i}")
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "regime")
    metrics = dim["metrics"]
    assert metrics["matched_trades"] == 0
    assert metrics["unmatched"]["stale"] == 14
    assert metrics["slices"] == {}
    assert any(f["classification"] == C.DATA_QUALITY_WARNING
               and "stale" in f["observation"] for f in dim["findings"])
    assert any(f["classification"] == C.INSUFFICIENT_EVIDENCE
               and "no closed trade could be matched" in f["observation"]
               for f in dim["findings"])
    # No regime slice finding claims a regime/outcome association.
    assert not [f for f in report["findings"]
                if f["classification"] == C.STATISTICAL_OBSERVATION
                and f["dimension"] == "regime"
                and "matched to" in f["observation"]]


def test_missing_regime_data_is_reported_not_fabricated(tmp_path, repo):
    root = tmp_path / "empty_history"
    root.mkdir()
    seed_many_paper(repo, 35, model="MODEL_1", wins=20)
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "regime")
    assert dim["metrics"]["regime_status"] == "no_regime_data"
    assert dim["metrics"]["matched_trades"] == 0
    assert any(f["classification"] == C.INSUFFICIENT_EVIDENCE
               and "no usable local market-regime data" in f["observation"]
               for f in dim["findings"])


def test_regime_filter_excludes_other_regimes_and_unmatched_trades(
        tmp_path, repo):
    root = tmp_path / "history"
    root.mkdir()
    _seed_regime_trades(repo, root, count=14)
    # A second trade series in a stale period is never in the trending filter.
    base = datetime(2026, 10, 5, 9, 0)
    for i in range(5):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="XAUUSD", outcome="WIN",
                   pnl_r=1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15),
                   fingerprint=f"stale-filter-{i}")
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, regime="trending_up",
        include_execution=False, use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "regime")
    assert set(dim["metrics"]["slices"]).issubset({"trending_up"})
    # Regime-filtered records count only the matching regime trades.
    model_metrics = _evaluation(report, "paper", "MODEL_1", "model")[
        "metrics"]["verified_closed_trades"]
    assert model_metrics == dim["metrics"]["matched_trades"]


def test_regime_asset_limit_is_bounded(tmp_path, repo):
    from trading.asset_manager import AssetManager
    root = tmp_path / "history"
    root.mkdir()
    configured = [a.name for a in AssetManager().list_assets()]
    assets = configured[:ev.MAX_REGIME_ASSETS + 2]
    for asset in assets:
        _dataset(root, asset, days=1, kind="trend")
        seed_paper(repo, model="MODEL_1", asset=asset, outcome="WIN",
                   pnl_r=1.0, entry_time=datetime(2026, 9, 1, 14, 0),
                   exit_time=datetime(2026, 9, 1, 14, 15),
                   fingerprint=f"lim-{asset}")
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "regime")
    assert len(dim["metrics"]["assets_analysed"]) <= ev.MAX_REGIME_ASSETS
    reasons = {m["reason"] for m in dim["metrics"]["assets_missing"]}
    assert "regime_asset_limit_reached" in reasons


# --------------------------------------------------------------------------- #
# 8. Execution evidence separation
# --------------------------------------------------------------------------- #
def _seed_execution(repo, model="MODEL_1", n=12, reject_every=0,
                    slippage_price=100.0, asset="TEST"):
    verify_offset(2.0)
    for i in range(n):
        at = EXEC_T0 + timedelta(minutes=i)
        rejected = bool(reject_every and i % reject_every == 0)
        seed_attempt(
            repo, f"{model}-{asset}-{i}", model=model, asset=asset,
            generated_at=at, signal_time=at, submitted_at=at,
            requested_price=100.0, reply_at=at + timedelta(milliseconds=20),
            retcode=(10006 if rejected else 10009),
            reported_price=(None if rejected else slippage_price),
            reported_volume=(None if rejected else 0.10),
            deal_ticket=("0" if rejected else "501"), uncertain=rejected,
            response_latency_ns=5_000_000)


def test_execution_evidence_is_separate_and_broker_only(repo):
    _seed_execution(repo, model="MODEL_1", n=12, reject_every=3,
                    slippage_price=100.05)
    assert _seed_many_broker(repo, 35, model="MODEL_1") == 35
    report = ev.build_evaluation_report(
        repo, as_of_utc=EXEC_T0 + timedelta(hours=2),
        environments=("paper", "broker"), include_execution=True,
        use_cache=False)
    broker = _evaluation(report, "broker", "MODEL_1", "execution")
    assert broker["metrics"]["applicable"] is True
    quality = broker["metrics"]["execution_quality"]
    assert quality is not None
    assert quality["quality"]["classification"] in (
        "good_execution", "degraded_execution", "poor_execution",
        "insufficient_evidence")
    # Strategy performance is reported in a separate block.
    assert "strategy_performance" in broker["metrics"]
    assert broker["metrics"]["separation_statement"]
    assert any("no causation" in f["observation"].lower() or
               "does not establish" in f["observation"].lower()
               for f in broker["findings"]
               if f["classification"] == C.STATISTICAL_OBSERVATION)
    # Paper has no broker execution evidence: kept separate.
    paper = _evaluation(report, "paper", "MODEL_1", "execution")
    assert paper["metrics"]["applicable"] is False
    assert paper["metrics"]["execution_quality"] is None
    assert any(f["classification"] == C.INSUFFICIENT_EVIDENCE
               for f in paper["findings"])


def test_execution_insufficient_below_floor_and_no_causation(repo):
    _seed_execution(repo, model="MODEL_1", n=4)
    assert _seed_many_broker(repo, 35, model="MODEL_1") == 35
    report = ev.build_evaluation_report(
        repo, as_of_utc=EXEC_T0 + timedelta(hours=2),
        environments=("broker",), include_execution=True, use_cache=False)
    broker = _evaluation(report, "broker", "MODEL_1", "execution")
    assert any(f["classification"] == C.INSUFFICIENT_EVIDENCE
               and "sample floor" in f["observation"]
               for f in broker["findings"])
    # No finding attributes trading losses to execution.
    for finding in report["findings"]:
        text = finding["observation"].lower()
        assert "caused the loss" not in text
        assert "execution caused" not in text


def test_execution_is_omitted_when_not_requested(repo):
    _seed_execution(repo, model="MODEL_1", n=12)
    report = ev.build_evaluation_report(
        repo, as_of_utc=EXEC_T0 + timedelta(hours=2),
        environments=("broker",), include_execution=False, use_cache=False)
    broker = _evaluation(report, "broker", "MODEL_1", "execution")
    assert broker["metrics"]["applicable"] is False
    source = next(s for s in report["evidence_sources"]
                  if s["module"] == "trading.execution_intelligence")
    assert source["status"] == "unavailable"


# --------------------------------------------------------------------------- #
# 9. Historical period comparisons
# --------------------------------------------------------------------------- #
def test_period_comparison_evaluates_both_periods_independently(repo):
    day1 = datetime(2026, 1, 5, 14, 0)
    day2 = datetime(2026, 1, 6, 14, 0)
    for i in range(30):
        entry = day1 + timedelta(minutes=10 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="WIN", pnl_r=2.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=5),
                   fingerprint=f"pa-{i}")
        entry2 = day2 + timedelta(minutes=10 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="LOSS", pnl_r=-1.0, entry_time=entry2,
                   exit_time=entry2 + timedelta(minutes=5),
                   fingerprint=f"pb-{i}")
    repo.session.commit()
    comparison = ev.compare_periods(
        repo, period_a=(datetime(2026, 1, 5, 0, 0), datetime(2026, 1, 6, 0, 0)),
        period_b=(datetime(2026, 1, 6, 0, 0), datetime(2026, 1, 7, 0, 0)),
        models=("MODEL_1",), environments=("paper",), include_execution=False)
    row = comparison["models_compared"]["paper"]["MODEL_1"]
    assert row["period_a"]["n_trades"] == 30
    assert row["period_b"]["n_trades"] == 30
    assert row["period_a"]["metrics"]["expectancy_r"] == 2.0
    assert row["period_b"]["metrics"]["expectancy_r"] == -1.0
    assert row["delta"]["expectancy_r_a_minus_b"] == 3.0
    assert row["tests"]["significant_realised_r"] is True
    assert row["tests"]["permutation"]["p_value_holm"] < 0.05
    assert row["classification"] == C.STATISTICAL_OBSERVATION
    # Per-dimension comparisons are independently calculated.
    by_inst = comparison["by_instrument"]["paper"]["MODEL_1"]
    assert by_inst[0]["key"] == "EURUSD"
    assert by_inst[0]["period_a"]["n_trades"] == 30
    assert by_inst[0]["period_b"]["n_trades"] == 30


def test_period_comparison_reports_insufficient_when_a_period_is_small(repo):
    day1 = datetime(2026, 1, 5, 14, 0)
    for i in range(35):
        entry = day1 + timedelta(minutes=10 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="WIN", pnl_r=1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=5),
                   fingerprint=f"only-a-{i}")
    repo.session.commit()
    comparison = ev.compare_periods(
        repo, period_a=(datetime(2026, 1, 5, 0, 0), datetime(2026, 1, 6, 0, 0)),
        period_b=(datetime(2026, 1, 7, 0, 0), datetime(2026, 1, 8, 0, 0)),
        models=("MODEL_1",), environments=("paper",), include_execution=False)
    row = comparison["models_compared"]["paper"]["MODEL_1"]
    assert row["period_a"]["n_trades"] == 35
    assert row["period_b"]["n_trades"] == 0
    assert row["classification"] == C.INSUFFICIENT_EVIDENCE
    assert row["tests"] is None


def test_period_comparison_validates_bounds(repo):
    with pytest.raises(ValueError):
        ev.compare_periods(
            repo, period_a=(datetime(2026, 1, 6, 0, 0),
                            datetime(2026, 1, 5, 0, 0)),
            period_b=(datetime(2026, 1, 7, 0, 0),
                      datetime(2026, 1, 8, 0, 0)))
    with pytest.raises(ValueError):
        ev.compare_periods(
            repo, period_a=(None, datetime(2026, 1, 6, 0, 0)),
            period_b=(datetime(2026, 1, 7, 0, 0),
                      datetime(2026, 1, 8, 0, 0)))


def test_api_returns_period_comparison_when_compare_period_supplied(repo):
    day1 = datetime(2026, 1, 5, 14, 0)
    for i in range(15):
        entry = day1 + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="WIN", pnl_r=2.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=10),
                   fingerprint=f"api-pa-{i}")
    for i in range(15):
        entry = day1 + timedelta(days=1, minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="LOSS", pnl_r=-1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=10),
                   fingerprint=f"api-pb-{i}")
    repo.session.commit()
    client = admin_client(repo)
    response = client.get(
        PATH + "?model=MODEL_1&environment=paper&include_execution=0"
               "&date_from=2026-01-05&date_to=2026-01-05"
               "&compare_from=2026-01-06&compare_to=2026-01-06")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["available"] is True
    assert "comparison" in payload
    row = payload["comparison"]["models_compared"]["paper"]["MODEL_1"]
    assert row["period_a"]["n_trades"] == 15
    assert row["period_b"]["n_trades"] == 15
    assert response.headers["Cache-Control"] == "no-store"
    # Partial compare parameters are refused.
    bad = client.get(PATH + "?model=MODEL_1&date_from=2026-01-05"
                            "&date_to=2026-01-05&compare_from=2026-01-06")
    assert bad.status_code == 400
    assert bad.get_json()["reason"] == "invalid_compare_period"


# --------------------------------------------------------------------------- #
# 10. Small sample handling
# --------------------------------------------------------------------------- #
def test_small_sample_is_insufficient_evidence_not_a_performance_verdict(repo):
    seed_many_paper(repo, 29, model="MODEL_1", wins=25)
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "model")
    classes = dim["finding_classes"]
    assert C.INSUFFICIENT_EVIDENCE in classes
    assert C.STATISTICAL_OBSERVATION not in classes
    assert dim["metrics"]["evidence_gate_passed"] is False
    assert dim["metrics"]["verified_closed_trades"] == 29
    # No finding claims profitability.
    for finding in report["findings"]:
        assert "profitable" not in finding["observation"].lower().replace(
            "no profitable", "").replace("not profitable", "")


def test_evidence_gate_blocks_comparisons_below_thirty_trades(repo):
    # 25 trades in each of two instruments: slices >= 10 but below the gate.
    _seed_by_asset(repo, asset="EURUSD", n=13, win=True)
    _seed_by_asset(repo, asset="GBPUSD", n=12, win=False)
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "instrument")
    assert dim["metrics"]["pairwise_comparisons"] == []
    assert any("evidence gate is not met" in f["observation"]
               for f in dim["findings"])


def test_low_completeness_blocks_performance_verdict(repo):
    # 35 closed trades plus enough incomplete outcomes to drop completeness
    # below 80%. Incomplete paper rows are excluded with a stated reason.
    seed_many_paper(repo, 35, model="MODEL_1", wins=30)
    for i in range(12):
        sig = make_signal(repo, model="MODEL_1", fingerprint=f"incomplete-{i}")
        trade = make_paper_trade(repo, sig, outcome="WIN", pnl_r=2.0,
                                 reason="model2_paper_forward_test_no_broker_order")
        trade.outcome = "WIN"
        trade.exit_time_utc = None  # incomplete: no exit time
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "model")
    assert dim["metrics"]["completeness_ratio"] < 0.8
    assert dim["metrics"]["evidence_gate_passed"] is False
    assert C.INSUFFICIENT_EVIDENCE in dim["finding_classes"]
    assert any(f["classification"] == C.DATA_QUALITY_WARNING
               and "completeness" in f["observation"].lower()
               for f in report["findings"])


# --------------------------------------------------------------------------- #
# 11. Statistical calculation correctness
# --------------------------------------------------------------------------- #
def test_bootstrap_ci_is_seeded_and_brackets_the_mean():
    values = [2.0, -1.0, 2.0, -1.0, 2.0, -1.0, 2.0, -1.0, 2.0, -1.0]
    first = stats.bootstrap_mean_ci(values, iterations=500, seed=42)
    second = stats.bootstrap_mean_ci(values, iterations=500, seed=42)
    assert first == second
    assert first["low"] <= 0.5 <= first["high"]
    assert first["method"] == "bootstrap_percentile"
    assert first["samples"] == 10
    assert stats.bootstrap_mean_ci([]) is None


def test_permutation_test_exact_and_monte_carlo():
    exact = stats.permutation_test_mean_diff([2.0] * 5, [-1.0] * 5,
                                             iterations=100, seed=1)
    assert exact["method"] == "exact_permutation"
    assert exact["observed_diff"] == 3.0
    assert exact["p_value"] < 0.05
    # Identical groups: no difference.
    same = stats.permutation_test_mean_diff([1.0, 2.0, 3.0], [1.0, 2.0, 3.0],
                                            iterations=100, seed=1)
    assert same["observed_diff"] == 0.0
    assert same["p_value"] == 1.0
    # Monte Carlo path for larger groups is seeded and deterministic.
    a = [2.0, 1.0, 3.0] * 10
    b = [-1.0, -2.0, -0.5] * 10
    mc1 = stats.permutation_test_mean_diff(a, b, iterations=500, seed=7)
    mc2 = stats.permutation_test_mean_diff(a, b, iterations=500, seed=7)
    assert mc1 == mc2
    assert mc1["method"] == "monte_carlo_permutation"
    assert mc1["p_value"] < 0.05
    assert stats.permutation_test_mean_diff([], [1.0]) is None


def test_fisher_exact_matches_known_values():
    # Classic 2x2 table [[3, 1], [1, 3]]: two-sided p = 0.485714...
    assert stats.fisher_exact_two_sided(3, 4, 1, 4) == round(34 / 70, 6)
    # Perfect separation with small samples: p = 2 / C(10, 5) = 2/252.
    assert stats.fisher_exact_two_sided(5, 5, 0, 5) == round(2 / 252, 6)
    assert stats.fisher_exact_two_sided(0, 0, 1, 5) is None


def test_holm_bonferroni_adjusts_and_preserves_order():
    raw = [0.01, 0.04, 0.03]
    adjusted = stats.holm_bonferroni(raw)
    assert adjusted == [0.03, 0.06, 0.06]
    assert stats.holm_bonferroni([]) == []
    assert stats.holm_bonferroni([0.5]) == [0.5]


def test_confidence_interval_computed_only_for_gated_slices(repo):
    # 20 + 15 trades: the model has 35 (>= 30, CI computed) while each
    # instrument slice is below 30 (no CI).
    _seed_by_asset(repo, asset="EURUSD", n=20, win=True)
    _seed_by_asset(repo, asset="GBPUSD", n=15, win=False)
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    model_metrics = _evaluation(report, "paper", "MODEL_1", "model")[
        "metrics"]
    assert model_metrics["expectancy_ci"] is not None
    inst = _evaluation(report, "paper", "MODEL_1", "instrument")
    for key in ("EURUSD", "GBPUSD"):
        slice_metrics = inst["metrics"]["slices"][key]["metrics"]
        assert slice_metrics["expectancy_ci"] is None


def test_report_is_deterministic_and_json_safe(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=25)
    repo.session.commit()
    first = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        as_of_utc=datetime(2026, 3, 1, 12, 0), include_execution=False,
        use_cache=False)
    second = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        as_of_utc=datetime(2026, 3, 1, 12, 0), include_execution=False,
        use_cache=False)
    assert json.dumps(ev.report_to_dict(first), sort_keys=True) == \
        json.dumps(ev.report_to_dict(second), sort_keys=True)
    # Finding IDs are unique and stable.
    ids = [f["finding_id"] for f in first["findings"]]
    assert len(ids) == len(set(ids))


# --------------------------------------------------------------------------- #
# 12. Evidence traceability
# --------------------------------------------------------------------------- #
def test_every_finding_has_required_fields_and_traceable_refs(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=25)
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    required = ("finding_id", "classification", "dimension", "model",
                "observation", "supporting_metrics", "sample_size",
                "evidence_refs", "limitations", "confidence",
                "confidence_basis")
    evidence_sections = {f"evaluations:paper:MODEL_1:{d}"
                         for d in ("model", "instrument", "session",
                                   "direction", "regime", "execution")}
    evidence_sections.update({"sample_sizes:paper:MODEL_1",
                              "data_quality:paper",
                              "model_comparisons:paper"})
    for finding in report["findings"]:
        for field in required:
            assert field in finding, (finding.get("finding_id"), field)
        assert finding["classification"] in C.FINDING_CLASSES
        assert finding["confidence"] in C.CONFIDENCE_LEVELS
        assert finding["evidence_refs"]
        assert finding["limitations"]
        for ref in finding["evidence_refs"]:
            assert ref in evidence_sections or ref.startswith(
                "evidence_sources:"), ref
    # Every finding appears in exactly one classification bucket.
    bucketed = [fid for ids in report["findings_by_classification"].values()
                for fid in ids]
    assert sorted(bucketed) == sorted(f["finding_id"]
                                      for f in report["findings"])
    # Only the five documented classifications are used.
    assert set(report["findings_by_classification"]) == set(C.FINDING_CLASSES)


def test_only_the_five_documented_classifications_are_used(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=25)
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    assert {f["classification"] for f in report["findings"]} <= set(
        C.FINDING_CLASSES)
    assert report["methodology"]["finding_classifications"] == list(
        C.FINDING_CLASSES)


def test_hypothesis_is_never_presented_as_verified(repo):
    # 35 losing trades: negative expectancy hypothesis is raised, never a
    # verified profitability claim.
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    hypotheses = [f for f in report["findings"]
                  if f["classification"] == C.HYPOTHESIS]
    assert hypotheses
    for finding in hypotheses:
        assert finding["confidence"] == C.CONFIDENCE_LOW
        assert any("hypothesis" in l.lower() for l in finding["limitations"])


# --------------------------------------------------------------------------- #
# 13. Invalid filter handling
# --------------------------------------------------------------------------- #
def test_validation_rejects_invalid_arguments(repo):
    with pytest.raises(ValueError):
        ev.build_evaluation_report(repo, models=("MODEL_9",))
    with pytest.raises(ValueError):
        ev.build_evaluation_report(repo, environments=("live",))
    with pytest.raises(ValueError):
        ev.build_evaluation_report(repo, timeframe="M1")
    with pytest.raises(ValueError):
        ev.build_evaluation_report(repo, instrument="../../etc")
    with pytest.raises(ValueError):
        ev.build_evaluation_report(repo, session="ny_midnight")
    with pytest.raises(ValueError):
        ev.build_evaluation_report(repo, direction="sideways")
    with pytest.raises(ValueError):
        ev.build_evaluation_report(repo, regime="bullish")
    with pytest.raises(ValueError):
        ev.build_evaluation_report(
            repo, date_from=datetime(2026, 1, 10),
            date_to=datetime(2026, 1, 5))


def test_api_filters_and_validation(repo):
    seed_many_paper(repo, 35, model="MODEL_3", wins=20)
    repo.session.commit()
    admin = admin_client(repo)
    payload = admin.get(
        PATH + "?model=MODEL_3&environment=paper&instrument=EURUSD"
               "&session=ny_am&direction=buy&regime=trending"
               "&timeframe=H1&include_execution=0&as_of=2026-02-01").get_json()
    assert payload["available"] is True
    assert payload["filters"]["model"] == "MODEL_3"
    assert payload["filters"]["environment"] == "paper"
    assert payload["filters"]["instrument"] == "EURUSD"
    assert payload["filters"]["session"] == "ny_am"
    assert payload["filters"]["direction"] == "buy"
    assert payload["filters"]["regime"] == "trending"
    assert payload["filters"]["timeframe"] == "H1"
    assert payload["filters"]["include_execution"] is False
    assert list(payload["report"]["evaluations"]["paper"]) == ["MODEL_3"]
    for query, reason in (
        ("?model=MODEL_9", "invalid_model"),
        ("?environment=live", "invalid_environment"),
        ("?instrument=../../etc", "invalid_instrument"),
        ("?session=nope", "invalid_session"),
        ("?direction=sideways", "invalid_direction"),
        ("?regime=bullish", "invalid_regime"),
        ("?timeframe=M1", "invalid_timeframe"),
        ("?as_of=garbage", "invalid_as_of"),
        ("?include_execution=maybe", "invalid_include_execution"),
        ("?refresh=maybe", "invalid_refresh"),
        ("?date_from=garbage", "invalid_date_from"),
        ("?date_to=2026-13-40", "invalid_date_to"),
        ("?date_from=2026-01-10&date_to=2026-01-05", "invalid_date_range"),
        ("?compare_from=2026-01-01&compare_to=2026-01-02",
         "missing_period_a"),
        ("?date_from=2026-01-01&date_to=2026-01-02"
         "&compare_from=2026-01-05&compare_to=2026-01-04",
         "invalid_compare_range"),
    ):
        bad = admin.get(PATH + query)
        assert bad.status_code == 400, query
        assert bad.get_json()["reason"] == reason, query
        assert bad.headers["Cache-Control"] == "no-store"


def test_api_failed_read_returns_unavailable(repo, monkeypatch):
    admin = admin_client(repo)

    def failed_read(*_args, **_kwargs):
        raise OperationalError("read", {}, RuntimeError("fixture unreadable"))

    monkeypatch.setattr(repo, "trade_outcomes", failed_read)
    response = admin.get(PATH)
    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store"
    assert response.get_json() == {"available": False,
                                   "reason": "evaluation_unavailable"}


# --------------------------------------------------------------------------- #
# 14. API authentication
# --------------------------------------------------------------------------- #
def test_api_is_admin_only_and_no_store(repo):
    app = create_app(settings=_settings(), repository=repo, setup_db=False,
                     jobs=_FakeJobs())
    anon = app.test_client()
    assert anon.get(PATH).status_code == 401
    customer = app.test_client()
    _sign_in(customer, repo, role=models.ROLE_CLIENT)
    assert customer.get(PATH).status_code == 403
    admin = app.test_client()
    _sign_in(admin, repo, username="eval-admin")
    response = admin.get(PATH)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["filters"]["model"] is None
    assert payload["filters"]["timeframe"] == ev.DEFAULT_REGIME_TIMEFRAME
    assert payload["report"]["models_examined"] == list(ev.MODELS)
    assert payload["report"]["methodology"]["modifies_trading_behaviour"] is False
    assert payload["report"]["methodology"]["writes_to_database"] is False
    assert payload["report"]["methodology"]["network_calls"] is False
    assert payload["report"]["methodology"]["runs_backtests"] is False
    # GET only.
    for verb in ("post", "put", "patch", "delete"):
        assert getattr(admin, verb)(PATH).status_code == 405


def test_route_is_registered_alongside_existing_routes(repo):
    app = create_app(settings=_settings(), repository=repo, setup_db=False,
                     jobs=_FakeJobs())
    rules = {str(rule) for rule in app.url_map.iter_rules()}
    assert PATH in rules
    for existing in ("/api/research",
                     "/api/execution-intelligence",
                     "/api/intelligence/regime",
                     "/api/performance/monitor",
                     "/api/execution-monitoring"):
        assert existing in rules


# --------------------------------------------------------------------------- #
# 15. Read-only guarantees
# --------------------------------------------------------------------------- #
def test_evaluation_is_read_only_no_session_writes(repo, monkeypatch):
    seed_many_paper(repo, 35, model="MODEL_1", wins=20)
    repo.session.commit()
    admin = admin_client(repo)

    def _no_commit():
        raise AssertionError("evaluation must never write")

    monkeypatch.setattr(repo.session, "commit", _no_commit)
    response = admin.get(PATH + "?include_execution=0")
    assert response.status_code == 200


def test_evaluation_does_not_create_or_change_trading_records(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=20)
    repo.session.commit()
    before = {
        "signals": repo.session.query(models.Signal).count(),
        "trades": repo.session.query(models.Trade).count(),
        "outcomes": repo.session.query(models.TradeOutcome).count(),
        "backtests": repo.session.query(models.Backtest).count(),
        "backtest_trades": repo.session.query(models.BacktestTrade).count(),
    }
    ev.build_evaluation_report(repo, include_execution=False, use_cache=False)
    after = {
        "signals": repo.session.query(models.Signal).count(),
        "trades": repo.session.query(models.Trade).count(),
        "outcomes": repo.session.query(models.TradeOutcome).count(),
        "backtests": repo.session.query(models.Backtest).count(),
        "backtest_trades": repo.session.query(models.BacktestTrade).count(),
    }
    assert before == after


def test_evaluation_modules_have_no_write_network_or_execution_surface():
    files = [ROOT / "market_intelligence" / "evaluation" / name
             for name in ("contracts.py", "engine.py", "stats.py", "__init__.py")]
    files.append(ROOT / "app" / "strategy_evaluation_api.py")
    forbidden_names = {
        "prepare_broker_submission", "append_execution_event",
        "save_broker_observations", "order_send", "initialize",
        "save_trade_outcome", "sync_broker_outcomes", "sync_paper_outcomes",
        "finalize_paper_trade", "simulate",
    }
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name):
                    assert func.id not in forbidden_names, (path.name, func.id)
                if isinstance(func, ast.Attribute):
                    base = func.value
                    if isinstance(base, ast.Name) and base.id in {
                            "session", "requests", "urllib", "mt5"}:
                        assert func.attr not in {
                            "add", "commit", "flush", "merge", "delete",
                            "get", "post", "initialize", "order_send",
                        }, (path.name, base.id, func.attr)
        text = path.read_text(encoding="utf-8")
        assert "import requests" not in text
        assert "import MetaTrader5" not in text
        assert "trading.db" not in text
        assert "dotenv" not in text


def test_no_trading_module_imports_the_evaluation_package():
    for path in sorted((ROOT / "trading").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "market_intelligence.evaluation" not in text, path.name
    for rel in ("scanner.py", "runner.py", "config.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "market_intelligence.evaluation" not in text
        assert "strategy_evaluation_api" not in text


def test_evaluation_modules_do_not_import_execution_or_mt5_modules():
    forbidden = ("trading.executor", "trading.mt5_client",
                 "trading.risk_manager", "trading.risk_limits",
                 "trading.reconciliation", "trading.model2", "trading.model3",
                 "trading.strategy", "trading.signal_engine", "scanner",
                 "MetaTrader5", "requests", "urllib", "httpx", "openai",
                 "anthropic")
    # ``trading.model2_sessions`` is the shared session-key table (windows
    # borrowed from trading.sessions), not the Model 2 strategy; it is the
    # only read-only Model 2 module the engine imports.
    allowed = {"trading.model2_sessions"}
    for path in (ROOT / "market_intelligence" / "evaluation" / "engine.py",
                 ROOT / "market_intelligence" / "evaluation" / "contracts.py",
                 ROOT / "market_intelligence" / "evaluation" / "stats.py",
                 ROOT / "app" / "strategy_evaluation_api.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module)
                names.update(f"{node.module}.{alias.name}"
                             for alias in node.names)
        for name in names - allowed:
            for bad in forbidden:
                assert bad not in name, (path.name, name)


def test_evaluation_does_not_change_model2_holds_or_settings(repo):
    report = ev.build_evaluation_report(
        repo, include_execution=False, use_cache=False)
    assert report["methodology"]["model2_q03_q11_holds_preserved"] is True
    assert report["methodology"]["strategy_or_execution_changes"] is False
    assert report["methodology"]["optimisation_or_auto_apply"] is False
    from trading import model2_policy
    assert model2_policy.execution_blockers()


def test_tasks_one_to_five_modules_still_present():
    for rel in ("trading/outcomes.py", "trading/monitor.py",
                "market_intelligence/regime/service.py",
                "trading/execution_intelligence.py",
                "market_intelligence/research/engine.py",
                "app/research_api.py",
                "docs/PHASE_4_TASK2_MONITOR.md",
                "docs/PHASE_4_TASK_3_MARKET_INTELLIGENCE.md",
                "docs/PHASE_4_TASK_4_EXECUTION_INTELLIGENCE.md",
                "docs/PHASE_4_TASK_5_AI_RESEARCH_AGENT.md"):
        assert (ROOT / rel).exists(), rel


# --------------------------------------------------------------------------- #
# 16. Cache correctness
# --------------------------------------------------------------------------- #
def test_cache_serves_repeated_requests_and_refresh_bypasses(repo, monkeypatch):
    seed_many_paper(repo, 35, model="MODEL_1", wins=20)
    repo.session.commit()
    admin = admin_client(repo)
    calls = {"n": 0}
    real_prepare = ev._prepare

    def counting_prepare(*args, **kwargs):
        calls["n"] += 1
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(ev, "_prepare", counting_prepare)
    first = admin.get(PATH + "?include_execution=0&as_of=2026-03-01T12:00:00Z")
    second = admin.get(PATH + "?include_execution=0&as_of=2026-03-01T12:00:00Z")
    assert first.status_code == second.status_code == 200
    assert calls["n"] == 1
    refreshed = admin.get(
        PATH + "?include_execution=0&as_of=2026-03-01T12:00:00Z&refresh=1")
    assert refreshed.status_code == 200
    assert calls["n"] == 2
    # A different filter is a different cache entry.
    admin.get(PATH + "?model=MODEL_2&include_execution=0"
                   "&as_of=2026-03-01T12:00:00Z")
    assert calls["n"] == 3


def test_cache_key_separates_filters_and_is_bounded(repo, monkeypatch):
    seed_many_paper(repo, 35, model="MODEL_1", wins=20)
    repo.session.commit()
    calls = {"n": 0}
    real_prepare = ev._prepare

    def counting_prepare(*args, **kwargs):
        calls["n"] += 1
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(ev, "_prepare", counting_prepare)
    ev.build_evaluation_report(repo, include_execution=False,
                               as_of_utc=datetime(2026, 3, 1, 12, 0))
    ev.build_evaluation_report(repo, include_execution=True,
                               as_of_utc=datetime(2026, 3, 1, 12, 0))
    ev.build_evaluation_report(repo, models=("MODEL_2",),
                               include_execution=False,
                               as_of_utc=datetime(2026, 3, 1, 12, 0))
    ev.build_evaluation_report(repo, instrument="EURUSD",
                               include_execution=False,
                               as_of_utc=datetime(2026, 3, 1, 12, 0))
    ev.build_evaluation_report(repo, direction="buy",
                               include_execution=False,
                               as_of_utc=datetime(2026, 3, 1, 12, 0))
    assert calls["n"] == 5
    assert ev.cache_info()["entries"] <= ev.CACHE_MAX_ENTRIES
    # Bounded size: more distinct entries evict the oldest.
    for i in range(ev.CACHE_MAX_ENTRIES + 3):
        ev.build_evaluation_report(
            repo, include_execution=False,
            as_of_utc=datetime(2026, 3, 1, 12, 0) + timedelta(days=i))
    assert ev.cache_info()["entries"] <= ev.CACHE_MAX_ENTRIES


def test_cache_ttl_expires(repo, monkeypatch):
    seed_many_paper(repo, 35, model="MODEL_1", wins=20)
    repo.session.commit()
    clock = {"now": 1000.0}
    monkeypatch.setattr(ev.time, "monotonic", lambda: clock["now"])
    ev.build_evaluation_report(repo, include_execution=False,
                               as_of_utc=datetime(2026, 3, 1, 12, 0))
    assert ev.cache_info()["entries"] == 1
    clock["now"] += ev.CACHE_TTL_SECONDS + 1
    ev.build_evaluation_report(repo, include_execution=False,
                               as_of_utc=datetime(2026, 3, 1, 12, 0))
    # The expired entry was replaced with a fresh one.
    assert ev.cache_info()["entries"] == 1


# --------------------------------------------------------------------------- #
# 17. Empty database handling
# --------------------------------------------------------------------------- #
def test_empty_database_returns_honest_insufficient_evidence(repo):
    report = ev.build_evaluation_report(repo, include_execution=False,
                                        use_cache=False)
    for env in ev.ENVIRONMENTS:
        for model in ev.MODELS:
            dim = _evaluation(report, env, model, "model")
            assert dim["metrics"]["verified_closed_trades"] == 0
            assert dim["finding_classes"] == [C.INSUFFICIENT_EVIDENCE]
    assert report["confidence_and_limitations"]["level"] == \
        C.CONFIDENCE_NOT_ASSESSABLE
    assert report["sample_sizes"]["paper"]["MODEL_1"][
        "closed_verified_trades"] == 0


def test_empty_database_api_returns_200_with_empty_report(repo):
    admin = admin_client(repo)
    response = admin.get(PATH + "?include_execution=0")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["report"]["findings"]


# --------------------------------------------------------------------------- #
# 18. Missing and incomplete data
# --------------------------------------------------------------------------- #
def test_incomplete_outcomes_are_disclosed_and_lower_completeness(repo):
    seed_paper(repo, model="MODEL_2", outcome="WIN", pnl_r=2.0,
               fingerprint="good-1")
    for i in range(4):
        sig = make_signal(repo, model="MODEL_2",
                          fingerprint=f"incomplete-{i}")
        trade = make_paper_trade(repo, sig, outcome="WIN", pnl_r=2.0,
                                 reason="model2_paper_forward_test_no_broker_order")
        trade.exit_time_utc = None
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_2",),
        include_execution=False, use_cache=False)
    quality = report["data_quality"]["paper"]
    assert quality["exclusion_categories"]["incomplete"] == 4
    assert quality["completeness_ratio"] < 1.0
    assert any(f["classification"] == C.DATA_QUALITY_WARNING
               and "incomplete or ambiguous" in f["observation"]
               for f in report["findings"])


def test_missing_attribution_is_disclosed_not_folded_into_a_model(repo):
    # A paper record with missing asset attribution still counts in model
    # metrics but forms no instrument slice.
    sig = make_signal(repo, model="MODEL_3", asset="", fingerprint="no-asset")
    make_paper_trade(repo, sig, outcome="WIN", pnl_r=2.0, asset="")
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_3",),
        include_execution=False, use_cache=False)
    model_metrics = _evaluation(report, "paper", "MODEL_3", "model")[
        "metrics"]
    assert model_metrics["verified_closed_trades"] == 1
    assert model_metrics["missing_asset_attribution"] == 1
    inst = _evaluation(report, "paper", "MODEL_3", "instrument")
    assert inst["metrics"]["slices"] == {}
    assert inst["metrics"]["missing_attribution_excluded"] == 1
    assert any(f["classification"] == C.DATA_QUALITY_WARNING
               and "lack asset attribution" in f["observation"]
               for f in report["findings"])


def test_unsettled_paper_rows_are_disclosed_as_not_settled(repo):
    sig = make_signal(repo, model="MODEL_2", fingerprint="unsettled-1")
    make_paper_trade(repo, sig, outcome="OPEN", pnl_r=0.0,
                     reason="model2_paper_forward_test_no_broker_order")
    repo.session.commit()
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_2",),
        include_execution=False, use_cache=False)
    quality = report["data_quality"]["paper"]
    assert quality["exclusion_categories"]["still_open"] >= 1
    assert _evaluation(report, "paper", "MODEL_2", "model")[
        "metrics"]["verified_closed_trades"] == 0


# --------------------------------------------------------------------------- #
# Review-fix regression tests
# --------------------------------------------------------------------------- #
def test_period_comparison_rejects_overlapping_periods(repo):
    # Overlapping periods would share trades and break test independence.
    with pytest.raises(ValueError):
        ev.compare_periods(
            repo, period_a=(datetime(2026, 1, 5, 0, 0),
                            datetime(2026, 1, 7, 0, 0)),
            period_b=(datetime(2026, 1, 6, 0, 0),
                      datetime(2026, 1, 8, 0, 0)))
    # Adjacent half-open periods are allowed (no shared trades).
    day1 = datetime(2026, 1, 5, 14, 0)
    for i in range(12):
        entry = day1 + timedelta(minutes=10 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="WIN", pnl_r=1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=5),
                   fingerprint=f"adj-a-{i}")
    repo.session.commit()
    comparison = ev.compare_periods(
        repo, period_a=(datetime(2026, 1, 5, 0, 0), datetime(2026, 1, 6, 0, 0)),
        period_b=(datetime(2026, 1, 6, 0, 0), datetime(2026, 1, 7, 0, 0)),
        models=("MODEL_1",), environments=("paper",), include_execution=False)
    row = comparison["models_compared"]["paper"]["MODEL_1"]
    assert row["period_a"]["n_trades"] == 12
    assert row["period_b"]["n_trades"] == 0


def test_api_rejects_overlapping_compare_periods(repo):
    admin = admin_client(repo)
    bad = admin.get(
        PATH + "?model=MODEL_1&environment=paper&include_execution=0"
               "&date_from=2026-01-05&date_to=2026-01-07"
               "&compare_from=2026-01-06&compare_to=2026-01-08")
    assert bad.status_code == 400
    assert bad.get_json()["reason"] == "overlapping_compare_periods"


def test_api_comparison_response_is_json_serialisable(repo):
    # Comparison datetimes must be converted exactly like report datetimes.
    admin = admin_client(repo)
    response = admin.get(
        PATH + "?model=MODEL_1&environment=paper&include_execution=0"
               "&date_from=2026-01-05&date_to=2026-01-05"
               "&compare_from=2026-01-06&compare_to=2026-01-06")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["comparison"]["period_a"]["date_from_utc"].endswith("Z")


def test_cache_hit_marks_cached_flag_without_mutating_stored_report(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=20)
    repo.session.commit()
    first = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, as_of_utc=datetime(2026, 3, 1, 12, 0))
    assert first["filters"]["cached"] is False
    second = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, as_of_utc=datetime(2026, 3, 1, 12, 0))
    assert second["filters"]["cached"] is True
    # The stored report object was not mutated by the hit.
    assert first["filters"]["cached"] is False


def test_regime_history_coverage_and_short_history_limitation(tmp_path, repo):
    root = tmp_path / "history"
    root.mkdir()
    _seed_regime_trades(repo, root)
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    dim = _evaluation(report, "paper", "MODEL_1", "regime")
    coverage = dim["metrics"]["history_coverage"]
    assert "XAUUSD" in coverage
    assert coverage["XAUUSD"]["classified_bars"] > 0
    assert coverage["XAUUSD"]["first_classified_bar_close_utc"] is not None
    assert any("history_coverage" in l for l in dim["limitations"])


def test_methodology_discloses_non_independence_of_same_period_trades(repo):
    report = ev.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    assumptions = {
        name: report["methodology"]["statistical_methods"][name]["assumption"]
        for name in report["methodology"]["statistical_methods"]
    }
    assert all("clustering" in text or "correlated" in text
               for text in assumptions.values())
    assert any("effective sample size" in l
               for l in report["confidence_and_limitations"]["limitations"])


def test_date_bounds_require_naive_utc_datetimes(repo):
    from datetime import timezone
    # Non-datetime bounds raise ValueError (not TypeError).
    with pytest.raises(ValueError):
        ev.build_evaluation_report(repo, date_from="2026-01-05")
    # Timezone-aware bounds are refused: the engine works in naive UTC.
    with pytest.raises(ValueError):
        ev.build_evaluation_report(
            repo, date_from=datetime(2026, 1, 5, tzinfo=timezone.utc))
    with pytest.raises(ValueError):
        ev.compare_periods(
            repo,
            period_a=(datetime(2026, 1, 5, tzinfo=timezone.utc),
                      datetime(2026, 1, 6, tzinfo=timezone.utc)),
            period_b=(datetime(2026, 1, 7), datetime(2026, 1, 8)))
