"""Frozen contracts for the Phase 4 Task 5 read-only research agent.

The research agent is a deterministic, local-Python investigation layer over
the existing Tasks 1-4 evidence. It never writes to the database, never
changes a model, a signal, risk or execution, never calls the network and
never requires an external AI provider. See
``docs/PHASE_4_TASK_5_AI_RESEARCH_AGENT.md``.

All timestamps are naive UTC, matching the repository convention. A value that
cannot be established from the stored evidence is ``None`` - never an invented
zero, a guessed fill or a fabricated confidence score.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

# --------------------------------------------------------------------------- #
# Finding classifications (the only vocabulary a finding may use)
# --------------------------------------------------------------------------- #
VERIFIED_OBSERVATION = "VERIFIED_OBSERVATION"
STATISTICAL_OBSERVATION = "STATISTICAL_OBSERVATION"
HYPOTHESIS = "HYPOTHESIS"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
DATA_QUALITY_WARNING = "DATA_QUALITY_WARNING"

FINDING_CLASSES = (
    VERIFIED_OBSERVATION,
    STATISTICAL_OBSERVATION,
    HYPOTHESIS,
    INSUFFICIENT_EVIDENCE,
    DATA_QUALITY_WARNING,
)

# --------------------------------------------------------------------------- #
# Research categories (which required investigation capability produced it)
# --------------------------------------------------------------------------- #
CATEGORY_TRADE_OUTCOMES = "trade_outcomes"
CATEGORY_MODEL_PERFORMANCE = "model_performance"
CATEGORY_MODEL_COMPARISON = "model_comparison"
CATEGORY_MARKET_REGIME = "market_regime"
CATEGORY_EXECUTION_QUALITY = "execution_quality"
CATEGORY_RECURRING_PATTERN = "recurring_pattern"
CATEGORY_DATA_QUALITY = "data_quality"

CATEGORIES = (
    CATEGORY_TRADE_OUTCOMES,
    CATEGORY_MODEL_PERFORMANCE,
    CATEGORY_MODEL_COMPARISON,
    CATEGORY_MARKET_REGIME,
    CATEGORY_EXECUTION_QUALITY,
    CATEGORY_RECURRING_PATTERN,
    CATEGORY_DATA_QUALITY,
)

# --------------------------------------------------------------------------- #
# Descriptive confidence levels (never a numeric score)
# --------------------------------------------------------------------------- #
CONFIDENCE_NOT_ASSESSABLE = "not_assessable"
CONFIDENCE_LOW = "low"
CONFIDENCE_MODERATE = "moderate"

CONFIDENCE_LEVELS = (
    CONFIDENCE_NOT_ASSESSABLE,
    CONFIDENCE_LOW,
    CONFIDENCE_MODERATE,
)

# --------------------------------------------------------------------------- #
# Evidence source statuses
# --------------------------------------------------------------------------- #
SOURCE_USED = "used"
SOURCE_PARTIAL = "partial"
SOURCE_UNAVAILABLE = "unavailable"
SOURCE_NOT_USED = "not_used"
SOURCE_EXCLUDED = "excluded_by_filter"


@dataclass(frozen=True)
class Finding:
    """One classified research finding, traceable to its evidence.

    ``evidence_refs`` are stable locators into the report's own evidence
    sections (``supporting_metrics[...]``, ``models_research[...]``,
    ``regime_research...``, ``execution_research...``, ``evidence_sources[...]``)
    and ``metrics`` carries the exact numbers the statement was derived from.
    """

    finding_id: str
    classification: str
    category: str
    statement: str
    environment: str | None
    model: str | None
    instruments: tuple[str, ...]
    sample_size: int | None
    evidence_refs: tuple[str, ...]
    metrics: dict
    limitations: tuple[str, ...] = ()


@dataclass(frozen=True)
class Contradiction:
    """Evidence that argues against (or qualifies) one or more findings.

    ``against_finding_ids`` always references findings present in the same
    report; a hypothesis is never left without its counter-evidence when any
    exists in the data.
    """

    contradiction_id: str
    statement: str
    against_finding_ids: tuple[str, ...]
    classification: str
    environment: str | None
    model: str | None
    evidence_refs: tuple[str, ...]
    metrics: dict


@dataclass(frozen=True)
class EvidenceSource:
    """One source of evidence the research report used (or could not use)."""

    name: str
    module: str
    description: str
    status: str
    read_only: bool
    record_count: int | None
    note: str


@dataclass(frozen=True)
class DataGap:
    """One missing or unreliable piece of evidence behind the findings."""

    code: str
    description: str
    environment: str | None
    model: str | None
    affected_count: int | None
    evidence_refs: tuple[str, ...]
    classification: str = DATA_QUALITY_WARNING


@dataclass(frozen=True)
class ModelSample:
    """Sample sizes for one environment x model slice.

    ``closed_trades``/``sample_label`` are model-specific; the considered,
    excluded and completeness figures are environment-wide, exactly as the
    Phase 4 Task 2 monitor defines them (they are not re-derived per model).
    """

    environment: str
    model: str
    closed_trades: int
    sample_label: str
    wins: int
    losses: int
    breakevens: int
    environment_considered: int
    environment_excluded_total: int
    environment_completeness_ratio: float | None
    outcome_source_ratio: float | None
    record_sources: tuple[tuple[str, int], ...]
    broker_execution_submitted_attempts: int | None
    regime_matched_trades: int | None


@dataclass(frozen=True)
class SliceOutcome:
    """One dimension value (instrument/session/direction/regime) outcome slice."""

    dimension: str
    key: str
    label: str
    n_trades: int
    wins: int
    losses: int
    breakevens: int
    win_rate: float | None
    expectancy_r: float | None
    total_r: float | None
    sample_label: str
    strength: str


@dataclass(frozen=True)
class MetricGroup:
    """A named block of supporting metrics referenced by findings."""

    name: str
    scope: str
    values: dict


@dataclass(frozen=True)
class DateRange:
    """Requested research date range plus the observed record coverage."""

    date_from_utc: datetime | None
    date_to_utc: datetime | None
    filter_active: bool
    observed_first_entry_utc: datetime | None
    observed_last_entry_utc: datetime | None
    observed_first_exit_utc: datetime | None
    observed_last_exit_utc: datetime | None
    note: str


@dataclass(frozen=True)
class ConfidenceAndLimitations:
    """Descriptive confidence (never a numeric score) and its basis."""

    level: str
    basis: tuple[str, ...]
    limitations: tuple[str, ...]


@dataclass(frozen=True)
class RegimeAssetContext:
    """Current-condition market-regime context for one instrument (read-only)."""

    asset: str
    source_status: str
    source_reason: str
    source_kind: str
    timestamp_verification_status: str | None
    timeframe: str
    timeframe_status: str
    classification_available: bool
    regime: str | None
    regime_label: str | None
    trend_direction: str | None
    age_minutes: float | None
    stale_after_minutes: float | None
    as_of_utc: datetime | None
    last_bar_close_utc: datetime | None
    unavailable_reason: str | None
    usable_as_current_evidence: bool
    note: str


@dataclass(frozen=True)
class ModelResearch:
    """Research view for one environment x model slice."""

    environment: str
    model: str
    sample: ModelSample
    metrics: dict
    health_status: str
    health_flags: tuple[str, ...]
    direction_breakdown: tuple[SliceOutcome, ...]
    recent_vs_earlier: dict
    regime: dict
    execution: dict | None
    finding_ids: tuple[str, ...]


@dataclass(frozen=True)
class ResearchReport:
    """The structured research report (sections 1-13 of the Task 5 format)."""

    # 1. Research title
    title: str
    # 2. Research question
    research_question: str
    # 3. Models and instruments examined
    models_examined: tuple[str, ...]
    instruments_examined: tuple[str, ...]
    # 4. Date range
    date_range: DateRange
    # 5. Evidence sources used
    evidence_sources: tuple[EvidenceSource, ...]
    # 6. Sample sizes
    sample_sizes: tuple[ModelSample, ...]
    # 7. Verified observations (+ statistical observations kept separate)
    verified_observations: tuple[Finding, ...]
    statistical_observations: tuple[Finding, ...]
    # 8. Supporting metrics
    supporting_metrics: tuple[MetricGroup, ...]
    # 9. Possible explanations or hypotheses
    hypotheses: tuple[Finding, ...]
    # 10. Contradictory evidence
    contradictory_evidence: tuple[Contradiction, ...]
    # 11. Missing or unreliable data
    missing_or_unreliable_data: tuple[DataGap, ...]
    insufficient_evidence: tuple[Finding, ...]
    data_quality_warnings: tuple[Finding, ...]
    # 12. Confidence and limitations
    confidence_and_limitations: ConfidenceAndLimitations
    # 13. Further investigation required
    further_investigation_required: tuple[str, ...]
    # Complete classified finding list (each finding appears once here and in
    # exactly one classification-specific tuple above).
    findings: tuple[Finding, ...]
    # Per environment x model research detail and evidence sections.
    models_research: tuple[ModelResearch, ...]
    regime_research: dict
    execution_research: dict
    methodology: dict
    filters: dict
    generated_at_utc: datetime | None = None

    @property
    def recurring_patterns(self) -> tuple[Finding, ...]:
        """Findings that describe a recurring pattern (not serialized twice)."""
        return tuple(f for f in self.findings
                     if f.category == CATEGORY_RECURRING_PATTERN)
