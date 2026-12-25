"""Phase 4 Task 7: Evidence-Based Recommendations — focused offline tests.

Admin-gated, GET-only, read-only recommendations derived from the Task 1-6
evidence. Temp SQLite only, synthetic candles/exports, no MT5, no network.
Covers:

1. Evidence reuse from Tasks 1-6.
2. Model and environment isolation.
3. Recommendation accuracy and prioritisation.
4. Insufficient evidence handling.
5. Sample-size and completeness gates.
6. Statistical and causal limitations.
7. Execution-versus-strategy separation.
8. Backtest-versus-live separation.
9. Missing, stale and invalid data.
10. Recommendation IDs and deterministic output.
11. API authentication, validation and serialization.
12. Read-only behaviour.
13. Regression protection for Tasks 1-6 and Q03/Q11.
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
from market_intelligence.evaluation import engine as eval_engine
from market_intelligence.recommendations import contracts as C
from market_intelligence.recommendations import engine as rec
from market_intelligence.research import engine as research_engine
from test_intelligence import make_backtest, make_paper_trade, make_signal
from test_phase4_task2_monitor import seed_many_paper, seed_paper
from test_phase4_task3_regime import (alternating, trend_rows,
                                      write_dedicated_dataset)
from test_phase4_task4_execution_intelligence import (T0 as EXEC_T0,
                                                      seed_attempt,
                                                      verify_offset)
from test_web import _FakeJobs, _sign_in

ROOT = Path(__file__).resolve().parent.parent
PATH = "/api/recommendations"


@pytest.fixture
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'rec.db'}")
    engine = get_engine(settings)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as instance:
            yield instance
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _clean_rec_state(monkeypatch, tmp_path):
    rec.clear_cache()
    eval_engine.clear_cache()
    research_engine.clear_cache()
    monkeypatch.setattr("trading.time_utils.configured_server_utc_offset",
                        lambda: None)
    empty = tmp_path / "no_real_history"
    empty.mkdir(exist_ok=True)
    monkeypatch.setattr(rec, "DEFAULT_DATA_ROOT", empty)
    from trading import time_utils as tu
    tu.clear_server_utc_offset()
    yield
    rec.clear_cache()
    eval_engine.clear_cache()
    research_engine.clear_cache()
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


def _recs(report, **match):
    out = []
    for item in report["recommendations"]:
        if all(item.get(k) == v for k, v in match.items()):
            out.append(item)
    return out


def _dataset(root: Path, asset="XAUUSD", days=4, kind="trend"):
    start = datetime(2026, 9, 1, 0, 0)
    rows = (trend_rows(1440 * days, 0.05, 0.05) if kind == "trend"
            else alternating(1440 * days, 0.5, 0.2))
    write_dedicated_dataset(root, asset, rows, start=start)
    return start


def _seed_broker_direction(repo, *, model="MODEL_1", asset="EURUSD",
                           direction="buy", n=12, win=True, base=None,
                           entry=1.10, sl=1.09):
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


# --------------------------------------------------------------------------- #
# 1. Evidence reuse from Tasks 1-6
# --------------------------------------------------------------------------- #
def test_recommendations_reuse_task6_metrics_without_re_deriving(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    evaluation = eval_engine.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    task6_metrics = evaluation["evaluations"]["paper"]["MODEL_1"]["model"][
        "metrics"]["metrics"]
    model_recs = _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE,
                       classification=C.STATISTICAL_OBSERVATION)
    assert len(model_recs) == 1
    item = model_recs[0]
    # The numbers are copied verbatim from the Task 6 report.
    assert item["supporting_metrics"]["metrics"] == task6_metrics
    assert item["supporting_metrics"]["n_trades"] == 35
    assert item["supporting_metrics"]["metrics"]["expectancy_r"] == \
        task6_metrics["expectancy_r"]
    assert item["environment"] == "paper" and item["model"] == "MODEL_1"
    # Source finding IDs come from the Task 6 report.
    task6_ids = {f["finding_id"] for f in evaluation["findings"]}
    assert set(item["source_finding_ids"]) <= task6_ids
    assert item["source_finding_ids"]
    assert all(ref.startswith("evaluation:") for ref in item["evidence_refs"])
    sources = {s["module"] for s in report["evidence_sources"]}
    assert "market_intelligence.evaluation.engine" in sources
    assert "market_intelligence.research.engine" in sources


def test_recommendations_reuse_task5_recent_vs_earlier_evidence(repo):
    # 15 early wins (+2R) then 20 recent losses (-1R): overall expectancy is
    # still positive, but the recent window deteriorated.
    base = datetime(2026, 1, 5, 14, 0)
    for i in range(35):
        entry = base + timedelta(minutes=30 * i)
        is_win = i < 15
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="WIN" if is_win else "LOSS",
                   pnl_r=2.0 if is_win else -1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15),
                   fingerprint=f"hist-{i}")
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    hist = _recs(report, category=C.CATEGORY_HISTORICAL_CHANGE)
    assert len(hist) == 1
    item = hist[0]
    research = research_engine.build_research_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    row = next(r for r in research.models_research
               if r.environment == "paper" and r.model == "MODEL_1")
    assert item["supporting_metrics"]["recent"] == row.recent_vs_earlier[
        "recent"]
    assert item["supporting_metrics"]["delta_expectancy_r"] == \
        row.recent_vs_earlier["delta_expectancy_r"]
    assert item["supporting_metrics"]["delta_expectancy_r"] < 0
    assert item["supporting_metrics"]["recent_negative"] is True
    assert any(ref.startswith("research:") for ref in item["evidence_refs"])
    # Overall expectancy is positive, so no negative-expectancy recommendation
    # (the extended loss streak is still disclosed as a risk-flag item).
    model_recs = _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE,
                       classification=C.STATISTICAL_OBSERVATION)
    assert not any(r["title"].startswith("Negative expectancy")
                   for r in model_recs)
    assert any("losing streak" in r["title"].lower() for r in model_recs)


# --------------------------------------------------------------------------- #
# 2. Model and environment isolation
# --------------------------------------------------------------------------- #
def test_models_are_isolated_in_recommendations(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    seed_many_paper(repo, 35, model="MODEL_2", wins=35)
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), include_execution=False,
        use_cache=False)
    negative = _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE,
                     classification=C.STATISTICAL_OBSERVATION)
    assert [r["model"] for r in negative] == ["MODEL_1"]
    assert all(r["model"] != "MODEL_3" for r in report["recommendations"])
    # Model filter excludes the others.
    only = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_2",),
        include_execution=False, use_cache=False)
    assert only["models_examined"] == ["MODEL_2"]
    assert all(r["model"] in (None, "MODEL_2")
               for r in only["recommendations"])


def test_environments_are_never_merged_in_recommendations(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    _seed_broker_direction(repo, model="MODEL_1", direction="buy", n=35,
                           win=True)
    report = rec.build_recommendations_report(
        repo, models=("MODEL_1",), include_execution=False, use_cache=False)
    paper_model = _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE,
                        environment="paper", model="MODEL_1")
    broker_model = _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE,
                         environment="broker", model="MODEL_1")
    assert any(r["classification"] == C.STATISTICAL_OBSERVATION
               for r in paper_model)
    assert not any(r["classification"] == C.STATISTICAL_OBSERVATION
                   for r in broker_model)
    # Environment filter excludes the others.
    only = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    assert only["environments_examined"] == ["paper"]
    assert all(r["environment"] in ("paper", None)
               for r in only["recommendations"])


# --------------------------------------------------------------------------- #
# 3. Recommendation accuracy and prioritisation
# --------------------------------------------------------------------------- #
def test_negative_expectancy_is_prioritised_and_deterministic(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    item = _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE,
                 classification=C.STATISTICAL_OBSERVATION)[0]
    assert item["priority"] in C.PRIORITIES
    assert item["priority"] == C.PRIORITY_HIGH
    assert 0 <= item["priority_score"] <= 100
    factors = item["priority_factors"]
    assert factors["total"] == item["priority_score"]
    assert sum(factors[k] for k in (
        "classification_points", "impact_points", "sample_points",
        "completeness_points", "recurrence_points",
        "actionability_points")) == item["priority_score"]
    # Sorted by priority then score descending.
    order = {C.PRIORITY_HIGH: 0, C.PRIORITY_MEDIUM: 1, C.PRIORITY_LOW: 2}
    keys = [(order[r["priority"]], -r["priority_score"])
            for r in report["recommendations"]]
    assert keys == sorted(keys)
    assert report["summary"]["by_priority"]["high"] >= 1
    # Required fields present on every recommendation.
    required = ("recommendation_id", "category", "priority", "title",
                "observation", "suggested_investigation", "classification",
                "model", "supporting_metrics", "sample_size",
                "evidence_refs", "confidence", "confidence_basis",
                "limitations", "statistical_caveats", "created_at_utc",
                "status", "requires_human_review")
    for rec_item in report["recommendations"]:
        for field in required:
            assert field in rec_item, field
        assert rec_item["status"] == C.STATUS_GENERATED_UNREVIEWED
        assert rec_item["requires_human_review"] is True
        assert rec_item["classification"] in C.FINDING_CLASSES
        assert rec_item["confidence"] in C.CONFIDENCE_LEVELS
        assert rec_item["title"]
        assert rec_item["suggested_investigation"]
        assert rec_item["evidence_refs"]


def test_priority_function_is_transparent_and_bounded():
    score, priority, factors = rec._priority(
        C.STATISTICAL_OBSERVATION, impact=40, sample_size=50,
        completeness=1.0, recurring=True, actionable=True)
    assert score == 100 and priority == C.PRIORITY_HIGH
    assert factors["total"] == 100
    score, priority, _ = rec._priority(
        C.INSUFFICIENT_EVIDENCE, impact=5, sample_size=2,
        completeness=None, recurring=False, actionable=True)
    assert priority == C.PRIORITY_LOW and score < rec._PRIORITY_MEDIUM_AT
    # Positive expectancy carries zero impact: never a profitability claim.
    assert rec._outcome_impact(0.5, 0.4, 10.0, base=10) == 0
    # Negative expectancy impact is bounded and deterministic.
    assert 10 <= rec._outcome_impact(-0.5, 0.4, -10.0, base=10) <= 25
    assert rec._outcome_impact(-2.0, 0.0, -35.0, base=10) == 25
    assert rec._outcome_impact(-1.0, 1.0, 35.0, base=10) == 10
    assert rec._outcome_impact(-2.0, 0.0, -35.0, base=10, bonus=10) == 35


def test_stronger_slices_are_not_presented_as_profitability(repo):
    base = datetime(2026, 1, 5, 14, 0)
    for i in range(35):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="WIN", pnl_r=2.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=10),
                   fingerprint=f"strong-{i}")
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    stronger = _recs(report, category=C.CATEGORY_INSTRUMENT)
    assert stronger
    assert all(r["priority_factors"]["impact_points"] == 0
               for r in stronger)
    for r in report["recommendations"]:
        text = (r["title"] + " " + r["observation"]).lower()
        assert "guarantee" not in text
        assert "profitable" not in text.replace("not profitable", "")


def test_category_and_priority_filters(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    only = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        category=C.CATEGORY_MODEL_PERFORMANCE, include_execution=False,
        use_cache=False)
    assert only["recommendations"]
    assert all(r["category"] == C.CATEGORY_MODEL_PERFORMANCE
               for r in only["recommendations"])
    high = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        priority=C.PRIORITY_HIGH, include_execution=False, use_cache=False)
    assert high["recommendations"]
    assert all(r["priority"] == C.PRIORITY_HIGH
               for r in high["recommendations"])
    none = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        category=C.CATEGORY_MARKET_REGIME, include_execution=False,
        use_cache=False)
    assert none["recommendations"] == []
    assert none["summary"]["total"] == 0


# --------------------------------------------------------------------------- #
# 4. Insufficient evidence handling
# --------------------------------------------------------------------------- #
def test_small_sample_is_insufficient_evidence_not_a_performance_claim(repo):
    seed_many_paper(repo, 8, model="MODEL_1", wins=0)
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    model_recs = _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE)
    assert len(model_recs) == 1
    item = model_recs[0]
    assert item["classification"] == C.INSUFFICIENT_EVIDENCE
    assert item["confidence"] == C.CONFIDENCE_NOT_ASSESSABLE
    assert "Insufficient evidence" in item["title"]
    assert item["priority"] == C.PRIORITY_LOW
    assert item["supporting_metrics"]["evidence_gate_passed"] is False
    assert any(n["environment"] == "paper" and n["model"] == "MODEL_1"
               for n in report["insufficient_evidence"])
    # No slice/direction/regime/historical recommendation below the gate.
    for category in (C.CATEGORY_INSTRUMENT, C.CATEGORY_SESSION,
                     C.CATEGORY_DIRECTION, C.CATEGORY_MARKET_REGIME,
                     C.CATEGORY_HISTORICAL_CHANGE):
        assert not _recs(report, category=category)


def test_empty_database_returns_honest_insufficient_report(repo):
    report = rec.build_recommendations_report(
        repo, include_execution=False, use_cache=False)
    # Every live model has a zero-trade insufficient note; no recommendation
    # claims a performance outcome (only data-quality disclosures remain).
    assert not _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE)
    assert all(r["category"] == C.CATEGORY_DATA_QUALITY
               for r in report["recommendations"])
    assert all(r["classification"] == C.DATA_QUALITY_WARNING
               for r in report["recommendations"])
    assert report["confidence_and_limitations"]["level"] == \
        C.CONFIDENCE_NOT_ASSESSABLE
    reasons = {(n["environment"], n["model"]) for n in
               report["insufficient_evidence"]}
    assert ("paper", "MODEL_1") in reasons
    assert ("broker", "MODEL_2") in reasons


# --------------------------------------------------------------------------- #
# 5. Sample-size and completeness gates
# --------------------------------------------------------------------------- #
def test_low_completeness_blocks_performance_and_raises_data_quality(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    for i in range(12):
        sig = make_signal(repo, model="MODEL_1", fingerprint=f"inc-{i}")
        trade = make_paper_trade(
            repo, sig, outcome="WIN", pnl_r=2.0,
            reason="model2_paper_forward_test_no_broker_order")
        trade.outcome = "WIN"
        trade.exit_time_utc = None
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    model_recs = _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE)
    assert [r["classification"] for r in model_recs] == [
        C.INSUFFICIENT_EVIDENCE]
    dq = _recs(report, category=C.CATEGORY_DATA_QUALITY)
    assert dq
    completeness_recs = [r for r in dq if "completeness" in r["title"].lower()]
    assert completeness_recs
    assert completeness_recs[0]["classification"] == C.DATA_QUALITY_WARNING
    assert completeness_recs[0]["priority"] == C.PRIORITY_HIGH
    assert completeness_recs[0]["supporting_metrics"]["completeness_ratio"] \
        < completeness_recs[0]["supporting_metrics"]["min_completeness"]
    # No slice or historical recommendation below the gate.
    assert not _recs(report, category=C.CATEGORY_HISTORICAL_CHANGE)


def test_slices_below_ten_trades_produce_no_recommendation(repo):
    base = datetime(2026, 1, 5, 14, 0)
    for i in range(30):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="WIN", pnl_r=1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=10),
                   fingerprint=f"gate-a-{i}")
    for i in range(6):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="GBPUSD", session="ny_am",
                   outcome="LOSS", pnl_r=-1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=10),
                   fingerprint=f"gate-b-{i}")
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    instrument = _recs(report, category=C.CATEGORY_INSTRUMENT)
    assert all(r["supporting_metrics"]["key"] != "GBPUSD"
               for r in instrument)
    assert all(r["sample_size"] >= rec.STRENGTH_MIN_TRADES
               for r in instrument)


# --------------------------------------------------------------------------- #
# 6. Statistical and causal limitations
# --------------------------------------------------------------------------- #
def test_every_recommendation_discloses_statistical_and_causal_caveats(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    assert report["recommendations"]
    for item in report["recommendations"]:
        caveats = " ".join(item["statistical_caveats"]).lower()
        assert "no causation" in caveats
        assert "not assumed independent" in caveats
        assert "not a probability of profitability" in caveats
        assert item["limitations"]
        assert item["confidence_basis"]
    methodology = report["methodology"]
    assert methodology["causation_claims"] is False
    assert methodology["thresholds_are_engineering_defaults"] is True
    assert methodology["priority_scoring"]["weights"]["impact_max"] == 40
    # The global limitations repeat the non-independence disclosure.
    global_text = " ".join(
        report["confidence_and_limitations"]["limitations"]).lower()
    assert "not assumed independent" in global_text
    assert "human review and approval" in global_text


# --------------------------------------------------------------------------- #
# 7. Execution-versus-strategy separation
# --------------------------------------------------------------------------- #
def test_degraded_execution_recommendation_is_separate_from_strategy(repo):
    _seed_execution(repo, model="MODEL_1", n=12, reject_every=3)
    _seed_broker_direction(repo, model="MODEL_1", direction="buy", n=35,
                           win=False)
    report = rec.build_recommendations_report(
        repo, environments=("broker",), models=("MODEL_1",),
        as_of_utc=EXEC_T0 + timedelta(hours=2), include_execution=True,
        use_cache=False)
    exec_recs = _recs(report, category=C.CATEGORY_EXECUTION_QUALITY)
    assert len(exec_recs) == 1
    item = exec_recs[0]
    assert item["classification"] == C.STATISTICAL_OBSERVATION
    assert item["environment"] == "broker"
    quality = item["supporting_metrics"]["execution_quality"]["quality"]
    assert quality["classification"] in ("poor_execution",
                                         "degraded_execution")
    assert "strategy_performance" in item["supporting_metrics"]
    text = (item["observation"] + " " + item["suggested_investigation"]
            + " " + " ".join(item["limitations"])).lower()
    assert "does not establish that execution caused" in text
    assert "not attributed to execution" in text
    assert "execution caused the loss" not in text
    # The strategy negative-expectancy recommendation stays separate.
    strategy = _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE,
                     classification=C.STATISTICAL_OBSERVATION)
    assert strategy
    assert all(r["category"] == C.CATEGORY_MODEL_PERFORMANCE
               for r in strategy)


def test_execution_recommendation_absent_for_paper_and_below_floor(repo):
    _seed_execution(repo, model="MODEL_1", n=4)
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper", "broker"), models=("MODEL_1",),
        as_of_utc=EXEC_T0 + timedelta(hours=2), include_execution=True,
        use_cache=False)
    # Paper has no broker execution evidence.
    assert not _recs(report, category=C.CATEGORY_EXECUTION_QUALITY,
                     environment="paper")
    # Broker has 4 submitted attempts: below the 10-sample floor.
    broker_exec = _recs(report, category=C.CATEGORY_EXECUTION_QUALITY,
                        environment="broker")
    assert not broker_exec
    assert any(n["environment"] == "broker" and "execution" in n["reason"]
               for n in report["insufficient_evidence"])
    # Omitting execution removes the evidence source.
    omitted = rec.build_recommendations_report(
        repo, environments=("broker",), models=("MODEL_1",),
        as_of_utc=EXEC_T0 + timedelta(hours=2), include_execution=False,
        use_cache=False)
    assert not _recs(omitted, category=C.CATEGORY_EXECUTION_QUALITY)


def test_execution_primary_classification_finding_is_cited_for_positive_strategy(
        repo):
    # Positive-expectancy strategy: Task 6 emits the primary execution
    # classification finding (moderate) and a supplementary statistical
    # finding (low, "no supporting strategy evidence"). Both must be cited;
    # the primary finding must not be discarded by last-wins selection.
    _seed_execution(repo, model="MODEL_1", n=12, reject_every=3)
    _seed_broker_direction(repo, model="MODEL_1", direction="buy", n=35,
                           win=True)
    evaluation = eval_engine.build_evaluation_report(
        repo, environments=("broker",), models=("MODEL_1",),
        as_of_utc=EXEC_T0 + timedelta(hours=2), include_execution=True,
        use_cache=False)
    exec_dim = evaluation["evaluations"]["broker"]["MODEL_1"]["execution"]
    stat_ids = [f["finding_id"] for f in exec_dim["findings"]
                if f["classification"] == C.STATISTICAL_OBSERVATION]
    assert len(stat_ids) == 2
    primary = next(f for f in exec_dim["findings"]
                   if f["finding_id"] == stat_ids[0])
    supplementary = next(f for f in exec_dim["findings"]
                         if f["finding_id"] == stat_ids[1])
    assert primary["confidence"] == C.CONFIDENCE_MODERATE
    assert supplementary["confidence"] == C.CONFIDENCE_LOW

    report = rec.build_recommendations_report(
        repo, environments=("broker",), models=("MODEL_1",),
        as_of_utc=EXEC_T0 + timedelta(hours=2), include_execution=True,
        use_cache=False)
    exec_recs = _recs(report, category=C.CATEGORY_EXECUTION_QUALITY)
    assert len(exec_recs) == 1
    item = exec_recs[0]
    # The primary execution classification finding is cited first, and the
    # supplementary finding is preserved; ordering is Task 6 report order.
    assert item["source_finding_ids"] == list(stat_ids)
    assert primary["finding_id"] in item["source_finding_ids"]
    assert item["classification"] == C.STATISTICAL_OBSERVATION
    # Conservative confidence: the low-confidence supplementary finding is
    # among the cited evidence, so confidence is low and consistent with it.
    assert item["confidence"] == C.CONFIDENCE_LOW
    assert item["confidence_basis"] == supplementary["confidence_basis"]
    # Evidence references are deterministic, include the dimension ref, and
    # contain no duplicate reference.
    assert item["evidence_refs"] == list(dict.fromkeys(
        item["evidence_refs"]))
    assert "evaluation:evaluations:broker:MODEL_1:execution" in \
        item["evidence_refs"]
    assert len(item["evidence_refs"]) == 3
    # Scoring is unchanged by this selection fix.
    assert item["priority_factors"]["impact_points"] == 25
    assert item["priority_score"] == 80


def test_execution_negative_strategy_cites_primary_and_hypothesis(repo):
    # Negative-expectancy strategy: Task 6 emits the primary classification
    # finding (moderate) and the execution-contribution HYPOTHESIS (low).
    # Both remain cited with no duplicate evidence references and confidence
    # consistent with the primary classification evidence.
    _seed_execution(repo, model="MODEL_1", n=12, reject_every=3)
    _seed_broker_direction(repo, model="MODEL_1", direction="buy", n=35,
                           win=False)
    evaluation = eval_engine.build_evaluation_report(
        repo, environments=("broker",), models=("MODEL_1",),
        as_of_utc=EXEC_T0 + timedelta(hours=2), include_execution=True,
        use_cache=False)
    exec_dim = evaluation["evaluations"]["broker"]["MODEL_1"]["execution"]
    stat_ids = [f["finding_id"] for f in exec_dim["findings"]
                if f["classification"] == C.STATISTICAL_OBSERVATION]
    hyp_ids = [f["finding_id"] for f in exec_dim["findings"]
               if f["classification"] == C.HYPOTHESIS]
    assert len(stat_ids) == 1 and len(hyp_ids) == 1

    report = rec.build_recommendations_report(
        repo, environments=("broker",), models=("MODEL_1",),
        as_of_utc=EXEC_T0 + timedelta(hours=2), include_execution=True,
        use_cache=False)
    exec_recs = _recs(report, category=C.CATEGORY_EXECUTION_QUALITY)
    assert len(exec_recs) == 1
    item = exec_recs[0]
    assert item["source_finding_ids"] == [stat_ids[0], hyp_ids[0]]
    assert item["classification"] == C.STATISTICAL_OBSERVATION
    assert item["confidence"] == C.CONFIDENCE_MODERATE
    assert item["confidence_basis"] == (
        "Task 4 deterministic classification over submitted broker "
        "attempts (engineering-default thresholds).")
    assert item["evidence_refs"] == list(dict.fromkeys(
        item["evidence_refs"]))
    assert "evaluation:evaluations:broker:MODEL_1:execution" in \
        item["evidence_refs"]
    assert "evaluation:evaluations:broker:MODEL_1:model" in \
        item["evidence_refs"]
    assert item["priority_factors"]["impact_points"] == 25
    assert item["priority_score"] == 80
    # No duplicate limitation lines from the two cited findings.
    assert len(item["limitations"]) == len(set(item["limitations"]))


# --------------------------------------------------------------------------- #
# 8. Backtest-versus-live separation
# --------------------------------------------------------------------------- #
def test_backtest_simulation_never_produces_live_performance_recommendations(
        repo):
    make_backtest(repo, model="MODEL_1", trades=[
        {"outcome": "LOSS", "pnl": -1.0, "entry_time_utc":
         datetime(2026, 1, 5, 14, 0) + timedelta(minutes=10 * i)}
        for i in range(35)])
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, models=("MODEL_1",), environments=("backtest",),
        include_execution=False, use_cache=False)
    assert report["recommendations"] == []
    notes = [n for n in report["insufficient_evidence"]
             if n["environment"] == "backtest"]
    assert notes
    assert any("simulation" in n["reason"] for n in notes)
    assert any("not live performance" in n["reason"] for n in notes)
    # With mixed environments, backtest never contributes a recommendation.
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    mixed = rec.build_recommendations_report(
        repo, models=("MODEL_1",), include_execution=False, use_cache=False)
    assert all(r["environment"] != "backtest"
               for r in mixed["recommendations"])
    assert _recs(mixed, category=C.CATEGORY_MODEL_PERFORMANCE,
                 environment="paper")


# --------------------------------------------------------------------------- #
# 9. Missing, stale and invalid data
# --------------------------------------------------------------------------- #
def test_regime_recommendation_only_with_fresh_sufficient_history(
        tmp_path, repo):
    root = tmp_path / "history"
    root.mkdir()
    _dataset(root, "XAUUSD", days=4, kind="trend")
    base = datetime(2026, 9, 2, 9, 0)
    for i in range(35):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="XAUUSD", outcome="LOSS",
                   pnl_r=-1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15),
                   fingerprint=f"reg-{i}")
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    regime = _recs(report, category=C.CATEGORY_MARKET_REGIME)
    assert regime
    item = regime[0]
    assert item["classification"] == C.STATISTICAL_OBSERVATION
    assert item["regime"] and item["regime"].startswith("trending")
    assert item["sample_size"] >= rec.STRENGTH_MIN_TRADES
    cov = item["supporting_metrics"]["history_coverage"]
    assert "XAUUSD" in cov
    text = (item["observation"] + " " + " ".join(item["limitations"])).lower()
    assert "short local" in text or "short history" in text
    assert "not shown to have caused" in text or "not causation" in text \
        or "correlation is not causation" in text


def test_stale_regime_history_produces_no_regime_recommendation(tmp_path,
                                                                repo):
    root = tmp_path / "history"
    root.mkdir()
    _dataset(root, "XAUUSD", days=4, kind="trend")
    base = datetime(2026, 10, 5, 9, 0)
    for i in range(35):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="XAUUSD", outcome="LOSS",
                   pnl_r=-1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=15),
                   fingerprint=f"stale-reg-{i}")
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        timeframe="M15", data_root=root, include_execution=False,
        use_cache=False)
    assert not _recs(report, category=C.CATEGORY_MARKET_REGIME)
    assert any(n["environment"] == "paper" and n["model"] == "MODEL_1"
               and "regime" in n["reason"]
               for n in report["insufficient_evidence"])
    # The stale regime data is disclosed as a data-quality recommendation.
    dq = _recs(report, category=C.CATEGORY_DATA_QUALITY)
    assert any("regime" in r["title"].lower() for r in dq)


def test_missing_regime_history_produces_no_regime_recommendation(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    assert not _recs(report, category=C.CATEGORY_MARKET_REGIME)
    assert any("regime" in n["reason"]
               for n in report["insufficient_evidence"])


def test_missing_attribution_is_disclosed_not_folded_into_a_model(repo):
    sig = make_signal(repo, model="MODEL_3", asset="", fingerprint="no-asset")
    make_paper_trade(repo, sig, outcome="WIN", pnl_r=2.0, asset="")
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_3",),
        include_execution=False, use_cache=False)
    dq = _recs(report, category=C.CATEGORY_DATA_QUALITY)
    assert any("attribution" in r["title"].lower() for r in dq)
    assert all(r["classification"] == C.DATA_QUALITY_WARNING for r in dq)


def test_validation_rejects_invalid_arguments(repo):
    with pytest.raises(ValueError):
        rec.build_recommendations_report(repo, models=("MODEL_9",))
    with pytest.raises(ValueError):
        rec.build_recommendations_report(repo, environments=("live",))
    with pytest.raises(ValueError):
        rec.build_recommendations_report(repo, category="unknown")
    with pytest.raises(ValueError):
        rec.build_recommendations_report(repo, priority="urgent")
    with pytest.raises(ValueError):
        rec.build_recommendations_report(repo, instrument="../../etc")
    with pytest.raises(ValueError):
        rec.build_recommendations_report(repo, timeframe="M1")
    with pytest.raises(ValueError):
        rec.build_recommendations_report(
            repo, date_from=datetime(2026, 1, 10),
            date_to=datetime(2026, 1, 5))
    with pytest.raises(ValueError):
        rec.build_recommendations_report(repo, date_from="2026-01-05")
    from datetime import timezone
    with pytest.raises(ValueError):
        rec.build_recommendations_report(
            repo, date_from=datetime(2026, 1, 5, tzinfo=timezone.utc))


# --------------------------------------------------------------------------- #
# 10. Recommendation IDs and deterministic output
# --------------------------------------------------------------------------- #
def test_recommendations_are_deterministic_with_unique_stable_ids(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    seed_many_paper(repo, 35, model="MODEL_2", wins=35)
    repo.session.commit()
    first = rec.build_recommendations_report(
        repo, environments=("paper",), include_execution=False,
        as_of_utc=datetime(2026, 3, 1, 12, 0), use_cache=False)
    second = rec.build_recommendations_report(
        repo, environments=("paper",), include_execution=False,
        as_of_utc=datetime(2026, 3, 1, 12, 0), use_cache=False)
    assert json.dumps(rec.report_to_dict(first), sort_keys=True) == \
        json.dumps(rec.report_to_dict(second), sort_keys=True)
    ids = [r["recommendation_id"] for r in first["recommendations"]]
    assert len(ids) == len(set(ids))
    assert all(i.startswith("REC-") for i in ids)
    assert all(r["created_at_utc"] == datetime(2026, 3, 1, 12, 0)
               for r in first["recommendations"])
    json.dumps(rec.report_to_dict(first))  # JSON-serialisable
    # Summary buckets agree with the list.
    summary = first["summary"]
    assert summary["total"] == len(first["recommendations"])
    assert sum(summary["by_priority"].values()) == summary["total"]
    assert sum(summary["by_category"].values()) == summary["total"]
    assert summary["by_status"] == {
        C.STATUS_GENERATED_UNREVIEWED: summary["total"]}


def test_lifecycle_status_is_generated_unreviewed_never_persisted(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    assert report["recommendations"]
    for item in report["recommendations"]:
        assert item["status"] == C.STATUS_GENERATED_UNREVIEWED
        assert item["status"] not in (C.STATUS_ACKNOWLEDGED,
                                      C.STATUS_DISMISSED, C.STATUS_RESOLVED)
    methodology = report["methodology"]
    assert methodology["persists_recommendation_state"] is False
    assert methodology["persisted_statuses_used"] == [
        C.STATUS_GENERATED_UNREVIEWED]
    assert set(methodology["lifecycle_statuses_declared"]) == set(
        C.LIFECYCLE_STATUSES)
    assert report["summary"]["persisted"] is False
    assert report["summary"]["requires_human_review"] is True


# --------------------------------------------------------------------------- #
# 11. API authentication, validation and serialization
# --------------------------------------------------------------------------- #
def test_api_is_admin_only_get_only_and_no_store(repo):
    app = create_app(settings=_settings(), repository=repo, setup_db=False,
                     jobs=_FakeJobs())
    anon = app.test_client()
    assert anon.get(PATH).status_code == 401
    customer = app.test_client()
    _sign_in(customer, repo, role=models.ROLE_CLIENT)
    assert customer.get(PATH).status_code == 403
    admin = app.test_client()
    _sign_in(admin, repo, username="rec-admin")
    response = admin.get(PATH + "?include_execution=0")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["report"]["methodology"]["modifies_trading_behaviour"] is False
    assert payload["report"]["methodology"]["writes_to_database"] is False
    assert payload["report"]["methodology"]["network_calls"] is False
    assert payload["report"]["methodology"]["runs_backtests"] is False
    assert payload["report"]["methodology"]["requires_human_review"] is True
    assert payload["categories"] == list(C.CATEGORIES)
    assert payload["priorities"] == list(C.PRIORITIES)
    assert payload["lifecycle_statuses"] == list(C.LIFECYCLE_STATUSES)
    for verb in ("post", "put", "patch", "delete"):
        assert getattr(admin, verb)(PATH).status_code == 405


def test_api_filters_validation_and_serialization(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    admin = admin_client(repo)
    response = admin.get(
        PATH + "?model=MODEL_1&environment=paper&instrument=eurusd"
               "&category=model_performance&priority=high"
               "&timeframe=H1&include_execution=0&as_of=2026-02-01")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["filters"]["model"] == "MODEL_1"
    assert payload["filters"]["environment"] == "paper"
    assert payload["filters"]["instrument"] == "EURUSD"
    assert payload["filters"]["category"] == "model_performance"
    assert payload["filters"]["priority"] == "high"
    assert payload["filters"]["timeframe"] == "H1"
    assert payload["filters"]["include_execution"] is False
    assert payload["report"]["recommendations"]
    assert all(r["category"] == "model_performance"
               for r in payload["report"]["recommendations"])
    assert all(r["priority"] == "high"
               for r in payload["report"]["recommendations"])
    json.dumps(payload)  # fully JSON-serialisable
    for query, reason in (
        ("?model=MODEL_9", "invalid_model"),
        ("?environment=live", "invalid_environment"),
        ("?instrument=../../etc", "invalid_instrument"),
        ("?category=nope", "invalid_category"),
        ("?priority=urgent", "invalid_priority"),
        ("?timeframe=M1", "invalid_timeframe"),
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


def test_api_failed_read_returns_unavailable(repo, monkeypatch):
    admin = admin_client(repo)

    def failed_read(*_args, **_kwargs):
        raise OperationalError("read", {}, RuntimeError("fixture unreadable"))

    monkeypatch.setattr(repo, "trade_outcomes", failed_read)
    response = admin.get(PATH)
    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store"
    assert response.get_json() == {"available": False,
                                   "reason": "recommendations_unavailable"}


def test_route_is_registered_alongside_existing_routes(repo):
    app = create_app(settings=_settings(), repository=repo, setup_db=False,
                     jobs=_FakeJobs())
    rules = {str(rule) for rule in app.url_map.iter_rules()}
    assert PATH in rules
    for existing in ("/api/research", "/api/strategy-evaluation",
                     "/api/execution-intelligence",
                     "/api/intelligence/regime",
                     "/api/performance/monitor",
                     "/api/execution-monitoring"):
        assert existing in rules


def test_cache_hit_marks_cached_without_mutating_stored_report(repo,
                                                               monkeypatch):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    calls = {"n": 0}
    real_build = rec._build_report

    def counting_build(ctx):
        calls["n"] += 1
        return real_build(ctx)

    monkeypatch.setattr(rec, "_build_report", counting_build)
    first = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, as_of_utc=datetime(2026, 3, 1, 12, 0))
    second = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, as_of_utc=datetime(2026, 3, 1, 12, 0))
    assert calls["n"] == 1
    assert first["filters"]["cached"] is False
    assert second["filters"]["cached"] is True
    assert first["filters"]["cached"] is False
    refreshed = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, as_of_utc=datetime(2026, 3, 1, 12, 0),
        refresh=True)
    assert calls["n"] == 2
    assert refreshed["filters"]["cached"] is False
    assert rec.cache_info()["entries"] <= rec.CACHE_MAX_ENTRIES


# --------------------------------------------------------------------------- #
# 12. Read-only behaviour
# --------------------------------------------------------------------------- #
def test_recommendations_are_read_only_no_session_writes(repo, monkeypatch):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    admin = admin_client(repo)

    def _no_commit():
        raise AssertionError("recommendations must never write")

    monkeypatch.setattr(repo.session, "commit", _no_commit)
    response = admin.get(PATH + "?include_execution=0")
    assert response.status_code == 200


def test_recommendations_do_not_create_or_change_records(repo):
    seed_many_paper(repo, 35, model="MODEL_1", wins=0)
    repo.session.commit()
    tables = (models.Signal, models.Trade, models.TradeOutcome,
              models.Backtest, models.BacktestTrade)
    before = {t.__name__: repo.session.query(t).count() for t in tables}
    rec.build_recommendations_report(repo, include_execution=False,
                                     use_cache=False)
    after = {t.__name__: repo.session.query(t).count() for t in tables}
    assert before == after


def test_recommendation_modules_have_no_write_network_or_execution_surface():
    files = [ROOT / "market_intelligence" / "recommendations" / name
             for name in ("contracts.py", "engine.py", "__init__.py")]
    files.append(ROOT / "app" / "recommendations_api.py")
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


def test_no_trading_module_imports_the_recommendations_package():
    for path in sorted((ROOT / "trading").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "market_intelligence.recommendations" not in text, path.name
    for rel in ("scanner.py", "runner.py", "config.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "market_intelligence.recommendations" not in text
        assert "recommendations_api" not in text


def test_recommendation_modules_do_not_import_execution_or_mt5_modules():
    forbidden = ("trading.executor", "trading.mt5_client",
                 "trading.risk_manager", "trading.risk_limits",
                 "trading.reconciliation", "trading.model2", "trading.model3",
                 "trading.strategy", "trading.signal_engine", "scanner",
                 "MetaTrader5", "requests", "urllib", "httpx", "openai",
                 "anthropic")
    allowed = {"trading.model2_sessions", "trading.execution_intelligence"}
    for path in (ROOT / "market_intelligence" / "recommendations" /
                 "engine.py",
                 ROOT / "market_intelligence" / "recommendations" /
                 "contracts.py",
                 ROOT / "app" / "recommendations_api.py"):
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


# --------------------------------------------------------------------------- #
# 13. Regression protection for Tasks 1-6 and Q03/Q11
# --------------------------------------------------------------------------- #
def test_recommendations_do_not_change_model2_holds_or_settings(repo):
    report = rec.build_recommendations_report(
        repo, include_execution=False, use_cache=False)
    assert report["methodology"]["model2_q03_q11_holds_preserved"] is True
    assert report["methodology"]["strategy_or_execution_changes"] is False
    assert report["methodology"]["optimisation_or_auto_apply"] is False
    from trading import model2_policy
    assert model2_policy.execution_blockers()


def test_tasks_one_to_six_modules_still_present():
    for rel in ("trading/outcomes.py", "trading/monitor.py",
                "market_intelligence/regime/service.py",
                "trading/execution_intelligence.py",
                "market_intelligence/research/engine.py",
                "app/research_api.py",
                "market_intelligence/evaluation/engine.py",
                "app/strategy_evaluation_api.py",
                "docs/PHASE_4_TASK2_MONITOR.md",
                "docs/PHASE_4_TASK_3_MARKET_INTELLIGENCE.md",
                "docs/PHASE_4_TASK_4_EXECUTION_INTELLIGENCE.md",
                "docs/PHASE_4_TASK_5_AI_RESEARCH_AGENT.md",
                "docs/PHASE_4_TASK_6_STRATEGY_EVALUATION_LAB.md"):
        assert (ROOT / rel).exists(), rel


# --------------------------------------------------------------------------- #
# Review-fix regression tests (D1-D3)
# --------------------------------------------------------------------------- #
def test_direction_one_sided_evidence_does_not_claim_a_test_was_run(repo):
    # 35 buy trades and zero sell trades: Task 6 performs no long-vs-short
    # comparison, so the recommendation must say it was not concluded.
    base = datetime(2026, 1, 5, 14, 0)
    for i in range(35):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="WIN", pnl_r=2.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=10),
                   fingerprint=f"dir-buy-{i}")
    repo.session.commit()
    evaluation = eval_engine.build_evaluation_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    task6_dir = evaluation["evaluations"]["paper"]["MODEL_1"]["direction"]
    assert task6_dir["metrics"]["pairwise_comparisons"] == []
    assert task6_dir["metrics"]["direction_floor_met"] is False

    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    direction = _recs(report, category=C.CATEGORY_DIRECTION)
    assert len(direction) == 1
    item = direction[0]
    obs = item["observation"]
    assert "No statistically significant long-versus-short difference" \
        not in obs
    assert "comparison was not concluded" in obs
    assert "direction_floor_met=False" in obs
    assert "Short (sell) n=0" in obs
    assert "No significance test was performed" in obs
    assert "collect more closed verified outcomes" in \
        item["suggested_investigation"].lower()
    assert "Short (sell)" in item["suggested_investigation"]
    assert item["supporting_metrics"]["pairwise_comparison_performed"] is False
    assert item["supporting_metrics"]["direction_floor_met"] is False
    assert item["supporting_metrics"]["long_trades"] == 35
    assert item["supporting_metrics"]["short_trades"] == 0
    limitations_text = " ".join(item["limitations"]).lower()
    assert "not concluded" in limitations_text
    assert "not statistically significant" not in limitations_text
    assert "no significance test was performed" in obs.lower()
    assert item["supporting_metrics"]["direction_floor_met"] is False
    assert item["supporting_metrics"]["short_trades"] == 0
    assert "Short (sell) n=0" in obs


def test_direction_significant_buy_versus_sell_comparison_is_reported(repo):
    assert _seed_broker_direction(repo, direction="buy", n=15, win=True) == 15
    assert _seed_broker_direction(repo, direction="sell", n=15, win=False) == 15
    report = rec.build_recommendations_report(
        repo, environments=("broker",), models=("MODEL_1",),
        include_execution=False, use_cache=False)
    direction = _recs(report, category=C.CATEGORY_DIRECTION)
    assert len(direction) == 1
    item = direction[0]
    assert item["title"].startswith("Significant long-versus-short difference")
    assert "statistically significant" in item["observation"]
    assert "Holm-adjusted p=" in item["observation"]
    comparison = item["supporting_metrics"]["comparison"]
    assert comparison["significant_realised_r"] is True
    assert item["direction"] == "buy"
    assert item["priority"] == C.PRIORITY_MEDIUM


def test_still_open_only_exclusion_is_not_labelled_incomplete_or_ambiguous(
        repo):
    sig = make_signal(repo, model="MODEL_2", fingerprint="open-only")
    make_paper_trade(repo, sig, outcome="OPEN", pnl_r=0.0,
                     reason="model2_paper_forward_test_no_broker_order")
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_2",),
        include_execution=False, use_cache=False)
    dq = _recs(report, category=C.CATEGORY_DATA_QUALITY)
    excluded = [r for r in dq if "excluded_total" in r["supporting_metrics"]]
    assert len(excluded) == 1
    item = excluded[0]
    assert "incomplete or ambiguous" not in item["title"].lower()
    assert "still-open" in item["title"].lower()
    assert item["priority_factors"]["impact_points"] == 8
    assert item["supporting_metrics"]["still_open"] == 1
    assert item["supporting_metrics"]["incomplete"] == 0
    assert item["supporting_metrics"]["ambiguous"] == 0
    assert item["supporting_metrics"]["excluded_total"] == 1
    # No data-quality item claims incomplete/ambiguous outcomes were excluded.
    assert not any("incomplete or ambiguous" in r["title"].lower()
                   for r in dq)


def test_incomplete_and_ambiguous_exclusions_keep_their_title_and_impact(
        repo):
    seed_paper(repo, model="MODEL_2", outcome="WIN", pnl_r=2.0,
               fingerprint="good-1")
    for i in range(4):
        sig = make_signal(repo, model="MODEL_2",
                          fingerprint=f"inc-{i}")
        trade = make_paper_trade(
            repo, sig, outcome="WIN", pnl_r=2.0,
            reason="model2_paper_forward_test_no_broker_order")
        trade.outcome = "WIN"
        trade.exit_time_utc = None
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_2",),
        include_execution=False, use_cache=False)
    dq = _recs(report, category=C.CATEGORY_DATA_QUALITY)
    incomplete = [r for r in dq
                  if "incomplete or ambiguous" in r["title"].lower()]
    # Both the exclusion-accounting item and the dedicated incomplete item
    # carry incomplete > 0, so both are accurately titled and carry impact 18.
    assert len(incomplete) == 2
    assert all(r["priority_factors"]["impact_points"] == 18
               for r in incomplete)
    assert any(r["supporting_metrics"].get("incomplete") == 4
               and "excluded_total" not in r["supporting_metrics"]
               for r in incomplete)


def test_instrument_filtered_model_observation_does_not_print_none(repo):
    base = datetime(2026, 1, 5, 14, 0)
    for i in range(35):
        entry = base + timedelta(minutes=20 * i)
        seed_paper(repo, model="MODEL_1", asset="EURUSD", session="ny_am",
                   outcome="LOSS", pnl_r=-1.0, entry_time=entry,
                   exit_time=entry + timedelta(minutes=10),
                   fingerprint=f"filt-loss-{i}")
    repo.session.commit()
    report = rec.build_recommendations_report(
        repo, environments=("paper",), models=("MODEL_1",),
        instrument="EURUSD", include_execution=False, use_cache=False)
    model_recs = _recs(report, category=C.CATEGORY_MODEL_PERFORMANCE,
                       classification=C.STATISTICAL_OBSERVATION)
    assert len(model_recs) == 1
    item = model_recs[0]
    obs = item["observation"]
    assert "health status: None" not in obs
    assert "risk flags: none" not in obs
    assert "Task 2 health status and risk flags were not assessed" in obs
    assert "Instrument filter active: EURUSD" in obs
    assert item["supporting_metrics"]["health_status"] is None
