"""Contracts for the Phase 4 Task 7 Evidence-Based Recommendations engine.

Recommendations reuse the Phase 4 Task 5 finding-classification and
confidence vocabulary verbatim (``market_intelligence.research.contracts``)
so a recommendation and a finding mean the same thing. A recommendation is a
read-only, generated, unreviewed decision-support item: it never represents
an acknowledged, resolved or implemented action, and it always requires
human review and approval.

All timestamps are naive UTC, matching the repository convention.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from market_intelligence.research.contracts import (  # re-exported vocabulary
    CONFIDENCE_LEVELS,
    CONFIDENCE_LOW,
    CONFIDENCE_MODERATE,
    CONFIDENCE_NOT_ASSESSABLE,
    DATA_QUALITY_WARNING,
    FINDING_CLASSES,
    HYPOTHESIS,
    INSUFFICIENT_EVIDENCE,
    STATISTICAL_OBSERVATION,
    VERIFIED_OBSERVATION,
)

# --------------------------------------------------------------------------- #
# Recommendation categories (brief section 3: capabilities 1-8)
# --------------------------------------------------------------------------- #
CATEGORY_MODEL_PERFORMANCE = "model_performance"
CATEGORY_INSTRUMENT = "instrument"
CATEGORY_SESSION = "session"
CATEGORY_DIRECTION = "direction"
CATEGORY_MARKET_REGIME = "market_regime"
CATEGORY_EXECUTION_QUALITY = "execution_quality"
CATEGORY_DATA_QUALITY = "data_quality"
CATEGORY_HISTORICAL_CHANGE = "historical_change"

CATEGORIES = (
    CATEGORY_MODEL_PERFORMANCE,
    CATEGORY_INSTRUMENT,
    CATEGORY_SESSION,
    CATEGORY_DIRECTION,
    CATEGORY_MARKET_REGIME,
    CATEGORY_EXECUTION_QUALITY,
    CATEGORY_DATA_QUALITY,
    CATEGORY_HISTORICAL_CHANGE,
)

# --------------------------------------------------------------------------- #
# Priorities (deterministic, transparent score; see engine._priority)
# --------------------------------------------------------------------------- #
PRIORITY_HIGH = "high"
PRIORITY_MEDIUM = "medium"
PRIORITY_LOW = "low"

PRIORITIES = (PRIORITY_HIGH, PRIORITY_MEDIUM, PRIORITY_LOW)

# --------------------------------------------------------------------------- #
# Recommendation lifecycle
#
# The lifecycle vocabulary is declared for human review workflows, but this
# read-only engine keeps no persistent state: every generated recommendation
# carries STATUS_GENERATED_UNREVIEWED and is never presented as
# acknowledged, dismissed or resolved. No database migration is introduced.
# --------------------------------------------------------------------------- #
STATUS_OPEN = "OPEN"
STATUS_ACKNOWLEDGED = "ACKNOWLEDGED"
STATUS_DISMISSED = "DISMISSED"
STATUS_RESOLVED = "RESOLVED"

LIFECYCLE_STATUSES = (
    STATUS_OPEN,
    STATUS_ACKNOWLEDGED,
    STATUS_DISMISSED,
    STATUS_RESOLVED,
)

STATUS_GENERATED_UNREVIEWED = "GENERATED_UNREVIEWED"


@dataclass(frozen=True)
class Recommendation:
    """One prioritised, explainable, read-only recommendation.

    ``supporting_metrics`` carries the exact numbers copied from the source
    Task 5/6 report the recommendation was derived from; ``evidence_refs``
    are stable locators into those reports (``evaluation:<section>...`` or
    ``research:<section>...``) and ``source_finding_ids`` are the Task 6
    finding IDs the recommendation rests on.
    """

    recommendation_id: str
    category: str
    priority: str
    priority_score: int
    priority_factors: dict
    title: str
    observation: str
    suggested_investigation: str
    classification: str
    environment: str | None
    model: str | None
    instrument: str | None
    session: str | None
    direction: str | None
    regime: str | None
    supporting_metrics: dict
    sample_size: int | None
    evidence_refs: tuple
    source_finding_ids: tuple
    confidence: str
    confidence_basis: str
    limitations: tuple
    statistical_caveats: tuple
    created_at_utc: datetime | None
    status: str = STATUS_GENERATED_UNREVIEWED
    requires_human_review: bool = True

    def as_dict(self) -> dict:
        return {
            "recommendation_id": self.recommendation_id,
            "category": self.category,
            "priority": self.priority,
            "priority_score": self.priority_score,
            "priority_factors": self.priority_factors,
            "title": self.title,
            "observation": self.observation,
            "suggested_investigation": self.suggested_investigation,
            "classification": self.classification,
            "environment": self.environment,
            "model": self.model,
            "instrument": self.instrument,
            "session": self.session,
            "direction": self.direction,
            "regime": self.regime,
            "supporting_metrics": self.supporting_metrics,
            "sample_size": self.sample_size,
            "evidence_refs": list(self.evidence_refs),
            "source_finding_ids": list(self.source_finding_ids),
            "confidence": self.confidence,
            "confidence_basis": self.confidence_basis,
            "limitations": list(self.limitations),
            "statistical_caveats": list(self.statistical_caveats),
            "created_at_utc": self.created_at_utc,
            "status": self.status,
            "requires_human_review": self.requires_human_review,
        }
