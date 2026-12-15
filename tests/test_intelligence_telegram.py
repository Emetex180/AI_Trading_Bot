"""Phase 3 Task 8: Telegram A+B — pending alert, journal, in-place edit.

All transports are fakes; no network. Covers capture, journal replay,
retry policy (architecture §4.2 item 6), sanitization/length, and
scanner→executor isolation.
"""
from __future__ import annotations

import queue
import threading
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import notifications.telegram as tg
from config import get_settings
from database.repository import Repository, ensure_schema, get_engine
from market_intelligence import journal as journal_mod
from market_intelligence.bulletin import BulletinCache, bulletin_cache
from market_intelligence.contracts import NewsItem
from market_intelligence.providers.base import RawLlmResult
from market_intelligence.telegram_edit import TelegramEditService, render_intel_block
from market_intelligence.worker import AnalysisWorker
from notifications.telegram import (
    ALERT_ONLY_TAG, EditResult, SendResult, TelegramNotifier, format_signal_alert)
from trading import time_utils as tu
from trading.signal_engine import Signal

T = datetime(2026, 12, 9, 15, 0, 0)


@pytest.fixture()
def repo(tmp_path):
    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'tg.db'}")
    engine = get_engine(settings)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as r:
            yield r
    finally:
        engine.dispose()


def make_signal(repo, *, asset="XAUUSD", direction="buy"):
    sig = Signal(asset=asset, direction=direction, entry=2400.0, sl=2390.0,
                 tp=2420.0, entry_time_utc=T, entry_time_ny=tu.utc_to_ny(T),
                 session_primary="ny_am", session_keys=["ny_am"],
                 liquidity_type="PDL", liquidity_price=2390.0,
                 cisd_tf="M5", rr=2.0, status="APPROVED", risk_approved=True)
    return repo.save_signal(sig)


def finish_analysis(repo, row, *, verdict="SUPPORTS", status="completed",
                    summary="Evidence is consistent with the setup.",
                    facts=None, refs=None):
    repo.get_or_create_analysis({
        "signal_id": row.id, "fingerprint": row.fingerprint,
        "asset": row.asset, "model": row.model, "scope": "signal",
        "status": "queued", "provider": "fake", "provider_model": "fake-1",
        "prompt_version": "signal-analysis-v1"})
    repo.finish_analysis(row.fingerprint, {
        "verdict": verdict, "status": status, "summary": summary,
        "facts": facts if facts is not None else [
            {"text": "Gold advanced.", "evidence": "news:1", "stance": "supporting"}],
        "interpretation": [], "bullish_factors": ["dollar weakness"],
        "bearish_factors": [], "risks": ["CPI ahead"], "unknowns": [],
        "evidence_refs": refs or [
            {"kind": "news", "id": "news:1", "label": "Gold rallies",
             "at_utc": T.isoformat(), "url": "https://example.test/1"}],
        "provider": "fake", "provider_model": "fake-1",
        "analyzed_at_utc": T + timedelta(minutes=3),
    })
    return repo.get_analysis_by_signal_id(row.id)


class FakeEditNotifier:
    """Records editMessageText calls; scripted results; sends are forbidden."""

    def __init__(self, results=()):
        self.settings = SimpleNamespace(
            telegram_chat_id="chat-1", telegram_bot_token="tok-secret",
            telegram_enabled=True, telegram_timeout_seconds=5)
        self.channel_id = "chan-9"
        self._results = list(results)
        self.edits = []
        self.sends = []

    def edit_message(self, chat_id, message_id, text):
        self.edits.append((chat_id, message_id, text))
        if self._results:
            return self._results.pop(0)
        return EditResult(ok=True)

    def send_signal(self, signal):  # must never be called by the edit path
        self.sends.append(signal)
        raise AssertionError("second message attempted")


def edit_service(repo, notifier, sleeps=None):
    return TelegramEditService(
        repo, notifier,
        sleep_fn=(sleeps.append if sleeps is not None else (lambda s: None)),
        now_fn=lambda: T + timedelta(minutes=4))


# --------------------------------------------------------------------------- #
# Initial alert (A)
# --------------------------------------------------------------------------- #
def test_initial_alert_pending_and_bulletin(repo):
    row = make_signal(repo)
    sig = Signal(asset="XAUUSD", direction="buy", entry=2400.0, sl=2390.0,
                 tp=2420.0, entry_time_utc=T, entry_time_ny=tu.utc_to_ny(T),
                 rr=2.0, status="APPROVED")
    sig._intel_bulletin = "Market context (as of 15:00 UTC): News: \"Gold up\""
    sig._intel_pending = True
    text = format_signal_alert(sig)
    assert "Market context (as of 15:00 UTC)" in text
    assert "AI analysis: Pending" in text
    assert text.splitlines()[-1] == ALERT_ONLY_TAG  # tag stays last


def test_legacy_alert_unchanged_without_intel_attrs():
    sig = Signal(asset="XAUUSD", direction="buy", entry=2400.0, sl=2390.0,
                 tp=2420.0, entry_time_utc=T, entry_time_ny=tu.utc_to_ny(T),
                 rr=2.0, status="APPROVED")
    text = format_signal_alert(sig)
    assert "Pending" not in text
    assert "Market context" not in text
    assert text.splitlines()[-1] == ALERT_ONLY_TAG


def test_send_captures_both_destination_ids():
    settings = SimpleNamespace(
        telegram_enabled=True, telegram_bot_token="tok",
        telegram_chat_id="chat-1", telegram_channel_id="chan-9",
        telegram_timeout_seconds=5)
    notifier = TelegramNotifier(
        settings=settings,
        transport=lambda text: SendResult(ok=True, message_id=11),
        channel_transport=lambda text: SendResult(ok=True, message_id=22))
    sig = Signal(asset="XAUUSD", direction="buy", entry=1.0, sl=0.9, tp=1.2,
                 entry_time_utc=T, entry_time_ny=tu.utc_to_ny(T), rr=2.0)
    result = notifier.send_signal(sig)
    assert result.ok and result.message_id == 11
    assert result.mirror_message_id == 22


class _FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


def test_transport_parses_message_id_and_edit_outcomes(monkeypatch):
    monkeypatch.setattr(tg.requests, "post", lambda url, json=None, timeout=None:
                        _FakeResp(200, {"ok": True, "result": {"message_id": 77}}))
    sent = tg._transport_telegram("tok", "chat", "body", 5)
    assert sent.ok and sent.message_id == 77

    monkeypatch.setattr(tg.requests, "post", lambda url, json=None, timeout=None:
                        _FakeResp(400, {"ok": False, "error_code": 400,
                                        "description": "Bad Request: message is not modified"}))
    assert tg._transport_telegram_edit("tok", "chat", 77, "x", 5).ok is True

    monkeypatch.setattr(tg.requests, "post", lambda url, json=None, timeout=None:
                        _FakeResp(429, {"ok": False, "error_code": 429,
                                        "description": "Too Many Requests",
                                        "parameters": {"retry_after": 7}}))
    limited = tg._transport_telegram_edit("tok", "chat", 77, "x", 5)
    assert not limited.ok and limited.retry_after == 7.0


# --------------------------------------------------------------------------- #
# Edit-on-completion (B/C) + reliability
# --------------------------------------------------------------------------- #
def test_successful_edit_both_destinations_no_second_message(repo):
    row = make_signal(repo)
    analysis = finish_analysis(repo, row)
    repo.attach_telegram_refs(row.fingerprint, {"chat": 11, "channel": 22},
                              signal_id=row.id)
    notifier = FakeEditNotifier()
    status = edit_service(repo, notifier).edit_for_fingerprint(
        row.fingerprint, bulletin="Market context (as of 15:00 UTC): News: \"Gold up\"")
    assert status == "edited"
    assert [(c, m) for c, m, _ in notifier.edits] == [("chat-1", 11), ("chan-9", 22)]
    text = notifier.edits[0][1] and notifier.edits[0][2]
    assert notifier.edits[0][2] == notifier.edits[1][2]
    assert "AI analysis: SUPPORTS" in text
    assert "Evidence is consistent" in text
    assert "Gold advanced." in text
    assert "Pending" not in text
    assert ALERT_ONLY_TAG in text
    assert notifier.sends == []
    saved = repo.get_analysis_by_fingerprint(row.fingerprint)
    assert saved.telegram_edit_status == "edited"
    assert saved.telegram_edited_at_utc is not None
    runs, total = repo.intelligence_provider_runs(kind="telegram_edit", limit=10)
    assert total == 2 and all(r.ok for r in runs)


def test_duplicate_completion_does_not_reedit(repo):
    row = make_signal(repo)
    finish_analysis(repo, row)
    repo.attach_telegram_refs(row.fingerprint, {"chat": 11}, signal_id=row.id)
    notifier = FakeEditNotifier()
    svc = edit_service(repo, notifier)
    assert svc.edit_for_fingerprint(row.fingerprint) == "edited"
    assert svc.edit_for_fingerprint(row.fingerprint) == "edited"
    assert len(notifier.edits) == 1


def test_429_retry_after_once_then_success(repo):
    row = make_signal(repo)
    finish_analysis(repo, row)
    repo.attach_telegram_refs(row.fingerprint, {"chat": 11}, signal_id=row.id)
    notifier = FakeEditNotifier(results=[
        EditResult(ok=False, http_status=429, retry_after=0),
        EditResult(ok=True)])
    sleeps = []
    status = edit_service(repo, notifier, sleeps).edit_for_fingerprint(row.fingerprint)
    assert status == "edited"
    assert len(notifier.edits) == 2 and sleeps == [0.0]


def test_permanent_edit_failure_is_terminal(repo):
    row = make_signal(repo)
    finish_analysis(repo, row)
    repo.attach_telegram_refs(row.fingerprint, {"chat": 11}, signal_id=row.id)
    notifier = FakeEditNotifier(results=[
        EditResult(ok=False, http_status=400, error="telegram_api:message to edit not found")])
    status = edit_service(repo, notifier).edit_for_fingerprint(row.fingerprint)
    assert status == "failed"
    assert len(notifier.edits) == 1  # no retry loop, no replacement message
    assert repo.get_analysis_by_fingerprint(row.fingerprint).telegram_edit_status == "failed"
    runs, total = repo.intelligence_provider_runs(kind="telegram_edit", limit=5)
    assert total == 1 and not runs[0].ok and "tok-secret" not in (runs[0].error_reason or "")


def test_message_not_modified_counts_as_success(repo):
    row = make_signal(repo)
    finish_analysis(repo, row)
    repo.attach_telegram_refs(row.fingerprint, {"chat": 11}, signal_id=row.id)
    notifier = FakeEditNotifier(results=[EditResult(ok=True, not_modified=True)])
    assert edit_service(repo, notifier).edit_for_fingerprint(row.fingerprint) == "edited"


def test_missing_refs_recorded_skipped(repo):
    row = make_signal(repo)
    finish_analysis(repo, row)
    notifier = FakeEditNotifier()
    status = edit_service(repo, notifier).edit_for_fingerprint(row.fingerprint)
    assert status == "skipped_no_message_id"
    assert notifier.edits == []
    assert repo.get_analysis_by_fingerprint(
        row.fingerprint).telegram_edit_status == "skipped_no_message_id"


def test_unavailable_terminal_edits_honest_state(repo):
    row = make_signal(repo)
    finish_analysis(repo, row, verdict="UNAVAILABLE", status="timeout",
                    summary=None, facts=[])
    repo.attach_telegram_refs(row.fingerprint, {"chat": 11}, signal_id=row.id)
    notifier = FakeEditNotifier()
    assert edit_service(repo, notifier).edit_for_fingerprint(row.fingerprint) == "edited"
    text = notifier.edits[0][2]
    assert "AI analysis: Unavailable" in text
    assert "SUPPORTS" not in text and "score" not in text.lower()


def test_edited_text_length_cap_preserves_verdict(repo):
    row = make_signal(repo)
    long_facts = [{"text": "x" * 280, "evidence": "news:1", "stance": "supporting"}
                  for _ in range(6)]
    analysis = finish_analysis(repo, row, summary="s" * 600, facts=long_facts)
    repo.attach_telegram_refs(row.fingerprint, {"chat": 11}, signal_id=row.id)
    notifier = FakeEditNotifier()
    edit_service(repo, notifier).edit_for_fingerprint(row.fingerprint)
    text = notifier.edits[0][2]
    assert len(text) <= 4096
    assert "AI analysis: SUPPORTS" in text
    assert ALERT_ONLY_TAG in text


# --------------------------------------------------------------------------- #
# Journal: append, replay, rotation, duplicates
# --------------------------------------------------------------------------- #
def test_journal_append_and_replay_edits_once(repo, tmp_path):
    row = make_signal(repo)
    finish_analysis(repo, row)
    path = tmp_path / "intelligence_outbox.jsonl"
    assert journal_mod.append_record(
        path, journal_mod.make_record(row.fingerprint, row.id, {"chat": 55}))
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("not-json\n")
        handle.write(json_line(row) + "\n")  # duplicate delivery

    notifier = FakeEditNotifier()
    worker = AnalysisWorker(
        lambda: None, queue.Queue(), stop_event=threading.Event(),
        journal_file=path)
    service = SimpleNamespace(repo=repo)
    ingested = worker._ingest_journal(service, edit_service(repo, notifier))
    assert ingested == 2  # duplicate lines applied idempotently
    refs = repo.get_analysis_by_fingerprint(row.fingerprint).telegram_message_ids
    assert refs == {"chat": 55}
    assert len(notifier.edits) == 1  # exactly one edit despite duplicates
    assert not path.exists()  # consumed journal rotated away
    assert journal_mod.archive_path(path).exists()


def json_line(row):
    import json as _json
    return _json.dumps({"fingerprint": row.fingerprint, "signal_id": row.id,
                        "telegram_message_ids": {"chat": 55},
                        "ts": T.isoformat()})


def test_journal_replay_creates_queued_row(repo, tmp_path):
    row = make_signal(repo)
    path = tmp_path / "intelligence_outbox.jsonl"
    journal_mod.append_record(
        path, journal_mod.make_record(row.fingerprint, row.id, {"chat": 66}))
    worker = AnalysisWorker(lambda: None, queue.Queue(),
                            stop_event=threading.Event(), journal_file=path)
    worker._ingest_journal(SimpleNamespace(repo=repo))
    created = repo.get_analysis_by_fingerprint(row.fingerprint)
    assert created is not None and created.status == "queued"
    assert created.telegram_message_ids == {"chat": 66}
    assert created.asset == row.asset


# --------------------------------------------------------------------------- #
# Bulletin cache
# --------------------------------------------------------------------------- #
def test_bulletin_cache_freshness(repo):
    cache = BulletinCache(now_fn=lambda: T)
    assert cache.bulletin_for("XAUUSD") is None
    item = NewsItem(provider="t", provider_item_id=None,
                    url="https://x.test/b1", headline="Gold jumps",
                    source="Wire", summary=None,
                    published_at_utc=T - timedelta(hours=1),
                    assets=("XAUUSD",), currencies=("USD",),
                    fetched_at_utc=T)
    repo.upsert_news_item(item.as_row_fields())
    cache.refresh_news(repo, now=T)
    cache.update_volatility("XAUUSD", "elevated", 1.6, T - timedelta(minutes=2))
    text = cache.bulletin_for("XAUUSD")
    assert "Gold jumps" in text and "elevated" in text
    cache.update_volatility("XAUUSD", "abnormal", 3.0, T - timedelta(hours=2))
    text2 = cache.bulletin_for("XAUUSD")
    assert "abnormal" not in text2  # stale volatility drops out alone


# --------------------------------------------------------------------------- #
# Worker integration + scanner isolation
# --------------------------------------------------------------------------- #
class _FakeLlm:
    name = "fake"
    model = "fake-1"

    def analyze(self, bundle):
        nid = next((r.ref_id for r in bundle.evidence_refs if r.kind == "news"), None)
        return RawLlmResult(parsed={
            "verdict": "SUPPORTS", "summary": "Consistent.",
            "facts": [{"text": "Gold advanced.", "evidence": nid,
                       "stance": "supporting"}]}, model="fake-1")


def test_worker_processes_payload_and_edits(repo):
    from market_intelligence.analysis_service import AnalysisService

    row = make_signal(repo)
    item = NewsItem(provider="t", provider_item_id=None, url="https://x.test/w1",
                    headline="Gold up", source="Wire", summary="s",
                    published_at_utc=T - timedelta(hours=1), assets=("XAUUSD",),
                    currencies=("USD",), fetched_at_utc=T)
    repo.upsert_news_item(item.as_row_fields())
    notifier = FakeEditNotifier()
    service = AnalysisService(repo, _FakeLlm(), now_fn=lambda: T + timedelta(minutes=10))
    worker = AnalysisWorker(
        lambda: service, queue.Queue(), stop_event=threading.Event(),
        edit_service_factory=lambda r: edit_service(r, notifier))
    payload = {"signal_id": row.id, "fingerprint": row.fingerprint,
               "asset": "XAUUSD", "model": row.model, "direction": "buy",
               "entry_time_utc": T, "candles": {},
               "telegram_message_ids": {"chat": 99},
               "bulletin": "Market context (as of 15:00 UTC): News: \"Gold up\""}
    result = worker._process_payload(service, edit_service(repo, notifier), payload)
    assert result["verdict"] == "SUPPORTS"
    saved = repo.get_analysis_by_fingerprint(row.fingerprint)
    assert saved.telegram_message_ids == {"chat": 99}
    assert saved.telegram_edit_status == "edited"
    assert len(notifier.edits) == 1 and notifier.edits[0][1] == 99
    assert "Pending" not in notifier.edits[0][2]


def _scanner_with(repo, tmp_path, monkeypatch, *, journal_ok=True):
    from ai.analyzer import AiAnalyzer
    from trading.asset_manager import Asset
    from trading.executor import Executor

    import scanner as scanner_mod
    from notifications.telegram import TelegramNotifier

    asset = Asset(name="TEST", broker_symbol="TEST", enabled=True,
                  overrides={"min_history_h1": "5"})
    settings = replace(get_settings(), auto_trading=False, ai_enabled=False,
                       intelligence_enabled=True, telegram_enabled=True,
                       telegram_bot_token="tok", telegram_chat_id="chat-1",
                       telegram_channel_id="")
    sent_texts = []

    def transport(text):
        sent_texts.append(text)
        return SendResult(ok=True, message_id=4242)

    enqueued = []
    scanner = scanner_mod.AssetScanner(
        asset, settings=settings, repo=repo,
        analyzer=AiAnalyzer(settings=settings, transport=lambda p: None),
        notifier=TelegramNotifier(settings=settings, transport=transport),
        executor=Executor(settings=settings),
        analysis_enqueue=enqueued.append)
    journal_file = tmp_path / "intelligence_outbox.jsonl"
    if not journal_ok:
        blocker = tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")
        journal_file = blocker / "intelligence_outbox.jsonl"
    monkeypatch.setattr(journal_mod, "journal_path",
                        lambda settings=None: journal_file)
    return scanner, sent_texts, enqueued, journal_file


def test_scanner_journals_before_executor_and_keeps_pending(repo, tmp_path, monkeypatch):
    bulletin_cache.clear()
    scanner, sent, enqueued, journal_file = _scanner_with(repo, tmp_path, monkeypatch)
    from test_strategy import build_scenario
    warm, feed = build_scenario()
    scanner.warm(warm)
    assert scanner.step(feed) == 1
    # Execution still happened (SKIPPED record), alert carried Pending.
    assert repo.count_trades() == 1
    assert sent and "AI analysis: Pending" in sent[0]
    # Journal line written before execution with captured ids.
    records, malformed = journal_mod.read_records(journal_file)
    assert malformed == 0 and len(records) == 1
    assert records[0]["telegram_message_ids"] == {"chat": 4242}
    # Queue payload carries the same refs.
    assert enqueued and enqueued[0]["telegram_message_ids"] == {"chat": 4242}


def test_scanner_journal_failure_is_isolated(repo, tmp_path, monkeypatch):
    bulletin_cache.clear()
    scanner, sent, enqueued, journal_file = _scanner_with(
        repo, tmp_path, monkeypatch, journal_ok=False)
    from test_strategy import build_scenario
    warm, feed = build_scenario()
    scanner.warm(warm)
    assert scanner.step(feed) == 1          # execution path unaffected
    assert repo.count_trades() == 1
    assert enqueued                          # payload path still active
    assert enqueued[0]["telegram_message_ids"] == {"chat": 4242}


def test_render_intel_block_unavailable_has_no_verdict():
    fake = SimpleNamespace(verdict="UNAVAILABLE", status="provider_disabled",
                           summary=None, facts=[], interpretation=[],
                           bullish_factors=[], bearish_factors=[], risks=[],
                           unknowns=["Missing evidence: news"])
    block = render_intel_block(fake)
    assert "Unavailable" in block and "Missing evidence: news" in block
    assert "SUPPORTS" not in block
