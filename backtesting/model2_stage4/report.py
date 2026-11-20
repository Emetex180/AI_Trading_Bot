"""Serializable Stage 4 preparation and future run reporting."""
from __future__ import annotations

import json
from dataclasses import dataclass

from .data import HistoricalDataset
from .manifest import BacktestManifest
from .metrics import RouteMetrics
from .simulation import EventLog, RunReadiness


@dataclass(frozen=True)
class Stage4Report:
    manifest: BacktestManifest
    datasets: tuple[HistoricalDataset, ...]
    readiness: tuple[RunReadiness, ...]
    metrics: tuple[RouteMetrics, ...] = ()
    event_log: EventLog | None = None

    def __post_init__(self):
        if not isinstance(self.manifest, BacktestManifest):
            raise ValueError("Typed manifest required")
        object.__setattr__(self, "datasets", tuple(self.datasets))
        object.__setattr__(self, "readiness", tuple(self.readiness))
        object.__setattr__(self, "metrics", tuple(self.metrics))
        if any(not isinstance(item, HistoricalDataset) for item in self.datasets):
            raise ValueError("Typed datasets required")
        if any(not isinstance(item, RunReadiness) for item in self.readiness):
            raise ValueError("Typed readiness rows required")
        if any(not isinstance(item, RouteMetrics) for item in self.metrics):
            raise ValueError("Typed route metrics required")
        routes = {item.route_id for item in self.readiness}
        if any(metric.route_id not in routes for metric in self.metrics):
            raise ValueError("Metrics route lacks readiness row")
        if self.event_log is not None and not isinstance(self.event_log, EventLog):
            raise ValueError("Typed event log required")

    @property
    def executable_routes(self) -> tuple[str, ...]:
        return tuple(item.route_id for item in self.readiness if item.executable)

    @property
    def status(self) -> str:
        return "READY_FOR_AUTHORIZED_OFFLINE_RUN" if self.executable_routes else "BLOCKED_PREPARATION"

    def as_dict(self) -> dict:
        metric_by_route = {item.route_id: item.as_dict() for item in self.metrics}
        return {
            "report_version": "model2-stage4-report-v1",
            "status": self.status,
            "manifest": self.manifest.as_dict(),
            "datasets": [item.as_dict() for item in self.datasets],
            "routes": [dict(item.as_dict(), metrics=metric_by_route.get(item.route_id))
                       for item in self.readiness],
            "event_log_rows": len(self.event_log.rows) if self.event_log is not None else 0,
            "performance_computed": bool(self.metrics),
        }

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True, indent=2,
                          ensure_ascii=False, allow_nan=False) + "\n"
