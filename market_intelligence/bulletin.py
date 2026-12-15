"""Deterministic per-asset market bulletin cache (Phase 3 Task 8, §4.2-A).

The initial Telegram alert embeds a *deterministic* market-context bulletin
(cached news/events/volatility, labelled with its as-of time) plus the
pending line; the per-signal LLM verdict replaces the pending line later
via in-place edit. The bulletin must be available synchronously in the
scanner callback, which may perform no database query — so it is read from
this process-wide in-memory cache, populated only by the existing worker
threads (news/calendar pollers refresh from their own sessions after each
cycle; the runner's volatility publish loop updates the volatility part).
The scanner only reads the dict. A cold cache (workers off, first minutes
after boot) yields no bulletin — the pending line still shows, honestly.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta

from trading import time_utils as tu

MAX_NEWS_AGE_HOURS = 4
MAX_EVENT_PAST_HOURS = 2
MAX_EVENT_FUTURE_HOURS = 8
MAX_VOLATILITY_AGE_MINUTES = 15


def _hhmm(value: datetime | None) -> str:
    return value.strftime("%H:%M") if value else "—"


class BulletinCache:
    """Thread-safe in-memory snapshot of the freshest per-asset context."""

    def __init__(self, now_fn=tu.now_utc):
        self._lock = threading.Lock()
        self._news: dict[str, tuple] = {}        # asset -> (items, as_of)
        self._events: dict[str, tuple] = {}      # asset -> (event_tuple, as_of)
        self._volatility: dict[str, tuple] = {}  # asset -> (label, rel, as_of)
        self._now = now_fn

    def clear(self) -> None:
        with self._lock:
            self._news.clear()
            self._events.clear()
            self._volatility.clear()

    def update_news(self, by_asset: dict) -> None:
        with self._lock:
            for asset, items in by_asset.items():
                self._news[asset] = (tuple(items), self._now())

    def update_event(self, asset: str, event) -> None:
        with self._lock:
            self._events[asset] = (tuple(event), self._now())

    def update_volatility(self, asset: str, label, relative_atr, as_of) -> None:
        with self._lock:
            self._volatility[asset] = (label, relative_atr, as_of)

    def refresh_news(self, repo, *, now=None) -> None:
        """Rebuild the news part from one worker-session query (bounded)."""
        now = now or self._now()
        rows = repo.recent_news(since_utc=now - timedelta(hours=MAX_NEWS_AGE_HOURS),
                                limit=100)
        by_asset: dict[str, list] = {}
        for row in rows:
            for asset in (getattr(row, "assets", None) or ()):
                items = by_asset.setdefault(asset, [])
                if len(items) < 2:
                    items.append((row.headline, row.source, row.published_at_utc))
        self.update_news(by_asset)

    def refresh_events(self, repo, *, now=None) -> None:
        """Rebuild the calendar part: next medium/high event per asset."""
        from .asset_mapping import assets_for_currency

        now = now or self._now()
        rows = repo.economic_events_in_window(
            start_utc=now - timedelta(hours=MAX_EVENT_PAST_HOURS),
            end_utc=now + timedelta(hours=MAX_EVENT_FUTURE_HOURS), limit=200)
        seen: set[str] = set()
        for row in rows:
            if row.importance is not None and row.importance not in ("medium", "high"):
                continue
            for asset in assets_for_currency(row.currency):
                if asset in seen:
                    continue
                seen.add(asset)
                self.update_event(asset, (row.name, row.importance,
                                           row.scheduled_at_utc))

    def bulletin_for(self, asset: str) -> str | None:
        """Deterministic bulletin text for one asset, or None if nothing
        fresh is cached. Stale components drop out individually."""
        if not asset:
            return None
        now = self._now()
        with self._lock:
            news_items, news_as_of = self._news.get(asset, ((), None))
            event, event_as_of = self._events.get(asset, (None, None))
            vol = self._volatility.get(asset)
        parts: list[str] = []
        stamps: list[datetime] = []

        fresh_news = [(h, s, p) for (h, s, p) in news_items
                      if p is not None and now - p <= timedelta(hours=MAX_NEWS_AGE_HOURS)]
        if fresh_news:
            frags = []
            for headline, source, published in fresh_news[:2]:
                frags.append(f'"{headline}" ({source} {_hhmm(published)} UTC)')
                stamps.append(published)
            parts.append("News: " + " · ".join(frags))
            if news_as_of:
                stamps.append(news_as_of)

        if event:
            name, importance, scheduled = event
            if (scheduled is not None
                    and -timedelta(hours=MAX_EVENT_PAST_HOURS) <= scheduled - now
                    <= timedelta(hours=MAX_EVENT_FUTURE_HOURS)):
                parts.append(f"Next: {name} ({importance or '—'}) {_hhmm(scheduled)} UTC")
                stamps.append(scheduled)
                if event_as_of:
                    stamps.append(event_as_of)

        if vol:
            label, relative, as_of = vol
            if label and as_of is not None and now - as_of <= timedelta(
                    minutes=MAX_VOLATILITY_AGE_MINUTES):
                rel = f" ×{relative:.2f}" if isinstance(relative, (int, float)) else ""
                parts.append(f"Volatility: {label}{rel}")
                stamps.append(as_of)

        if not parts:
            return None
        as_of = max(stamps) if stamps else now
        text = f"Market context (as of {_hhmm(as_of)} UTC): " + " · ".join(parts)
        return text[:600]


#: Process-wide cache singleton. Populated by the intelligence poll workers
#: and the runner's volatility publish loop; read by scanners at send time.
bulletin_cache = BulletinCache()
