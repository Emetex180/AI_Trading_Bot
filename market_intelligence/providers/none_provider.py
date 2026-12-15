"""The safe-disabled news provider — the default until licensing allows more.

Every fetch raises ``ProviderUnavailable("disabled")`` so the service records
an explicit unavailable diagnostic instead of silence. This is also what an
unknown provider name resolves to at build time (see `worker.build_news_service`).
"""
from __future__ import annotations

from datetime import datetime
from typing import Sequence

from ..contracts import NewsItem, ProviderUnavailable


class NoneNewsProvider:
    name = "none"

    def fetch_news(self, *, queries: Sequence[str],
                   published_after: datetime, limit: int) -> list[NewsItem]:
        raise ProviderUnavailable("disabled")


class NoneCalendarProvider:
    """Safe-disabled calendar provider — the default (licensing gate G2)."""

    name = "none"

    def fetch_events(self, *, date_from, date_to):
        raise ProviderUnavailable("disabled")


class NoneLlmProvider:
    """Safe-disabled LLM provider — the default until AI is enabled (G3)."""

    name = "none"
    model = ""

    def analyze(self, bundle):
        raise ProviderUnavailable("disabled")
