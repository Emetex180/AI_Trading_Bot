"""Economic calendar collection service (architecture §6/§11, Task 3).

One cycle: fetch a rolling window → filter to registry currencies → store
with revision-safe upsert → record a `provider_runs(kind='calendar')`
diagnostic. Same approved retry/circuit-breaker policy as news. Collection
window [now−26h, now+52h] is wider than the §11 *context* window
([signal−2h, signal+8h]) so revisions (Actual filling in, Previous revised)
are captured on later polls; relevance filtering happens at read time in
later tasks, storage keeps the slightly wider evidence set. Never raises
for provider faults; never reads or influences signals/execution.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Sequence

from trading import time_utils as tu

from .asset_mapping import assets_for_currency, currencies_for
from .contracts import EconomicEvent, ProviderUnavailable
from .redaction import redact
from .service import CIRCUIT_COOLDOWN_SECONDS, CircuitBreaker, RETRY_DELAY_SECONDS

log = logging.getLogger(__name__)

FETCH_BACK_HOURS = 26
FETCH_FORWARD_HOURS = 52
CONTEXT_BACK_HOURS = 2      # architecture §11 relevance window (read-side)
CONTEXT_FORWARD_HOURS = 8


@dataclass
class CalendarCollectStats:
    ok: bool = False
    fetched: int = 0
    stored_new: int = 0
    revised: int = 0
    skipped_irrelevant: int = 0
    skipped_invalid: int = 0
    latency_ms: int | None = None
    error: str | None = None
    circuit_open: bool = False
    detail: dict = field(default_factory=dict)


def event_status(scheduled_at_utc: datetime, now_utc: datetime) -> str:
    """``upcoming`` before the scheduled instant, ``occurred`` at/after it."""
    return "upcoming" if scheduled_at_utc > now_utc else "occurred"


def relevant_currencies(assets: Sequence[str]) -> set[str]:
    out: set[str] = set()
    for asset in assets:
        out.update(currencies_for(asset))
    return out


class CalendarService:
    """One calendar provider, one repository, the approved policies."""

    def __init__(self, repo, provider, *, breaker: CircuitBreaker | None = None,
                 now_fn: Callable[[], datetime] = tu.now_utc,
                 sleep_fn: Callable[[float], None] = time.sleep,
                 retry_delay: float = RETRY_DELAY_SECONDS,
                 secrets: tuple[str, ...] = ()):
        self.repo = repo
        self.provider = provider
        self.breaker = breaker or CircuitBreaker(now_fn=now_fn)
        self._now = now_fn
        self._sleep = sleep_fn
        self.retry_delay = retry_delay
        self._secrets = secrets

    def collect_once(self, assets: Sequence[str]) -> CalendarCollectStats:
        started = self._now()
        stats = CalendarCollectStats()
        if not self.breaker.allow():
            stats.circuit_open = True
            stats.error = "circuit_open"
            self._record_run(started, stats)
            return stats
        wanted = relevant_currencies(assets)
        window_from = started - timedelta(hours=FETCH_BACK_HOURS)
        window_to = started + timedelta(hours=FETCH_FORWARD_HOURS)
        stats.detail.update({"window_from": window_from.isoformat(),
                             "window_to": window_to.isoformat(),
                             "currencies": sorted(wanted)})
        t0 = time.monotonic()
        try:
            events = self._fetch_with_retry(window_from, window_to)
        except ProviderUnavailable as exc:
            stats.latency_ms = int((time.monotonic() - t0) * 1000)
            stats.error = redact(exc.reason, self._secrets)[:512]
            self.breaker.record_failure()
            stats.detail["breaker_state"] = self.breaker.state
            self._record_run(started, stats)
            log.warning("calendar provider %s unavailable: %s",
                        self.provider.name, stats.error)
            return stats
        stats.latency_ms = int((time.monotonic() - t0) * 1000)
        self.breaker.record_success()
        stats.ok = True
        stats.fetched = len(events)
        stats.skipped_invalid = int(getattr(self.provider, "last_skipped", 0) or 0)
        self._store(events, wanted, started, stats)
        stats.detail["breaker_state"] = self.breaker.state
        self._record_run(started, stats)
        return stats

    def _fetch_with_retry(self, date_from, date_to) -> list[EconomicEvent]:
        try:
            return self.provider.fetch_events(date_from=date_from, date_to=date_to)
        except ProviderUnavailable:
            if self.retry_delay:
                self._sleep(self.retry_delay)
            return self.provider.fetch_events(date_from=date_from, date_to=date_to)

    def _store(self, events, wanted: set[str], now: datetime,
               stats: CalendarCollectStats) -> None:
        for event in events:
            # Currency-less events are stored explicitly unattributed rather
            # than dropped or guessed; currency-bearing events outside the
            # registry's currencies are irrelevant to this platform.
            if event.currency is not None and event.currency not in wanted:
                stats.skipped_irrelevant += 1
                continue
            if not event.name.strip():
                stats.skipped_invalid += 1
                continue
            fields = EconomicEvent(
                **{**event.__dict__, "fetched_at_utc": now}).as_row_fields()
            _, created = self.repo.upsert_economic_event(fields)
            if created:
                stats.stored_new += 1
            else:
                stats.revised += 1

    def _record_run(self, started: datetime, stats: CalendarCollectStats) -> None:
        try:
            self.repo.record_provider_run(
                provider=self.provider.name, kind="calendar",
                started_at_utc=started, finished_at_utc=self._now(),
                ok=stats.ok, latency_ms=stats.latency_ms,
                items_count=stats.stored_new if stats.ok else None,
                error_reason=stats.error,
                detail={**stats.detail, "fetched": stats.fetched,
                        "stored_new": stats.stored_new, "revised": stats.revised,
                        "skipped_irrelevant": stats.skipped_irrelevant,
                        "skipped_invalid": stats.skipped_invalid,
                        "circuit_open": stats.circuit_open})
        except Exception as exc:  # diagnostics must never break collection
            log.warning("could not record calendar run: %s",
                        redact(str(exc), self._secrets))


__all__ = ["CalendarService", "CalendarCollectStats", "event_status",
           "relevant_currencies", "assets_for_currency",
           "CONTEXT_BACK_HOURS", "CONTEXT_FORWARD_HOURS",
           "CIRCUIT_COOLDOWN_SECONDS"]
