"""News polling worker (architecture §3): owned by runner.JobManager.

The worker exists only inside the process that owns the live engine session
— `runner` starts it alongside `_live_worker` and only when
`INTELLIGENCE_ENABLED` is on. It owns its repository (created inside the
worker thread), polls the news provider on the configured interval, and
never raises into the polling loop. With the provider at its safe default
(`none`) it still records explicit unavailable diagnostics each cycle rather
than failing silently.
"""
from __future__ import annotations

import logging
import threading
from typing import Callable

from config import Settings

from .providers import MarketauxNewsProvider, NoneNewsProvider
from .service import NewsService

log = logging.getLogger(__name__)


class DropCounter:
    """Thread-safe in-memory counter of queue-overflow drops (architecture §4.2B).

    The scanner only increments this (via the runner's non-blocking enqueue);
    the analysis worker drains the delta and persists it asynchronously as a
    `provider_runs` diagnostic. Nothing here touches the database.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._total = 0
        self._reported = 0

    def increment(self, n: int = 1) -> None:
        with self._lock:
            self._total += n

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    def drain(self) -> int:
        """Return drops since the last drain, resetting the delta."""
        with self._lock:
            delta = self._total - self._reported
            self._reported = self._total
            return delta


def build_analysis_service(settings: Settings, repo):
    """Construct the analysis service for the configured AI settings.

    Reuses the existing `AI_ENABLED`/`LLM_*` gate (architecture §6, Gate G3):
    disabled or key-less configuration resolves to the safe-disabled LLM
    provider, which the service turns into an explicit UNAVAILABLE /
    provider_disabled analysis — never a silent skip, never a trade effect.
    """
    from .analysis_service import AnalysisService
    from .providers import NoneLlmProvider, OpenAiCompatibleLlmProvider

    if getattr(settings, "ai_enabled", False):
        provider = OpenAiCompatibleLlmProvider(
            api_url=settings.llm_api_url, api_key=settings.llm_api_key,
            model=settings.llm_model,
            timeout=settings.llm_timeout_seconds)
        secrets = (settings.llm_api_key,) if settings.llm_api_key else ()
    else:
        provider = NoneLlmProvider()
        secrets = ()
    return AnalysisService(repo, provider, secrets=secrets)


def build_telegram_edit_service(settings: Settings, repo):
    """Original-message edit service for the analysis worker (Task 8).

    Returns None when `INTELLIGENCE_TELEGRAM_EDIT` is off — analyses then
    simply never edit (the alert keeps its truthful pending line and the
    dashboard row remains authoritative). The notifier is constructed
    here, inside the worker thread via the factory, with the real
    editMessageText transport; sends are never performed by this service.
    """
    if not getattr(settings, "intelligence_telegram_edit", True):
        return None
    from notifications.telegram import TelegramNotifier

    from .telegram_edit import TelegramEditService

    return TelegramEditService(repo, TelegramNotifier(settings=settings))


def build_news_service(settings: Settings, repo) -> NewsService:
    """Construct the news service for the configured provider name.

    Unknown names resolve to the safe-disabled provider (never an exception
    at startup); `marketaux` without a key resolves to the adapter, which
    itself reports `missing_credentials` on every fetch.
    """
    provider_name = (settings.news_provider or "none").lower()
    if provider_name == "marketaux":
        provider = MarketauxNewsProvider(
            settings.news_api_key, timeout=settings.news_timeout_seconds)
        secrets = (settings.news_api_key,) if settings.news_api_key else ()
    else:
        provider = NoneNewsProvider()
        secrets = ()
    return NewsService(repo, provider, secrets=secrets)


class NewsPollWorker:
    """Poll `service.collect_once(assets())` until `stop_event` is set."""

    def __init__(self, service_factory: Callable[[], NewsService],
                 assets_fn: Callable[[], list[str]], *,
                 poll_seconds: float, stop_event: threading.Event):
        self._service_factory = service_factory
        self._assets_fn = assets_fn
        self.poll_seconds = max(1, int(poll_seconds))
        self.stop_event = stop_event
        self.last_stats = None

    def run(self) -> None:
        service = self._service_factory()  # repo/session born in this thread
        while not self.stop_event.is_set():
            try:
                self.last_stats = service.collect_once(self._assets_fn())
                # Task 8: refresh the scanner-visible bulletin cache from
                # this worker's own session (never from the scanner thread).
                from .bulletin import bulletin_cache
                bulletin_cache.refresh_news(service.repo)
            except Exception as exc:  # a poll failure must never kill the loop
                log.warning("news poll cycle failed: %s", exc)
            # Interruptible wait: returns True at once when stop is signalled.
            if self.stop_event.wait(self.poll_seconds):
                break

    def start(self, *, name: str = "intelligence-news") -> threading.Thread:
        thread = threading.Thread(target=self.run, name=name, daemon=True)
        thread.start()
        return thread


def build_calendar_service(settings: Settings, repo):
    """Construct the calendar service for the configured provider name.

    `tradingeconomics` resolves to its adapter (which reports
    `missing_credentials` until a licensed key exists — Gate G2). Every other
    name — including `fmp`, the conditional fallback candidate — resolves to
    the safe-disabled provider: FMP is never auto-activated here; wiring it
    requires its own licensing check and approval.
    """
    from .calendar_service import CalendarService
    from .providers import TradingEconomicsCalendarProvider, NoneCalendarProvider

    provider_name = (getattr(settings, "calendar_provider", "none") or "none").lower()
    if provider_name == "tradingeconomics":
        provider = TradingEconomicsCalendarProvider(
            settings.calendar_api_key, timeout=settings.calendar_timeout_seconds)
        secrets = (settings.calendar_api_key,) if settings.calendar_api_key else ()
    else:
        provider = NoneCalendarProvider()
        secrets = ()
    return CalendarService(repo, provider, secrets=secrets)


class CalendarPollWorker:
    """Poll `service.collect_once(assets())` until `stop_event` is set."""

    def __init__(self, service_factory, assets_fn, *,
                 poll_seconds: float, stop_event: threading.Event):
        self._service_factory = service_factory
        self._assets_fn = assets_fn
        self.poll_seconds = max(1, int(poll_seconds))
        self.stop_event = stop_event
        self.last_stats = None

    def run(self) -> None:
        service = self._service_factory()  # repo/session born in this thread
        while not self.stop_event.is_set():
            try:
                self.last_stats = service.collect_once(self._assets_fn())
                from .bulletin import bulletin_cache
                bulletin_cache.refresh_events(service.repo)
            except Exception as exc:  # a poll failure must never kill the loop
                log.warning("calendar poll cycle failed: %s", exc)
            if self.stop_event.wait(self.poll_seconds):
                break

    def start(self, *, name: str = "intelligence-calendar") -> threading.Thread:
        thread = threading.Thread(target=self.run, name=name, daemon=True)
        thread.start()
        return thread


class AnalysisWorker:
    """Drain the bounded analysis queue on its own thread (Task 5).

    Owns its repository (created inside the thread by the factory). On
    start it sweeps: stale `running` claims are re-queued and recent
    APPROVED signals without an analysis (cap 100) are enqueued — recovery
    after a crash without ever re-running a finished analysis (the
    fingerprint claim guard makes duplicates harmless). Each loop also
    persists the queue-overflow drop delta as a `provider_runs` row,
    asynchronously, off the scanner path. Failures are logged, never raised.
    """

    SWEEP_HOURS = 24
    SWEEP_CAP = 100
    CLAIM_TTL_MINUTES = 15
    #: Transient provider failures become sweep-retryable only after this
    # age, bounding retries to at most roughly one per hour per signal
    # (audit M-3) without any schema change.
    TRANSIENT_RETRY_AFTER_HOURS = 1
    TRANSIENT_STATUSES = ("timeout", "unavailable")

    def __init__(self, service_factory, queue, *,
                 stop_event: threading.Event, drop_counter: DropCounter | None = None,
                 now_fn=None, edit_service_factory=None, journal_file=None):
        from trading import time_utils as tu
        self._service_factory = service_factory
        self.queue = queue
        self.stop_event = stop_event
        self.drops = drop_counter or DropCounter()
        self._now = now_fn or tu.now_utc
        self._edit_service_factory = edit_service_factory
        self._journal_file = journal_file
        self.last_result = None

    def _flush_drops(self, service) -> None:
        delta = self.drops.drain()
        if delta <= 0:
            return
        try:
            now = self._now()
            service.repo.record_provider_run(
                provider="intelligence", kind="queue_overflow",
                started_at_utc=now, finished_at_utc=now, ok=False,
                items_count=delta, error_reason="queue_full",
                detail={"dropped": delta, "total_dropped": self.drops.total})
        except Exception as exc:
            log.warning("could not persist queue-overflow diagnostic: %s", exc)

    def _sweep_eligible(self, analysis, now) -> bool:
        """Whether an existing analysis row should be (re-)enqueued.

        - `queued`: stranded by a crash/expired claim (audit M-1) — always.
        - `timeout`/`unavailable` older than the retry age (audit M-3).
        Everything else (live `running`, terminal outcomes) is left alone.
        """
        from datetime import timedelta, timezone
        status = getattr(analysis, "status", None)
        if status == "queued":
            return True
        if status in self.TRANSIENT_STATUSES:
            analyzed_at = getattr(analysis, "analyzed_at_utc", None)
            if analyzed_at is None:
                return False
            if getattr(analyzed_at, "tzinfo", None) is not None:
                analyzed_at = analyzed_at.astimezone(timezone.utc).replace(tzinfo=None)
            return now - analyzed_at >= timedelta(
                hours=self.TRANSIENT_RETRY_AFTER_HOURS)
        return False

    def sweep(self, service) -> int:
        """Re-queue stale claims + recent un-analysed APPROVED signals."""
        from datetime import timedelta
        now = self._now()
        enqueued = 0
        try:
            service.repo.reset_expired_analysis_claims(
                before_utc=now - timedelta(minutes=self.CLAIM_TTL_MINUTES))
            signals = service.repo.signals_since(
                now - timedelta(hours=self.SWEEP_HOURS), limit=500)
            for row in signals:
                if enqueued >= self.SWEEP_CAP:
                    break
                if getattr(row, "status", None) != "APPROVED":
                    continue
                analysis = service.repo.get_analysis_by_signal_id(row.id)
                if analysis is not None and not self._sweep_eligible(analysis, now):
                    continue
                payload = {
                    "signal_id": row.id, "fingerprint": row.fingerprint,
                    "asset": row.asset, "model": row.model,
                    "direction": row.direction,
                    "entry_time_utc": row.entry_time_utc, "candles": {},
                    # Task 8: recovered analyses still edit their original
                    # alert — refs were attached by payload/journal ingest.
                    "telegram_message_ids":
                        getattr(analysis, "telegram_message_ids", None),
                }
                try:
                    self.queue.put_nowait(payload)
                    enqueued += 1
                except Exception:
                    self.drops.increment()
        except Exception as exc:
            log.warning("analysis sweep failed: %s", exc)
        return enqueued

    # ------------------------------------------------------------------ #
    # Task 8: journal ingest + original-message edit (worker thread only)
    # ------------------------------------------------------------------ #
    def _ingest_journal(self, service, edit_service=None) -> int:
        """Attach journalled message ids; edit already-terminal analyses.

        Runs at startup (before the sweep, §4.2 item 5) and each cycle.
        Fully-consumed journals rotate by rename; any attach failure
        leaves the file in place for the next cycle (idempotent replay).
        """
        if self._journal_file is None:
            return 0
        from . import journal as journal_mod

        records, malformed = journal_mod.read_records(self._journal_file)
        if malformed:
            log.warning("intelligence journal: %d malformed line(s) skipped",
                        malformed)
        failures = 0
        ingested = 0
        for record in records:
            try:
                refs = record.get("telegram_message_ids") or {}
                row = service.repo.attach_telegram_refs(
                    str(record.get("fingerprint") or ""), refs,
                    signal_id=record.get("signal_id"))
                if row is None:
                    continue
                ingested += 1
                if (edit_service is not None
                        and getattr(row, "status", None) not in (None, "queued", "running")
                        and not getattr(row, "telegram_edit_status", None)):
                    edit_service.edit_for_fingerprint(row.fingerprint, refs=refs)
            except Exception as exc:
                failures += 1
                log.warning("journal ingest failed for one record: %s", exc)
        if failures == 0 and (records or malformed):
            journal_mod.rotate(self._journal_file)
        return ingested

    def _process_payload(self, service, edit_service, payload) -> dict:
        """Attach refs (first write), analyse, then edit on terminal."""
        refs = payload.get("telegram_message_ids") if isinstance(payload, dict) else None
        fingerprint = str(payload.get("fingerprint") or "") if isinstance(payload, dict) else ""
        if refs and fingerprint:
            try:
                service.repo.attach_telegram_refs(
                    fingerprint, refs,
                    signal_id=payload.get("signal_id"),
                    asset=payload.get("asset") or "",
                    model=payload.get("model") or "")
            except Exception as exc:
                log.warning("telegram ref attach failed: %s", exc)
        result = service.analyze_payload(payload)
        if (edit_service is not None and fingerprint
                and result.get("status") not in ("duplicate",)
                and not str(result.get("status", "")).startswith("rejected")):
            try:
                edit_service.edit_for_fingerprint(
                    fingerprint, refs=refs, bulletin=payload.get("bulletin"))
            except Exception as exc:  # edit failure can never kill the loop
                log.warning("telegram edit failed: %s", exc)
        return result

    def run(self) -> None:
        import queue as queue_mod
        service = self._service_factory()  # repo/session born in this thread
        edit_service = None
        if self._edit_service_factory is not None:
            try:
                edit_service = self._edit_service_factory(service.repo)
            except Exception as exc:
                log.warning("telegram edit service unavailable: %s", exc)
        # Journal before sweep: lost jobs recreate their queued rows first.
        self._ingest_journal(service, edit_service)
        self.sweep(service)
        while not self.stop_event.is_set():
            try:
                payload = self.queue.get(timeout=1.0)
            except queue_mod.Empty:
                self._ingest_journal(service, edit_service)
                self._flush_drops(service)
                continue
            try:
                self.last_result = self._process_payload(service, edit_service, payload)
            except Exception as exc:  # one bad payload must not kill the loop
                log.warning("analysis job failed: %s", exc)
            finally:
                try:
                    self.queue.task_done()
                except Exception:
                    pass
            self._flush_drops(service)

    def start(self, *, name: str = "intelligence-analysis") -> threading.Thread:
        thread = threading.Thread(target=self.run, name=name, daemon=True)
        thread.start()
        return thread


def build_retention_service(settings: Settings, repo):
    """Retention pass for the configured policies (architecture §8).

    Built with the worker's own repository inside its thread; the batch
    size is clamped server-side so a misconfiguration cannot turn cleanup
    into one long write lock.
    """
    from .retention import RetentionService, policy_from_settings

    batch = getattr(settings, "intelligence_retention_batch_size", 500)
    try:
        batch = int(batch)
    except (TypeError, ValueError):
        batch = 500
    batch = max(1, min(batch, 5000))
    return RetentionService(repo, policy_from_settings(settings),
                            batch_size=batch)


class RetentionWorker:
    """Periodic retention cleanup on its own thread (Task 6).

    Owned exactly like the poll workers: started by `runner.JobManager`
    only alongside a live session in the lease-holding process (so cleanup
    can never run in competing processes), stopped via the shared
    intelligence stop event. Failures are logged, never raised — cleanup
    can never affect scanning or execution.
    """

    def __init__(self, service_factory, *,
                 poll_seconds: float, stop_event: threading.Event):
        self._service_factory = service_factory
        self.poll_seconds = max(1, int(poll_seconds))
        self.stop_event = stop_event
        self.last_stats = None

    def run(self) -> None:
        service = self._service_factory()  # repo/session born in this thread
        while not self.stop_event.is_set():
            try:
                self.last_stats = service.run_once()
            except Exception as exc:  # cleanup failure must never kill the loop
                log.warning("retention pass failed: %s", exc)
            # Interruptible wait: returns True at once when stop is signalled.
            if self.stop_event.wait(self.poll_seconds):
                break

    def start(self, *, name: str = "intelligence-retention") -> threading.Thread:
        thread = threading.Thread(target=self.run, name=name, daemon=True)
        thread.start()
        return thread
