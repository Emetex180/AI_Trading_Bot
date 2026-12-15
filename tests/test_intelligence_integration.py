"""Phase 3 Task 9: integrated pipeline verification.

End-to-end (all transports faked, temp SQLite/journal, no MT5/network):
scanner → journal → analysis worker → original-message edit, the
intelligence-disabled legacy path, restart recovery without duplicate
edits, JobManager worker lifecycle, and the Task 9 URL-scheme fixes.
"""
from __future__ import annotations

import queue
import threading
from dataclasses import replace
from datetime import timedelta

import pytest

from config import get_settings
from database.repository import Repository, ensure_schema, get_engine
from market_intelligence import journal as journal_mod
from market_intelligence.analysis_service import AnalysisService
from market_intelligence.bulletin import bulletin_cache
from market_intelligence.contracts import NewsItem
from market_intelligence.providers.base import RawLlmResult
from market_intelligence.providers.news_http import MarketauxNewsProvider
from market_intelligence.telegram_edit import TelegramEditService
from market_intelligence.worker import AnalysisWorker
from notifications.telegram import SendResult, TelegramNotifier
from trading import time_utils as tu

from test_intelligence_telegram import FakeEditNotifier, _scanner_with


@pytest.fixture()
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'integ.db'}")
    engine = get_engine(settings)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as r:
            yield r
    finally:
        engine.dispose()


class _FakeLlm:
    name = "fake"
    model = "fake-1"

    def analyze(self, bundle):
        nid = next((r.ref_id for r in bundle.evidence_refs if r.kind == "news"), None)
        return RawLlmResult(parsed={
            "verdict": "SUPPORTS", "summary": "Context consistent.",
            "facts": [{"text": "Cited headline moved the asset.",
                       "evidence": nid, "stance": "supporting"}],
            "unknowns": []}, model="fake-1")


def _seed_news(repo, *, asset, published):
    item = NewsItem(provider="t", provider_item_id=None,
                    url=f"https://x.test/{asset}-{published.timestamp()}",
                    headline="Integration headline", source="Wire", summary="s",
                    published_at_utc=published, assets=(asset,),
                    currencies=("USD",), fetched_at_utc=published)
    row, _ = repo.upsert_news_item(item.as_row_fields())
    return row


def test_full_pipeline_scanner_journal_worker_edit(repo, tmp_path, monkeypatch):
    bulletin_cache.clear()
    scanner, sent, enqueued, journal_file = _scanner_with(repo, tmp_path, monkeypatch)
    from test_strategy import build_scenario
    warm, feed = build_scenario()
    scanner.warm(warm)
    assert scanner.step(feed) == 1
    assert repo.count_trades() == 1                      # execution unaffected
    assert "AI analysis: Pending" in sent[0]
    assert len(enqueued) == 1
    payload = enqueued[0]
    assert payload["telegram_message_ids"] == {"chat": 4242}

    entry = payload["entry_time_utc"]
    _seed_news(repo, asset=payload["asset"], published=entry - timedelta(hours=1))

    notifier = FakeEditNotifier()
    service = AnalysisService(repo, _FakeLlm(),
                              now_fn=lambda: entry + timedelta(minutes=10))
    editsvc = TelegramEditService(repo, notifier, sleep_fn=lambda s: None,
                                  now_fn=lambda: entry + timedelta(minutes=11))
    worker = AnalysisWorker(lambda: service, queue.Queue(),
                            stop_event=threading.Event(),
                            edit_service_factory=lambda r: editsvc,
                            journal_file=journal_file)
    # Restart-style ingest first: row created from journal with refs intact.
    worker._ingest_journal(service, editsvc)
    result = worker._process_payload(service, editsvc, payload)
    assert result["verdict"] == "SUPPORTS"
    saved = repo.get_analysis_by_signal_id(payload["signal_id"])
    assert saved is not None and saved.telegram_edit_status == "edited"
    assert saved.telegram_message_ids == {"chat": 4242}
    assert len(notifier.edits) == 1                       # one destination
    text = notifier.edits[0][2]
    assert "AI analysis: SUPPORTS" in text and "Pending" not in text
    assert "Integration headline" in text                 # evidence attributed
    assert notifier.sends == []                           # never a second message


def test_intelligence_disabled_keeps_legacy_alert_no_journal(repo, tmp_path, monkeypatch):
    bulletin_cache.clear()
    scanner, sent, enqueued, journal_file = _scanner_with(repo, tmp_path, monkeypatch)
    scanner.settings = replace(scanner.settings, intelligence_enabled=False)
    scanner.analysis_enqueue = None
    from test_strategy import build_scenario
    warm, feed = build_scenario()
    scanner.warm(warm)
    assert scanner.step(feed) == 1
    assert repo.count_trades() == 1
    assert "Pending" not in sent[0]
    assert not journal_file.exists()


def test_restart_recovery_never_duplicate_edits(repo, tmp_path):
    from test_intelligence_telegram import finish_analysis, make_signal

    row = make_signal(repo)
    finish_analysis(repo, row)  # completed before the (simulated) crash
    journal_file = tmp_path / "intelligence_outbox.jsonl"
    journal_mod.append_record(
        journal_file,
        journal_mod.make_record(row.fingerprint, row.id, {"chat": 77}))

    notifier = FakeEditNotifier()
    editsvc = TelegramEditService(repo, notifier, sleep_fn=lambda s: None)
    worker1 = AnalysisWorker(lambda: None, queue.Queue(),
                             stop_event=threading.Event(),
                             journal_file=journal_file)
    worker1._ingest_journal(type("S", (), {"repo": repo})(), editsvc)
    assert len(notifier.edits) == 1

    # Re-delivery of the same journal record (at-least-once) + a fresh
    # worker instance must not edit again.
    journal_mod.append_record(
        journal_file,
        journal_mod.make_record(row.fingerprint, row.id, {"chat": 77}))
    worker2 = AnalysisWorker(lambda: None, queue.Queue(),
                             stop_event=threading.Event(),
                             journal_file=journal_file)
    worker2._ingest_journal(type("S", (), {"repo": repo})(), editsvc)
    assert len(notifier.edits) == 1
    assert repo.get_analysis_by_fingerprint(
        row.fingerprint).telegram_edit_status == "edited"


def test_jobmanager_intelligence_lifecycle_single_set(tmp_path):
    from runner import JobManager

    settings = replace(get_settings(), intelligence_enabled=True,
                       db_url=f"sqlite:///{tmp_path / 'jm.db'}",
                       news_poll_seconds=3600, calendar_poll_seconds=3600,
                       intelligence_retention_poll_seconds=3600)
    jobs = JobManager(settings=settings)
    try:
        jobs._start_intelligence_worker()
        threads = [jobs._intelligence_thread, jobs._calendar_thread,
                   jobs._analysis_thread, jobs._retention_thread]
        assert all(t is not None and t.is_alive() for t in threads)
        jobs._start_intelligence_worker()  # re-start is a no-op, no duplicates
        assert jobs._intelligence_thread is threads[0]
        assert jobs._retention_thread is threads[3]
    finally:
        jobs._stop_intelligence_worker(timeout=5)
    assert jobs._intelligence_thread is None
    assert jobs._calendar_thread is None
    assert jobs._analysis_thread is None
    assert jobs._retention_thread is None


def test_news_ingestion_rejects_non_web_url_schemes():
    body = {"data": [
        {"uuid": "1", "title": "Bad scheme", "url": "javascript:alert(1)",
         "source": "Wire", "published_at": "2026-12-09T14:00:00Z"},
        {"uuid": "2", "title": "Good", "url": "https://example.test/ok",
         "source": "Wire", "published_at": "2026-12-09T14:00:00Z"},
    ]}
    provider = MarketauxNewsProvider(
        "key", transport=lambda url, params, timeout: body)
    from datetime import datetime
    items = provider.fetch_news(
        queries=["gold"], published_after=datetime(2026, 12, 9, 13, 0, 0), limit=10)
    assert [i.headline for i in items] == ["Good"]


def test_setup_detail_unsafe_evidence_url_is_text_not_link(repo):
    from database.models import ROLE_CLIENT  # noqa: F401
    from test_intelligence_api import _client_for, _seed_signal

    row = _seed_signal(repo)
    from test_intelligence_telegram import finish_analysis
    finish_analysis(repo, row, refs=[
        {"kind": "news", "id": "news:9", "label": "click-me",
         "at_utc": None, "url": "javascript:alert(1)"}])
    client = _client_for(repo, plan="premium", username="prem-url")
    html = client.get(f"/setups/{row.id}").get_data(as_text=True)
    assert 'href="javascript:' not in html
    assert "click-me" in html  # label still shown as plain text


def test_intelligence_js_linkify_allows_only_web_schemes():
    from pathlib import Path
    source = (Path(__file__).resolve().parent.parent
              / "app" / "static" / "js" / "intelligence.js").read_text(encoding="utf-8")
    assert "function safeUrl" in source
    assert "/^https?:\\/\\//i" in source
    assert "a.href = ref.url" not in source
    assert "a.href = n.url" not in source
