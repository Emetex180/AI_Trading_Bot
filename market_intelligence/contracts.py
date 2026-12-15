"""Boundary contracts for news intelligence (architecture §5/§8).

Frozen dataclasses only — nothing here mutates. Timestamps are naive UTC,
matching the repository convention; a missing value is ``None``, never an
invented zero or a fabricated "now".
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from datetime import datetime


class ProviderUnavailable(RuntimeError):
    """A provider could not deliver data (disabled, down, malformed, …).

    ``reason`` is a short, secret-redacted machine-readable string safe to
    persist in `provider_runs.error_reason`. Callers must never embed raw
    exception text or request URLs (they can contain api keys) here without
    passing them through :mod:`market_intelligence.redaction` first.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def url_hash(url: str) -> str:
    """Stable hash of the normalised article URL (the dedup key with provider)."""
    return hashlib.sha256(url.strip().lower().encode("utf-8")).hexdigest()


def _normalise_headline(headline: str) -> str:
    text = re.sub(r"[^a-z0-9 ]+", " ", headline.lower())
    return re.sub(r"\s+", " ", text).strip()


def content_hash(headline: str) -> str:
    """Hash of the normalised headline — catches syndicated duplicates that
    arrive under different URLs/sources. Windowed by the caller (see
    ``Repository.news_content_hash_seen``), so identical headlines on later
    days are not suppressed forever."""
    return hashlib.sha256(_normalise_headline(headline).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class NewsItem:
    """One normalised article as returned by a provider adapter.

    `published_at_utc` is when the source published it; `event_at_utc` is when
    the underlying event occurred/will occur, when the provider distinguishes
    the two — ``None`` when unknown. Publication time is never presented as
    event time by inventing a value.
    """

    provider: str
    provider_item_id: str | None
    url: str
    headline: str
    source: str
    summary: str | None
    published_at_utc: datetime
    event_at_utc: datetime | None = None
    assets: tuple[str, ...] = ()
    currencies: tuple[str, ...] = ()
    fetched_at_utc: datetime | None = None

    @property
    def url_hash(self) -> str:
        return url_hash(self.url)

    @property
    def content_hash(self) -> str:
        return content_hash(self.headline)

    def with_association(self, assets: tuple[str, ...],
                         currencies: tuple[str, ...]) -> "NewsItem":
        return replace(self, assets=tuple(assets), currencies=tuple(currencies))

    def as_row_fields(self) -> dict:
        """Repository-ready fields (lists for JSON columns, naive UTC)."""
        return {
            "provider": self.provider,
            "provider_item_id": self.provider_item_id,
            "url": self.url,
            "url_hash": self.url_hash,
            "headline": self.headline[:512],
            "source": self.source[:128],
            "summary": self.summary,
            "published_at_utc": self.published_at_utc,
            "event_at_utc": self.event_at_utc,
            "assets": list(self.assets),
            "currencies": list(self.currencies),
            "content_hash": self.content_hash,
            "fetched_at_utc": self.fetched_at_utc,
        }


@dataclass(frozen=True)
class EconomicEvent:
    """One normalised economic-calendar event as returned by a provider.

    Scheduled time is the event's own instant (naive UTC); publication vs
    retrieval times are never conflated — `fetched_at_utc` is recorded only
    at persistence. Economic values are preserved exactly as supplied
    (strings like ``"178K"`` or ``"2.5%"``); not-yet-published values are
    ``None``, never ``""`` or 0.
    """

    provider: str
    provider_event_id: str | None
    name: str
    currency: str | None
    country: str | None
    scheduled_at_utc: datetime
    importance: str | None = None            # normalised label (low/medium/high)
    provider_importance: str | None = None   # provider's raw level, verbatim
    previous_value: str | None = None
    forecast_value: str | None = None
    actual_value: str | None = None
    revised_value: str | None = None
    unit: str | None = None
    source_url: str | None = None
    fetched_at_utc: datetime | None = None
    updated_at_utc: datetime | None = None

    def as_row_fields(self) -> dict:
        """Repository-ready fields (naive UTC; ``updated_at`` defaults to fetch)."""
        fetched = self.fetched_at_utc
        return {
            "provider": self.provider,
            "provider_event_id": self.provider_event_id,
            "name": self.name,
            "currency": self.currency,
            "country": self.country,
            "scheduled_at_utc": self.scheduled_at_utc,
            "importance": self.importance,
            "provider_importance": self.provider_importance,
            "previous_value": self.previous_value,
            "forecast_value": self.forecast_value,
            "actual_value": self.actual_value,
            "revised_value": self.revised_value,
            "unit": self.unit,
            "source_url": self.source_url,
            "fetched_at_utc": fetched,
            "updated_at_utc": self.updated_at_utc or fetched,
        }


@dataclass(frozen=True)
class MarketConditions:
    """One volatility/market-conditions snapshot (Task 4, advisory only).

    `status` gates interpretation: only ``"ok"`` snapshots carry a
    `volatility_label`. Metrics are ``None`` — never 0 — when the underlying
    data cannot support them. `detail` records calculation provenance
    (periods, candle counts, dropped/invalid counts, reference points).
    """

    asset: str
    computed_at_utc: datetime
    as_of_candle_utc: datetime | None
    atr_by_tf: dict
    relative_atr_m5: float | None = None
    volatility_label: str | None = None   # suppressed|normal|elevated|abnormal
    range_expansion: float | None = None
    spread_points: float | None = None
    status: str = "unavailable"           # ok|insufficient_data|stale|invalid_data|unavailable
    detail: dict = None  # type: ignore[assignment]

    def __post_init__(self):
        if self.detail is None:
            object.__setattr__(self, "detail", {})

    def as_row_fields(self) -> dict:
        return {
            "asset": self.asset,
            "computed_at_utc": self.computed_at_utc,
            "as_of_candle_utc": self.as_of_candle_utc,
            "atr": dict(self.atr_by_tf),
            "relative_atr_m5": self.relative_atr_m5,
            "range_expansion": self.range_expansion,
            "volatility_label": self.volatility_label,
            "spread_points": self.spread_points,
            "status": self.status,
            "detail": dict(self.detail),
        }


# --------------------------------------------------------------------------- #
# Task 5: signal-specific AI analysis contracts (architecture §5, D4/D-e)
# --------------------------------------------------------------------------- #
VERDICT_SUPPORTS = "SUPPORTS"
VERDICT_CONFLICTS = "CONFLICTS"
VERDICT_INCONCLUSIVE = "INCONCLUSIVE"
VERDICT_UNAVAILABLE = "UNAVAILABLE"
VERDICTS = frozenset({VERDICT_SUPPORTS, VERDICT_CONFLICTS,
                      VERDICT_INCONCLUSIVE, VERDICT_UNAVAILABLE})
#: Verdicts an LLM may return; UNAVAILABLE is reserved for service-side failure.
LLM_VERDICTS = frozenset({VERDICT_SUPPORTS, VERDICT_CONFLICTS, VERDICT_INCONCLUSIVE})
STANCES = frozenset({"supporting", "conflicting", "neutral"})

PROMPT_VERSION = "signal-analysis-v1"


@dataclass(frozen=True)
class EvidenceRef:
    """Traceable pointer from an analysis back to its source record."""

    kind: str            # news | event | volatility | signal
    ref_id: str          # e.g. "news:42", "event:7", "volatility:XAUUSD@<iso>"
    label: str
    at_utc: datetime | None = None
    url: str | None = None

    def as_dict(self) -> dict:
        return {"kind": self.kind, "id": self.ref_id, "label": self.label,
                "at_utc": self.at_utc.isoformat() if self.at_utc else None,
                "url": self.url}


@dataclass(frozen=True)
class ContextBundle:
    """Everything the analysis engine may legitimately look at for one signal.

    Plain dicts/lists only, so the prompt rendering and tests stay simple.
    `missing` names every evidence class that could not be obtained — the
    model must carry these into `unknowns`, never treat absence as support.
    """

    signal: dict
    news: tuple = ()
    events: tuple = ()
    conditions: dict | None = None
    evidence_refs: tuple = ()
    missing: tuple = ()
    context_as_of_utc: datetime | None = None
    market_data_as_of_utc: datetime | None = None

    def evidence_ids(self) -> set[str]:
        return {ref.ref_id for ref in self.evidence_refs}
