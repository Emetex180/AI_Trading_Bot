"""Frozen contracts for the Phase 4 Task 3 market-intelligence layer.

Read-only, advisory-only descriptions of observable market conditions. Nothing
in this package can change a model, a session, an asset permission, risk, or
execution; see ``docs/PHASE_4_TASK_3_MARKET_INTELLIGENCE.md``.

All timestamps are naive UTC, matching the repository convention; a value that
cannot be measured is ``None`` — never an invented zero or a fabricated "now".
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

# --------------------------------------------------------------------------- #
# Data-quality status vocabulary (one status per timeframe observation)
# --------------------------------------------------------------------------- #
STATUS_VALID = "valid"
STATUS_INCOMPLETE = "incomplete"
STATUS_STALE = "stale"
STATUS_MISSING = "missing"
STATUS_INVALID = "invalid"
STATUS_INSUFFICIENT = "insufficient_data"

DATA_STATUSES = (STATUS_VALID, STATUS_INCOMPLETE, STATUS_STALE,
                 STATUS_MISSING, STATUS_INVALID, STATUS_INSUFFICIENT)

# --------------------------------------------------------------------------- #
# Regime vocabulary — descriptions of observed conditions, never trade signals
# --------------------------------------------------------------------------- #
REGIME_TRENDING = "trending"
REGIME_RANGING = "ranging"
REGIME_HIGH_VOLATILITY = "high_volatility"
REGIME_LOW_VOLATILITY = "low_volatility"
REGIME_VOLATILITY_EXPANSION = "volatility_expansion"
REGIME_VOLATILITY_CONTRACTION = "volatility_contraction"
REGIME_UNCLEAR = "unclear"

REGIMES = (
    REGIME_TRENDING,
    REGIME_RANGING,
    REGIME_HIGH_VOLATILITY,
    REGIME_LOW_VOLATILITY,
    REGIME_VOLATILITY_EXPANSION,
    REGIME_VOLATILITY_CONTRACTION,
    REGIME_UNCLEAR,
)

REGIME_LABELS = {
    REGIME_TRENDING: "Trending",
    REGIME_RANGING: "Ranging / consolidating",
    REGIME_HIGH_VOLATILITY: "High volatility",
    REGIME_LOW_VOLATILITY: "Low volatility",
    REGIME_VOLATILITY_EXPANSION: "Volatility expansion",
    REGIME_VOLATILITY_CONTRACTION: "Volatility contraction",
    REGIME_UNCLEAR: "Unclear / mixed",
}

DIRECTION_UP = "up"
DIRECTION_DOWN = "down"
DIRECTION_FLAT = "flat"

#: Phase 3 volatility labels (``market_intelligence.volatility``) mapped into
#: three descriptive volatility levels.
VOLATILITY_LEVELS = ("low", "normal", "high")

SESSION_OUTSIDE_KEY = "outside_session"
SESSION_NOT_APPLICABLE_KEY = "not_applicable"


# --------------------------------------------------------------------------- #
# Data-source and data-quality records
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SourceInfo:
    """What local market-data source backs one configured instrument."""

    asset: str
    configured: bool
    enabled: bool
    export_symbol: str | None
    status: str                     # available | missing
    reason: str
    source_kind: str                # dedicated_manifest | adjusted_view | none
    dataset: str | None             # path relative to the history root
    bars_file: str | None
    rows: int
    sha256: str | None
    hash_verified: bool
    timestamp_interpretation: str | None
    timestamp_verification_status: str | None
    offset_hours: float | None
    contract_verified: bool
    contract_description: str | None
    contract_path: str | None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SpreadSummary:
    """Spread evidence from the M1 source records (never zero-filled)."""

    asset: str
    unit: str
    m1_bars: int
    bars_with_record: int
    positive_bars: int
    zero_bars: int
    missing_bars: int
    positive_coverage_ratio: float | None
    latest_raw_points: int | None
    latest_points: int | None
    median_points: float | None
    mean_points: float | None
    min_positive_points: int | None
    max_points: int | None
    point_size: float | None
    median_spread_price: float | None
    status: str                     # usable | limited | unavailable
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SessionSummary:
    """Observable session behaviour on one timeframe (NY-clock sessions)."""

    key: str
    label: str
    window_ny: str
    start_ny: str
    end_ny: str
    bars: int
    sufficient: bool
    status: str                     # ok | insufficient_data
    mean_range: float | None
    median_range: float | None
    mean_range_atr: float | None
    range_ratio_vs_overall: float | None
    up_bar_fraction: float | None
    body_to_range_ratio: float | None


# --------------------------------------------------------------------------- #
# Per-timeframe market context
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TimeframeContext:
    """Deterministic market context for one instrument on one timeframe.

    ``metrics``, ``structure``, ``data_quality`` and ``freshness`` are plain
    dicts because their keys describe variable evidence (counts, ratios,
    reasons); everything that can be absent is ``None``.
    """

    asset: str
    timeframe: str
    status: str
    classification_available: bool
    regime: str | None
    regime_label: str | None
    trend_direction: str | None
    volatility_label: str | None
    observations: tuple[str, ...]
    metrics: dict
    structure: dict
    data_quality: dict
    sessions: tuple[SessionSummary, ...]
    outside_session_bars: int
    as_of_utc: datetime | None
    last_bar_close_utc: datetime | None
    freshness: dict
    unavailable_reason: str | None = None


# --------------------------------------------------------------------------- #
# Historical regime analysis (no lookahead)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class HistoryPoint:
    t_utc: datetime                 # bar open time
    regime: str | None
    direction: str | None           # trend direction, only when trending
    volatility_label: str | None
    relative_atr: float | None
    atr_change_ratio: float | None
    efficiency_ratio: float | None
    displacement_atr: float | None
    unavailable_reason: str | None = None


@dataclass(frozen=True)
class RegimeSegment:
    regime: str
    trend_direction: str | None
    start_utc: datetime
    end_utc: datetime               # close time of the last bar in the segment
    bars: int
    duration_minutes: int


@dataclass(frozen=True)
class RegimeTransition:
    from_regime: str
    to_regime: str
    at_utc: datetime                # open time of the first bar of the new regime
    from_direction: str | None = None
    to_direction: str | None = None


@dataclass(frozen=True)
class RegimeDurationStats:
    regime: str
    observations: int
    share_of_classified: float | None
    segments: int
    total_duration_minutes: int
    mean_duration_minutes: float | None
    median_duration_minutes: float | None
    max_duration_minutes: int | None


@dataclass(frozen=True)
class RegimeHistory:
    asset: str
    timeframe: str
    bars: int
    classified_bars: int
    unclassified_bars: int
    warmup_bars: int
    unavailable_frequency: float | None
    unavailable_by_reason: dict
    points: tuple[HistoryPoint, ...]
    segments: tuple[RegimeSegment, ...]
    transitions: tuple[RegimeTransition, ...]
    transition_counts: dict
    durations: tuple[RegimeDurationStats, ...]
    volatility: dict
    session_regime_counts: dict
    data_quality: dict


# --------------------------------------------------------------------------- #
# Stored Phase 3 volatility snapshot (current-data source, read-only)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class StoredSnapshotContext:
    asset: str
    present: bool
    status: str | None
    volatility_label: str | None
    relative_atr_m5: float | None
    atr_by_tf: dict
    range_expansion: float | None
    spread_points: float | None
    as_of_candle_utc: datetime | None
    computed_at_utc: datetime | None
    age_minutes: float | None
    stale: bool
    note: str


# --------------------------------------------------------------------------- #
# Report records
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class AssetContext:
    asset: str
    configured: bool
    enabled: bool
    source: SourceInfo
    spread: SpreadSummary
    timeframes: dict                # timeframe key -> TimeframeContext
    stored_snapshot: StoredSnapshotContext | None
    histories: dict                 # timeframe key -> RegimeHistory (when requested)


@dataclass(frozen=True)
class RegimeReport:
    generated_at_utc: datetime
    data_root: str
    assets: tuple[AssetContext, ...]
    methodology: dict
    notes: tuple[str, ...] = ()
