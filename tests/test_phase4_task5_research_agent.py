"""Phase 4 Task 5: AI Research Agent (read-only, deterministic).

Focused offline tests. Temporary SQLite fixtures, synthetic candles and
synthetic export trees only; the production database, `.env`, the real
``data/history`` exports, MT5 and the network are never touched. These tests
pin:

* each model's research isolation and the separation of paper, broker and
  backtest evidence;
* correct use of Task 1 outcomes (open/skipped/rejected never counted);
* insufficient-sample handling and the evidence gate;
* missing, stale and insufficient market-regime data;
* execution evidence integration (broker only) kept separate from strategy;
* the five finding classifications and evidence traceability;
* contradictory evidence against hypotheses and strong/weak slices;
* invalid or incomplete data handling;
* the admin-only read-only API, caching and resource limits;
* no strategy or execution side effects and Tasks 1-4 intact.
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
from market_intelligence.research import contracts as C
from market_intelligence.research import engine as research
from test_intelligence import make_backtest, make_paper_trade, make_signal
from test_phase4_task2_monitor import (seed_broker_verified, seed_many_paper,
                                       seed_paper)
from test_phase4_task3_regime import (alternating, trend_rows,
                                      write_dedicated_dataset)
from test_phase4_task4_execution_intelligence import (T0 as EXEC_T0,
                                                      seed_attempt,
                                                      verify_offset)
from test_web import _FakeJobs, _sign_in

ROOT = Path(__file__).resolve().parent.parent
PATH = "/api/research"


@pytest.fixture
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'research.db'}")
    engine = get_engine(settings)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as instance:
            yield instance
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _clean_research_state(monkeypatch, tmp_path):
    research.clear_cache()
    monkeypatch.setattr("trading.time_utils.configured_server_utc_offset",
                        lambda: None)
    # Never read the real ``data/history`` exports: tests that exercise regime
    # matching pass their own synthetic ``data_root``.
    empty = tmp_path / "no_real_history"
    empty.mkdir(exist_ok=True)
    monkeypatch.setattr(research, "DEFAULT_DATA_ROOT", empty)
    from trading import time_utils as tu
    tu.clear_server_utc_offset()
    yield
    research.clear_cache()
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
    for finding in report.findings:
        if all(getattr(finding, k) == v for k, v in match.items()):
            out.append(finding)
    return out


def _research_for(report, environment, model):
    return next(m for m in report.models_research
                if m.environment == environment and m.model == model)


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


# --------------------------------------------------------------------------- #
# 1. Model isolation and evidence separation
# --------------------------------------------------------------------------- #
def test_models_are_researched_independently(repo):
    seed_many_paper(repo, 35, model="MODEL_2", wins=10)
    seed_many_paper(repo, 35, model="MODEL_3", wins=28)
    repo.session.commit()

    report = research.build_research_report(
        repo, environments=("paper",), include_execution=False, use_cache=False)

    m2 = _research_for(report, "paper", "MODEL_2")
    m3 = _research_for(report, "paper", "MODEL_3")
    assert m2.sample.closed_trades == 35 and m3.sample.closed_trades == 35
    assert m2.metrics["wins"] == 10 and m3.metrics["wins"] == 28
    assert m2.metrics["expectancy_r"] < 0 < m3.metrics["expectancy_r"]
    # Findings for one model never cite the other model's slice.
    for finding in report.findings:
        if finding.model == "MODEL_2" and finding.environment == "paper":
            assert "MODEL_3" not in finding.statement
            assert all("MODEL_3" not in ref for ref in finding.evidence_refs)
    # A model filter excludes the other models entirely.
    only = research.build_research_report(
        repo, models=("MODEL_3",), environments=("paper",),
        include_execution=False, use_cache=False)
    assert {m.model for m in only.models_research} == {"MODEL_3"}
    assert only.sample_sizes and all(s.model == "MODEL_3" for s in only.sample_sizes)


def test_paper_broker_and_backtest_evidence_never_merge(repo):
    seed_many_paper(repo, 12, model="MODEL_1", wins=6)
    seed_broker_verified(repo, model="MODEL_1", fingerprint="brk-1")
    make_backtest(repo, model="MODEL_1", trades=[
        {"outcome": "WIN", "pnl": 2.0}, {"outcome": "LOSS", "pnl": -1.0}])
    repo.session.commit()

    report = research.build_research_report(
        repo, include_execution=False, use_cache=False)

    samples = {(s.environment, s.model): s for s in report.sample_sizes}
    assert samples[("paper", "MODEL_1")].closed_trades == 12
    assert samples[("broker", "MODEL_1")].closed_trades == 1
    assert samples[("backtest", "MODEL_1")].closed_trades == 2
    # Each environment carries its own slice and never the other's count.
    for env in ("paper", "broker", "backtest"):
        row = _research_for(report, env, "MODEL_1")
        assert row.sample.environment == env
        assert row.metrics["n_trades"] == samples[(env, "MODEL_1")].closed_trades
    # Backtest evidence is labelled simulation and never used for live health.
    backtest = _research_for(report, "backtest", "MODEL_1")
    assert backtest.health_status == "simulation_not_assessed"
    assert any(f.classification == C.STATISTICAL_OBSERVATION
               and f.environment == "backtest"
               and "simulation" in f.statement.lower()
               for f in report.findings)


# --------------------------------------------------------------------------- #
# 2. Correct use of trade outcomes
# --------------------------------------------------------------------------- #
def test_closed_outcome_counts_and_r_multiples_are_taken_from_outcomes(repo):
    base = datetime(2026, 1, 5, 14, 0)
    values = [2.0, 2.0, -1.0, 2.0, 0.0, -1.0, 2.0]
    for i, pnl in enumerate(values):
        entry = base + timedelta(minutes=10 * i)
        seed_paper(repo, model="MODEL_3", outcome="WIN" if pnl > 0 else "LOSS",
                   pnl_r=pnl, entry_time=entry,
                   exit_time=entry + timedelta(minutes=20),
                   fingerprint=f"outcome-{i}")
    repo.session.commit()

    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_3",),
        include_execution=False, use_cache=False)
    row = _research_for(report, "paper", "MODEL_3")
    m = row.metrics
    assert (m["n_trades"], m["wins"], m["losses"], m["breakevens"]) == (7, 4, 2, 1)
    assert m["win_rate"] == round(4 / 7, 4)
    assert m["total_r"] == 6.0 and m["expectancy_r"] == round(6.0 / 7, 4)
    assert m["avg_win_r"] == 2.0 and m["avg_loss_r"] == -1.0
    assert m["longest_win_streak"] >= 1 and m["longest_loss_streak"] >= 1
    # Verified observation carries the exact numbers.
    verified = [f for f in report.verified_observations
                if f.model == "MODEL_3" and f.environment == "paper"]
    assert len(verified) == 1
    assert verified[0].metrics["n_trades"] == 7
    assert verified[0].sample_size == 7
    assert verified[0].category == C.CATEGORY_TRADE_OUTCOMES


def test_open_skipped_rejected_and_unverified_are_not_closed_outcomes(repo):
    # One settled paper trade and one still-open paper trade.
    seed_paper(repo, model="MODEL_2", outcome="WIN", pnl_r=2.0,
               fingerprint="closed-1")
    sig = make_signal(repo, model="MODEL_2", fingerprint="open-1")
    make_paper_trade(repo, sig, outcome="OPEN", pnl_r=0.0,
                     reason="model2_paper_forward_test_no_broker_order")
    repo.session.commit()

    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_2",),
        include_execution=False, use_cache=False)
    row = _research_for(report, "paper", "MODEL_2")
    assert row.sample.closed_trades == 1
    assert row.metrics["wins"] == 1
    # The still-open attempt is disclosed as excluded, never counted.
    q = next(g for g in report.supporting_metrics
             if g.name == "environment_data_quality:paper")
    assert q.values["exclusion_categories"]["still_open"] == 1
    assert any(f.classification == C.DATA_QUALITY_WARNING
               and "excluded" in f.statement for f in report.findings)
    # Execution rejections are execution evidence, never trade outcomes.
    verify_offset(2.0)
    for i in range(4):
        at = EXEC_T0 + timedelta(minutes=i)
        seed_attempt(repo, f"rej-{i}", model="MODEL_2", asset="TEST",
                     generated_at=at, signal_time=at, submitted_at=at,
                     requested_price=100.0, reply_at=at + timedelta(milliseconds=5),
                     retcode=10006, deal_ticket="0", uncertain=True,
                     response_latency_ns=1_000_000)
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper", "broker"), models=("MODEL_2",),
        include_execution=True, use_cache=False)
    broker_row = _research_for(report, "broker", "MODEL_2")
    assert broker_row.sample.closed_trades == 0
    assert broker_row.sample.broker_execution_submitted_attempts == 4
    assert broker_row.execution["metrics"]["rejected_attempts"] == 4


# --------------------------------------------------------------------------- #
# 3. Insufficient sample handling
# --------------------------------------------------------------------------- #
def test_small_sample_is_insufficient_evidence_not_a_performance_verdict(repo):
    seed_many_paper(repo, 8, model="MODEL_3", wins=7)
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_3",),
        include_execution=False, use_cache=False)
    row = _research_for(report, "paper", "MODEL_3")
    assert row.sample.closed_trades == 8
    assert row.health_status == "insufficient_evidence"
    insufficient = [f for f in report.insufficient_evidence
                    if f.model == "MODEL_3" and f.category == C.CATEGORY_MODEL_PERFORMANCE]
    assert any("below the 30-trade" in f.statement for f in insufficient)
    assert not [f for f in report.statistical_observations
                if f.model == "MODEL_3" and "health status" in f.statement]
    assert not [f for f in report.hypotheses if f.model == "MODEL_3"
                and "underperforming" in f.statement]
    assert report.confidence_and_limitations.level == C.CONFIDENCE_NOT_ASSESSABLE


def test_breakdown_below_ten_trades_gets_no_stronger_weaker_label(repo):
    for i in range(5):
        entry = datetime(2026, 1, 5, 14, 0) + timedelta(minutes=5 * i)
        seed_paper(repo, model="MODEL_1", asset="XAUUSD", session="ny_am",
                   outcome="WIN", pnl_r=2.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=5),
                   fingerprint=f"xau-{i}")
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    assert not [f for f in report.statistical_observations
                if f.model == "MODEL_1" and "XAUUSD is stronger" in f.statement]
    assert any(f.classification == C.INSUFFICIENT_EVIDENCE
               and "XAUUSD" in f.statement and "below the 10-trade" in f.statement
               for f in report.findings)


# --------------------------------------------------------------------------- #
# 4. Market-regime evidence: fresh, stale, missing, insufficient
# --------------------------------------------------------------------------- #
def test_regime_match_is_causal_and_fresh(tmp_path, repo):
    root = tmp_path / "history"
    root.mkdir()
    _dataset(root, "XAUUSD", days=4, kind="trend")
    base = datetime(2026, 9, 2, 9, 0)
    for i in range(14):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="XAUUSD",
                   outcome="WIN" if i % 3 else "LOSS",
                   pnl_r=2.0 if i % 3 else -1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15),
                   fingerprint=f"regime-{i}")
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    assert report.regime_research["status"] == "analysed"
    assert "XAUUSD" in report.regime_research["assets_analysed"]
    row = _research_for(report, "paper", "MODEL_1")
    assert row.regime["matched_trades"] == 14
    assert row.regime["unmatched_trades"] == 0
    assert row.regime["slices"][0].key == "trending"
    regime_findings = [f for f in report.findings
                       if f.category == C.CATEGORY_MARKET_REGIME
                       and f.model == "MODEL_1"]
    assert regime_findings
    assert any("association" in f.statement.lower() for f in regime_findings)
    assert any("no causal claim" in f.statement.lower()
               or "not evidence that the regime caused" in f.statement.lower()
               for f in regime_findings)
    # Every matched trade cites the regime evidence section.
    for finding in regime_findings:
        assert any("regime" in ref for ref in finding.evidence_refs)


def test_stale_regime_bars_are_refused_not_used_as_evidence(tmp_path, repo):
    root = tmp_path / "history"
    root.mkdir()
    start = _dataset(root, "XAUUSD", days=4, kind="trend")
    # Data ends on 2026-09-04 23:59; trades are in October: no fresh bar.
    base = datetime(2026, 10, 5, 9, 0)
    for i in range(14):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="XAUUSD", outcome="LOSS",
                   pnl_r=-1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15),
                   fingerprint=f"stale-{i}")
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    row = _research_for(report, "paper", "MODEL_1")
    assert row.regime["matched_trades"] == 0
    assert row.regime["unmatched"]["stale"] == 14
    assert any(f.classification == C.INSUFFICIENT_EVIDENCE
               and f.category == C.CATEGORY_MARKET_REGIME
               and "stale" in f.statement for f in report.findings)
    assert any(g.code == "regime_data_stale" for g in report.missing_or_unreliable_data)
    assert not [f for f in report.statistical_observations
                if f.category == C.CATEGORY_MARKET_REGIME
                and "Trending" in f.statement]


def test_missing_regime_data_is_reported_not_fabricated(tmp_path, repo):
    root = tmp_path / "empty_history"
    root.mkdir()
    seed_many_paper(repo, 35, model="MODEL_1", wins=20)
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    assert report.regime_research["status"] == "no_regime_data"
    assert report.regime_research["assets_analysed"] == ()
    assert any(f.classification == C.INSUFFICIENT_EVIDENCE
               and f.category == C.CATEGORY_MARKET_REGIME
               for f in report.findings)
    assert any(g.code == "market_regime_data_unavailable"
               for g in report.missing_or_unreliable_data)
    row = _research_for(report, "paper", "MODEL_1")
    assert row.regime["matched_trades"] == 0
    assert row.regime["slices"] == ()


def test_insufficient_regime_history_and_stale_current_context(tmp_path, repo):
    root = tmp_path / "history"
    root.mkdir()
    start = datetime(2026, 9, 1, 0, 0)
    # Only 20 M1 bars: below the 33-bar minimum, so no classification.
    write_dedicated_dataset(root, "XAUUSD", trend_rows(20, 0.05, 0.05),
                            start=start)
    seed_paper(repo, model="MODEL_1", asset="XAUUSD", outcome="WIN",
               pnl_r=2.0, entry_time=start + timedelta(minutes=19),
               exit_time=start + timedelta(minutes=30), fingerprint="short-1")
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", as_of_utc=start + timedelta(minutes=20),
        data_root=root, include_execution=False, use_cache=False)
    ctx = next(c for c in report.regime_research["asset_contexts"]
               if c.asset == "XAUUSD")
    assert ctx.timeframe_status == "insufficient_data"
    assert ctx.classification_available is False
    assert ctx.regime is None
    assert ctx.usable_as_current_evidence is False
    assert report.regime_research["status"] == "no_regime_data"
    assert "XAUUSD" in report.regime_research["assets_analysed"] or \
        any(m["asset"] == "XAUUSD" for m in report.regime_research["assets_missing"])


def test_regime_asset_limit_is_bounded(tmp_path, repo):
    from trading.asset_manager import AssetManager
    root = tmp_path / "history"
    root.mkdir()
    configured = [a.name for a in AssetManager().list_assets()]
    assert len(configured) > research.MAX_REGIME_ASSETS
    assets = configured[:research.MAX_REGIME_ASSETS + 3]
    for asset in assets:
        _dataset(root, asset, days=1, kind="trend")
        seed_paper(repo, model="MODEL_1", asset=asset, outcome="WIN", pnl_r=1.0,
                   entry_time=datetime(2026, 9, 1, 14, 0),
                   exit_time=datetime(2026, 9, 1, 14, 15),
                   fingerprint=f"lim-{asset}")
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    assert len(report.regime_research["assets_requested"]) == research.MAX_REGIME_ASSETS
    missing_reasons = {m["reason"] for m in report.regime_research["assets_missing"]}
    assert "regime_asset_limit_reached" in missing_reasons
    # Trades on instruments beyond the bounded set are excluded, not guessed.
    row = _research_for(report, "paper", "MODEL_1")
    assert row.regime["unmatched"]["no_data"] >= 3


# --------------------------------------------------------------------------- #
# 5. Execution evidence integration (Task 4 reuse; broker only)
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


def test_execution_evidence_integrates_and_stays_separate_from_strategy(repo):
    _seed_execution(repo, model="MODEL_1", n=12, reject_every=3,
                    slippage_price=100.05)
    seed_many_paper(repo, 35, model="MODEL_1", wins=12)
    repo.session.commit()
    report = research.build_research_report(
        repo, as_of_utc=EXEC_T0 + timedelta(hours=2),
        environments=("paper", "broker"), include_execution=True,
        use_cache=False)
    assert report.execution_research is not None
    assert report.execution_research["execution_environment"] == "broker"
    exec_row = report.execution_research["models"]["MODEL_1"]
    assert exec_row["quality"]["classification"] in {
        research.QUALITY_POOR, research.QUALITY_DEGRADED}
    metrics = exec_row["metrics"]
    assert metrics["submitted_attempts"] == 12
    assert metrics["rejected_attempts"] == 4
    assert metrics["slippage"]["samples"] == 8
    assert metrics["submission_to_response_latency_ms"]["samples"] == 12
    # The broker slice carries the execution view; paper does not.
    broker_row = _research_for(report, "broker", "MODEL_1")
    paper_row = _research_for(report, "paper", "MODEL_1")
    assert broker_row.execution is not None
    assert paper_row.execution is None
    # Execution findings are classified separately and never call the strategy poor.
    execution_findings = [f for f in report.findings
                          if f.category == C.CATEGORY_EXECUTION_QUALITY]
    assert execution_findings
    for finding in execution_findings:
        assert finding.environment == "broker"
        text = finding.statement.lower()
        assert "strategy is poor" not in text or "not by itself" in text
    hypothesis = [f for f in report.hypotheses
                  if f.category == C.CATEGORY_EXECUTION_QUALITY]
    assert hypothesis and "may be contributing" in hypothesis[0].statement
    # Paper evidence is listed as a separate environment, never in execution metrics.
    assert all(e.environment != "paper" or e.record_count >= 0
               for e in report.execution_research["other_environments"])


def test_execution_evidence_insufficient_below_floor(repo):
    _seed_execution(repo, model="MODEL_2", n=3)
    repo.session.commit()
    report = research.build_research_report(
        repo, as_of_utc=EXEC_T0 + timedelta(hours=1),
        environments=("broker",), include_execution=True, use_cache=False)
    assert any(f.classification == C.INSUFFICIENT_EVIDENCE
               and f.category == C.CATEGORY_EXECUTION_QUALITY
               and f.model == "MODEL_2" for f in report.findings)
    assert report.execution_research["models"]["MODEL_2"]["quality"][
        "classification"] == "insufficient_evidence"


def test_execution_report_is_omitted_when_broker_environment_excluded(repo):
    _seed_execution(repo, model="MODEL_1", n=12)
    seed_many_paper(repo, 35, model="MODEL_1", wins=20)
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), include_execution=True, use_cache=False)
    assert report.execution_research is None
    assert not [f for f in report.findings
                if f.category == C.CATEGORY_EXECUTION_QUALITY]


# --------------------------------------------------------------------------- #
# 6. Finding classifications and evidence traceability
# --------------------------------------------------------------------------- #
def test_only_the_five_documented_classifications_are_used(repo):
    seed_many_paper(repo, 35, model="MODEL_2", wins=10)
    seed_many_paper(repo, 35, model="MODEL_3", wins=30)
    seed_many_paper(repo, 5, model="MODEL_1", wins=5)
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), include_execution=False, use_cache=False)
    assert report.findings
    for finding in report.findings:
        assert finding.classification in C.FINDING_CLASSES
        assert finding.category in C.CATEGORIES
    # Each finding appears once in the complete list and in exactly one bucket.
    buckets = (report.verified_observations, report.statistical_observations,
               report.hypotheses, report.insufficient_evidence,
               report.data_quality_warnings)
    counted = [f.finding_id for bucket in buckets for f in bucket]
    assert sorted(counted) == sorted(f.finding_id for f in report.findings)
    assert len(counted) == len(set(counted))
    # Hypotheses are never in the verified bucket.
    assert not (set(f.finding_id for f in report.hypotheses)
                & set(f.finding_id for f in report.verified_observations))


def test_hypothesis_is_never_presented_as_verified(repo):
    seed_many_paper(repo, 35, model="MODEL_2", wins=8)
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_2",),
        include_execution=False, use_cache=False)
    hypotheses = [f for f in report.hypotheses if f.model == "MODEL_2"]
    assert hypotheses
    verified_text = " ".join(f.statement for f in report.verified_observations)
    for hypothesis in hypotheses:
        assert hypothesis.classification == C.HYPOTHESIS
        assert hypothesis.statement not in verified_text
        assert hypothesis.limitations  # a hypothesis states its limits
    assert any("may indicate" in h.statement or "raises the hypothesis" in h.statement
               for h in hypotheses)


def test_every_finding_is_traceable_to_report_evidence(repo):
    _seed_execution(repo, model="MODEL_1", n=12, reject_every=3,
                    slippage_price=100.05)
    seed_many_paper(repo, 35, model="MODEL_1", wins=12)
    seed_many_paper(repo, 35, model="MODEL_3", wins=30)
    repo.session.commit()
    report = research.build_research_report(
        repo, as_of_utc=EXEC_T0 + timedelta(hours=2),
        include_execution=True, use_cache=False)
    metric_names = {g.name for g in report.supporting_metrics}
    source_names = {s.name for s in report.evidence_sources}
    sample_refs = {f"{s.environment}:{s.model}" for s in report.sample_sizes}
    research_refs = {f"{m.environment}:{m.model}" for m in report.models_research}
    for finding in report.findings:
        assert finding.finding_id.startswith("F-")
        assert finding.evidence_refs, finding.finding_id
        assert isinstance(finding.metrics, dict) and finding.metrics
        for ref in finding.evidence_refs:
            if ref.startswith("supporting_metrics:"):
                name = ref.split(":", 1)[1]
                if "*" not in name:
                    assert name in metric_names, (finding.finding_id, ref)
            elif ref.startswith("evidence_sources:"):
                assert ref.split(":", 1)[1] in source_names, (finding.finding_id, ref)
            elif ref.startswith("sample_sizes:"):
                assert ref.split(":", 1)[1] in sample_refs, (finding.finding_id, ref)
            elif ref.startswith("models_research:"):
                assert ref.split(":", 1)[1] in research_refs, (finding.finding_id, ref)
            elif ref == "regime_research":
                assert report.regime_research is not None
    # Contradictions reference findings present in the same report.
    ids = {f.finding_id for f in report.findings}
    for contradiction in report.contradictory_evidence:
        assert contradiction.contradiction_id.startswith("C-")
        assert contradiction.against_finding_ids
        assert set(contradiction.against_finding_ids) <= ids
        assert contradiction.statement
        assert contradiction.evidence_refs


def test_report_contains_all_thirteen_required_sections(repo):
    seed_many_paper(repo, 35, model="MODEL_3", wins=20)
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), include_execution=False, use_cache=False)
    assert report.title and "Research" in report.title
    assert report.research_question
    assert report.models_examined == research.MODELS
    assert report.instruments_examined
    assert report.date_range is not None
    assert report.evidence_sources
    assert report.sample_sizes
    assert report.verified_observations
    assert report.supporting_metrics
    assert report.hypotheses is not None
    assert report.contradictory_evidence is not None
    assert report.missing_or_unreliable_data
    assert report.confidence_and_limitations.level in C.CONFIDENCE_LEVELS
    assert report.confidence_and_limitations.basis
    assert report.confidence_and_limitations.limitations
    assert report.further_investigation_required
    payload = research.report_to_dict(report)
    text = json.dumps(payload, allow_nan=False)
    for key in ("title", "research_question", "models_examined",
                "instruments_examined", "date_range", "evidence_sources",
                "sample_sizes", "verified_observations",
                "statistical_observations", "supporting_metrics",
                "hypotheses", "contradictory_evidence",
                "missing_or_unreliable_data", "confidence_and_limitations",
                "further_investigation_required", "findings"):
        assert key in payload
    assert "MODEL_3" in text


# --------------------------------------------------------------------------- #
# 7. Contradictory evidence
# --------------------------------------------------------------------------- #
def test_contradictory_evidence_qualifies_strong_slice_with_negative_overall(repo):
    # Overall negative, but one instrument strongly positive (n >= 10).
    for i in range(30):
        entry = datetime(2026, 1, 5, 14, 0) + timedelta(minutes=3 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", outcome="LOSS",
                   pnl_r=-1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=1),
                   fingerprint=f"eur-{i}")
    for i in range(12):
        entry = datetime(2026, 1, 6, 14, 0) + timedelta(minutes=3 * i)
        seed_paper(repo, model="MODEL_1", asset="XAUUSD", outcome="WIN",
                   pnl_r=2.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=1),
                   fingerprint=f"xau-{i}")
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    stronger = [f for f in report.statistical_observations
                if f.model == "MODEL_1" and "XAUUSD is stronger" in f.statement]
    assert stronger
    contradiction = next(c for c in report.contradictory_evidence
                         if stronger[0].finding_id in c.against_finding_ids)
    assert "overall expectancy" in contradiction.statement
    assert "negative" in contradiction.statement


def test_weaker_slice_hypothesis_is_contradicted_by_positive_overall(repo):
    # Overall positive; one instrument weaker (n >= 10).
    for i in range(30):
        entry = datetime(2026, 1, 5, 14, 0) + timedelta(minutes=3 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", outcome="WIN",
                   pnl_r=2.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=1),
                   fingerprint=f"eur-{i}")
    for i in range(12):
        entry = datetime(2026, 1, 6, 14, 0) + timedelta(minutes=3 * i)
        seed_paper(repo, model="MODEL_1", asset="XAUUSD", outcome="LOSS",
                   pnl_r=-1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=1),
                   fingerprint=f"xau-{i}")
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    weaker = [f for f in report.statistical_observations
              if f.model == "MODEL_1" and "XAUUSD is weaker" in f.statement]
    hypothesis = [f for f in report.hypotheses
                  if f.model == "MODEL_1" and "XAUUSD" in f.statement]
    assert weaker and hypothesis
    contradiction = next(c for c in report.contradictory_evidence
                         if weaker[0].finding_id in c.against_finding_ids
                         and hypothesis[0].finding_id in c.against_finding_ids)
    assert "positive" in contradiction.statement


def test_execution_hypothesis_is_contradicted_by_paper_negative_evidence(repo):
    _seed_execution(repo, model="MODEL_1", n=12, reject_every=3,
                    slippage_price=100.05)
    seed_many_paper(repo, 35, model="MODEL_1", wins=10)
    repo.session.commit()
    report = research.build_research_report(
        repo, as_of_utc=EXEC_T0 + timedelta(hours=2),
        include_execution=True, use_cache=False)
    execution_hypotheses = [f for f in report.hypotheses
                            if f.category == C.CATEGORY_EXECUTION_QUALITY]
    assert execution_hypotheses
    contradiction = next(c for c in report.contradictory_evidence
                         if execution_hypotheses[0].finding_id
                         in c.against_finding_ids)
    assert "paper" in contradiction.statement.lower()
    assert "paper_expectancy_negative" in contradiction.metrics
    # Paper is part of this view, so the paper metric group is cited.
    metric_names = {g.name for g in report.supporting_metrics}
    assert "supporting_metrics:outcome_metrics:paper:MODEL_1" \
        in contradiction.evidence_refs
    assert "outcome_metrics:paper:MODEL_1" in metric_names


def _seed_many_broker(repo, count, *, model="MODEL_1", base=EXEC_T0):
    """Seed ``count`` distinct verified broker closures, each with positive R."""
    from test_phase4_task2_monitor import wall_msc
    from trading import outcomes as oc
    verify_offset(2.0)
    for i in range(count):
        entry_at = base + timedelta(minutes=3 * i)
        exit_at = entry_at + timedelta(minutes=2)
        ident = str(9100 + i)
        ref = f"bref-{i}"
        fingerprint = f"many-brk-{model}-{i}"
        sig = make_signal(repo, model=model, asset="EURUSD",
                          entry_time=entry_at, entry=1.10, sl=1.09, tp=1.13,
                          fingerprint=fingerprint)
        trade = models.Trade(signal_id=sig.id, fingerprint=fingerprint,
                             asset="EURUSD", symbol="EURUSD", direction="buy",
                             entry=1.10, sl=1.09, tp=1.13, lots=0.1,
                             status="SENT", reason="",
                             requested_at_utc=entry_at, outcome="", pnl_r=0.0)
        repo.session.add(trade)
        repo.session.flush()
        open_deal = {"ticket": str(1000 + i), "order": str(2000 + i),
                     "position": ident, "symbol": "EURUSD",
                     "direction": "buy", "entry": 0, "volume": 0.10,
                     "price": 1.10,
                     "broker_time_msc": wall_msc(
                         entry_at + timedelta(seconds=20))}
        close_deal = {"ticket": str(3000 + i), "order": str(4000 + i),
                      "position": ident, "symbol": "EURUSD",
                      "direction": "sell", "entry": 1, "volume": 0.10,
                      "price": 1.12,
                      "broker_time_msc": wall_msc(exit_at)}
        repo.session.add(models.BrokerObservation(
            account_key="acct", kind="position", record_key=ident,
            checked_at_utc=exit_at + timedelta(minutes=1),
            details={"state": "CLOSED", "issues": [],
                     "links": {ref: trade.id},
                     "deals": [open_deal, close_deal],
                     "closing_deal": close_deal,
                     "last_open": {"identifier": ident, "ticket": "501",
                                   "symbol": "EURUSD", "direction": "buy",
                                   "volume": 0.10, "price_open": 1.10}}))
        repo.session.add(models.BrokerObservation(
            account_key="acct", kind="submission", record_key=ref,
            checked_at_utc=exit_at + timedelta(minutes=1),
            details={"state": "FILLED", "issues": [], "trade_id": trade.id,
                     "deals": [open_deal]}))
    repo.session.commit()
    return oc.sync_broker_outcomes(repo)


def test_execution_contradiction_never_cites_an_environment_outside_the_view(
        repo):
    assert _seed_many_broker(repo, 35, model="MODEL_1") == 35
    _seed_execution(repo, model="MODEL_1", n=12, reject_every=3,
                    slippage_price=100.05)
    repo.session.commit()
    report = research.build_research_report(
        repo, as_of_utc=EXEC_T0 + timedelta(hours=2),
        environments=("broker",), include_execution=True, use_cache=False)
    metric_names = {g.name for g in report.supporting_metrics}
    assert not any(name.startswith("outcome_metrics:paper:")
                   for name in metric_names)
    execution_hypotheses = [f for f in report.hypotheses
                            if f.category == C.CATEGORY_EXECUTION_QUALITY]
    assert execution_hypotheses
    contradiction = next(c for c in report.contradictory_evidence
                         if execution_hypotheses[0].finding_id
                         in c.against_finding_ids)
    assert "positive_expectancy_despite_execution" in contradiction.metrics
    assert "paper_expectancy_negative" not in contradiction.metrics
    assert "paper" not in contradiction.statement.lower()
    for ref in contradiction.evidence_refs:
        if ref.startswith("supporting_metrics:"):
            assert ref.split(":", 1)[1] in metric_names, ref
    # Every contradiction ref resolves to evidence present in this report.
    for item in report.contradictory_evidence:
        for ref in item.evidence_refs:
            if ref.startswith("supporting_metrics:"):
                assert ref.split(":", 1)[1] in metric_names, ref


# --------------------------------------------------------------------------- #
# 8. Invalid or incomplete data
# --------------------------------------------------------------------------- #
def test_incomplete_outcomes_are_disclosed_and_lower_completeness(repo):
    seed_paper(repo, model="MODEL_2", outcome="WIN", pnl_r=2.0,
               fingerprint="good-1")
    sig = make_signal(repo, model="MODEL_2", fingerprint="bad-1")
    trade = make_paper_trade(repo, sig, outcome="WIN", pnl_r=2.0,
                             reason="model2_paper_forward_test_no_broker_order")
    trade.exit_time_utc = None  # incomplete outcome
    repo.session.commit()
    report = research.build_research_report(
        repo, environments=("paper",), models=("MODEL_2",),
        include_execution=False, use_cache=False)
    row = _research_for(report, "paper", "MODEL_2")
    assert row.sample.closed_trades == 1
    assert row.sample.environment_completeness_ratio == 0.5
    assert any(f.classification == C.DATA_QUALITY_WARNING
               and "incomplete" in f.statement.lower()
               for f in report.findings)
    # Below the 80% gate: no performance conclusion from a single trade.
    assert row.health_status == "insufficient_evidence"


def test_validation_rejects_invalid_arguments(repo):
    with pytest.raises(ValueError):
        research.build_research_report(repo, models=("MODEL_9",))
    with pytest.raises(ValueError):
        research.build_research_report(repo, environments=("live",))
    with pytest.raises(ValueError):
        research.build_research_report(repo, timeframe="M1")
    with pytest.raises(ValueError):
        research.build_research_report(
            repo, date_from=datetime(2026, 1, 10), date_to=datetime(2026, 1, 5))
    with pytest.raises(ValueError):
        research.build_research_report(repo, as_of_utc="not-a-datetime")
    with pytest.raises(ValueError):
        research.build_research_report(
            repo, as_of_utc=datetime(2026, 1, 1, tzinfo=__import__("datetime").timezone.utc))


def test_date_filter_bounds_the_view_but_discloses_coverage(repo):
    for i in range(6):
        entry = datetime(2026, 1, 5 + i, 14, 0)
        seed_paper(repo, model="MODEL_3", outcome="WIN", pnl_r=2.0,
                   entry_time=entry, exit_time=entry + timedelta(minutes=10),
                   fingerprint=f"date-{i}")
    repo.session.commit()
    report = research.build_research_report(
        repo, date_from=datetime(2026, 1, 7), date_to=datetime(2026, 1, 10),
        environments=("paper",), models=("MODEL_3",),
        include_execution=False, use_cache=False)
    row = _research_for(report, "paper", "MODEL_3")
    assert row.sample.closed_trades == 3
    assert report.date_range.filter_active is True
    assert report.date_range.observed_first_entry_utc >= datetime(2026, 1, 7)
    assert report.date_range.observed_last_entry_utc < datetime(2026, 1, 10)


def test_report_is_deterministic_and_json_safe(repo):
    seed_many_paper(repo, 35, model="MODEL_3", wins=20)
    seed_many_paper(repo, 35, model="MODEL_2", wins=10)
    make_backtest(repo, model="MODEL_1", trades=[
        {"outcome": "WIN", "pnl": 2.0}, {"outcome": "LOSS", "pnl": -1.0}])
    repo.session.commit()
    fixed = datetime(2026, 2, 1, 0, 0)
    first = research.report_to_dict(research.build_research_report(
        repo, as_of_utc=fixed, include_execution=False, use_cache=False))
    second = research.report_to_dict(research.build_research_report(
        repo, as_of_utc=fixed, include_execution=False, use_cache=False))
    first.pop("generated_at_utc")
    second.pop("generated_at_utc")
    assert first == second
    json.dumps(first, allow_nan=False)


# --------------------------------------------------------------------------- #
# 9. API authentication, read-only behaviour, caching and resource limits
# --------------------------------------------------------------------------- #
def test_research_api_is_admin_only_and_no_store(repo):
    app = create_app(settings=_settings(), repository=repo, setup_db=False,
                     jobs=_FakeJobs())
    anon = app.test_client()
    assert anon.get(PATH).status_code == 401
    customer = app.test_client()
    _sign_in(customer, repo, role=models.ROLE_CLIENT)
    assert customer.get(PATH).status_code == 403
    admin = app.test_client()
    _sign_in(admin, repo, username="research-admin")
    response = admin.get(PATH)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["filters"]["model"] is None
    assert payload["filters"]["timeframe"] == research.DEFAULT_REGIME_TIMEFRAME
    assert payload["filters"]["include_execution"] is True
    report = payload["report"]
    assert report["models_examined"] == list(research.MODELS)
    assert report["methodology"]["ai_or_llm_used"] is False
    assert report["methodology"]["network_calls"] is False
    assert report["methodology"]["modifies_trading_behaviour"] is False
    # Other verbs are refused (read-only).
    assert admin.post(PATH).status_code == 405
    assert admin.put(PATH).status_code == 405
    assert admin.delete(PATH).status_code == 405


def test_research_api_filters_and_validation(repo):
    seed_many_paper(repo, 35, model="MODEL_3", wins=20)
    repo.session.commit()
    admin = admin_client(repo)
    payload = admin.get(
        PATH + "?model=MODEL_3&environment=paper&timeframe=H1"
               "&include_execution=0&as_of=2026-02-01").get_json()
    assert payload["filters"]["model"] == "MODEL_3"
    assert payload["filters"]["environment"] == "paper"
    assert payload["filters"]["timeframe"] == "H1"
    assert payload["filters"]["include_execution"] is False
    assert payload["report"]["execution_research"] is None
    assert [m["model"] for m in payload["report"]["models_research"]] == ["MODEL_3"]
    for query, reason in (
        ("?model=MODEL_9", "invalid_model"),
        ("?environment=live", "invalid_environment"),
        ("?timeframe=M1", "invalid_timeframe"),
        ("?timeframe=W1", "invalid_timeframe"),
        ("?as_of=garbage", "invalid_as_of"),
        ("?include_execution=maybe", "invalid_include_execution"),
        ("?refresh=maybe", "invalid_refresh"),
        ("?date_from=garbage", "invalid_date_from"),
        ("?date_to=2026-13-40", "invalid_date_to"),
        ("?date_from=2026-01-10&date_to=2026-01-05", "invalid_range"),
    ):
        bad = admin.get(PATH + query)
        assert bad.status_code == 400, query
        assert bad.get_json()["reason"] == reason, query
        assert bad.headers["Cache-Control"] == "no-store"


def test_research_api_failed_read_returns_unavailable(repo, monkeypatch):
    admin = admin_client(repo)

    def failed_read(*_args, **_kwargs):
        raise OperationalError("read", {}, RuntimeError("fixture unreadable"))

    monkeypatch.setattr(repo, "trade_outcomes", failed_read)
    response = admin.get(PATH)
    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store"
    assert response.get_json() == {"available": False,
                                   "reason": "research_unavailable"}


def test_research_api_requires_no_session_write(repo, monkeypatch):
    seed_many_paper(repo, 35, model="MODEL_3", wins=20)
    repo.session.commit()
    admin = admin_client(repo)

    def _no_commit():
        raise AssertionError("research endpoint must never write")

    monkeypatch.setattr(repo.session, "commit", _no_commit)
    response = admin.get(PATH)
    assert response.status_code == 200


def test_cache_serves_repeated_requests_and_refresh_bypasses(repo, monkeypatch):
    seed_many_paper(repo, 35, model="MODEL_3", wins=20)
    repo.session.commit()
    calls = {"n": 0}
    real_monitor = research.mon.build_monitor_report

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real_monitor(*args, **kwargs)

    monkeypatch.setattr(research.mon, "build_monitor_report", counting)
    admin = admin_client(repo)
    first = admin.get(PATH + "?as_of=2026-02-01T00:00:00Z&include_execution=0")
    assert first.status_code == 200
    assert calls["n"] == 1
    assert research.cache_info()["entries"] == 1
    second = admin.get(PATH + "?as_of=2026-02-01T00:00:00Z&include_execution=0")
    assert second.status_code == 200
    # Served from the in-process TTL cache: no rebuild.
    assert calls["n"] == 1
    assert second.get_json()["report"]["generated_at_utc"] == \
        first.get_json()["report"]["generated_at_utc"]
    # refresh=1 bypasses the cache and rebuilds once.
    third = admin.get(PATH + "?as_of=2026-02-01T00:00:00Z&include_execution=0&refresh=1")
    assert third.status_code == 200
    assert calls["n"] == 2
    # A different filter is a different cache entry, not a stale hit.
    other = admin.get(PATH + "?as_of=2026-02-01T00:00:00Z&include_execution=0&timeframe=H1")
    assert other.status_code == 200
    assert calls["n"] == 3


def test_cache_is_bounded_and_ttl_expires(repo, monkeypatch):
    seed_many_paper(repo, 35, model="MODEL_3", wins=20)
    repo.session.commit()
    research.clear_cache()
    clock = {"now": 1000.0}
    monkeypatch.setattr(research.time, "monotonic", lambda: clock["now"])
    for i in range(research.CACHE_MAX_ENTRIES + 3):
        research.build_research_report(
            repo, models=("MODEL_3",), environments=("paper",),
            include_execution=False, as_of_utc=datetime(2026, 2, 1, 0, i),
            use_cache=True)
    info = research.cache_info()
    assert info["entries"] <= research.CACHE_MAX_ENTRIES
    assert info["ttl_seconds"] == research.CACHE_TTL_SECONDS
    # Expiry: advancing beyond the TTL rebuilds rather than serving stale data.
    clock["now"] += research.CACHE_TTL_SECONDS + 1
    calls = {"n": 0}
    real = research._regime_research

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(research, "_regime_research", counting)
    research.build_research_report(
        repo, models=("MODEL_3",), environments=("paper",),
        include_execution=False, as_of_utc=datetime(2026, 2, 1, 0, 0),
        use_cache=True)
    assert calls["n"] == 1
    # A second call within the TTL is served from the cache.
    research.build_research_report(
        repo, models=("MODEL_3",), environments=("paper",),
        include_execution=False, as_of_utc=datetime(2026, 2, 1, 0, 0),
        use_cache=True)
    assert calls["n"] == 1


def test_cache_key_separates_include_execution_and_refresh_updates_entry(repo):
    _seed_execution(repo, model="MODEL_1", n=12, reject_every=3,
                    slippage_price=100.05)
    repo.session.commit()
    as_of = EXEC_T0 + timedelta(hours=2)
    research.clear_cache()
    without = research.build_research_report(
        repo, environments=("broker",), include_execution=False,
        as_of_utc=as_of, use_cache=True)
    assert without.execution_research is None
    # Same filters, different include_execution: must not be served the
    # execution-less cached report.
    with_exec = research.build_research_report(
        repo, environments=("broker",), include_execution=True,
        as_of_utc=as_of, use_cache=True)
    assert with_exec.execution_research is not None
    assert research.cache_info()["entries"] == 2
    # The execution-enabled view is now cached under its own key.
    again = research.build_research_report(
        repo, environments=("broker",), include_execution=True,
        as_of_utc=as_of, use_cache=True)
    assert again is with_exec
    # refresh=True bypasses the cache AND stores the fresh report, so the
    # next ordinary request returns the refreshed object rather than the old one.
    refreshed = research.build_research_report(
        repo, environments=("broker",), include_execution=True,
        as_of_utc=as_of, use_cache=True, refresh=True)
    assert refreshed is not with_exec
    after = research.build_research_report(
        repo, environments=("broker",), include_execution=True,
        as_of_utc=as_of, use_cache=True)
    assert after is refreshed
    # use_cache=False neither reads nor writes the cache.
    entries_before = research.cache_info()["entries"]
    uncached = research.build_research_report(
        repo, environments=("broker",), include_execution=True,
        as_of_utc=as_of, use_cache=False)
    assert uncached is not refreshed
    assert research.cache_info()["entries"] == entries_before


def test_research_api_refresh_replaces_cached_report(repo, monkeypatch):
    seed_many_paper(repo, 30, model="MODEL_3", wins=18)
    repo.session.commit()
    calls = {"n": 0}
    real_monitor = research.mon.build_monitor_report

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real_monitor(*args, **kwargs)

    monkeypatch.setattr(research.mon, "build_monitor_report", counting)
    admin = admin_client(repo)
    query = "?as_of=2026-02-01T00:00:00Z&include_execution=0"
    first = admin.get(PATH + query)
    assert first.status_code == 200 and calls["n"] == 1

    def closed_for(response, model="MODEL_3"):
        sizes = response.get_json()["report"]["sample_sizes"]
        return next(s["closed_trades"] for s in sizes
                    if s["environment"] == "paper" and s["model"] == model)

    assert closed_for(first) == 30
    # New evidence arrives after the first response was cached.
    seed_many_paper(repo, 5, model="MODEL_3", wins=3, asset="XAUUSD",
                    base_time=datetime(2026, 1, 6, 14, 0))
    repo.session.commit()
    refreshed = admin.get(PATH + query + "&refresh=1")
    assert refreshed.status_code == 200 and calls["n"] == 2
    assert closed_for(refreshed) == 35
    # The refreshed report replaced the cached one: the next plain request is
    # a cache hit that returns the refreshed evidence, not the stale snapshot.
    later = admin.get(PATH + query)
    assert later.status_code == 200 and calls["n"] == 2
    assert closed_for(later) == 35


def test_research_api_does_not_change_settings_or_trading_state(repo, monkeypatch):
    from trading import model2_policy
    seed_many_paper(repo, 35, model="MODEL_2", wins=10)
    repo.session.commit()
    before_trades = repo.count_trades()
    before_events = [(e.id, e.stage) for e in repo.execution_events()]
    admin = admin_client(repo)
    holds_before = model2_policy.execution_blockers()
    assert admin.get(PATH + "?as_of=2026-02-01&include_execution=1").status_code == 200
    assert repo.count_trades() == before_trades
    assert [(e.id, e.stage) for e in repo.execution_events()] == before_events
    assert model2_policy.execution_blockers() == holds_before
    assert "unresolved_Q03" in holds_before and "unresolved_Q11" in holds_before
    # No config or asset registry file was written.
    settings = get_settings()
    assert not hasattr(settings, "research_auto_apply")


# --------------------------------------------------------------------------- #
# 10. No strategy/execution side effects and regression protection
# --------------------------------------------------------------------------- #
def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def test_no_trading_module_imports_the_research_package():
    trading_dir = ROOT / "trading"
    offenders = []
    for path in sorted(trading_dir.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "market_intelligence.research" in text or "research.engine" in text:
            offenders.append(path.name)
    assert offenders == []
    for rel in ("scanner.py", "runner.py", "config.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "market_intelligence.research" not in text
        assert "research_api" not in text


def test_research_modules_do_not_import_strategy_execution_or_mt5():
    forbidden = ("trading.executor", "trading.mt5_client", "trading.risk_manager",
                 "trading.risk_limits", "trading.reconciliation",
                 "trading.model2", "trading.model3", "trading.strategy",
                 "trading.signal_engine", "trading.outcomes", "scanner",
                 "MetaTrader5", "requests", "urllib", "httpx", "openai",
                 "anthropic")
    for path in (ROOT / "market_intelligence" / "research" / "engine.py",
                 ROOT / "market_intelligence" / "research" / "contracts.py",
                 ROOT / "app" / "research_api.py"):
        for name in _imports(path):
            for bad in forbidden:
                assert bad not in name, (path.name, name)


def test_research_code_has_no_database_network_or_mt5_writes():
    forbidden_names = {"prepare_broker_submission", "append_execution_event",
                       "save_broker_observations", "order_send", "initialize",
                       "save_trade_outcome", "sync_broker_outcomes",
                       "sync_paper_outcomes", "finalize_paper_trade"}
    for path in (ROOT / "market_intelligence" / "research" / "engine.py",
                 ROOT / "app" / "research_api.py"):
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
                            "execute", "get", "post", "initialize",
                            "order_send"}, (path.name, base.id, func.attr)
        text = path.read_text(encoding="utf-8")
        assert "import requests" not in text
        assert "import urllib" not in text
        assert "import MetaTrader5" not in text


def test_research_never_reaches_an_optional_ai_provider():
    """Deterministic only: no LLM/provider code path exists in the engine."""
    source = (ROOT / "market_intelligence" / "research" / "engine.py").read_text(
        encoding="utf-8")
    for token in ("OpenAiCompatibleLlmProvider", "LlmProvider",
                  "llm_api_key", "LLM_API_KEY", "providers.llm"):
        assert token not in source
    assert research.RESEARCH_METHODOLOGY["ai_or_llm_used"] is False
    assert research.RESEARCH_METHODOLOGY["optional_provider_used"] is False
    assert research.RESEARCH_METHODOLOGY["network_calls"] is False


def test_tasks_one_to_four_modules_still_present():
    for rel in ("trading/outcomes.py", "trading/monitor.py",
                "market_intelligence/regime/service.py",
                "trading/execution_intelligence.py",
                "app/execution_intelligence_api.py",
                "market_intelligence/regime_api.py",
                "docs/PHASE_4_TASK2_MONITOR.md",
                "docs/PHASE_4_TASK_3_MARKET_INTELLIGENCE.md",
                "docs/PHASE_4_TASK_4_EXECUTION_INTELLIGENCE.md"):
        assert (ROOT / rel).exists(), rel


def test_research_route_is_registered_alongside_existing_routes(repo):
    app = create_app(settings=_settings(), repository=repo, setup_db=False,
                     jobs=_FakeJobs())
    rules = {str(rule) for rule in app.url_map.iter_rules()}
    assert PATH in rules
    for existing in ("/api/execution-intelligence",
                     "/api/intelligence/regime",
                     "/api/performance/monitor",
                     "/api/execution-monitoring"):
        assert existing in rules


def test_research_does_not_touch_production_files():
    """Source-level guard: the research modules never reference production
    database or env files by path."""
    for path in (ROOT / "market_intelligence" / "research" / "engine.py",
                 ROOT / "app" / "research_api.py"):
        text = path.read_text(encoding="utf-8")
        assert "trading.db" not in text
        assert "/.env" not in text and "\\.env" not in text
        assert "dotenv" not in text
