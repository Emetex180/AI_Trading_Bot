"""End-to-end integrated runner acceptance using synthetic, hypothetical gates.

Nothing in this file is timestamp authority, dataset admission, D20 approval or
D21.c permission for real history.  The fixtures prove only that exact matching
gates invoke the full simulator and that any gate/input drift blocks first.
"""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json

import pytest

from test_model2_stage3 import observed
from test_model2_er01_evaluator_planner import _annotations
from backtesting.model2_stage4.authorization import (
    D21cAuthorization, DatasetAdmissionRecord, _REQUIRED_ADMISSION_ROLES,
)
from backtesting.model2_stage4.contract_schedule import DatedContractFacts, DatedMarginFacts
from backtesting.model2_stage4.data import (
    DataQualityReport, DataSourceManifest, HistoricalDataset,
)
from backtesting.model2_stage4.data_package import (
    DataPackage, DataPackageArtifact, DataPackageInterval,
)
from backtesting.model2_stage4.d20_protocol import D20FillScenarios, D20SampleRationale
from backtesting.model2_stage4.execution import ExecutionCostModel
from backtesting.model2_stage4.historical_execution import ExecutionScenario
from backtesting.model2_stage4.historical_finance import (
    FinancialTimeline, FundingEvent, RacePolicy, VenueConstraints,
)
from backtesting.model2_stage4.historical_inputs import (
    BoundSimulatorArtifact, HistoricalStateBoundary,
)
from backtesting.model2_stage4.historical_observer import CalendarObserver, HistoricalCalendar
from backtesting.model2_stage4.historical_simulator import ER01HistoricalSimulator
from backtesting.model2_stage4.historical_streams import (
    AnnotationTimeline, DatedPlanningRecord, PlanningTimeline,
)
from backtesting.model2_stage4.manifest import BacktestManifest, FileDigest
from backtesting.model2_stage4.performance_runner import (
    ER01OfflinePerformanceRunner, ER01PerformanceRunBlocked,
)
from test_model2_stage4_d20_protocol import _full_protocol
from trading.model2_stage3 import APPROVED_ER01_POLICY

T = datetime(2026, 1, 6, 12, 20, 1)


def digest(role, name=None, sha=None, size=1):
    name = name or role
    return FileDigest(f"synthetic/{name}.json", size,
                      sha or sha256(name.encode()).hexdigest(), role)


class SyntheticCalendarObserver(CalendarObserver):
    """Public observer contract with portable state; no strategy invention."""
    def __init__(self, row, activation, calendar):
        self.row = deepcopy(row)
        self.activation = activation
        self.calendar = calendar
        self.at = None
        self.feedback = []
        self.context = None
        self.risk = None
        self.release_permission = False

    def feed(self, candle):
        self.at = candle.t_utc + timedelta(minutes=1)
        return []

    def feed_quote(self, *, t_utc, bid, ask):
        self.at = t_utc
        return []

    def observations(self, direction):
        if self.at is None or self.at < self.activation:
            return {key: self.row[key]
                    for key in ("model", "ruleset", "spec_sha256", "executable")}
        return deepcopy(self.row)

    def set_context(self, context):
        self.context = context

    def record_simulated_event(self, direction, **event):
        self.feedback.append((direction, event))
        self.row["locked"] = True
        return True

    def reserve_simulated_risk(self, direction, *, total, amount):
        self.risk = (direction, str(total), str(amount))

    def consumption_state(self):
        return {
            "version": "synthetic-public-observer-v1",
            "at": None if self.at is None else self.at.isoformat(),
            "row": deepcopy(self.row),
            "feedback": deepcopy(self.feedback),
            "context": None if self.context is None else repr(self.context),
            "risk": self.risk,
            "release_permission": self.release_permission,
        }


@pytest.fixture
def integrated(tmp_path):
    engine, base_candidate, _quote = observed()
    candidate = replace(base_candidate, asset="XAUUSD")
    inputs = _annotations(candidate)
    start = T.replace(second=0) - timedelta(minutes=1)
    end = start + timedelta(minutes=5)
    interval = DataPackageInterval(start, T, T + timedelta(seconds=2), end)

    contract = DatedContractFacts(
        "XAUUSD", "USD", "USD", "USD", ".01", ".1", "10",
        ".01", ".01", "10", "10", "EXPLICIT_SCENARIO",
        T + timedelta(days=1), start, end + timedelta(seconds=1),
        "synthetic dated contract", "SCENARIO")
    costs = ExecutionCostModel(
        "XAUUSD", "USD", "synthetic dated costs", T + timedelta(days=1),
        start, end + timedelta(seconds=1), "1", "1", ".01", ".3", "SCENARIO")
    margin = DatedMarginFacts(
        "XAUUSD", "USD", "100", T + timedelta(days=1), start,
        end + timedelta(seconds=1), "synthetic dated margin", "SCENARIO")
    planning_value = PlanningTimeline((DatedPlanningRecord(
        contract, costs, margin, "2", "2", "4", "10000",
        "synthetic exact planning facts"),))
    race = RacePolicy("FILL_BEFORE_ACK", 0, True, "synthetic explicit race order")
    finance_value = FinancialTimeline(
        planning_value, (),
        (VenueConstraints(start, end + timedelta(seconds=1), "XAUUSD", "1", ".01",
                          "synthetic venue constraints", "SCENARIO"),),
        (FundingEvent("roll-1", T + timedelta(seconds=2), "-.25", "USD",
                      "BEFORE_QUOTES", "synthetic dated rollover"),), race)
    calendar_value = HistoricalCalendar(
        start, end, ("2026-01-02", "2026-01-05", "2026-01-06"), (), (),
        "synthetic exact-feed calendar", True, "OPEN")
    scenario_values = (
        ExecutionScenario("limit", "LIMIT", "1", "1", 0, 0, 0, True,
                          "1", "1", "synthetic named execution"),
        ExecutionScenario("missed", "MISSED", "1", "1", 0, 0, 0, False,
                          "1", "1", "synthetic named execution"),
    )

    bars_rows = tuple(
        __import__("backtesting.model2_stage4.data", fromlist=["BarRecord"]).BarRecord(
            start + timedelta(minutes=i), start + timedelta(minutes=i + 1),
            "65", "90", "50", "65", "1", i + 2)
        for i in range(5))
    target = min(price for _, price in candidate.destination_prices)
    tick_prices = (
        ("65.01", "65.02"), ("64.99", "65"),
        (str(target + Decimal(".01")), str(target + Decimal(".02"))),
        (str(target + Decimal(".02")), str(target + Decimal(".03"))),
    )
    quote_cls = __import__("backtesting.model2_stage4.data", fromlist=["QuoteRecord"]).QuoteRecord
    tick_rows = tuple(quote_cls(T + timedelta(seconds=i), bid, ask, i + 2, i)
                      for i, (bid, ask) in enumerate(tick_prices))
    bar_sha, tick_sha = sha256(b"synthetic-bars").hexdigest(), sha256(b"synthetic-ticks").hexdigest()
    common = dict(
        asset="XAUUSD", contract="XAUUSD-MetaQuotes-Demo", source="synthetic",
        provenance="synthetic integration fixture", timestamp_semantics="utc_iso",
        calendar="synthetic exact-feed calendar",
        timestamp_interpretation="MT5_DOCUMENTED_UTC",
        timestamp_verification_status="VERIFIED",
        timestamp_authority="hypothetical integration authority, not real evidence")
    bars = HistoricalDataset(
        DataSourceManifest(dataset_id="bars", timeframe="M1", quote_basis="bid", **common),
        bar_sha, bars=bars_rows,
        quality=DataQualityReport(len(bars_rows), start, end, (), (), (), (), (), (), ()))
    ticks = HistoricalDataset(
        DataSourceManifest(dataset_id="ticks", timeframe="TICK", quote_basis="bid_ask", **common),
        tick_sha, quotes=tick_rows,
        quality=DataQualityReport(len(tick_rows), T, T + timedelta(seconds=3),
                                  (), (), (), (), (), (), ()))

    role_digests = {
        "bars": digest("bars", sha=bar_sha, size=len(b"synthetic-bars")),
        "ticks": digest("ticks", sha=tick_sha, size=len(b"synthetic-ticks")),
    }
    for role in _REQUIRED_ADMISSION_ROLES:
        role_digests.setdefault(role, digest(role))
    artifacts = tuple(DataPackageArtifact(
        role, role_digests[role], start, end, True)
        for role in _REQUIRED_ADMISSION_ROLES)
    package = DataPackage(
        "synthetic-integrated-package", interval, artifacts,
        "CONVERGED_BY_EVIDENCE", "synthetic calendar", "synthetic provenance",
        "tests only", "synthetic empty-state evidence")

    annotations = BoundSimulatorArtifact(
        digest("annotations", "derived-annotations"), AnnotationTimeline((inputs,)),
        (role_digests["annotations"], role_digests["news"]))
    planning = BoundSimulatorArtifact(
        digest("planning_inputs"), planning_value,
        (role_digests["contract"], role_digests["cost"]))
    scenarios = BoundSimulatorArtifact(
        digest("execution_scenarios", "derived-scenarios"), scenario_values,
        (role_digests["execution_scenarios"],))
    finance = BoundSimulatorArtifact(
        digest("financial_inputs"), finance_value,
        (role_digests["contract"], role_digests["cost"]))
    calendar = BoundSimulatorArtifact(
        digest("calendar_inputs"), calendar_value, (role_digests["calendar"],))
    state_boundary = BoundSimulatorArtifact(
        digest("state_boundary"), HistoricalStateBoundary(
            start, "EMPTY_STATE_AT_WARM_UP", "synthetic admitted boundary", True),
        (role_digests["state_boundary"],))

    public_row = deepcopy(engine.observations("buy"))
    factory = lambda: SyntheticCalendarObserver(public_row, T, calendar_value)
    simulator = ER01HistoricalSimulator(
        bars=bars, ticks=ticks, annotations=annotations, planning=planning,
        scenarios=scenarios, finance=finance, calendar=calendar,
        state_boundary=state_boundary,
        observation_factory=factory, interval=interval, starting_cash="10000",
        source_digests=tuple(role_digests[role] for role in _REQUIRED_ADMISSION_ROLES),
        observer_factory_id="SyntheticCalendarObserver:v1",
        environment_fingerprint="synthetic-python-environment-v1")

    protocol = _full_protocol()
    protocol = replace(
        protocol,
        population=replace(protocol.population,
            contract="XAUUSD-MetaQuotes-Demo", feed="synthetic-feed",
            evaluation_from_utc=interval.evaluation_from_utc,
            evaluation_to_utc=interval.evaluation_to_utc),
        state_history=replace(protocol.state_history,
            warm_up_from_utc=interval.warm_up_from_utc,
            tail_to_utc=interval.tail_to_utc),
        splits=replace(protocol.splits,
            development_from_utc=interval.warm_up_from_utc,
            development_to_utc=interval.evaluation_from_utc - timedelta(seconds=30),
            validation_from_utc=interval.evaluation_from_utc - timedelta(seconds=30),
            validation_to_utc=interval.evaluation_from_utc,
            untouched_test_from_utc=interval.evaluation_from_utc,
            untouched_test_to_utc=interval.evaluation_to_utc,
            frozen_at_utc=datetime(2025, 12, 1), trials=(), declared_trial_count=0),
        fills=D20FillScenarios(tuple(v.scenario_id for v in scenario_values),
                               "synthetic named execution paths"),
        sample=D20SampleRationale("EXPLORATORY_ONLY", None,
                                  "synthetic integration acceptance only"))
    assert protocol.frozen
    admission = DatasetAdmissionRecord(
        "synthetic-integrated-admission", package.fingerprint, protocol.fingerprint,
        _REQUIRED_ADMISSION_ROLES, "synthetic timestamp review", "synthetic gap review",
        datetime(2025, 12, 2), "synthetic reviewer",
        "synthetic/dataset_admission.json", approved=True,
        data_quality_certified=True)

    references = tuple(role_digests[role] for role in _REQUIRED_ADMISSION_ROLES
                       if role not in {"bars", "ticks"})
    references += tuple(digest(role) for role in
                        ("specification", "policy", "d20_protocol", "dataset_admission"))
    code_paths = {
        "backtesting/model2_stage4/historical_streams.py",
        "backtesting/model2_stage4/historical_inputs.py",
        "backtesting/model2_stage4/historical_observer.py",
        "backtesting/model2_stage4/historical_execution.py",
        "backtesting/model2_stage4/historical_finance.py",
        "backtesting/model2_stage4/historical_checkpoint.py",
        "backtesting/model2_stage4/historical_simulator.py",
        "backtesting/model2_stage4/performance_runner.py",
        "trading/model2.py", "trading/model2_stage3/er01.py",
        "trading/model2_stage3/er01_policy.py",
        "trading/model2_stage3/er01_planner.py",
        "trading/model2_stage3/ledger.py",
    }
    code = tuple(digest("code", path.replace("/", "-"))
                 if False else FileDigest(path, 1, sha256(path.encode()).hexdigest(), "code")
                 for path in sorted(code_paths))
    manifest = BacktestManifest(
        "synthetic-integrated-run", datetime(2025, 12, 1), ("ER01",),
        "synthetic-spec", APPROVED_ER01_POLICY.policy_id, "pending", "PREP_ONLY",
        (role_digests["bars"], role_digests["ticks"]), code,
        {"source": "synthetic exact costs"},
        {"d20_protocol_fingerprint": protocol.fingerprint,
         "data_package_fingerprint": package.fingerprint,
         "dataset_admission_fingerprint": admission.fingerprint,
         "simulator_input_fingerprints": simulator.input_fingerprints,
         "observer_factory_id": simulator.observer_factory_id,
         "environment_fingerprint": simulator.environment_fingerprint},
        seed=protocol.seed, references=references)
    authority = D21cAuthorization(
        manifest.run_id, manifest.execution_fingerprint, protocol.fingerprint,
        package.fingerprint, admission.fingerprint, datetime(2025, 12, 3),
        "synthetic grantor", "synthetic/d21c_authorization.json", granted=True)
    manifest = replace(
        manifest, mode="AUTHORIZED_OFFLINE", authorization_status="GRANTED",
        authorization=authority.reference,
        references=(*manifest.references, digest("d21c_authorization")))
    runner = ER01OfflinePerformanceRunner(
        manifest=manifest, protocol=protocol, package=package,
        admission=admission, authorization=authority,
        simulator=simulator, datasets=(bars, ticks))
    return dict(runner=runner, simulator=simulator, manifest=manifest,
                protocol=protocol, package=package, admission=admission,
                authority=authority)


def test_runner_genuinely_invokes_integrated_simulator(integrated, monkeypatch):
    runner, simulator = integrated["runner"], integrated["simulator"]
    assert runner.blockers() == ()
    calls = []
    original = simulator.execute
    def tracked(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)
    monkeypatch.setattr(simulator, "execute", tracked)
    result = runner.run()
    assert calls == [{"be_tolerance_cash": integrated["protocol"].metrics.be_tolerance_cash}]
    assert result.performance_computed is True and result.production_released is False
    assert result.simulation.complete
    assert {v.scenario_id for v in result.simulation.scenarios} == {"limit", "missed"}
    assert all(v.restart_restorable for v in result.simulation.scenarios)
    assert result.simulation.metric_bounds
    assert result.as_dict()["simulation"]["performance_computed"] is False
    json.loads(result.to_json())


def test_integrated_result_includes_funding_observer_races_and_reporting(integrated):
    result = integrated["runner"].run()
    limit = next(v for v in result.simulation.scenarios if v.scenario_id == "limit")
    assert any(row["event_id"].startswith("funding:") for row in limit.cashflows)
    assert limit.final_observer_state["consumption"]["risk"] is not None
    assert limit.final_observer_state["consumption"]["feedback"]
    assert not limit.blockers
    assert result.scenario_metrics
    assert all(metric.max_realized_drawdown_cash >= 0 for metric in result.scenario_metrics)
    assert all(metric.max_marked_drawdown_cash is not None for metric in result.scenario_metrics)


@pytest.mark.parametrize("drift,expected", [
    ("timestamp", "historical_dataset_not_real_timestamp_verified"),
    ("admission", "dataset_admission_incomplete"),
    ("d20", "d20:splits_not_frozen"),
    ("d21c", "d21c_not_granted"),
    ("input", "manifest_simulator_input_fingerprints_mismatch"),
    ("calendar", "simulator_source_digest_mismatch:calendar"),
    ("code", "manifest_missing_integrated_code:"),
])
def test_every_gate_and_binding_blocks_before_simulator_execution(integrated, drift, expected, monkeypatch):
    runner = integrated["runner"]
    if drift == "timestamp":
        runner.datasets = (replace(runner.datasets[0], manifest=replace(
            runner.datasets[0].manifest,
            timestamp_interpretation="PROVISIONAL_UNRESOLVED",
            timestamp_verification_status="PROVISIONAL_UNRESOLVED")), runner.datasets[1])
    elif drift == "admission":
        runner.admission = replace(runner.admission, approved=False,
                                   data_quality_certified=False)
    elif drift == "d20":
        runner.protocol = replace(runner.protocol,
                                  splits=replace(runner.protocol.splits,
                                                 frozen_at_utc=None))
    elif drift == "d21c":
        runner.authorization = replace(runner.authorization, granted=False)
    elif drift == "input":
        protocol = dict(runner.manifest.protocol)
        protocol["simulator_input_fingerprints"] = {}
        runner.manifest = replace(runner.manifest, protocol=protocol)
    elif drift == "calendar":
        runner.simulator.source_digests = tuple(
            value for value in runner.simulator.source_digests
            if value.role != "calendar")
    else:
        runner.manifest = replace(runner.manifest, code=runner.manifest.code[:-1])
    monkeypatch.setattr(runner.simulator, "execute",
                        lambda **kwargs: (_ for _ in ()).throw(AssertionError("simulator ran")))
    blockers = runner.blockers()
    assert any(value.startswith(expected) for value in blockers)
    with pytest.raises(ER01PerformanceRunBlocked):
        runner.run()


def test_D20_minimum_candidate_mode_blocks_short_synthetic_sample(integrated):
    runner = integrated["runner"]
    protocol = replace(runner.protocol, sample=D20SampleRationale(
        "MINIMUM_CANDIDATES", 2, "synthetic minimum-count gate test"))
    admission = replace(runner.admission, protocol_fingerprint=protocol.fingerprint)
    manifest_protocol = dict(runner.manifest.protocol)
    manifest_protocol.update(
        d20_protocol_fingerprint=protocol.fingerprint,
        dataset_admission_fingerprint=admission.fingerprint)
    manifest = replace(runner.manifest, protocol=manifest_protocol)
    authority = replace(
        runner.authorization,
        execution_fingerprint=manifest.execution_fingerprint,
        protocol_fingerprint=protocol.fingerprint,
        admission_fingerprint=admission.fingerprint)
    runner.protocol, runner.admission = protocol, admission
    runner.manifest, runner.authorization = manifest, authority
    assert runner.blockers() == ()
    with pytest.raises(ER01PerformanceRunBlocked, match="minimum_candidates"):
        runner.run()


def test_legacy_replay_cannot_be_reintroduced(integrated):
    runner = integrated["runner"]
    runner.legacy_replay = object()
    assert "legacy_ER01MergedReplay_is_not_a_performance_runner" in runner.blockers()
    with pytest.raises(ER01PerformanceRunBlocked):
        runner.run()
