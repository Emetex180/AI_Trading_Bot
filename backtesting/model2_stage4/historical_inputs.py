"""Strict hash-bound typed simulator inputs; parsing is not data admission."""
from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from trading.model2_stage3.er01_policy import (
    ER01AnnotatedInputs, AnnotatedRange, AnnotatedOpposingGap, AnnotatedDailyZone,
    HistoricalNewsCalendar, HistoricalNewsEvent,
)
from .contract_schedule import DatedContractFacts, DatedMarginFacts
from .data import parse_utc
from .execution import ExecutionCostModel
from .historical_execution import ExecutionScenario
from .historical_streams import AnnotationTimeline, PlanningTimeline, DatedPlanningRecord
from .manifest import FileDigest
from .historical_finance import FinancialTimeline, VenueConstraints, FundingEvent, RacePolicy
from .contract_schedule import DatedFXRate
from .historical_observer import HistoricalCalendar, CalendarSession
from trading.model2_policy import Model2Context, GapEvidence


@dataclass(frozen=True)
class HistoricalStateBoundary:
    at_utc: datetime
    mode: str
    source: str
    empty_state_verified: bool

    def __post_init__(self):
        from trading.model2_stage3.contracts import identity, utc
        utc(self.at_utc); identity(self.source)
        if self.mode != "EMPTY_STATE_AT_WARM_UP" or self.empty_state_verified is not True:
            raise ValueError("Only an explicitly verified empty-state boundary is supported")


_ROLE_KIND = {
    "annotations": (AnnotationTimeline, ER01AnnotatedInputs),
    "planning_inputs": (PlanningTimeline, DatedPlanningRecord),
    "execution_scenarios": (tuple, ExecutionScenario),
    "financial_inputs": (FinancialTimeline, FinancialTimeline),
    "calendar_inputs": (HistoricalCalendar, HistoricalCalendar),
    "contract": (tuple, DatedContractFacts),
    "cost": (tuple, ExecutionCostModel),
    "calendar": (HistoricalCalendar, HistoricalCalendar),
    "news": (tuple, HistoricalNewsCalendar),
    "state_boundary": (HistoricalStateBoundary, HistoricalStateBoundary),
}


def wire(value):
    if is_dataclass(value):
        return {field.name: wire(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            raise ValueError("Simulator records use naive true UTC internally")
        return value.isoformat() + "Z"
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Nonfinite simulator value")
        return str(value)
    if isinstance(value, (tuple, list)):
        return [wire(item) for item in value]
    if isinstance(value, dict):
        return {key: wire(item) for key, item in value.items()}
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate simulator JSON field: " + key)
        result[key] = value
    return result


def _record(cls, row):
    if not isinstance(row, dict) or set(row) != {field.name for field in fields(cls)}:
        raise ValueError("Exact typed fields required for " + cls.__name__)
    values = dict(row)
    for key, value in values.items():
        if (key.endswith("_utc") and key != "candle_open_times_utc") or key in {"known_at", "valid_until", "formed_at"}:
            values[key] = parse_utc(value, "utc_iso")
    if cls is AnnotatedOpposingGap:
        values["candle_open_times_utc"] = tuple(parse_utc(v, "utc_iso") for v in row["candle_open_times_utc"])
    elif cls is ER01AnnotatedInputs:
        for key, kind in (("governing_range", AnnotatedRange), ("opposing_gap", AnnotatedOpposingGap),
                          ("daily_zone", AnnotatedDailyZone), ("news_calendar", HistoricalNewsCalendar)):
            values[key] = _record(kind, row[key])
    elif cls is HistoricalNewsCalendar:
        values["events"] = tuple(_record(HistoricalNewsEvent, value) for value in row["events"])
    elif cls is DatedPlanningRecord:
        for key, kind in (("contract", DatedContractFacts), ("costs", ExecutionCostModel), ("margin", DatedMarginFacts)):
            values[key] = _record(kind, row[key])
    elif cls is FinancialTimeline:
        values["planning"] = _record(PlanningTimeline, row["planning"])
        for key, kind in (("fx", DatedFXRate), ("venue", VenueConstraints), ("funding", FundingEvent)):
            values[key] = tuple(_record(kind, value) for value in row[key])
        if values.get("race_policy") is not None:
            values["race_policy"] = _record(RacePolicy, values["race_policy"])
    elif cls is PlanningTimeline:
        values["entries"] = tuple(_record(DatedPlanningRecord, value) for value in row["entries"])
    elif cls is Model2Context:
        values["gaps"] = tuple(_record(GapEvidence, value) for value in row["gaps"])
    elif cls is HistoricalCalendar:
        values["trading_dates"] = tuple(row["trading_dates"])
        values["sessions"] = tuple(_record(CalendarSession, value) for value in row["sessions"])
        values["closures"] = tuple(tuple(parse_utc(v, "utc_iso") for v in pair) for pair in row["closures"])
    return cls(**values)


@dataclass(frozen=True)
class BoundSimulatorArtifact:
    digest: FileDigest
    value: AnnotationTimeline | PlanningTimeline | tuple[ExecutionScenario, ...] | FinancialTimeline | HistoricalCalendar | HistoricalStateBoundary
    source_digests: tuple[FileDigest, ...] = ()

    def __post_init__(self):
        sources = tuple(self.source_digests) or (self.digest,)
        if any(not isinstance(item, FileDigest) for item in sources):
            raise ValueError("Typed source digests required")
        if len({(item.role, item.path) for item in sources}) != len(sources):
            raise ValueError("Duplicate bound simulator source")
        object.__setattr__(self, "source_digests", sources)

    @property
    def fingerprint(self):
        payload = {"digest": self.digest.as_dict(),
                   "source_digests": [item.as_dict() for item in self.source_digests],
                   "typed_value": wire(self.value)}
        return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def load_simulator_artifact(root: Path, digest: FileDigest, *,
                            package_fingerprint: str | None = None) -> BoundSimulatorArtifact:
    """Read one allowed local file; never executes a downloaded script/module.

    Each simulator view is hash-pinned by the reviewed manifest and bound to the
    exact package fingerprint. Loading validates types only; it is not data
    admission, D20 freeze or D21.c authority.
    """
    if not isinstance(digest, FileDigest):
        raise ValueError("Typed expected file digest required")
    if digest.role not in _ROLE_KIND:
        raise ValueError("Unsupported simulator input role")
    if package_fingerprint is not None:
        if not isinstance(package_fingerprint, str) or len(package_fingerprint) != 64 \
                or any(ch not in "0123456789abcdef" for ch in package_fingerprint.lower()):
            raise ValueError("Invalid package fingerprint label")
    label = digest.path
    relative = Path(label)
    root = Path(root).resolve()
    if (relative.is_absolute() or ".." in relative.parts or "\\" in label
            or not label.startswith(("data/history/", "research/model_2_reconstruction/"))):
        raise ValueError("Simulator input must be an allowed repository-relative path")
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Simulator input escapes repository")
    raw = path.read_bytes()
    if len(raw) != digest.bytes or sha256(raw).hexdigest() != digest.sha256:
        raise ValueError("Simulator input byte/hash mismatch")
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique,
                      parse_constant=lambda v: (_ for _ in ()).throw(ValueError("Nonfinite JSON")))
    allowed_keys = {"version", "entries", "value", "package_fingerprint"}
    if not isinstance(data, dict) or not allowed_keys.issuperset(data) or data.get("version") != "er01-simulator-input-v1":
        raise ValueError("Unsupported simulator artifact envelope")
    if package_fingerprint is not None and data.get("package_fingerprint") != package_fingerprint:
        raise ValueError("Simulator input is not bound to the admitted package fingerprint")
    if "entries" in data:
        entries = data["entries"]
        if not isinstance(entries, list) or not entries:
            raise ValueError("Nonempty typed simulator entries required")
        container, item_cls = _ROLE_KIND[digest.role]
        if container is tuple:
            result = tuple(_record(item_cls, row) for row in entries)
            if item_cls is ExecutionScenario and len({v.scenario_id for v in result}) != len(result):
                raise ValueError("Duplicate execution scenario identity")
        else:
            result = container(tuple(_record(item_cls, row) for row in entries))
    else:
        if not isinstance(data.get("value"), dict):
            raise ValueError("Unsupported simulator input envelope")
        if digest.role == "financial_inputs":
            result = _record(FinancialTimeline, data["value"])
        elif digest.role == "calendar_inputs":
            result = _record(HistoricalCalendar, data["value"])
        elif digest.role == "state_boundary":
            result = _record(HistoricalStateBoundary, data["value"])
        else:
            raise ValueError("Role requires an entries envelope")
    return BoundSimulatorArtifact(digest, result)
