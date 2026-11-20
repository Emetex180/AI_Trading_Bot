"""Integrated, offline ER01 historical simulator.

This module joins the already implemented causal observer, typed artifacts,
dated finance, execution scenarios and checkpoint support.  It has no authority
model: only ``ER01OfflinePerformanceRunner`` may turn its result into a named
performance run after timestamp, admission, D20 and D21.c gates all pass.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
from typing import Callable, Sequence

from trading.model2_stage3 import (
    ER01CausalEvaluator, ER01RestrictedPlanner, Quote, SimulationLedger,
    entry_events_from_plan,
)
from .data import BarRecord, HistoricalDataset
from .data_package import DataPackageInterval
from .historical_checkpoint import checkpoint, restore_checkpoint
from .historical_execution import ER01ExecutionRuntime, ExecutionScenario
from .historical_finance import FinancialLedger, FinancialTimeline, restore_ledger
from .historical_inputs import BoundSimulatorArtifact, HistoricalStateBoundary, wire
from .historical_observer import CalendarObserver, HistoricalCalendar, observer_context
from .historical_streams import AnnotationTimeline, PlanningTimeline, PublicObservationAdapter
from .manifest import FileDigest
from .metrics import FunnelCounts, RouteMetrics, TradeOutcome, compute_route_metrics


def completed_m5(bars: Sequence[BarRecord], calendar: HistoricalCalendar | None = None):
    """Aggregate only complete UTC-grid M5 buckets; never bridge unknown gaps."""
    result, bucket = [], []
    previous = None
    for bar in bars:
        if not isinstance(bar, BarRecord) or bar.available_at_utc != bar.open_time_utc + timedelta(minutes=1):
            raise ValueError("Completed M1 bars required")
        if bar.open_time_utc.second or bar.open_time_utc.microsecond:
            raise ValueError("Off-minute M1 opening time")
        if previous is not None and bar.open_time_utc != previous + timedelta(minutes=1):
            missing_from = previous + timedelta(minutes=1)
            if calendar is None or not calendar.explains(missing_from, bar.open_time_utc):
                raise ValueError("Unclassified M1 gap: no cross-gap aggregation permitted")
            bucket = []
        previous = bar.open_time_utc
        if bar.open_time_utc.minute % 5 == 0:
            bucket = [bar]
        elif bucket:
            bucket.append(bar)
        if len(bucket) == 5:
            result.append(BarRecord(
                bucket[0].open_time_utc, bucket[-1].available_at_utc,
                bucket[0].open, max(v.high for v in bucket), min(v.low for v in bucket),
                bucket[-1].close, sum((v.volume for v in bucket), Decimal("0")),
                bucket[0].source_row))
            bucket = []
    return tuple(result)


def phase_at(interval: DataPackageInterval, at_utc: datetime) -> str:
    if not interval.warm_up_from_utc <= at_utc <= interval.tail_to_utc:
        raise ValueError("Event outside full-state interval")
    if at_utc < interval.evaluation_from_utc:
        return "WARM_UP"
    return "EVALUATION" if at_utc < interval.evaluation_to_utc else "TAIL"


def _outcome_dict(value: TradeOutcome) -> dict:
    return {
        "route_id": value.route_id, "narrative_id": value.narrative_id,
        "order_id": value.order_id, "direction": value.direction,
        "opened_at_utc": value.opened_at_utc.isoformat(),
        "closed_at_utc": (None if value.closed_at_utc is None
                          else value.closed_at_utc.isoformat()),
        "quantity": str(value.quantity), "gross_cash": str(value.gross_cash),
        "costs_cash": str(value.costs_cash), "net_cash": str(value.net_cash),
        "planned_risk_cash": str(value.planned_risk_cash),
        "realized_r": (None if value.realized_r is None else str(value.realized_r)),
        "status": value.status,
    }


@dataclass(frozen=True)
class HistoricalScenarioResult:
    scenario_id: str
    candidates: tuple[dict, ...]
    activations: tuple[dict, ...]
    execution_records: tuple[dict, ...]
    outcomes: tuple[TradeOutcome, ...]
    marks: tuple[dict, ...]
    cashflows: tuple[dict, ...]
    unfilled: tuple[str, ...]
    final_snapshot: dict
    final_observer_state: dict
    blockers: tuple[str, ...]
    restart_restorable: bool

    def as_dict(self) -> dict:
        return {
            "scenario_id": self.scenario_id,
            "candidates": list(self.candidates), "activations": list(self.activations),
            "execution_records": list(self.execution_records),
            "outcomes": [_outcome_dict(v) for v in self.outcomes],
            "marks": list(self.marks), "cashflows": list(self.cashflows),
            "unfilled": list(self.unfilled), "final_snapshot": self.final_snapshot,
            "ledger_snapshot": self.final_snapshot,
            "accounting": restore_ledger(self.final_snapshot).diagnostics(),
            "final_observer_state": wire(self.final_observer_state),
            "blockers": list(self.blockers),
            "restart_restorable": self.restart_restorable,
        }


@dataclass(frozen=True)
class IntegratedSimulationResult:
    scenarios: tuple[HistoricalScenarioResult, ...]
    scenario_metrics: tuple[RouteMetrics, ...]
    metric_bounds: dict
    input_fingerprints: tuple[str, ...]
    blockers: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return not self.blockers and all(v.restart_restorable for v in self.scenarios)

    def as_dict(self) -> dict:
        return {
            "mode": "ER01_INTEGRATED_HISTORICAL_SIMULATION",
            "scenarios": [v.as_dict() for v in self.scenarios],
            "scenario_metrics": [v.as_dict() for v in self.scenario_metrics],
            "metric_bounds": self.metric_bounds,
            "input_fingerprints": list(self.input_fingerprints),
            "blockers": list(self.blockers), "complete": self.complete,
            "performance_computed": False, "production_released": False,
        }


class ER01HistoricalSimulator:
    """One integrated, deterministic simulator per named D20 scenario."""

    REQUIRED_VIEW_ROLES = {
        "annotations", "planning_inputs", "execution_scenarios",
        "financial_inputs", "calendar_inputs",
    }

    def __init__(self, *, bars: HistoricalDataset, ticks: HistoricalDataset,
                 annotations: BoundSimulatorArtifact, planning: BoundSimulatorArtifact,
                 scenarios: BoundSimulatorArtifact, observation_factory: Callable,
                 interval: DataPackageInterval, starting_cash,
                 finance: BoundSimulatorArtifact | None = None,
                 calendar: BoundSimulatorArtifact | None = None,
                 state_boundary: BoundSimulatorArtifact | None = None,
                 source_digests: Sequence[FileDigest] = (),
                 observer_factory_id: str = "",
                 environment_fingerprint: str = ""):
        if not isinstance(bars, HistoricalDataset) or not isinstance(ticks, HistoricalDataset):
            raise ValueError("Typed historical datasets required")
        if not bars.performance_ready or not ticks.performance_ready or not bars.bars or not ticks.quotes:
            raise ValueError("Validated UTC bar and quote inputs required; provisional data cannot enter simulator")
        if not isinstance(interval, DataPackageInterval):
            raise ValueError("Explicit population/state interval required")
        for artifact, role, kind in (
                (annotations, "annotations", AnnotationTimeline),
                (planning, "planning_inputs", PlanningTimeline),
                (scenarios, "execution_scenarios", tuple)):
            if (not isinstance(artifact, BoundSimulatorArtifact)
                    or artifact.digest.role != role or not isinstance(artifact.value, kind)):
                raise ValueError("Matching hash-bound simulator input required: " + role)
        if state_boundary is not None and (
                not isinstance(state_boundary, BoundSimulatorArtifact)
                or state_boundary.digest.role != "state_boundary"
                or not isinstance(state_boundary.value, HistoricalStateBoundary)):
            raise ValueError("Matching hash-bound state boundary required")
        if not scenarios.value or any(not isinstance(v, ExecutionScenario) for v in scenarios.value):
            raise ValueError("Typed execution scenario paths required")
        if finance is not None and (not isinstance(finance, BoundSimulatorArtifact)
                or finance.digest.role != "financial_inputs"
                or not isinstance(finance.value, FinancialTimeline)):
            raise ValueError("Matching hash-bound financial input required")
        if calendar is not None and (not isinstance(calendar, BoundSimulatorArtifact)
                or calendar.digest.role != "calendar_inputs"
                or not isinstance(calendar.value, HistoricalCalendar)):
            raise ValueError("Matching hash-bound calendar input required")
        if not callable(observation_factory):
            raise ValueError("Fresh observer factory required")
        if not isinstance(observer_factory_id, str) or not observer_factory_id.strip():
            observer_factory_id = "UNBOUND_COMPONENT_FACTORY"
        if not isinstance(environment_fingerprint, str):
            raise ValueError("Environment fingerprint must be text")
        self.bars, self.ticks = bars, ticks
        self.annotations, self.planning, self.scenarios = annotations, planning, scenarios
        self.finance, self.calendar, self.state_boundary = finance, calendar, state_boundary
        self.observation_factory = observation_factory
        self.factory = observation_factory  # compatibility alias for injected-test factories
        self.interval = interval
        self.starting_cash = Decimal(str(starting_cash))
        if not self.starting_cash.is_finite() or self.starting_cash <= 0:
            raise ValueError("Positive finite starting cash required")
        self.source_digests = tuple(source_digests)
        if any(not isinstance(v, FileDigest) for v in self.source_digests):
            raise ValueError("Typed admitted source digests required")
        self.observer_factory_id = observer_factory_id.strip()
        self.environment_fingerprint = environment_fingerprint.strip()
        calendar_value = None if calendar is None else calendar.value
        self.m5 = completed_m5(bars.bars, calendar_value)
        previous = None
        for quote in ticks.quotes:
            key = (quote.at_utc, quote.sequence)
            if previous is not None and key <= previous:
                raise ValueError("Strict quote time/sequence order required")
            previous = key
            phase_at(interval, quote.at_utc)
            if calendar_value is not None and not calendar_value.open_at(quote.at_utc):
                raise ValueError("Quote appears inside a verified closure")
        if (bars.bars[0].open_time_utc > ticks.quotes[0].at_utc
                or ticks.quotes[-1].at_utc > bars.bars[-1].available_at_utc):
            raise ValueError("Quotes must be within bar coverage")
        if (bars.manifest.asset != ticks.manifest.asset
                or bars.manifest.asset != annotations.value.entries[0].asset):
            raise ValueError("Simulator inputs name different instruments")

    @property
    def input_fingerprints(self) -> dict[str, str]:
        values = [self.annotations, self.planning, self.scenarios]
        if self.finance is not None:
            values.append(self.finance)
        if self.calendar is not None:
            values.append(self.calendar)
        if self.state_boundary is not None:
            values.append(self.state_boundary)
        return {v.digest.role: v.fingerprint for v in values}

    def acceptance_blockers(self) -> tuple[str, ...]:
        blockers = []
        if self.finance is None:
            blockers.append("simulator:dated_financial_timeline_required")
        elif self.finance.value.race_policy is None:
            blockers.append("simulator:explicit_race_policy_required")
        if self.calendar is None:
            blockers.append("simulator:historical_calendar_required")
        else:
            cal = self.calendar.value
            if (cal.from_utc > self.interval.warm_up_from_utc
                    or cal.to_utc < self.interval.tail_to_utc):
                blockers.append("simulator:calendar_does_not_cover_full_state_interval")
        if self.state_boundary is None:
            blockers.append("simulator:admitted_state_boundary_required")
        elif self.state_boundary.value.at_utc != self.interval.warm_up_from_utc:
            blockers.append("simulator:state_boundary_time_mismatch")
        if not self.source_digests:
            blockers.append("simulator:admitted_source_digest_binding_required")
        if self.observer_factory_id == "UNBOUND_COMPONENT_FACTORY":
            blockers.append("simulator:observer_factory_identity_required")
        if not self.environment_fingerprint:
            blockers.append("simulator:environment_fingerprint_required")
        if self.finance is not None and self.finance.value.planning != self.planning.value:
            blockers.append("simulator:financial_and_planning_timelines_differ")
        return tuple(dict.fromkeys(blockers))

    def run_correctness(self) -> dict:
        """Component route through the same reducer; never computes metrics."""
        results = self._execute_paths(verify_restart=False)
        return {
            "mode": "ER01_INTEGRATED_COMPONENT_CORRECTNESS",
            "paths": [v.as_dict() for v in results],
            "input_fingerprints": self.input_fingerprints,
            "bound_input_fingerprints": list(self.input_fingerprints.values()),
            "blockers": list(self.acceptance_blockers()),
            "performance_computed": False, "historical_ready": False,
            "executable": False, "full_historical_adapter_accepted": False,
        }

    def execute(self, *, be_tolerance_cash: Decimal) -> IntegratedSimulationResult:
        """Execute all named scenarios after the caller has passed run gates."""
        blockers = list(self.acceptance_blockers())
        if blockers:
            return IntegratedSimulationResult((), (), {},
                tuple(self.input_fingerprints.values()), tuple(blockers))
        tolerance = Decimal(str(be_tolerance_cash))
        if not tolerance.is_finite() or tolerance < 0:
            raise ValueError("Invalid BE tolerance")
        paths = self._execute_paths(verify_restart=True, tolerance=tolerance)
        for path in paths:
            blockers.extend(path.blockers)
            if not path.restart_restorable:
                blockers.append(f"simulator:restart_mismatch:{path.scenario_id}")
        scenario_metrics = []
        for path in paths:
            funnel = self._funnel(path)
            marks = [Decimal(v["marked_net_liquidation_cash"])
                     for v in path.marks if v["phase"] != "WARM_UP"]
            metrics = compute_route_metrics(
                "ER01", list(path.outcomes), funnel, marked_equity_cash=marks)
            metrics = replace(metrics,
                max_realized_drawdown_cash=self._cashflow_drawdown(path.cashflows))
            scenario_metrics.append(metrics)
        bounds = self._metric_bounds(scenario_metrics)
        return IntegratedSimulationResult(
            tuple(paths), tuple(scenario_metrics), bounds,
            tuple(self.input_fingerprints.values()), tuple(dict.fromkeys(blockers)))

    def _fresh_adapter(self, seen: list[object]) -> PublicObservationAdapter:
        adapter = PublicObservationAdapter(self.factory, self.bars.manifest.asset)
        if any(adapter.source is old for old in seen):
            raise ValueError("Scenario paths require independent fresh observation sources")
        seen.append(adapter.source)
        if self.calendar is not None:
            if (not isinstance(adapter.source, CalendarObserver)
                    or adapter.source.calendar != self.calendar.value):
                raise ValueError("Observer factory is not bound to the admitted calendar")
            adapter.release_resolved(True)
        return adapter

    def _events(self):
        rows = [(v.available_at_utc, 0, i, "bar", v)
                for i, v in enumerate(self.bars.bars)]
        rows += [(v.at_utc, 2, v.sequence, "quote", v)
                 for v in self.ticks.quotes]
        if self.finance is not None:
            for i, value in enumerate(self.finance.value.funding):
                rank = 1 if value.quote_order == "BEFORE_QUOTES" else 3
                rows.append((value.at_utc, rank, i, "funding", value))
        return tuple(sorted(rows, key=lambda v: v[:3]))

    def _execute_paths(self, *, verify_restart: bool,
                       tolerance: Decimal = Decimal("0")):
        seen = []
        results = []
        for scenario in self.scenarios.value:
            normal = self._execute_path(scenario, self._fresh_adapter(seen),
                                        tolerance=tolerance, restart_at=None)
            if verify_restart:
                restarted = self._execute_path(
                    scenario, self._fresh_adapter(seen), tolerance=tolerance,
                    restart_at=max(1, len(self.ticks.quotes) // 2))
                normal = replace(normal,
                    restart_restorable=self._comparable(normal) == self._comparable(restarted))
            results.append(normal)
        return tuple(results)

    @staticmethod
    def _comparable(value: HistoricalScenarioResult):
        row = value.as_dict()
        row.pop("restart_restorable", None)
        return row

    def _execute_path(self, scenario: ExecutionScenario,
                      adapter: PublicObservationAdapter, *, tolerance: Decimal,
                      restart_at: int | None) -> HistoricalScenarioResult:
        finance = None if self.finance is None else self.finance.value
        if finance is None:
            record = self.planning.value.at(self.interval.warm_up_from_utc)
            ledger = SimulationLedger(record.contract.to_linear_contract(),
                                      starting_cash=self.starting_cash)
        else:
            ledger = FinancialLedger(finance, starting_cash=self.starting_cash,
                                     at_utc=self.interval.warm_up_from_utc)
        runtime = ER01ExecutionRuntime(
            scenario, race_policy=(None if finance is None else finance.race_policy))
        evaluator = ER01CausalEvaluator()
        attempted: set[str] = set()
        candidates, activations, marks, cashflows = [], [], [], []
        quote_count = 0
        for at, _rank, seq, kind, value in self._events():
            phase = phase_at(self.interval, at)
            if kind == "bar":
                if self.calendar is not None and not self.calendar.value.open_at(at):
                    raise ValueError("Bar appears inside a verified closure")
                try:
                    inputs = self.annotations.value.at(at)
                    if callable(getattr(adapter.source, "set_context", None)):
                        adapter.update_context(observer_context(inputs))
                except ValueError:
                    pass  # warm-up may precede first causal context publication
                adapter.on_bar(value)
                continue
            if kind == "funding":
                ledger.fund(value)
                if hasattr(ledger, "cashflows"):
                    cashflows.extend(dict(row, phase=phase) for row in ledger.cashflows)
                    ledger.cashflows = []
                continue
            quote_count += 1
            quote = Quote(ledger.contract.asset, at, value.bid, value.ask,
                          f"historical-quote:{value.source_row}:{seq}")
            try:
                inputs = self.annotations.value.at(at)
                if callable(getattr(adapter.source, "set_context", None)):
                    adapter.update_context(observer_context(inputs))
            except ValueError:
                inputs = None
            candidate = adapter.on_quote(quote)
            if candidate is not None and candidate.observation_id not in attempted and phase != "TAIL":
                row = {"observation_id": candidate.observation_id,
                       "at_utc": at.isoformat(), "phase": phase,
                       "eligible": False, "submitted": False, "blockers": []}
                try:
                    if inputs is None:
                        raise ValueError("No causal annotation snapshot")
                    assessment = evaluator.evaluate(candidate, inputs, at_utc=at)
                    row["eligible"] = assessment.eligible
                    row["blockers"] = list(assessment.blockers)
                    if assessment.eligible:
                        active = any(not n.resolved for n in ledger.narratives.values())
                        held = any(p.quantity > 0 for p in ledger.positions.values())
                        pending = any(o.status in {"PENDING", "PARTIALLY_FILLED", "CANCEL_REQUESTED"}
                                      for o in ledger.orders.values())
                        if active or held or pending:
                            row["blockers"].append("existing_narrative_position_or_pending_order")
                        else:
                            facts = self.planning.value.facts(ledger, quote)
                            plan = ER01RestrictedPlanner(ledger.contract).plan(
                                assessment=assessment, candidate=candidate, facts=facts,
                                narrative_id="er01:" + candidate.observation_id,
                                order_id="er01-order:" + candidate.observation_id)
                            if plan.plan is None:
                                row["blockers"].extend(plan.blockers)
                            else:
                                ledger.apply_batch(entry_events_from_plan(
                                    plan.plan, event_id="activation:" + candidate.observation_id,
                                    at_utc=at, narrative_total=plan.allocation))
                                runtime.register(
                                    plan.plan, inputs.daily_zone,
                                    structural_low=assessment.frozen_structural_low,
                                    window_start_utc=assessment.entry_window_start_utc)
                                reserve = getattr(adapter.source, "reserve_simulated_risk", None)
                                if callable(reserve):
                                    adapter.reserve_risk("buy", total=plan.allocation,
                                                         amount=plan.allocation)
                                attempted.add(candidate.observation_id)
                                row["submitted"] = True
                                activations.append({
                                    "observation_id": candidate.observation_id,
                                    "order_id": plan.plan.order_id,
                                    "at_utc": at.isoformat(), "phase": phase})
                except ValueError as exc:
                    row["blockers"].append(str(exc))
                candidates.append(row)
            try:
                news = self.annotations.value.news_at(at)
            except ValueError:
                news = None
            costs = self.planning.value.at(at).costs
            venue = None if finance is None else finance.at(at)[1]
            applied = runtime.on_quote(
                ledger, quote, sequence=seq, costs=costs, news=news, venue=venue)
            for event in applied:
                if event.kind not in {"daily_objective", "resolve"}:
                    continue
                payload = json.loads(event.payload_json)
                action = ("daily_objective_reached" if event.kind == "daily_objective"
                          else payload["reason"])
                adapter.feedback("buy", event_id=event.event_id,
                                 kind=action, at_utc=at)
            diagnostics = ledger.diagnostics(quote)
            marked = diagnostics.get(
                "marked_net_liquidation_cash",
                diagnostics.get("marked_equity_before_future_exit_costs"))
            marks.append({
                "at_utc": at.isoformat(), "quote_sequence": seq, "phase": phase,
                "cash": diagnostics["cash"],
                "marked_net_liquidation_cash": marked,
                "ledger_event_count": len(ledger.events)})
            if hasattr(ledger, "cashflows"):
                cashflows.extend(dict(row, phase=phase) for row in ledger.cashflows)
                ledger.cashflows = []
            if restart_at is not None and quote_count == restart_at:
                observer_state = adapter.checkpoint()
                joint = checkpoint(runtime, ledger)
                adapter = PublicObservationAdapter(
                    self.factory, self.bars.manifest.asset)
                adapter.restore(observer_state)
                runtime, ledger = restore_checkpoint(joint)
                if hasattr(ledger, "cashflows"):
                    ledger.cashflows = []  # prefix cashflows are already in the path reducer
        snapshot = ledger.snapshot()
        if restore_ledger(snapshot).snapshot() != snapshot:
            raise AssertionError("Simulator journal restore mismatch")
        observer_state = adapter.checkpoint()
        outcomes = self._outcomes(ledger, activations, tolerance)
        evaluation_orders = {v["order_id"] for v in activations
                             if v["phase"] == "EVALUATION"}
        unfilled = tuple(order.order_id for order in ledger.orders.values()
                         if order.order_id in evaluation_orders and order.filled_quantity == 0)
        return HistoricalScenarioResult(
            scenario.scenario_id, tuple(candidates), tuple(activations),
            tuple(runtime.records), tuple(outcomes), tuple(marks),
            tuple(cashflows), unfilled, snapshot, observer_state,
            tuple(runtime.blockers), restart_restorable=(restart_at is None))

    def _outcomes(self, ledger, activations, tolerance: Decimal):
        evaluation_orders = {v["order_id"] for v in activations
                             if v["phase"] == "EVALUATION"}
        values = []
        for order_id, position in ledger.positions.items():
            if order_id not in evaluation_orders:
                continue
            order = ledger.orders[order_id]
            narrative = ledger.narratives[order.narrative_id]
            entry = [v for v in ledger.events if v.kind == "entry_fill"
                     and json.loads(v.payload_json).get("order_id") == order_id]
            exit_rows = [v for v in ledger.events if v.kind == "exit_fill"
                         and json.loads(v.payload_json).get("order_id") == order_id]
            if not entry:
                raise ValueError("Position has no entry event")
            funding = (ledger.net_realized(order_id) - position.realized_net
                       if hasattr(ledger, "net_realized") else Decimal("0"))
            gross = position.realized_gross + max(funding, Decimal("0"))
            costs = position.fees + max(-funding, Decimal("0"))
            net = gross - costs
            if position.quantity > 0:
                status = "OPEN"
            elif not narrative.resolved:
                status = "CENSORED"
            elif net > tolerance:
                status = "WIN"
            elif net < -tolerance:
                status = "LOSS"
            else:
                status = "BE"
            values.append(TradeOutcome(
                "ER01", order.narrative_id, order_id, "buy", entry[0].at_utc,
                (exit_rows[-1].at_utc if position.quantity == 0 and exit_rows else None),
                position.entered_quantity, gross, costs, order.allocation, status))
        return tuple(sorted(values, key=lambda v: (v.opened_at_utc, v.order_id)))

    @staticmethod
    def _funnel(path: HistoricalScenarioResult) -> FunnelCounts:
        candidates = [v for v in path.candidates if v["phase"] == "EVALUATION"]
        ineligible = [v for v in candidates if not v["eligible"]]
        ambiguous = sum(any("ambig" in reason.lower() for reason in v["blockers"])
                        for v in ineligible)
        evaluation_orders = {v["order_id"] for v in path.activations
                             if v["phase"] == "EVALUATION"}
        records = [v for v in path.execution_records if v["order_id"] in evaluation_orders]
        cancelled = sum(v["action"] == "cancelled" for v in records)
        expired = sum(v["action"] == "expired" for v in records)
        missing = sum(any(token in reason.lower() for token in
                          ("missing", "unavailable", "stale", "no causal", "dated")
                          for reason in v["blockers"]) for v in ineligible)
        return FunnelCounts(
            candidates=len(candidates), blocked_missing_data=missing,
            ineligible_known_rule=max(0, len(ineligible) - ambiguous - missing),
            ambiguous=ambiguous, activated=len([
                v for v in path.activations if v["phase"] == "EVALUATION"]),
            cancelled=cancelled, expired=expired, unfilled=len(path.unfilled))

    def _cashflow_drawdown(self, cashflows) -> Decimal:
        peak = self.starting_cash
        drawdown = Decimal("0")
        for row in cashflows:
            if row.get("phase") == "WARM_UP":
                continue
            cash = Decimal(row["cash"])
            peak = max(peak, cash)
            drawdown = max(drawdown, peak - cash)
        return drawdown

    @staticmethod
    def _metric_bounds(metrics: Sequence[RouteMetrics]) -> dict:
        if not metrics:
            return {}
        fields = ("net_cash", "expectancy_cash", "expectancy_r", "profit_factor",
                  "max_realized_drawdown_cash", "max_marked_drawdown_cash")
        result = {}
        for name in fields:
            values = [getattr(v, name) for v in metrics if getattr(v, name) is not None]
            result[name] = (None if not values else {
                "minimum": str(min(values)), "maximum": str(max(values))})
        return result


__all__ = [
    "completed_m5", "phase_at", "HistoricalScenarioResult",
    "IntegratedSimulationResult", "ER01HistoricalSimulator",
]
