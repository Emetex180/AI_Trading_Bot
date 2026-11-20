"""Fail-closed preparation and explicit event replay for future Model 2 history.

This is not a route detector and cannot turn ER01/ER02/ER03 executable. It
validates run inputs, exposes blockers, and replays caller-supplied ledger events
for simulator correctness without walking candles or inventing signals.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from trading.model2_policy import execution_blockers
from trading.model2_stage3 import LedgerEvent, LinearContract, SimulationLedger, route_contract
from trading.model2_stage3.contracts import identity, utc
from .data import HistoricalDataset
from .manifest import BacktestManifest

_REQUIRED_AUTHORIZED_DATASET_ROLES = {"bars", "ticks"}
_REQUIRED_AUTHORIZED_REFERENCE_ROLES = {
    "specification", "policy", "d20_protocol", "dataset_admission",
    "timestamp_authority", "contract", "cost", "annotations", "news",
    "d21c_authorization",
}


class HistoricalRunBlocked(ValueError):
    def __init__(self, blockers: tuple[str, ...]):
        self.blockers = blockers
        super().__init__("Historical Model 2 run blocked: " + "; ".join(blockers))


@dataclass(frozen=True)
class RunReadiness:
    manifest_fingerprint: str
    route_id: str
    dataset_ready: bool
    blockers: tuple[str, ...]

    @property
    def executable(self) -> bool:
        return not self.blockers

    def as_dict(self) -> dict:
        return {
            "manifest_fingerprint": self.manifest_fingerprint,
            "route_id": self.route_id,
            "dataset_ready": self.dataset_ready,
            "blockers": list(self.blockers),
            "executable": self.executable,
        }


@dataclass(frozen=True)
class SimulationLogEntry:
    sequence: int
    event_id: str
    at_utc: datetime
    route_id: str
    kind: str
    source: str
    payload: Mapping[str, Any]

    def __post_init__(self):
        if not isinstance(self.sequence, int) or self.sequence < 1:
            raise ValueError("Invalid event sequence")
        for value in (self.event_id, self.kind, self.source):
            identity(value)
        if self.route_id not in {"ER01", "ER02", "ER03"}:
            raise ValueError("Unknown route")
        utc(self.at_utc)
        if not isinstance(self.payload, Mapping):
            raise ValueError("Event payload must be a mapping")
        payload = dict(self.payload)
        json.dumps(payload, sort_keys=True, allow_nan=False)
        object.__setattr__(self, "payload", payload)

    def as_dict(self) -> dict:
        return {
            "sequence": self.sequence,
            "event_id": self.event_id,
            "at_utc": self.at_utc.isoformat(),
            "route_id": self.route_id,
            "kind": self.kind,
            "source": self.source,
            "payload": dict(self.payload),
        }


class EventLog:
    def __init__(self):
        self._rows: list[SimulationLogEntry] = []
        self._ids: set[str] = set()

    def append_ledger_event(self, route_id: str, event: LedgerEvent) -> SimulationLogEntry:
        if not isinstance(event, LedgerEvent):
            raise ValueError("Expected typed ledger event")
        if event.event_id in self._ids:
            existing = next(row for row in self._rows if row.event_id == event.event_id)
            candidate = event.as_dict()
            if (existing.at_utc.isoformat(), existing.kind, existing.source, dict(existing.payload)) != (
                    candidate["at_utc"], candidate["kind"], candidate["source"], candidate["payload"]):
                raise ValueError("Conflicting event-log identity")
            return existing
        if self._rows and event.at_utc < self._rows[-1].at_utc:
            raise ValueError("Out-of-order event log")
        row = SimulationLogEntry(len(self._rows) + 1, event.event_id, event.at_utc,
                                 route_id, event.kind, event.source,
                                 json.loads(event.payload_json))
        self._rows.append(row)
        self._ids.add(event.event_id)
        return row

    @property
    def rows(self) -> tuple[SimulationLogEntry, ...]:
        return tuple(self._rows)

    def to_jsonl(self) -> str:
        return "".join(json.dumps(row.as_dict(), sort_keys=True, allow_nan=False) + "\n"
                       for row in self._rows)


class PreparedHistoricalRun:
    """Validated inputs and hard route gates, with no strategy execution path."""

    def __init__(self, manifest: BacktestManifest, datasets: list[HistoricalDataset]):
        if not isinstance(manifest, BacktestManifest):
            raise ValueError("Typed backtest manifest required")
        if not datasets or any(not isinstance(item, HistoricalDataset) for item in datasets):
            raise ValueError("At least one typed historical dataset is required")
        declared = {item.sha256 for item in manifest.datasets}
        if any(item.source_sha256 not in declared for item in datasets):
            raise ValueError("Dataset is not pinned by the backtest manifest")
        self.manifest = manifest
        self.datasets = tuple(datasets)

    def readiness(self, route_id: str) -> RunReadiness:
        contract = route_contract(route_id)
        blockers: list[str] = []
        authorized_mode = self.manifest.mode == "AUTHORIZED_OFFLINE"
        if not authorized_mode:
            blockers.append("run_not_authorized:manifest_mode_PREP_ONLY")
        if authorized_mode and self.manifest.authorization_status != "GRANTED":
            blockers.append("run_not_authorized:authorization_status_NOT_AUTHORIZED")
        if not authorized_mode and self.manifest.authorization_status == "GRANTED":
            blockers.append("manifest_authorization_mode_conflict")
        if route_id not in self.manifest.route_ids:
            blockers.append("route_not_declared_in_manifest")

        dataset_ready = True
        for dataset in self.datasets:
            if not dataset.ready:
                dataset_ready = False
                blockers.extend(f"dataset:{dataset.manifest.dataset_id}:{reason}"
                                for reason in (dataset.quality.blockers if dataset.quality else ("not_validated",)))
            if authorized_mode and dataset.performance_blockers:
                dataset_ready = False
                blockers.extend(f"dataset:{dataset.manifest.dataset_id}:{reason}"
                                for reason in dataset.performance_blockers)

        if authorized_mode:
            dataset_roles = {item.role for item in self.manifest.datasets}
            for role in sorted(_REQUIRED_AUTHORIZED_DATASET_ROLES - dataset_roles):
                dataset_ready = False
                blockers.append(f"manifest_missing_dataset_role:{role}")
            reference_roles = {item.role for item in self.manifest.references}
            for role in sorted(_REQUIRED_AUTHORIZED_REFERENCE_ROLES - reference_roles):
                blockers.append(f"manifest_missing_reference_role:{role}")

        blockers.extend(execution_blockers())
        blockers.extend(contract.blockers)
        if not contract.executable:
            blockers.append(f"route_contract_non_executable:{route_id}")
        return RunReadiness(self.manifest.fingerprint, route_id, dataset_ready,
                            tuple(dict.fromkeys(blockers)))

    def assert_can_execute(self, route_id: str) -> None:
        readiness = self.readiness(route_id)
        if not readiness.executable:
            raise HistoricalRunBlocked(readiness.blockers)

    @staticmethod
    def replay_explicit_events(route_id: str, contract: LinearContract, *, starting_cash,
                               events: list[LedgerEvent]) -> tuple[SimulationLedger, EventLog]:
        """Replay explicit synthetic/caller events through the Stage 3 reducer.

        This validates accounting/event logging only and intentionally does not
        consult route readiness or market candles.
        """
        route_contract(route_id)
        ledger = SimulationLedger(contract, starting_cash=starting_cash)
        log = EventLog()
        for event in events:
            applied = ledger.apply(event)
            if applied:
                log.append_ledger_event(route_id, event)
        return ledger, log
