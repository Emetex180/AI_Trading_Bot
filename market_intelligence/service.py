"""News collection service: fetch → validate → associate → dedupe → persist.

Task 2 scope only (architecture §3/§11): one collection cycle = one provider
fetch with the approved retry/circuit-breaker policy, validation and asset
association, URL/content-hash deduplication, persistence, and a
`provider_runs` diagnostic row for every attempt. The service never raises
into its caller for provider problems — failures are recorded diagnostics.
It has no knowledge of signals, execution, or MT5.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Sequence
from urllib.parse import urlparse

from trading import time_utils as tu

from .asset_mapping import associate, queries_for_assets
from .contracts import NewsItem, ProviderUnavailable
from .redaction import redact

log = logging.getLogger(__name__)

# Approved defaults (architecture §11) — provisional, config-backed where the
# settings surface exists; never used to gate anything outside intelligence.
FETCH_LOOKBACK_HOURS = 6        # overlap successive polls; dedup absorbs repeats
FRESH_WINDOW_HOURS = 4          # ≈ one trading session; see freshness_label
BREAKING_AGE_MINUTES = 60
MAX_ITEM_AGE_DAYS = 7           # reject provider garbage far in the past
FUTURE_SKEW_MINUTES = 10        # tolerate small provider clock skew only
CONTENT_DEDUP_WINDOW_HOURS = 24
CIRCUIT_FAILURE_THRESHOLD = 5
CIRCUIT_COOLDOWN_SECONDS = 300
RETRY_DELAY_SECONDS = 2.0       # architecture §11: one retry, GETs only


class CircuitBreaker:
    """Per-provider failure isolation (architecture §11).

    Closed → opens after `threshold` consecutive failures → after `cooldown`
    one half-open probe is allowed; success closes, failure re-opens. Time is
    injected (`now_fn`) so tests never sleep. In-process only — a restart
    starts closed, which is safe: the first failure is recorded immediately.
    """

    def __init__(self, *, threshold: int = CIRCUIT_FAILURE_THRESHOLD,
                 cooldown_seconds: float = CIRCUIT_COOLDOWN_SECONDS,
                 now_fn: Callable[[], datetime] = tu.now_utc):
        self.threshold = threshold
        self.cooldown = timedelta(seconds=cooldown_seconds)
        self._now = now_fn
        self._failures = 0
        self._opened_at: datetime | None = None

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        if self._now() - self._opened_at >= self.cooldown:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        return self.state != "open"

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.threshold:
            self._opened_at = self._now()


def freshness_label(published_at_utc: datetime, fetched_at_utc: datetime,
                    now_utc: datetime) -> str:
    """``breaking | fresh | stale`` for one stored item (architecture §11).

    Breaking requires both recency *and* prompt first sighting, so old news
    reappearing after a restart is never presented as breaking.
    """
    age = now_utc - published_at_utc
    if age < timedelta(minutes=BREAKING_AGE_MINUTES) \
            and fetched_at_utc - published_at_utc < timedelta(minutes=15):
        return "breaking"
    if age < timedelta(hours=FRESH_WINDOW_HOURS):
        return "fresh"
    return "stale"


@dataclass
class CollectStats:
    ok: bool = False
    fetched: int = 0
    stored: int = 0
    duplicates: int = 0
    skipped_invalid: int = 0
    associated: int = 0
    latency_ms: int | None = None
    error: str | None = None
    circuit_open: bool = False
    detail: dict = field(default_factory=dict)


class NewsService:
    """One provider, one repository, the approved collection policies."""

    def __init__(self, repo, provider, *, breaker: CircuitBreaker | None = None,
                 now_fn: Callable[[], datetime] = tu.now_utc,
                 sleep_fn: Callable[[float], None] = time.sleep,
                 retry_delay: float = RETRY_DELAY_SECONDS,
                 limit_per_query: int = 25, secrets: tuple[str, ...] = ()):
        self.repo = repo
        self.provider = provider
        self.breaker = breaker or CircuitBreaker(now_fn=now_fn)
        self._now = now_fn
        self._sleep = sleep_fn
        self.retry_delay = retry_delay
        self.limit_per_query = limit_per_query
        self._secrets = secrets

    # ------------------------------------------------------------------ #
    def collect_once(self, assets: Sequence[str]) -> CollectStats:
        """Run one collection cycle for ``assets``; never raises for provider faults."""
        started = self._now()
        stats = CollectStats()
        if not self.breaker.allow():
            stats.circuit_open = True
            stats.error = "circuit_open"
            self._record_run(started, stats)
            return stats
        queries = queries_for_assets(assets)
        stats.detail["queries"] = len(queries)
        published_after = started - timedelta(hours=FETCH_LOOKBACK_HOURS)
        t0 = time.monotonic()
        try:
            items = self._fetch_with_retry(queries, published_after)
        except ProviderUnavailable as exc:
            stats.latency_ms = int((time.monotonic() - t0) * 1000)
            stats.error = redact(exc.reason, self._secrets)[:512]
            self.breaker.record_failure()
            stats.detail["breaker_state"] = self.breaker.state
            self._record_run(started, stats)
            log.warning("news provider %s unavailable: %s",
                        self.provider.name, stats.error)
            return stats
        stats.latency_ms = int((time.monotonic() - t0) * 1000)
        self.breaker.record_success()
        stats.ok = True
        stats.fetched = len(items)
        stats.skipped_invalid = int(getattr(self.provider, "last_skipped", 0) or 0)
        self._store(items, started, stats)
        stats.detail["breaker_state"] = self.breaker.state
        self._record_run(started, stats)
        return stats

    def _fetch_with_retry(self, queries, published_after) -> list[NewsItem]:
        """One approved retry for idempotent GET fetches, then give up."""
        try:
            return self.provider.fetch_news(
                queries=queries, published_after=published_after,
                limit=self.limit_per_query)
        except ProviderUnavailable:
            if self.retry_delay:
                self._sleep(self.retry_delay)
            return self.provider.fetch_news(
                queries=queries, published_after=published_after,
                limit=self.limit_per_query)

    # ------------------------------------------------------------------ #
    def _store(self, items: list[NewsItem], now: datetime, stats: CollectStats):
        for item in items:
            valid = self._validate(item, now, stats)
            if valid is None:
                continue
            assets, currencies = associate(
                (valid.headline, valid.summary or "",
                 *(self._entity_names(valid),)))
            valid = valid.with_association(assets, currencies)
            valid = NewsItem(**{**valid.__dict__, "fetched_at_utc": now})
            fields = valid.as_row_fields()
            _, created = self.repo.upsert_news_item(fields)
            if not created:
                stats.duplicates += 1
                continue
            if assets:
                stats.associated += 1
            stats.stored += 1

    @staticmethod
    def _entity_names(item: NewsItem) -> str:
        # Provider entity names are folded into the association haystack by
        # adapters that carry them in the contract; Task 2 adapters return
        # headline/summary only, so this is empty today (kept seam-stable).
        return ""

    def _validate(self, item: NewsItem, now: datetime,
                  stats: CollectStats) -> NewsItem | None:
        """Safety/quality gate: untrusted provider output, treated as data.

        Rejects non-http(s) URLs, empty headlines, future-dated items beyond
        clock-skew tolerance, and implausibly old items. Text is stored
        verbatim (inert data — never executed, templated, or interpreted);
        over-long headlines are truncated to the column width.
        """
        parsed = urlparse(item.url or "")
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            stats.skipped_invalid += 1
            return None
        headline = (item.headline or "").strip()
        if not headline:
            stats.skipped_invalid += 1
            return None
        if item.published_at_utc > now + timedelta(minutes=FUTURE_SKEW_MINUTES):
            stats.skipped_invalid += 1
            return None
        if item.published_at_utc < now - timedelta(days=MAX_ITEM_AGE_DAYS):
            stats.skipped_invalid += 1
            return None
        if self.repo.news_content_hash_seen(
                item.content_hash,
                since_utc=item.published_at_utc - timedelta(hours=CONTENT_DEDUP_WINDOW_HOURS)):
            stats.duplicates += 1
            return None
        return item

    # ------------------------------------------------------------------ #
    def _record_run(self, started: datetime, stats: CollectStats) -> None:
        try:
            self.repo.record_provider_run(
                provider=self.provider.name, kind="news",
                started_at_utc=started, finished_at_utc=self._now(),
                ok=stats.ok, latency_ms=stats.latency_ms,
                items_count=stats.stored if stats.ok else None,
                error_reason=stats.error,
                detail={**stats.detail, "fetched": stats.fetched,
                        "duplicates": stats.duplicates,
                        "skipped_invalid": stats.skipped_invalid,
                        "associated": stats.associated,
                        "circuit_open": stats.circuit_open})
        except Exception as exc:  # diagnostics must never break collection
            log.warning("could not record provider run: %s",
                        redact(str(exc), self._secrets))
