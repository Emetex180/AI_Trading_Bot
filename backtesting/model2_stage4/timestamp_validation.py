"""Pre-registered, offline timestamp-validation experiment for ER01 history.

The experiment compares price returns from preserved MetaQuotes-Demo raw-epoch
records with a separately documented UTC reference feed.  It searches every
pre-registered lag, reports all candidate scores and never labels the winning
lag as admitted UTC.  Dataset admission remains a separate human decision.
"""
from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import StringIO
from pathlib import Path
from typing import Iterable

from trading.model2_stage3.contracts import identity, utc


_EXPERIMENT_VERSION = "er01-timestamp-validation-v1"
_WINDOW_ROLES = {"DISCOVERY", "CONFIRMATION"}


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _positive_decimal(value, name: str, *, allow_zero: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not result.is_finite() or result < 0 or (result == 0 and not allow_zero):
        raise ValueError(f"Invalid {name}")
    return result


@dataclass(frozen=True)
class ValidationWindow:
    window_id: str
    raw_from_epoch: int
    raw_to_epoch_exclusive: int
    role: str

    def __post_init__(self):
        identity(self.window_id)
        if self.role not in _WINDOW_ROLES:
            raise ValueError("Timestamp window role must be DISCOVERY or CONFIRMATION")
        if (type(self.raw_from_epoch) is not int
                or type(self.raw_to_epoch_exclusive) is not int
                or self.raw_from_epoch < 0
                or self.raw_to_epoch_exclusive <= self.raw_from_epoch):
            raise ValueError("Invalid raw-epoch validation window")

    def as_dict(self) -> dict:
        return {
            "window_id": self.window_id,
            "raw_from_epoch": self.raw_from_epoch,
            "raw_to_epoch_exclusive": self.raw_to_epoch_exclusive,
            "role": self.role,
        }


@dataclass(frozen=True)
class TimestampExperimentPlan:
    experiment_id: str
    preregistered_at_utc: datetime
    raw_source_id: str
    reference_source_id: str
    reference_timestamp_authority: str
    sampling_seconds: int
    lag_min_seconds: int
    lag_max_seconds: int
    lag_step_seconds: int
    minimum_overlap_returns: int
    minimum_correlation: Decimal
    minimum_winner_margin: Decimal
    windows: tuple[ValidationWindow, ...]
    version: str = _EXPERIMENT_VERSION
    scoring_method: str = "PEARSON_CORRELATION_OF_EXACTLY_ALIGNED_SIMPLE_RETURNS"

    def __post_init__(self):
        for value in (self.experiment_id, self.raw_source_id,
                      self.reference_source_id, self.reference_timestamp_authority,
                      self.version, self.scoring_method):
            identity(value)
        utc(self.preregistered_at_utc)
        for name in ("sampling_seconds", "lag_step_seconds",
                     "minimum_overlap_returns"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        for name in ("lag_min_seconds", "lag_max_seconds"):
            if type(getattr(self, name)) is not int:
                raise ValueError(f"{name} must be an integer")
        if self.version != _EXPERIMENT_VERSION or self.scoring_method != (
                "PEARSON_CORRELATION_OF_EXACTLY_ALIGNED_SIMPLE_RETURNS"):
            raise ValueError("Unsupported timestamp experiment version or scoring method")
        if self.minimum_overlap_returns < 2:
            raise ValueError("At least two overlap returns are required")
        if self.lag_max_seconds < self.lag_min_seconds:
            raise ValueError("Lag search range is reversed")
        if ((self.lag_max_seconds - self.lag_min_seconds)
                % self.lag_step_seconds):
            raise ValueError("Lag range must align with lag step")
        if self.lag_min_seconds % self.sampling_seconds or self.lag_step_seconds % self.sampling_seconds:
            raise ValueError("Lag grid must align with sampling interval")
        object.__setattr__(
            self, "minimum_correlation",
            _positive_decimal(self.minimum_correlation, "minimum_correlation",
                              allow_zero=True))
        object.__setattr__(
            self, "minimum_winner_margin",
            _positive_decimal(self.minimum_winner_margin, "minimum_winner_margin",
                              allow_zero=True))
        if self.minimum_correlation > 1 or self.minimum_winner_margin > 2:
            raise ValueError("Invalid correlation threshold")
        windows = tuple(self.windows)
        if not windows or any(not isinstance(item, ValidationWindow) for item in windows):
            raise ValueError("Typed timestamp validation windows are required")
        if len({item.window_id for item in windows}) != len(windows):
            raise ValueError("Duplicate timestamp validation window")
        ordered = tuple(sorted(windows, key=lambda item: item.raw_from_epoch))
        if any(left.raw_to_epoch_exclusive > right.raw_from_epoch
               for left, right in zip(ordered, ordered[1:])):
            raise ValueError("Timestamp validation windows overlap")
        if not any(item.role == "CONFIRMATION" for item in windows):
            raise ValueError("At least one confirmation window is required")
        object.__setattr__(self, "windows", ordered)

    @property
    def candidate_lags(self) -> tuple[int, ...]:
        return tuple(range(self.lag_min_seconds, self.lag_max_seconds + 1,
                           self.lag_step_seconds))

    def as_dict(self) -> dict:
        return {
            "version": self.version,
            "experiment_id": self.experiment_id,
            "preregistered_at_utc": self.preregistered_at_utc.isoformat(),
            "raw_source_id": self.raw_source_id,
            "reference_source_id": self.reference_source_id,
            "reference_timestamp_authority": self.reference_timestamp_authority,
            "sampling_seconds": self.sampling_seconds,
            "lag_min_seconds": self.lag_min_seconds,
            "lag_max_seconds": self.lag_max_seconds,
            "lag_step_seconds": self.lag_step_seconds,
            "minimum_overlap_returns": self.minimum_overlap_returns,
            "minimum_correlation": str(self.minimum_correlation),
            "minimum_winner_margin": str(self.minimum_winner_margin),
            "scoring_method": self.scoring_method,
            "windows": [item.as_dict() for item in self.windows],
        }

    @property
    def fingerprint(self) -> str:
        return sha256(_canonical(self.as_dict())).hexdigest()


@dataclass(frozen=True)
class RawPricePoint:
    raw_epoch: int
    price: Decimal
    source_row: int

    def __post_init__(self):
        if type(self.raw_epoch) is not int or self.raw_epoch < 0:
            raise ValueError("Invalid raw epoch")
        object.__setattr__(self, "price", _positive_decimal(self.price, "raw price"))
        if type(self.source_row) is not int or self.source_row < 2:
            raise ValueError("Invalid raw source row")


@dataclass(frozen=True)
class UTCReferencePoint:
    utc_epoch: int
    price: Decimal
    source_row: int

    def __post_init__(self):
        if type(self.utc_epoch) is not int or self.utc_epoch < 0:
            raise ValueError("Invalid UTC reference epoch")
        object.__setattr__(self, "price", _positive_decimal(self.price, "reference price"))
        if type(self.source_row) is not int or self.source_row < 2:
            raise ValueError("Invalid reference source row")


@dataclass(frozen=True)
class LagScore:
    lag_seconds: int
    overlap_returns: int
    correlation: Decimal | None
    blockers: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "lag_seconds": self.lag_seconds,
            "overlap_returns": self.overlap_returns,
            "correlation": None if self.correlation is None else str(self.correlation),
            "blockers": list(self.blockers),
        }


@dataclass(frozen=True)
class WindowValidationResult:
    window: ValidationWindow
    scores: tuple[LagScore, ...]
    winning_lag_seconds: int | None
    winning_correlation: Decimal | None
    winner_margin: Decimal | None
    accepted: bool
    blockers: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "window": self.window.as_dict(),
            "scores": [item.as_dict() for item in self.scores],
            "winning_lag_seconds": self.winning_lag_seconds,
            "winning_correlation": (None if self.winning_correlation is None
                                    else str(self.winning_correlation)),
            "winner_margin": (None if self.winner_margin is None
                              else str(self.winner_margin)),
            "accepted": self.accepted,
            "blockers": list(self.blockers),
        }


@dataclass(frozen=True)
class TimestampValidationResult:
    plan_fingerprint: str
    raw_sha256: str
    reference_sha256: str
    windows: tuple[WindowValidationResult, ...]
    status: str
    candidate_mapping_eras: tuple[dict, ...]
    admitted_utc: bool = False

    def __post_init__(self):
        if self.admitted_utc is not False:
            raise ValueError("Timestamp experiment cannot admit UTC")

    def as_dict(self) -> dict:
        return {
            "version": _EXPERIMENT_VERSION,
            "plan_fingerprint": self.plan_fingerprint,
            "raw_sha256": self.raw_sha256,
            "reference_sha256": self.reference_sha256,
            "windows": [item.as_dict() for item in self.windows],
            "status": self.status,
            "candidate_mapping_eras": list(self.candidate_mapping_eras),
            "admitted_utc": self.admitted_utc,
            "disposition": "Independent review is required; this result never assigns UTC by itself.",
        }

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True, indent=2,
                          ensure_ascii=False, allow_nan=False) + "\n"


def _strict_rows(raw: bytes, required: set[str]):
    reader = csv.DictReader(StringIO(raw.decode("utf-8-sig")))
    if reader.fieldnames is None or not required.issubset(reader.fieldnames):
        raise ValueError("Timestamp experiment CSV is missing required columns")
    if len(reader.fieldnames) != len(set(reader.fieldnames)):
        raise ValueError("Timestamp experiment CSV has duplicate columns")
    for row in reader:
        if None in row or any(value is None or not value.strip() for value in row.values()):
            raise ValueError(f"Timestamp experiment CSV row {reader.line_num} is malformed")
        yield reader.line_num, row


def load_raw_price_csv(path: str | Path) -> tuple[tuple[RawPricePoint, ...], str]:
    raw = Path(path).read_bytes()
    points = []
    previous = None
    for row_number, row in _strict_rows(raw, {"raw_epoch", "close"}):
        try:
            epoch = int(row["raw_epoch"])
        except ValueError as exc:
            raise ValueError(f"Invalid raw epoch on row {row_number}") from exc
        if previous is not None and epoch <= previous:
            raise ValueError("Raw price epochs must be strictly increasing")
        points.append(RawPricePoint(epoch, row["close"], row_number))
        previous = epoch
    if not points:
        raise ValueError("Raw price file is empty")
    return tuple(points), sha256(raw).hexdigest()


def _parse_reference_utc(value: str) -> int:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValueError("Reference timestamps must include an explicit zero UTC offset")
    if parsed.microsecond:
        raise ValueError("Reference timestamps must be exact whole seconds; no truncation")
    return int(parsed.timestamp())


def load_utc_reference_csv(path: str | Path) -> tuple[tuple[UTCReferencePoint, ...], str]:
    raw = Path(path).read_bytes()
    points = []
    previous = None
    for row_number, row in _strict_rows(raw, {"time_utc", "close"}):
        try:
            epoch = _parse_reference_utc(row["time_utc"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid UTC reference time on row {row_number}") from exc
        if previous is not None and epoch <= previous:
            raise ValueError("UTC reference epochs must be strictly increasing")
        points.append(UTCReferencePoint(epoch, row["close"], row_number))
        previous = epoch
    if not points:
        raise ValueError("UTC reference file is empty")
    return tuple(points), sha256(raw).hexdigest()


def _returns(points: Iterable[tuple[int, Decimal]], sampling_seconds: int) -> dict[int, float]:
    result: dict[int, float] = {}
    previous_epoch = None
    previous_price = None
    for epoch, price in points:
        if previous_epoch is not None and epoch - previous_epoch == sampling_seconds:
            try:
                change = float((price - previous_price) / previous_price)
            except ArithmeticError as exc:
                raise ValueError("Timestamp experiment return is not numerically representable") from exc
            if not math.isfinite(change):
                raise ValueError("Timestamp experiment return is not numerically representable")
            result[epoch] = change
        previous_epoch, previous_price = epoch, price
    return result


def _correlation(left: list[float], right: list[float]) -> Decimal | None:
    if len(left) != len(right) or len(left) < 2:
        return None
    # Pearson correlation is unchanged by positive rescaling; bound operands
    # before variance calculations to avoid overflowing on finite returns.
    left_max = max(abs(value) for value in left)
    right_max = max(abs(value) for value in right)
    if left_max == 0 or right_max == 0:
        return None
    left = [value / left_max for value in left]
    right = [value / right_max for value in right]
    left_mean = sum(left) / len(left)
    right_mean = sum(right) / len(right)
    numerator = sum((x - left_mean) * (y - right_mean) for x, y in zip(left, right))
    left_scale = math.sqrt(sum((x - left_mean) ** 2 for x in left))
    right_scale = math.sqrt(sum((y - right_mean) ** 2 for y in right))
    if left_scale == 0 or right_scale == 0:
        return None
    # Floating-point round-off can otherwise produce 1.0000000000000002.
    value = numerator / (left_scale * right_scale)
    if not math.isfinite(value):
        return None
    return Decimal(str(max(-1.0, min(1.0, value))))


def run_timestamp_validation(plan: TimestampExperimentPlan,
                             raw_points: Iterable[RawPricePoint],
                             reference_points: Iterable[UTCReferencePoint], *,
                             raw_sha256: str, reference_sha256: str) -> TimestampValidationResult:
    if not isinstance(plan, TimestampExperimentPlan):
        raise ValueError("Typed timestamp experiment plan required")
    raw_values = tuple(raw_points)
    reference_values = tuple(reference_points)
    if any(not isinstance(item, RawPricePoint) for item in raw_values):
        raise ValueError("Typed raw points required")
    if any(not isinstance(item, UTCReferencePoint) for item in reference_values):
        raise ValueError("Typed UTC reference points required")
    for values, epoch_field in ((raw_values, "raw_epoch"),
                                (reference_values, "utc_epoch")):
        epochs = [getattr(item, epoch_field) for item in values]
        if not epochs or any(left >= right for left, right in zip(epochs, epochs[1:])):
            raise ValueError("Experiment points must be non-empty and strictly increasing")
        if any(epoch % plan.sampling_seconds for epoch in epochs):
            raise ValueError("Experiment points must align with the sampling grid")
    for digest in (raw_sha256, reference_sha256):
        if (not isinstance(digest, str) or len(digest) != 64
                or any(ch not in "0123456789abcdef" for ch in digest.lower())):
            raise ValueError("Invalid experiment source SHA-256")

    reference_returns = _returns(
        ((item.utc_epoch, item.price) for item in reference_values),
        plan.sampling_seconds)
    window_results: list[WindowValidationResult] = []
    for window in plan.windows:
        selected = tuple(item for item in raw_values
                         if window.raw_from_epoch <= item.raw_epoch < window.raw_to_epoch_exclusive)
        raw_returns = _returns(
            ((item.raw_epoch, item.price) for item in selected),
            plan.sampling_seconds)
        scores: list[LagScore] = []
        for lag in plan.candidate_lags:
            paired = [(value, reference_returns[epoch + lag])
                      for epoch, value in raw_returns.items()
                      if epoch + lag in reference_returns]
            lag_blockers = []
            corr = None
            if len(paired) < plan.minimum_overlap_returns:
                lag_blockers.append("below_minimum_overlap")
            else:
                corr = _correlation([item[0] for item in paired],
                                    [item[1] for item in paired])
                if corr is None:
                    lag_blockers.append("correlation_undefined")
            # Retain every pre-registered lag, including failed comparisons.
            scores.append(LagScore(lag, len(paired), corr, tuple(lag_blockers)))
        ranked = sorted((item for item in scores if item.correlation is not None),
                        key=lambda item: (-item.correlation, item.lag_seconds))
        blockers: list[str] = []
        if any(item.blockers for item in scores):
            blockers.append("preregistered_lag_search_incomplete")
        winner = ranked[0] if ranked else None
        runner_up = ranked[1] if len(ranked) > 1 else None
        margin = (None if runner_up is None else
                  winner.correlation - runner_up.correlation)
        if winner is None:
            blockers.append("no_lag_has_defined_correlation")
        else:
            if winner.correlation < plan.minimum_correlation:
                blockers.append("winning_correlation_below_preregistered_threshold")
            if runner_up is None:
                blockers.append("no_comparable_runner_up")
            elif margin == 0:
                blockers.append("winning_lag_tied")
            elif margin < plan.minimum_winner_margin:
                blockers.append("winner_margin_below_preregistered_threshold")
        window_results.append(WindowValidationResult(
            window, tuple(scores), None if winner is None else winner.lag_seconds,
            None if winner is None else winner.correlation, margin,
            not blockers, tuple(blockers)))

    confirmations = [item for item in window_results if item.window.role == "CONFIRMATION"]
    all_confirmed = bool(confirmations) and all(item.accepted for item in window_results)
    eras: list[dict] = []
    for item in window_results:
        if not item.accepted:
            continue
        row = {
            "raw_from_epoch": item.window.raw_from_epoch,
            "raw_to_epoch_exclusive": item.window.raw_to_epoch_exclusive,
            "candidate_utc_equals_raw_plus_seconds": item.winning_lag_seconds,
            "supporting_window_ids": [item.window.window_id],
        }
        # A comparison supports only this window. Never bridge unobserved time,
        # infer a DST transition, or turn sparse windows into a dated era table.
        eras.append(row)
    status = ("EMPIRICAL_MAPPING_CANDIDATE_NOT_ADMITTED" if all_confirmed
              else "INSUFFICIENT_OR_CONFLICTING_EVIDENCE")
    return TimestampValidationResult(
        plan.fingerprint, raw_sha256.lower(), reference_sha256.lower(),
        tuple(window_results), status, tuple(eras), admitted_utc=False)


__all__ = [
    "ValidationWindow", "TimestampExperimentPlan", "RawPricePoint",
    "UTCReferencePoint", "LagScore", "WindowValidationResult",
    "TimestampValidationResult", "load_raw_price_csv", "load_utc_reference_csv",
    "run_timestamp_validation",
]
