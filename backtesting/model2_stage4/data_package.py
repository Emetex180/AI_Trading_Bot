"""Typed historical data-package specification and coverage validation.

This module prepares the D19 data contract for a future authorized ER01 run.
It validates that supplied artifacts cover the required intervals with the
required roles; it never acquires data, never invents a calendar fact and never
turns an observed no-quote interval into a verified closure.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any, Mapping

from backtesting.model2_stage4.manifest import FileDigest
from trading.model2_stage3.contracts import identity, utc

_REQUIRED_DATA_ROLES = (
    "bars", "ticks", "annotations", "news", "contract", "cost",
    "timestamp_authority",
)
_ALLOWED_STATE_CONVERGENCE = {
    "EMPTY_STATE_AT_WARM_UP",
    "CONVERGED_BY_EVIDENCE",
}


def baseline_warm_up_start(evaluation_from_utc: datetime) -> datetime:
    """Start of the third complete calendar month before the evaluation month.

    Deterministic calendar arithmetic only (for a 2026-09-01 evaluation start
    the baseline warm-up begins 2026-06-01).  It is a coverage floor, not a
    claim that three months is statistically sufficient; D20 owns the sample
    rationale.
    """
    utc(evaluation_from_utc)
    year = evaluation_from_utc.year
    month = evaluation_from_utc.month - 3
    if month <= 0:
        month += 12
        year -= 1
    return datetime(year, month, 1)


@dataclass(frozen=True)
class DataPackageInterval:
    warm_up_from_utc: datetime
    evaluation_from_utc: datetime
    evaluation_to_utc: datetime
    tail_to_utc: datetime

    def __post_init__(self):
        for value in (self.warm_up_from_utc, self.evaluation_from_utc,
                      self.evaluation_to_utc, self.tail_to_utc):
            utc(value)
        if not (self.warm_up_from_utc < self.evaluation_from_utc
                < self.evaluation_to_utc <= self.tail_to_utc):
            raise ValueError("Data package intervals must be ordered and non-empty")

    def as_dict(self) -> dict:
        return {
            "warm_up_from_utc": self.warm_up_from_utc.isoformat(),
            "evaluation_from_utc": self.evaluation_from_utc.isoformat(),
            "evaluation_to_utc": self.evaluation_to_utc.isoformat(),
            "tail_to_utc": self.tail_to_utc.isoformat(),
        }


@dataclass(frozen=True)
class DataPackageArtifact:
    role: str
    digest: FileDigest
    coverage_from_utc: datetime | None
    coverage_to_utc: datetime | None
    explains_gaps: bool = False

    def __post_init__(self):
        identity(self.role)
        if not isinstance(self.digest, FileDigest):
            raise ValueError("Artifact requires a typed FileDigest")
        for value in (self.coverage_from_utc, self.coverage_to_utc):
            if value is not None:
                utc(value)
        if self.coverage_from_utc is not None and self.coverage_to_utc is not None:
            if self.coverage_to_utc <= self.coverage_from_utc:
                raise ValueError("Artifact coverage interval is empty")
        if type(self.explains_gaps) is not bool:
            raise ValueError("explains_gaps must be boolean")

    def covers(self, start: datetime, end: datetime) -> bool:
        return (self.coverage_from_utc is not None and self.coverage_to_utc is not None
                and self.coverage_from_utc <= start and end <= self.coverage_to_utc)

    def as_dict(self) -> dict:
        return {
            "role": self.role,
            "digest": self.digest.as_dict(),
            "coverage_from_utc": (None if self.coverage_from_utc is None
                                  else self.coverage_from_utc.isoformat()),
            "coverage_to_utc": (None if self.coverage_to_utc is None
                                else self.coverage_to_utc.isoformat()),
            "explains_gaps": self.explains_gaps,
        }


@dataclass(frozen=True)
class DataPackage:
    package_id: str
    interval: DataPackageInterval
    artifacts: tuple[DataPackageArtifact, ...]
    state_convergence: str
    calendar: str
    provenance: str
    license: str
    convergence_evidence: str | None = None

    def __post_init__(self):
        identity(self.package_id)
        for value in (self.calendar, self.provenance, self.license):
            identity(value)
        if self.state_convergence not in _ALLOWED_STATE_CONVERGENCE:
            raise ValueError("Unsupported state-convergence declaration")
        artifacts = tuple(self.artifacts)
        if any(not isinstance(item, DataPackageArtifact) for item in artifacts):
            raise ValueError("Typed data-package artifacts required")
        roles = [item.role for item in artifacts]
        if len(set(roles)) != len(roles):
            raise ValueError("Duplicate data-package role")
        if self.state_convergence == "CONVERGED_BY_EVIDENCE":
            evidence = self.convergence_evidence
            if evidence is None:
                raise ValueError("Converged state requires convergence evidence")
            identity(evidence)
        object.__setattr__(self, "artifacts", artifacts)

    @property
    def roles(self) -> tuple[str, ...]:
        return tuple(item.role for item in self.artifacts)

    def artifact(self, role: str) -> DataPackageArtifact | None:
        identity(role)
        matches = [item for item in self.artifacts if item.role == role]
        if len(matches) > 1:
            raise ValueError("Duplicate role in data package")
        return matches[0] if matches else None

    @property
    def blockers(self) -> tuple[str, ...]:
        blockers: list[str] = []
        missing = [role for role in _REQUIRED_DATA_ROLES
                   if self.artifact(role) is None]
        for role in missing:
            blockers.append(f"missing_data_role:{role}")
        warm_from = self.interval.warm_up_from_utc
        eval_from = self.interval.evaluation_from_utc
        eval_to = self.interval.evaluation_to_utc
        tail_to = self.interval.tail_to_utc

        bars = self.artifact("bars")
        if bars is not None and not bars.covers(warm_from, tail_to):
            blockers.append("bars_do_not_cover_warm_up_through_tail")
        ticks = self.artifact("ticks")
        if ticks is not None and not ticks.covers(eval_from, eval_to):
            blockers.append("ticks_do_not_cover_evaluation")
        annotations = self.artifact("annotations")
        if annotations is not None and not annotations.covers(warm_from, tail_to):
            blockers.append("annotations_do_not_cover_warm_up_through_tail")
        news = self.artifact("news")
        if news is not None and not news.covers(eval_from, eval_to):
            blockers.append("news_do_not_cover_evaluation")
        for role in ("contract", "cost", "timestamp_authority"):
            item = self.artifact(role)
            if item is not None and not item.covers(eval_from, eval_to):
                blockers.append(f"{role}_does_not_cover_evaluation")
        if self.state_convergence == "EMPTY_STATE_AT_WARM_UP" and warm_from >= eval_from:
            blockers.append("empty_state_boundary_must_precede_evaluation")
        return tuple(dict.fromkeys(blockers))

    @property
    def warnings(self) -> tuple[str, ...]:
        warnings: list[str] = []
        ticks = self.artifact("ticks")
        if ticks is not None and not ticks.covers(
                self.interval.warm_up_from_utc, self.interval.evaluation_from_utc):
            warnings.append("ticks_do_not_cover_warm_up_exact_prior_state_unverified")
        for item in self.artifacts:
            if item.role in {"bars", "ticks"} and not item.explains_gaps:
                warnings.append(f"{item.role}_gap_disposition_not_declared")
        return tuple(dict.fromkeys(warnings))

    @property
    def ready(self) -> bool:
        return not self.blockers

    @property
    def performance_authorized(self) -> bool:
        return False

    def as_dict(self) -> dict:
        return {
            "package_id": self.package_id,
            "interval": self.interval.as_dict(),
            "artifacts": [item.as_dict() for item in self.artifacts],
            "roles": list(self.roles),
            "state_convergence": self.state_convergence,
            "convergence_evidence": self.convergence_evidence,
            "calendar": self.calendar,
            "provenance": self.provenance,
            "license": self.license,
            "blockers": list(self.blockers),
            "warnings": list(self.warnings),
            "ready": self.ready,
            "performance_authorized": self.performance_authorized,
        }

    @property
    def fingerprint(self) -> str:
        return sha256(json.dumps(
            self.as_dict(), sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()

    def to_json(self) -> str:
        row = dict(self.as_dict(), fingerprint=self.fingerprint)
        return json.dumps(row, sort_keys=True, indent=2,
                          ensure_ascii=False, allow_nan=False) + "\n"


def preparation_report(package: DataPackage, *, protocol_fingerprint: str) -> dict:
    """Combine package coverage with D20 frozen status for run gating."""
    identity(protocol_fingerprint)
    return {
        "mode": "DATA_PACKAGE_PREPARATION_ONLY",
        "package": package.as_dict(),
        "protocol_fingerprint": protocol_fingerprint,
        "performance_computed": False,
        "run_authority": "NOT_GRANTED",
    }


__all__ = [
    "DataPackage", "DataPackageArtifact", "DataPackageInterval",
    "baseline_warm_up_start", "preparation_report",
]