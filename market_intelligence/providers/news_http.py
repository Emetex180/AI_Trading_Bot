"""Marketaux HTTP adapter for news (architecture §6, primary candidate).

LICENSING GATE (architecture §18): this adapter must not be activated with a
real key until written licensing/redistribution approval is obtained. It is
fully implemented and tested offline with mocked transports; with no key
configured it raises ``ProviderUnavailable("missing_credentials")`` before
any network call.

API shape (checked against Marketaux docs summaries 2026-12-09; live
verification requires a licensed key and is a Task 2 follow-up):
``GET /v1/news/all`` with ``api_token``, ``language``, ``published_after``,
``limit``, ``search``; articles carry ``uuid, title, description, url,
source, published_at, entities[]``. The token travels in the query string,
so every error path redacts before it can be logged or persisted.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable, Sequence
from urllib.parse import urlparse

import requests  # type: ignore

from ..contracts import NewsItem, ProviderUnavailable
from ..redaction import redact

DEFAULT_BASE_URL = "https://api.marketaux.com/v1/news/all"


def _transport_marketaux(url: str, params: dict, timeout: float) -> dict:
    resp = requests.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def parse_published_at(raw) -> datetime | None:
    """Parse an ISO-8601 timestamp to naive UTC; ``None`` when unparseable.

    Aware values convert properly; naive values are assumed UTC (documented
    assumption — Marketaux returns UTC ``…Z`` timestamps).
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


class MarketauxNewsProvider:
    name = "marketaux"

    def __init__(self, api_key: str = "", *, transport: Callable | None = None,
                 timeout: float = 10.0, base_url: str = DEFAULT_BASE_URL):
        self._api_key = api_key
        self.timeout = timeout
        self.base_url = base_url
        self.transport = transport or _transport_marketaux
        #: Items skipped during the last fetch for missing/invalid fields.
        self.last_skipped = 0

    def fetch_news(self, *, queries: Sequence[str],
                   published_after: datetime, limit: int) -> list[NewsItem]:
        if not self._api_key:
            raise ProviderUnavailable("missing_credentials")
        self.last_skipped = 0
        items: list[NewsItem] = []
        seen_ids: set[str] = set()
        for query in queries:
            params = {
                "api_token": self._api_key,
                "language": "en",
                "published_after": published_after.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "limit": max(1, int(limit)),
                "search": query,
            }
            try:
                body = self.transport(self.base_url, params, self.timeout)
            except Exception as exc:  # HTTP, timeout, connection — one outcome
                raise ProviderUnavailable(
                    redact(f"http_error:{type(exc).__name__}:{exc}",
                           (self._api_key,))) from None
            if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                raise ProviderUnavailable("malformed_response")
            for raw in body["data"]:
                item = self._normalise(raw)
                if item is None:
                    self.last_skipped += 1
                    continue
                key = item.provider_item_id or item.url
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                items.append(item)
        return items

    def _normalise(self, raw) -> NewsItem | None:
        if not isinstance(raw, dict):
            return None
        url = str(raw.get("url") or "").strip()
        headline = str(raw.get("title") or "").strip()
        published = parse_published_at(raw.get("published_at"))
        if not url or not headline or published is None:
            return None
        # Provider URLs are untrusted input that later reaches browser
        # anchors; only web schemes may enter storage (Task 9 review).
        if urlparse(url).scheme.lower() not in ("http", "https"):
            return None
        source = str(raw.get("source") or "").strip() or urlparse(url).netloc
        summary = str(raw.get("description") or raw.get("snippet") or "").strip() or None
        return NewsItem(
            provider=self.name,
            provider_item_id=str(raw.get("uuid") or "") or None,
            url=url,
            headline=headline,
            source=source,
            summary=summary,
            published_at_utc=published,
            event_at_utc=None,  # provider does not distinguish event time
        )
