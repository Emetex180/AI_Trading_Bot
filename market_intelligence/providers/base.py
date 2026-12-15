"""News provider abstraction (architecture §6).

A provider's only job is one HTTP conversation: fetch → normalise into
:class:`NewsItem` contracts → raise :class:`ProviderUnavailable` on any
failure. Providers never touch the database, MT5, or signals, and never
retry — retry/circuit-break policy lives in the service so it is identical
for every provider. Transports are injectable so tests never touch the
network (the `ai.analyzer` convention).
"""
from __future__ import annotations

from datetime import datetime
from typing import Protocol, Sequence

from ..contracts import EconomicEvent, NewsItem


class NewsProvider(Protocol):
    name: str

    def fetch_news(self, *, queries: Sequence[str],
                   published_after: datetime, limit: int) -> list[NewsItem]:
        """Fetch articles matching any of ``queries`` published after the cutoff.

        Raises :class:`ProviderUnavailable` (reason redacted) on any failure:
        disabled, HTTP error, timeout, malformed body.
        """
        ...


class CalendarProvider(Protocol):
    name: str

    def fetch_events(self, *, date_from: datetime,
                     date_to: datetime) -> list[EconomicEvent]:
        """Fetch events scheduled in [date_from, date_to] (naive UTC bounds).

        Raises :class:`ProviderUnavailable` (reason redacted) on any failure:
        disabled, HTTP error, timeout, malformed body. Filtering to relevant
        currencies happens in the service, not the adapter.
        """
        ...


from dataclasses import dataclass


@dataclass(frozen=True)
class RawLlmResult:
    """One LLM call's parsed output plus provider-reported usage."""

    parsed: dict
    model: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None


class LlmProvider(Protocol):
    name: str
    model: str

    def analyze(self, bundle) -> RawLlmResult:
        """Run one signal-specific analysis over a ContextBundle.

        Raises :class:`ProviderUnavailable` (reason redacted: `disabled`,
        `timeout`, `http_error`, `malformed_response`, …) on any failure.
        Output *validation* is the caller's job — providers only transport.
        """
        ...
