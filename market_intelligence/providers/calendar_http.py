"""TradingEconomics calendar HTTP adapter (architecture §6, primary candidate).

LICENSING/PRICING GATE (G2, architecture §18): TradingEconomics is preferred
conditional on acceptable written pricing, licensing and redistribution
terms. Nothing here may be activated with a real key until that gate passes;
with no key configured the adapter raises ``missing_credentials`` before any
network call. FMP remains the conditional fallback candidate (not wired —
see `worker.build_calendar_service`); it is never auto-activated.

Field names per TradingEconomics calendar schema summaries checked in
Task 1 (``CalendarID, Date, Country, Event, Previous, Forecast, Actual,
Revised, Importance, Currency, Unit, URL/SourceURL``; Importance 1=low,
2=medium, 3=high; ``Date`` is UTC). Live-shape verification requires a
licensed key (Gate G2 follow-up). Values are preserved exactly as supplied;
empty strings become ``None`` (not yet published — never invented zeros).
The API key travels in the ``c`` query parameter, so every error path is
redacted before it can be logged or persisted.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

import requests  # type: ignore

from ..contracts import EconomicEvent, ProviderUnavailable
from ..redaction import redact
from .news_http import parse_published_at

DEFAULT_BASE_URL = "https://api.tradingeconomics.com/calendar"

#: TE documented importance scale. Unknown raw values keep label None with
#: the raw value preserved in provider_importance (never reinterpreted).
IMPORTANCE_LABELS = {"1": "low", "2": "medium", "3": "high"}


def _transport_te(url: str, params: dict, timeout: float) -> dict:
    resp = requests.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _text_value(raw) -> str | None:
    """Preserve a provider economic value exactly; empty means unpublished."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, float):
        return str(int(raw)) if raw.is_integer() else str(raw)
    text = str(raw)
    return text if text.strip() else None


class TradingEconomicsCalendarProvider:
    name = "tradingeconomics"

    def __init__(self, api_key: str = "", *, transport: Callable | None = None,
                 timeout: float = 10.0, base_url: str = DEFAULT_BASE_URL):
        self._api_key = api_key
        self.timeout = timeout
        self.base_url = base_url
        self.transport = transport or _transport_te
        self.last_skipped = 0

    def fetch_events(self, *, date_from: datetime,
                     date_to: datetime) -> list[EconomicEvent]:
        if not self._api_key:
            raise ProviderUnavailable("missing_credentials")
        self.last_skipped = 0
        params = {
            "c": self._api_key,
            "f": "json",
            "d1": date_from.strftime("%Y-%m-%d"),
            "d2": date_to.strftime("%Y-%m-%d"),
        }
        try:
            body = self.transport(self.base_url, params, self.timeout)
        except Exception as exc:
            raise ProviderUnavailable(
                redact(f"http_error:{type(exc).__name__}:{exc}",
                       (self._api_key,))) from None
        if not isinstance(body, list):
            raise ProviderUnavailable("malformed_response")
        events: list[EconomicEvent] = []
        for raw in body:
            event = self._normalise(raw)
            if event is None:
                self.last_skipped += 1
                continue
            events.append(event)
        return events

    def _normalise(self, raw) -> EconomicEvent | None:
        if not isinstance(raw, dict):
            return None
        name = str(raw.get("Event") or "").strip()
        scheduled = parse_published_at(raw.get("Date"))
        if not name or scheduled is None:
            return None
        raw_importance = raw.get("Importance")
        provider_importance = (
            None if raw_importance is None or str(raw_importance).strip() == ""
            else str(raw_importance).strip())
        currency = str(raw.get("Currency") or "").strip().upper() or None
        country = str(raw.get("Country") or "").strip() or None
        source_url = str(raw.get("URL") or raw.get("SourceURL") or "").strip() or None
        return EconomicEvent(
            provider=self.name,
            provider_event_id=(
                str(raw.get("CalendarID")) if raw.get("CalendarID") is not None
                else None),
            name=name,
            currency=currency,
            country=country,
            scheduled_at_utc=scheduled,
            importance=IMPORTANCE_LABELS.get(provider_importance or ""),
            provider_importance=provider_importance,
            previous_value=_text_value(raw.get("Previous")),
            forecast_value=_text_value(raw.get("Forecast")),
            actual_value=_text_value(raw.get("Actual")),
            revised_value=_text_value(raw.get("Revised")),
            unit=_text_value(raw.get("Unit")),
            source_url=source_url,
        )
