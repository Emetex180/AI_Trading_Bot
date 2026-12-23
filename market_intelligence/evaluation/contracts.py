"""Contracts for the Phase 4 Task 6 Strategy Evaluation Lab.

The lab reuses the Task 5 finding classification vocabulary and descriptive
confidence levels verbatim (``market_intelligence.research.contracts``) so a
finding in the research report and a finding in the evaluation lab mean the
same thing. Every finding carries its dimension, model, environment,
observation, supporting metrics, sample size, evidence references,
limitations and the confidence/evidence-quality explanation behind it.

All timestamps are naive UTC, matching the repository convention.
"""
from __future__ import annotations

from dataclasses import dataclass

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
# Evaluation dimensions
# --------------------------------------------------------------------------- #
DIM_MODEL = "model"
DIM_INSTRUMENT = "instrument"
DIM_SESSION = "session"
DIM_DIRECTION = "direction"
DIM_REGIME = "regime"
DIM_EXECUTION = "execution"
DIM_PERIOD = "period"
DIM_DATA_QUALITY = "data_quality"

DIMENSIONS = (
    DIM_MODEL,
    DIM_INSTRUMENT,
    DIM_SESSION,
    DIM_DIRECTION,
    DIM_REGIME,
    DIM_EXECUTION,
    DIM_PERIOD,
    DIM_DATA_QUALITY,
)


@dataclass(frozen=True)
class EvaluationFinding:
    """One classified Strategy Evaluation Lab finding.

    ``supporting_metrics`` carries the exact numbers the observation was
    derived from; ``evidence_refs`` are stable locators into the report's own
    sections (``evaluations:<env>:<model>:<dimension>...``,
    ``model_comparisons:<env>...``, ``sample_sizes:<env>:<model>``,
    ``evidence_sources:<name>`` and, for period comparisons,
    ``comparison:<env>:<model>...``). ``confidence`` is descriptive only
    (``not_assessable`` / ``low`` / ``moderate``), never a numeric score.
    """

    finding_id: str
    classification: str
    dimension: str
    environment: str | None
    model: str | None
    observation: str
    supporting_metrics: dict
    sample_size: object
    evidence_refs: tuple
    limitations: tuple
    confidence: str
    confidence_basis: str

    def as_dict(self) -> dict:
        return {
            "finding_id": self.finding_id,
            "classification": self.classification,
            "dimension": self.dimension,
            "environment": self.environment,
            "model": self.model,
            "observation": self.observation,
            "supporting_metrics": self.supporting_metrics,
            "sample_size": self.sample_size,
            "evidence_refs": list(self.evidence_refs),
            "limitations": list(self.limitations),
            "confidence": self.confidence,
            "confidence_basis": self.confidence_basis,
        }
