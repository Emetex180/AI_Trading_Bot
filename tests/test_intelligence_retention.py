"""Phase 3 Task 6: intelligence retention — cutoffs, protection, batches."""
from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from config import get_settings
from database.repository import Repository, ensure_schema, get_engine
from market_intelligence.contracts import EconomicEvent, MarketConditions, NewsItem
from market_intelligence.retention import RetentionService, policy_from_settings
from market_intelligence.worker import RetentionWorker, build_retention_service
from trading.signal_engine import Signal

NOW = datetime(2026, 12, 9, 15, 0, 0)


@pytest.fixture()
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'ret.db'}")
    engine = get_engine(settings)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as r:
            yield r
    finally:
        engine.dispose()


def svc(repo, *, batch=500, **policy):
    full = {"news": 90, "events": 365, "snapshots": 90,
            "analyses": None, "provider_runs": None}
    full.update(policy)
    return RetentionService(repo, full, batch_size=batch, now_fn=lambda: NOW)


def add_news(repo, *, fetched, headline="h", url=None):
    item = NewsItem(provider="t", provider_item_id=None,
                    url=url or f"https://x.test/{abs(hash(headline + str(fetched))) % 999999}",
                    headline=headline, source="s", summary=None,
                    published_at_utc=fetched, assets=("XAUUSD",),
                    currencies=("USD",), fetched_at_utc=fetched)
    row, _ = repo.upsert_news_item(item.as_row_fields())
    return row


def add_event(repo, *, scheduled, name="E"):
    ev = EconomicEvent(provider="t", provider_event_id=None, name=name,
                       currency="USD", country="US", scheduled_at_utc=scheduled,
                       fetched_at_utc=NOW)
    row, _ = repo.upsert_economic_event(ev.as_row_fields())
    return row


def add_snapshot(repo, *, computed, asset="XAUUSD"):
    cond = MarketConditions(asset=asset, computed_at_utc=computed,
                            as_of_candle_utc=computed - timedelta(minutes=5),
                            atr_by_tf={"M5": 2.0}, relative_atr_m5=1.0,
                            volatility_label="normal", status="ok", detail={})
    return repo.save_market_condition_snapshot(cond.as_row_fields())


def add_analysis(repo, *, created, refs=(), fingerprint=None):
    repo.get_or_create_analysis({
        "signal_id": None, "fingerprint": fingerprint or f"fp-{created.timestamp()}",
        "asset": "XAUUSD", "model": "MODEL_1", "scope": "signal",
        "status": "completed", "provider": "fake",
        "evidence_refs": list(refs), "created_at_utc": created})
    return repo.get_analysis_by_fingerprint(
        fingerprint or f"fp-{created.timestamp()}")


def counts(repo):
    return repo.count_intelligence_rows()


# --------------------------------------------------------------------------- #
# Cutoffs + boundaries
# --------------------------------------------------------------------------- #
def test_news_cutoff_boundary_and_fresh_kept(repo):
    old = add_news(repo, fetched=NOW - timedelta(days=91), headline="old")
    edge = add_news(repo, fetched=NOW - timedelta(days=90), headline="edge")
    fresh = add_news(repo, fetched=NOW - timedelta(days=1), headline="fresh")
    stats = svc(repo).run_once()
    assert stats["deleted"]["news"] == 1
    remaining = {r.headline for r in repo.intelligence_news(limit=10)[0]}
    assert remaining == {"edge", "fresh"}  # exactly-at-cutoff is retained


def test_events_and_snapshots_cutoffs(repo):
    add_event(repo, scheduled=NOW - timedelta(days=366), name="old-event")
    add_event(repo, scheduled=NOW - timedelta(days=10), name="recent-event")
    add_snapshot(repo, computed=NOW - timedelta(days=91), asset="EURUSD")
    add_snapshot(repo, computed=NOW - timedelta(days=2), asset="GBPUSD")
    stats = svc(repo).run_once()
    assert stats["deleted"]["events"] == 1
    assert stats["deleted"]["snapshots"] == 1
    assert counts(repo)["events"] == 1 and counts(repo)["snapshots"] == 1


def test_analyses_and_provider_runs_indefinite_by_default(repo):
    add_analysis(repo, created=NOW - timedelta(days=3650))
    repo.record_provider_run(
        provider="marketaux", kind="news",
        started_at_utc=NOW - timedelta(days=3650), finished_at_utc=NOW,
        ok=True, items_count=1)
    stats = svc(repo).run_once()
    assert stats["deleted"]["analyses"] == 0
    assert stats["deleted"]["provider_runs"] == 0
    assert counts(repo)["analyses"] == 1


def test_finite_analyses_and_provider_runs_policies(repo):
    add_analysis(repo, created=NOW - timedelta(days=45))
    add_analysis(repo, created=NOW - timedelta(days=5), fingerprint="fp-fresh")
    repo.record_provider_run(
        provider="marketaux", kind="news",
        started_at_utc=NOW - timedelta(days=45), finished_at_utc=NOW, ok=True)
    stats = svc(repo, analyses=30, provider_runs=30).run_once()
    assert stats["deleted"]["analyses"] == 1
    assert stats["deleted"]["provider_runs"] == 1
    assert counts(repo)["analyses"] == 1


# --------------------------------------------------------------------------- #
# Referenced-record preservation
# --------------------------------------------------------------------------- #
def test_referenced_news_and_snapshot_preserved(repo):
    protected_news = add_news(repo, fetched=NOW - timedelta(days=200),
                              headline="referenced")
    add_news(repo, fetched=NOW - timedelta(days=200), headline="orphan",
             url="https://x.test/orphan")
    protected_snap = add_snapshot(repo, computed=NOW - timedelta(days=200))
    add_analysis(repo, created=NOW - timedelta(days=10), refs=[
        {"kind": "news", "id": f"news:{protected_news.id}", "label": "h"},
        {"kind": "volatility",
         "id": f"volatility:XAUUSD@{protected_snap.as_of_candle_utc.isoformat()}",
         "label": "v"},
    ])
    stats = svc(repo).run_once()
    assert stats["deleted"]["news"] == 1
    assert stats["skipped_protected"]["news"] == 1
    assert stats["deleted"]["snapshots"] == 0
    assert stats["skipped_protected"]["snapshots"] == 1
    headlines = {r.headline for r in repo.intelligence_news(limit=10)[0]}
    assert headlines == {"referenced"}


def test_evidence_released_when_referencing_analysis_ages_out(repo):
    news = add_news(repo, fetched=NOW - timedelta(days=200), headline="old-news")
    add_analysis(repo, created=NOW - timedelta(days=100), refs=[
        {"kind": "news", "id": f"news:{news.id}", "label": "h"}])
    # Analyses retained 30d: the 100d-old analysis ages out this pass, so its
    # evidence is no longer protected and is deleted in the same pass.
    stats = svc(repo, analyses=30).run_once()
    assert stats["deleted"]["analyses"] == 1
    assert stats["deleted"]["news"] == 1
    assert counts(repo)["news"] == 0


# --------------------------------------------------------------------------- #
# Batching, idempotency, diagnostics
# --------------------------------------------------------------------------- #
def test_batched_cleanup_and_idempotency(repo):
    for i in range(5):
        add_news(repo, fetched=NOW - timedelta(days=100), headline=f"n{i}",
                 url=f"https://x.test/b{i}")
    service = svc(repo, batch=2)
    first = service.run_once()
    assert first["deleted"]["news"] == 5
    second = service.run_once()
    assert second["deleted_total"] == 0
    assert counts(repo)["news"] == 0
    runs, total = repo.intelligence_provider_runs(kind="retention", limit=10)
    assert total == 2 and all(r.ok for r in runs)


def test_protection_does_not_stall_batched_progress(repo):
    """A protected row at the head of the scan must not block later rows."""
    protected = add_news(repo, fetched=NOW - timedelta(days=200), headline="keep")
    for i in range(3):
        add_news(repo, fetched=NOW - timedelta(days=200), headline=f"d{i}",
                 url=f"https://x.test/p{i}")
    add_analysis(repo, created=NOW - timedelta(days=1), refs=[
        {"kind": "news", "id": f"news:{protected.id}", "label": "h"}])
    stats = svc(repo, batch=2).run_once()
    assert stats["deleted"]["news"] == 3
    assert counts(repo)["news"] == 1


def test_policy_from_settings_defaults():
    settings = replace(get_settings(),
                       intelligence_news_retention_days=90,
                       intelligence_events_retention_days=365,
                       intelligence_snapshots_retention_days=90,
                       intelligence_analyses_retention_days=0,
                       intelligence_provider_runs_retention_days=0)
    assert policy_from_settings(settings) == {
        "news": 90, "events": 365, "snapshots": 90,
        "analyses": None, "provider_runs": None}
    built = build_retention_service(settings, repo=None)
    assert built.batch_size == 500


# --------------------------------------------------------------------------- #
# Worker lifecycle / ownership / isolation
# --------------------------------------------------------------------------- #
def test_retention_worker_survives_failures_and_stops_promptly():
    calls = {"n": 0}

    class Flaky:
        def run_once(self):
            calls["n"] += 1
            raise RuntimeError("boom")

    stop = threading.Event()
    worker = RetentionWorker(lambda: Flaky(), poll_seconds=1, stop_event=stop)
    thread = worker.start()
    deadline = time.time() + 10
    while calls["n"] < 2 and time.time() < deadline:
        time.sleep(0.05)
    assert calls["n"] >= 2            # failures did not kill the loop
    assert thread.is_alive()
    stop.set()
    thread.join(timeout=5)
    assert not thread.is_alive()      # shared shutdown works


def test_retention_ownership_is_jobmanager_only():
    root = Path(__file__).resolve().parent.parent
    runner_text = (root / "runner.py").read_text(encoding="utf-8")
    start_block = runner_text.split("def _start_intelligence_worker")[1]
    start_block = start_block.split("def _enqueue_intelligence")[0]
    assert "RetentionWorker" in start_block
    assert "_retention_thread" in runner_text.split(
        "def _stop_intelligence_worker")[1].split("def ")[0]
    web_text = (root / "app" / "web.py").read_text(encoding="utf-8")
    assert "RetentionWorker" not in web_text  # web process never cleans up


def test_retention_has_no_execution_surface():
    root = Path(__file__).resolve().parent.parent / "market_intelligence"
    offenders = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "import MetaTrader5" in text or "order_send(" in text \
                or "executor.execute" in text:
            offenders.append(path.name)
    assert offenders == []
    # Retention never touches signal/trade tables.
    retention_text = (root / "retention.py").read_text(encoding="utf-8")
    assert "save_signal" not in retention_text
    assert "order_send" not in retention_text
