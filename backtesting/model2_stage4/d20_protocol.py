"""Typed, fail-closed D20 evaluation protocol for the restricted ER01 profile.

D20 must be frozen *before* any historical outcome is inspected.  This module
records every required D20 dimension as an immutable, fingerprinted contract.
A protocol is `frozen` only when every section is supplied and internally
consistent; missing or contradictory fields are explicit blockers rather than
silent defaults.

This module performs no I/O, acquires no data and authorises no run.  A frozen
protocol is a precondition for a future authorized run, not permission to start
one (that is D21.c).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any

from trading.model2_stage3.contracts import identity, number, utc

PROTOCOL_VERSION = "model2-er01-d20-v1"
_TIMESTAMP_HYPOTHESES = {
    "OFFSET_ADJUSTED_PROVISIONAL",
    "MT5_DOCUMENTED_UTC_RAW_EPOCH",
    "BROKER_WALL_CLOCK_EPOCH_WITH_VERIFIED_OFFSET",
}
_SAMPLE_MODES = {"MINIMUM_CANDIDATES", "EXPLORATORY_ONLY"}
_SPREAD_SOURCES = {"OBSERVED_TICK_SPREAD", "SCENARIO"}
_METRIC_STATUSES = {"WIN", "LOSS", "BE", "OPEN", "CENSORED", "AMBIGUOUS"}
_REQUIRED_MANIFEST_DATASET_ROLES = ("bars", "ticks")
_REQUIRED_MANIFEST_REFERENCE_ROLES = (
    "specification", "policy", "timestamp_authority", "contract", "cost",
    "annotations", "news",
)


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _optional_text(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    return identity(value)


@dataclass(frozen=True)
class D20Population:
    route_id: str
    direction: str
    asset: str
    contract: str
    feed: str
    evaluation_from_utc: datetime
    evaluation_to_utc: datetime
    exclusion_rules: str
    data_quality_policy: str

    def __post_init__(self):
        for value in (self.route_id, self.direction, self.asset, self.contract,
                      self.feed, self.exclusion_rules, self.data_quality_policy):
            identity(value)
        utc(self.evaluation_from_utc)
        utc(self.evaluation_to_utc)
        if self.evaluation_to_utc <= self.evaluation_from_utc:
            raise ValueError("D20 evaluation interval is empty")

    def as_dict(self) -> dict:
        return {
            "route_id": self.route_id, "direction": self.direction,
            "asset": self.asset, "contract": self.contract, "feed": self.feed,
            "evaluation_from_utc": self.evaluation_from_utc.isoformat(),
            "evaluation_to_utc": self.evaluation_to_utc.isoformat(),
            "exclusion_rules": self.exclusion_rules,
            "data_quality_policy": self.data_quality_policy,
        }


@dataclass(frozen=True)
class D20TrialRecord:
    trial_id: str
    at_utc: datetime
    purpose: str
    artifact_fingerprint: str

    def __post_init__(self):
        for value in (self.trial_id, self.purpose, self.artifact_fingerprint):
            identity(value)
        utc(self.at_utc)

    def as_dict(self) -> dict:
        return {"trial_id": self.trial_id, "at_utc": self.at_utc.isoformat(),
                "purpose": self.purpose,
                "artifact_fingerprint": self.artifact_fingerprint}


@dataclass(frozen=True)
class D20Splits:
    development_from_utc: datetime
    development_to_utc: datetime
    validation_from_utc: datetime
    validation_to_utc: datetime
    untouched_test_from_utc: datetime
    untouched_test_to_utc: datetime
    frozen_at_utc: datetime | None
    trials: tuple[D20TrialRecord, ...] = ()
    declared_trial_count: int = 0

    def __post_init__(self):
        boundaries = (
            self.development_from_utc, self.development_to_utc,
            self.validation_from_utc, self.validation_to_utc,
            self.untouched_test_from_utc, self.untouched_test_to_utc,
        )
        for value in boundaries:
            utc(value)
        if self.frozen_at_utc is not None:
            utc(self.frozen_at_utc)
        if not (self.development_from_utc < self.development_to_utc
                <= self.validation_from_utc < self.validation_to_utc
                <= self.untouched_test_from_utc < self.untouched_test_to_utc):
            raise ValueError("D20 splits must be ordered and non-overlapping")
        trials = tuple(self.trials)
        if any(not isinstance(item, D20TrialRecord) for item in trials):
            raise ValueError("Typed trial records required")
        if len({item.trial_id for item in trials}) != len(trials):
            raise ValueError("Duplicate D20 trial id")
        if type(self.declared_trial_count) is not int or self.declared_trial_count < 0:
            raise ValueError("Invalid declared trial count")
        object.__setattr__(self, "trials", trials)

    @property
    def ordered(self) -> bool:
        return True

    def as_dict(self) -> dict:
        return {
            "development_from_utc": self.development_from_utc.isoformat(),
            "development_to_utc": self.development_to_utc.isoformat(),
            "validation_from_utc": self.validation_from_utc.isoformat(),
            "validation_to_utc": self.validation_to_utc.isoformat(),
            "untouched_test_from_utc": self.untouched_test_from_utc.isoformat(),
            "untouched_test_to_utc": self.untouched_test_to_utc.isoformat(),
            "frozen_at_utc": (None if self.frozen_at_utc is None
                              else self.frozen_at_utc.isoformat()),
            "trials": [item.as_dict() for item in self.trials],
            "declared_trial_count": self.declared_trial_count,
        }


@dataclass(frozen=True)
class D20SampleRationale:
    mode: str
    minimum_candidates: int | None
    rationale: str

    def __post_init__(self):
        identity(self.rationale)
        if self.mode not in _SAMPLE_MODES:
            raise ValueError("Unsupported D20 sample mode")
        if self.mode == "MINIMUM_CANDIDATES":
            if type(self.minimum_candidates) is not int or self.minimum_candidates <= 0:
                raise ValueError("Minimum-candidate mode needs a positive minimum")
        elif self.minimum_candidates is not None:
            raise ValueError("Exploratory mode must not claim a minimum sample")

    def as_dict(self) -> dict:
        return {"mode": self.mode, "minimum_candidates": self.minimum_candidates,
                "rationale": self.rationale}


@dataclass(frozen=True)
class D20StateHistory:
    warm_up_from_utc: datetime
    tail_to_utc: datetime
    convergence_rule: str
    open_state_policy: str

    def __post_init__(self):
        utc(self.warm_up_from_utc)
        utc(self.tail_to_utc)
        identity(self.convergence_rule)
        identity(self.open_state_policy)
        if self.tail_to_utc <= self.warm_up_from_utc:
            raise ValueError("D20 state-history interval is empty")

    def as_dict(self) -> dict:
        return {"warm_up_from_utc": self.warm_up_from_utc.isoformat(),
                "tail_to_utc": self.tail_to_utc.isoformat(),
                "convergence_rule": self.convergence_rule,
                "open_state_policy": self.open_state_policy}


@dataclass(frozen=True)
class D20Timestamp:
    hypothesis: str
    authority: str
    notes: str

    def __post_init__(self):
        if self.hypothesis not in _TIMESTAMP_HYPOTHESES:
            raise ValueError("Unsupported D20 timestamp hypothesis")
        identity(self.authority)
        identity(self.notes)

    def as_dict(self) -> dict:
        return {"hypothesis": self.hypothesis, "authority": self.authority,
                "notes": self.notes}


@dataclass(frozen=True)
class D20GapPolicy:
    closure_evidence: str
    observed_no_quote_policy: str
    missing_data_policy: str

    def __post_init__(self):
        for value in (self.closure_evidence, self.observed_no_quote_policy,
                      self.missing_data_policy):
            identity(value)

    def as_dict(self) -> dict:
        return {"closure_evidence": self.closure_evidence,
                "observed_no_quote_policy": self.observed_no_quote_policy,
                "missing_data_policy": self.missing_data_policy}


@dataclass(frozen=True)
class D20FillScenarios:
    scenarios: tuple[str, ...]
    execution_model: str

    def __post_init__(self):
        identity(self.execution_model)
        scenarios = tuple(self.scenarios)
        if not scenarios:
            raise ValueError("At least one named fill scenario is required")
        if any(not isinstance(item, str) or not item.strip() for item in scenarios):
            raise ValueError("Fill scenario labels must be non-empty strings")
        if len(set(scenarios)) != len(scenarios):
            raise ValueError("Duplicate fill scenario label")
        object.__setattr__(self, "scenarios", scenarios)

    def as_dict(self) -> dict:
        return {"scenarios": list(self.scenarios),
                "execution_model": self.execution_model}


@dataclass(frozen=True)
class D20CostPolicy:
    spread_source: str
    commission_label: str
    slippage_label: str
    funding_label: str
    valuation_method: str
    double_count_policy: str
    zero_cost_used: bool

    def __post_init__(self):
        if self.spread_source not in _SPREAD_SOURCES:
            raise ValueError("Unsupported D20 spread source")
        for value in (self.commission_label, self.slippage_label,
                      self.funding_label, self.valuation_method,
                      self.double_count_policy):
            identity(value)
        if type(self.zero_cost_used) is not bool:
            raise ValueError("zero_cost_used must be boolean")

    def as_dict(self) -> dict:
        return {"spread_source": self.spread_source,
                "commission_label": self.commission_label,
                "slippage_label": self.slippage_label,
                "funding_label": self.funding_label,
                "valuation_method": self.valuation_method,
                "double_count_policy": self.double_count_policy,
                "zero_cost_used": self.zero_cost_used}


@dataclass(frozen=True)
class D20AmbiguityPolicy:
    mode: str
    propagation: str

    def __post_init__(self):
        identity(self.mode)
        identity(self.propagation)

    def as_dict(self) -> dict:
        return {"mode": self.mode, "propagation": self.propagation}


@dataclass(frozen=True)
class D20NewsPolicy:
    provider: str
    provider_version: str
    relevance_set: str
    stale_threshold_hours: Decimal
    revision_policy: str

    def __post_init__(self):
        for value in (self.provider, self.provider_version, self.relevance_set,
                      self.revision_policy):
            identity(value)
        object.__setattr__(self, "stale_threshold_hours",
                           number(self.stale_threshold_hours, nonnegative=True))

    def as_dict(self) -> dict:
        return {"provider": self.provider,
                "provider_version": self.provider_version,
                "relevance_set": self.relevance_set,
                "stale_threshold_hours": str(self.stale_threshold_hours),
                "revision_policy": self.revision_policy}


@dataclass(frozen=True)
class D20AnnotationPolicy:
    outcome_blind: bool
    creator: str
    annotation_version: str
    known_at_required: bool

    def __post_init__(self):
        for value in (self.creator, self.annotation_version):
            identity(value)
        if type(self.outcome_blind) is not bool or type(self.known_at_required) is not bool:
            raise ValueError("Annotation policy flags must be boolean")

    def as_dict(self) -> dict:
        return {"outcome_blind": self.outcome_blind, "creator": self.creator,
                "annotation_version": self.annotation_version,
                "known_at_required": self.known_at_required}


@dataclass(frozen=True)
class D20MetricsPolicy:
    setup_r_basis: str
    win_definition: str
    loss_definition: str
    be_tolerance_cash: Decimal
    profit_factor: bool
    realized_drawdown: bool
    marked_drawdown: bool
    separate_state_reporting: bool

    def __post_init__(self):
        for value in (self.setup_r_basis, self.win_definition, self.loss_definition):
            identity(value)
        object.__setattr__(self, "be_tolerance_cash",
                           number(self.be_tolerance_cash, nonnegative=True))
        for name in ("profit_factor", "realized_drawdown", "marked_drawdown",
                     "separate_state_reporting"):
            if type(getattr(self, name)) is not bool:
                raise ValueError("Metric policy flags must be boolean")

    def as_dict(self) -> dict:
        return {"setup_r_basis": self.setup_r_basis,
                "win_definition": self.win_definition,
                "loss_definition": self.loss_definition,
                "be_tolerance_cash": str(self.be_tolerance_cash),
                "profit_factor": self.profit_factor,
                "realized_drawdown": self.realized_drawdown,
                "marked_drawdown": self.marked_drawdown,
                "separate_state_reporting": self.separate_state_reporting}


@dataclass(frozen=True)
class D20OutlierPolicy:
    extreme_spread: str
    reopen_quotes: str

    def __post_init__(self):
        identity(self.extreme_spread)
        identity(self.reopen_quotes)

    def as_dict(self) -> dict:
        return {"extreme_spread": self.extreme_spread,
                "reopen_quotes": self.reopen_quotes}


@dataclass(frozen=True)
class D20Authority:
    """D21.c remains separate; a frozen D20 grants no run authority."""

    run_id: str | None
    d21c_reference: str | None
    granted: bool = False

    def __post_init__(self):
        _optional_text(self.run_id, "run_id")
        _optional_text(self.d21c_reference, "d21c_reference")
        if type(self.granted) is not bool:
            raise ValueError("granted must be boolean")
        if self.granted and (self.run_id is None or self.d21c_reference is None):
            raise ValueError("Granted authority needs run_id and d21c_reference")

    def as_dict(self) -> dict:
        return {"run_id": self.run_id, "d21c_reference": self.d21c_reference,
                "granted": self.granted}


@dataclass(frozen=True)
class D20Protocol:
    protocol_version: str
    policy_id: str
    policy_fingerprint: str
    seed: int
    population: D20Population
    splits: D20Splits
    sample: D20SampleRationale
    state_history: D20StateHistory
    timestamp: D20Timestamp
    gaps: D20GapPolicy
    fills: D20FillScenarios
    costs: D20CostPolicy
    ambiguity: D20AmbiguityPolicy
    news: D20NewsPolicy
    annotations: D20AnnotationPolicy
    metrics: D20MetricsPolicy
    outliers: D20OutlierPolicy
    authority: D20Authority

    def __post_init__(self):
        identity(self.protocol_version)
        identity(self.policy_id)
        identity(self.policy_fingerprint)
        if type(self.seed) is not int or self.seed < 0:
            raise ValueError("Protocol seed must be a non-negative integer")
        expected = (
            (self.population, D20Population), (self.splits, D20Splits),
            (self.sample, D20SampleRationale), (self.state_history, D20StateHistory),
            (self.timestamp, D20Timestamp), (self.gaps, D20GapPolicy),
            (self.fills, D20FillScenarios), (self.costs, D20CostPolicy),
            (self.ambiguity, D20AmbiguityPolicy), (self.news, D20NewsPolicy),
            (self.annotations, D20AnnotationPolicy), (self.metrics, D20MetricsPolicy),
            (self.outliers, D20OutlierPolicy), (self.authority, D20Authority),
        )
        if any(not isinstance(value, kind) for value, kind in expected):
            raise ValueError("D20 protocol section type mismatch")

    @property
    def required_manifest_dataset_roles(self) -> tuple[str, ...]:
        return _REQUIRED_MANIFEST_DATASET_ROLES

    @property
    def required_manifest_reference_roles(self) -> tuple[str, ...]:
        return _REQUIRED_MANIFEST_REFERENCE_ROLES

    @property
    def blockers(self) -> tuple[str, ...]:
        blockers: list[str] = []
        if self.protocol_version != PROTOCOL_VERSION:
            blockers.append("unexpected_protocol_version")
        if self.population.route_id != "ER01":
            blockers.append("population_route_must_be_ER01")
        if self.population.direction != "buy":
            blockers.append("population_direction_must_be_long_only")
        if self.timestamp.hypothesis == "OFFSET_ADJUSTED_PROVISIONAL":
            blockers.append("timestamp_hypothesis_still_provisional")
        # Historical market dates are not the protocol-review clock. An honest
        # retrospective freeze can follow them, but all declared prior trials
        # must precede that actual freeze. Review/admission/D21.c stay separate.
        if self.splits.frozen_at_utc is None:
            blockers.append("splits_not_frozen")
        elif any(trial.at_utc > self.splits.frozen_at_utc
                 for trial in self.splits.trials):
            blockers.append("trial_record_after_protocol_freeze")
        if self.splits.declared_trial_count != len(self.splits.trials):
            blockers.append("trial_ledger_incomplete")
        if self.state_history.warm_up_from_utc >= self.population.evaluation_from_utc:
            blockers.append("warm_up_does_not_precede_evaluation")
        if self.state_history.tail_to_utc < self.population.evaluation_to_utc:
            blockers.append("tail_does_not_cover_evaluation")
        if self.state_history.warm_up_from_utc > self.splits.development_from_utc:
            blockers.append("warm_up_starts_after_development")
        if not self.annotations.outcome_blind:
            blockers.append("annotations_not_outcome_blind")
        if not self.annotations.known_at_required:
            blockers.append("annotations_known_at_not_required")
        if self.ambiguity.mode != "RETAIN_FEASIBLE_PATHS":
            blockers.append("ambiguity_paths_not_retained")
        if self.outliers.extreme_spread != "REPORT_ONLY_NEVER_DELETE":
            blockers.append("extreme_spread_not_report_only")
        if self.outliers.reopen_quotes != "REPORT_ONLY_NEVER_DELETE":
            blockers.append("reopen_quotes_not_report_only")
        if self.costs.zero_cost_used:
            blockers.append("zero_cost_policy_not_allowed")
        if not self.costs.double_count_policy.strip():
            blockers.append("cost_double_count_policy_missing")
        if not self.metrics.profit_factor:
            blockers.append("profit_factor_not_reported")
        if not self.metrics.realized_drawdown:
            blockers.append("realized_drawdown_not_reported")
        if not self.metrics.marked_drawdown:
            blockers.append("marked_drawdown_not_reported")
        if not self.metrics.separate_state_reporting:
            blockers.append("open_censored_ambiguous_not_reported_separately")
        if self.authority.granted:
            blockers.append("d20_must_not_grant_run_authority")
        return tuple(dict.fromkeys(blockers))

    @property
    def frozen(self) -> bool:
        return not self.blockers

    def as_dict(self) -> dict:
        return {
            "protocol_version": self.protocol_version,
            "policy_id": self.policy_id,
            "policy_fingerprint": self.policy_fingerprint,
            "seed": self.seed,
            "population": self.population.as_dict(),
            "splits": self.splits.as_dict(),
            "sample": self.sample.as_dict(),
            "state_history": self.state_history.as_dict(),
            "timestamp": self.timestamp.as_dict(),
            "gaps": self.gaps.as_dict(),
            "fills": self.fills.as_dict(),
            "costs": self.costs.as_dict(),
            "ambiguity": self.ambiguity.as_dict(),
            "news": self.news.as_dict(),
            "annotations": self.annotations.as_dict(),
            "metrics": self.metrics.as_dict(),
            "outliers": self.outliers.as_dict(),
            "authority": self.authority.as_dict(),
            "blockers": list(self.blockers),
            "frozen": self.frozen,
        }

    @property
    def fingerprint(self) -> str:
        return sha256(_canonical(self.as_dict())).hexdigest()

    def to_json(self) -> str:
        row = dict(self.as_dict(), fingerprint=self.fingerprint)
        return json.dumps(row, sort_keys=True, indent=2,
                          ensure_ascii=False, allow_nan=False) + "\n"


__all__ = [
    "PROTOCOL_VERSION", "D20Population", "D20TrialRecord", "D20Splits",
    "D20SampleRationale", "D20StateHistory", "D20Timestamp", "D20GapPolicy",
    "D20FillScenarios", "D20CostPolicy", "D20AmbiguityPolicy", "D20NewsPolicy",
    "D20AnnotationPolicy", "D20MetricsPolicy", "D20OutlierPolicy",
    "D20Authority", "D20Protocol", "_METRIC_STATUSES",
]