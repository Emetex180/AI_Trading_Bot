"""Guarded ER01 historical performance runner using the integrated simulator.

The runner has no production transport and cannot release a route.  It invokes
``ER01HistoricalSimulator`` only after exact timestamp/data admission, frozen
D20, package/manifest/code/input binding and D21.c authorization all match.
Synthetic acceptance tests exercise this gate; they do not create real authority.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Sequence

from trading.model2_stage3 import APPROVED_ER01_POLICY

from .authorization import (
    D21cAuthorization, DatasetAdmissionRecord, _REQUIRED_ADMISSION_ROLES,
)
from .data import HistoricalDataset
from .data_package import DataPackage
from .d20_protocol import D20Protocol
from .historical_simulator import ER01HistoricalSimulator, IntegratedSimulationResult
from .manifest import BacktestManifest


# Technical holds are closed only when the typed integrated simulator and exact
# bindings below pass.  Historical evidence/approval gates remain independent.
HISTORICAL_ADAPTER_BLOCKERS: tuple[str, ...] = ()

_REQUIRED_SIMULATOR_CODE = {
    "backtesting/model2_stage4/historical_streams.py",
    "backtesting/model2_stage4/historical_inputs.py",
    "backtesting/model2_stage4/historical_observer.py",
    "backtesting/model2_stage4/historical_execution.py",
    "backtesting/model2_stage4/historical_finance.py",
    "backtesting/model2_stage4/historical_checkpoint.py",
    "backtesting/model2_stage4/historical_simulator.py",
    "backtesting/model2_stage4/performance_runner.py",
    "trading/model2.py",
    "trading/model2_stage3/er01.py",
    "trading/model2_stage3/er01_policy.py",
    "trading/model2_stage3/er01_planner.py",
    "trading/model2_stage3/ledger.py",
}


class ER01PerformanceRunBlocked(ValueError):
    def __init__(self, blockers: Sequence[str]):
        self.blockers = tuple(dict.fromkeys(blockers))
        super().__init__("ER01 offline performance run blocked: " + "; ".join(self.blockers))


@dataclass(frozen=True)
class ER01PerformanceResult:
    run_id: str
    manifest_fingerprint: str
    execution_fingerprint: str
    protocol_fingerprint: str
    package_fingerprint: str
    admission_fingerprint: str
    authorization_fingerprint: str
    simulation: IntegratedSimulationResult

    @property
    def performance_computed(self) -> bool:
        return True

    @property
    def production_released(self) -> bool:
        return False

    @property
    def scenario_metrics(self):
        return self.simulation.scenario_metrics

    @property
    def outcomes(self):
        return tuple(v for path in self.simulation.scenarios for v in path.outcomes)

    def as_dict(self) -> dict:
        return {
            "version": "er01-integrated-authorized-offline-performance-v2",
            "run_id": self.run_id,
            "manifest_fingerprint": self.manifest_fingerprint,
            "execution_fingerprint": self.execution_fingerprint,
            "protocol_fingerprint": self.protocol_fingerprint,
            "package_fingerprint": self.package_fingerprint,
            "admission_fingerprint": self.admission_fingerprint,
            "authorization_fingerprint": self.authorization_fingerprint,
            "simulation": self.simulation.as_dict(),
            "performance_computed": True,
            "production_released": False,
        }

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True, indent=2,
                          ensure_ascii=False, allow_nan=False) + "\n"


class ER01OfflinePerformanceRunner:
    """Exact-run gate and sole performance entry point for the full simulator."""

    REQUIRED_REFERENCE_ROLES = {
        "specification", "policy", "d20_protocol", "dataset_admission",
        "timestamp_authority", "contract", "cost", "annotations", "news",
        "d21c_authorization", "calendar", "state_boundary", "execution_scenarios",
    }

    def __init__(self, *, manifest: BacktestManifest, protocol: D20Protocol,
                 package: DataPackage, admission: DatasetAdmissionRecord,
                 authorization: D21cAuthorization,
                 simulator: ER01HistoricalSimulator | None = None,
                 datasets: Sequence[HistoricalDataset] = (), replay=None):
        self.manifest = manifest
        self.protocol = protocol
        self.package = package
        self.admission = admission
        self.authorization = authorization
        self.simulator = simulator
        self.datasets = tuple(datasets) or (() if simulator is None else
                                             (simulator.bars, simulator.ticks))
        self.legacy_replay = replay

    def blockers(self) -> tuple[str, ...]:
        blockers: list[str] = []
        manifest, protocol = self.manifest, self.protocol
        package, admission, authority = self.package, self.admission, self.authorization

        if not isinstance(manifest, BacktestManifest):
            return ("typed_manifest_required",)
        for value, kind, reason in (
                (protocol, D20Protocol, "typed_d20_protocol_required"),
                (package, DataPackage, "typed_data_package_required"),
                (admission, DatasetAdmissionRecord, "typed_dataset_admission_required"),
                (authority, D21cAuthorization, "typed_d21c_authorization_required")):
            if not isinstance(value, kind):
                blockers.append(reason)
        if blockers:
            return tuple(blockers)
        if self.legacy_replay is not None:
            blockers.append("legacy_ER01MergedReplay_is_not_a_performance_runner")
        if not isinstance(self.simulator, ER01HistoricalSimulator):
            blockers.append("typed_integrated_historical_simulator_required")

        # Four independent historical-run gates. None is supplied by integration.
        if manifest.mode != "AUTHORIZED_OFFLINE":
            blockers.append("manifest_mode_not_AUTHORIZED_OFFLINE")
        if manifest.authorization_status != "GRANTED":
            blockers.append("manifest_authorization_not_GRANTED")
        if manifest.route_ids != ("ER01",):
            blockers.append("manifest_must_name_only_ER01")
        if manifest.run_id != authority.run_id:
            blockers.append("d21c_run_id_mismatch")
        if manifest.authorization != authority.reference:
            blockers.append("manifest_d21c_reference_mismatch")
        if manifest.execution_fingerprint != authority.execution_fingerprint:
            blockers.append("d21c_execution_fingerprint_mismatch")
        if not authority.granted:
            blockers.append("d21c_not_granted")

        if not protocol.frozen:
            blockers.extend(f"d20:{item}" for item in protocol.blockers)
        if protocol.policy_id != APPROVED_ER01_POLICY.policy_id:
            blockers.append("d20_policy_id_mismatch")
        if protocol.policy_fingerprint != APPROVED_ER01_POLICY.fingerprint:
            blockers.append("d20_policy_fingerprint_mismatch")
        if protocol.population.asset != "XAUUSD":
            blockers.append("d20_asset_must_be_XAUUSD")
        if (protocol.splits.untouched_test_from_utc != protocol.population.evaluation_from_utc
                or protocol.splits.untouched_test_to_utc != protocol.population.evaluation_to_utc):
            blockers.append("d20_untouched_test_must_match_evaluation_population")
        if manifest.seed != protocol.seed:
            blockers.append("manifest_d20_seed_mismatch")
        if protocol.authority.granted:
            blockers.append("d20_improperly_contains_run_authority")
        if protocol.fingerprint != authority.protocol_fingerprint:
            blockers.append("d21c_protocol_fingerprint_mismatch")

        if not package.ready:
            blockers.extend(f"package:{item}" for item in package.blockers)
        if set(package.roles) != set(_REQUIRED_ADMISSION_ROLES):
            blockers.append("package_missing_full_ER01_role_set")
        if package.fingerprint != authority.package_fingerprint:
            blockers.append("d21c_package_fingerprint_mismatch")
        for item in package.artifacts:
            if item.digest.role != item.role:
                blockers.append(f"package_digest_role_mismatch:{item.role}")
            if item.role != "state_boundary" and not item.covers(
                    package.interval.warm_up_from_utc, package.interval.tail_to_utc):
                blockers.append(f"package_full_state_coverage_missing:{item.role}")
        if not package.convergence_evidence:
            blockers.append("package_state_boundary_evidence_missing")
        if (package.interval.evaluation_from_utc != protocol.population.evaluation_from_utc
                or package.interval.evaluation_to_utc != protocol.population.evaluation_to_utc
                or package.interval.warm_up_from_utc != protocol.state_history.warm_up_from_utc
                or package.interval.tail_to_utc != protocol.state_history.tail_to_utc):
            blockers.append("package_d20_interval_mismatch")

        if not admission.complete:
            blockers.append("dataset_admission_incomplete")
        if admission.package_fingerprint != package.fingerprint:
            blockers.append("admission_package_fingerprint_mismatch")
        if admission.protocol_fingerprint != protocol.fingerprint:
            blockers.append("admission_protocol_fingerprint_mismatch")
        if admission.fingerprint != authority.admission_fingerprint:
            blockers.append("d21c_admission_fingerprint_mismatch")
        freeze = protocol.splits.frozen_at_utc
        if (freeze is not None and admission.reviewed_at_utc is not None
                and admission.reviewed_at_utc < freeze):
            blockers.append("admission_predates_protocol_freeze")
        if (admission.reviewed_at_utc is not None and authority.granted_at_utc is not None
                and authority.granted_at_utc < admission.reviewed_at_utc):
            blockers.append("d21c_predates_dataset_admission")
        if (authority.granted_at_utc is not None
                and authority.granted_at_utc < manifest.created_at_utc):
            blockers.append("d21c_predates_manifest_creation")

        if manifest.protocol.get("d20_protocol_fingerprint") != protocol.fingerprint:
            blockers.append("manifest_protocol_fingerprint_mismatch")
        if manifest.protocol.get("data_package_fingerprint") != package.fingerprint:
            blockers.append("manifest_package_fingerprint_mismatch")
        if manifest.protocol.get("dataset_admission_fingerprint") != admission.fingerprint:
            blockers.append("manifest_admission_fingerprint_mismatch")

        dataset_roles = {item.role: item for item in manifest.datasets}
        if len(dataset_roles) != len(manifest.datasets):
            blockers.append("manifest_duplicate_dataset_role")
        for role in ("bars", "ticks"):
            if role not in dataset_roles:
                blockers.append(f"manifest_missing_dataset_role:{role}")
        reference_roles: dict[str, list] = {}
        for item in manifest.references:
            reference_roles.setdefault(item.role, []).append(item)
        for role in sorted(self.REQUIRED_REFERENCE_ROLES):
            if len(reference_roles.get(role, [])) != 1:
                blockers.append(f"manifest_requires_exactly_one_reference_role:{role}")
        for artifact in package.artifacts:
            matches = [item for item in (*manifest.datasets, *manifest.references)
                       if item.role == artifact.role]
            if len(matches) != 1 or matches[0] != artifact.digest:
                blockers.append(f"manifest_package_digest_mismatch:{artifact.role}")
        if (len(reference_roles.get("dataset_admission", [])) == 1
                and reference_roles["dataset_admission"][0].path != admission.reference):
            blockers.append("manifest_dataset_admission_path_mismatch")
        if (len(reference_roles.get("d21c_authorization", [])) == 1
                and reference_roles["d21c_authorization"][0].path != authority.reference):
            blockers.append("manifest_d21c_path_mismatch")

        if not self.datasets:
            blockers.append("historical_datasets_required")
        for dataset in self.datasets:
            if not isinstance(dataset, HistoricalDataset):
                blockers.append("typed_historical_datasets_required")
                continue
            if dataset.source_sha256 not in {item.sha256 for item in manifest.datasets}:
                blockers.append("dataset_not_hash_pinned_by_manifest")
            blockers.extend(f"dataset:{item}" for item in dataset.performance_blockers)
        bars = [item for item in self.datasets
                if isinstance(item, HistoricalDataset) and item.bars]
        ticks = [item for item in self.datasets
                 if isinstance(item, HistoricalDataset) and item.quotes]
        if len(bars) != 1 or len(ticks) != 1:
            blockers.append("exactly_one_bar_and_tick_dataset_required")
        else:
            if dataset_roles.get("bars") is None or bars[0].source_sha256 != dataset_roles["bars"].sha256:
                blockers.append("bar_dataset_digest_role_mismatch")
            if dataset_roles.get("ticks") is None or ticks[0].source_sha256 != dataset_roles["ticks"].sha256:
                blockers.append("tick_dataset_digest_role_mismatch")
            for dataset in (bars[0], ticks[0]):
                source = dataset.manifest
                if source.timestamp_verification_status != "VERIFIED":
                    blockers.append("historical_dataset_not_real_timestamp_verified")
                if (source.asset != protocol.population.asset
                        or source.contract != protocol.population.contract):
                    blockers.append("historical_dataset_population_mismatch")
                expected = {
                    "MT5_DOCUMENTED_UTC_RAW_EPOCH": "MT5_DOCUMENTED_UTC",
                    "BROKER_WALL_CLOCK_EPOCH_WITH_VERIFIED_OFFSET": "BROKER_WALL_CLOCK_EPOCH",
                }.get(protocol.timestamp.hypothesis)
                if source.timestamp_interpretation != expected:
                    blockers.append("historical_dataset_d20_timestamp_mismatch")

        # Exact integrated-simulator binding. These checks replace the five old
        # broad adapter holds; no flag can mark them complete without matching data.
        simulator = self.simulator
        if isinstance(simulator, ER01HistoricalSimulator):
            if tuple(self.datasets) != (simulator.bars, simulator.ticks):
                blockers.append("simulator_datasets_do_not_match_runner_inputs")
            if simulator.interval != package.interval:
                blockers.append("simulator_package_interval_mismatch")
            source_by_role = {item.role: item for item in simulator.source_digests}
            if len(source_by_role) != len(simulator.source_digests):
                blockers.append("simulator_duplicate_admitted_source_role")
            for artifact in package.artifacts:
                if source_by_role.get(artifact.role) != artifact.digest:
                    blockers.append(f"simulator_source_digest_mismatch:{artifact.role}")
            if set(source_by_role) != set(package.roles):
                blockers.append("simulator_source_roles_do_not_equal_package_roles")
            view_roles = {
                "annotations": {item.role for item in simulator.annotations.source_digests},
                "planning_inputs": {item.role for item in simulator.planning.source_digests},
                "execution_scenarios": {item.role for item in simulator.scenarios.source_digests},
                "financial_inputs": ({item.role for item in simulator.finance.source_digests}
                                     if simulator.finance is not None else set()),
                "calendar_inputs": ({item.role for item in simulator.calendar.source_digests}
                                    if simulator.calendar is not None else set()),
                "state_boundary": ({item.role for item in simulator.state_boundary.source_digests}
                                   if simulator.state_boundary is not None else set()),
            }
            expected_view_roles = {
                "annotations": {"annotations", "news"},
                "planning_inputs": {"contract", "cost"},
                "execution_scenarios": {"execution_scenarios"},
                "financial_inputs": {"contract", "cost"},
                "calendar_inputs": {"calendar"},
                "state_boundary": {"state_boundary"},
            }
            for view, expected_roles in expected_view_roles.items():
                if view_roles[view] != expected_roles:
                    blockers.append(f"simulator_view_source_roles_mismatch:{view}")
            expected_fingerprints = manifest.protocol.get("simulator_input_fingerprints")
            if expected_fingerprints != simulator.input_fingerprints:
                blockers.append("manifest_simulator_input_fingerprints_mismatch")
            if manifest.protocol.get("observer_factory_id") != simulator.observer_factory_id:
                blockers.append("manifest_observer_factory_identity_mismatch")
            if manifest.protocol.get("environment_fingerprint") != simulator.environment_fingerprint:
                blockers.append("manifest_environment_fingerprint_mismatch")
            scenario_ids = tuple(v.scenario_id for v in simulator.scenarios.value)
            if set(scenario_ids) != set(protocol.fills.scenarios):
                blockers.append("simulator_D20_execution_scenarios_mismatch")
            blockers.extend(simulator.acceptance_blockers())

        code_paths = {item.path for item in manifest.code}
        for path in sorted(_REQUIRED_SIMULATOR_CODE - code_paths):
            blockers.append(f"manifest_missing_integrated_code:{path}")

        return tuple(dict.fromkeys(blockers))

    def assert_can_run(self) -> None:
        blockers = self.blockers()
        if blockers:
            raise ER01PerformanceRunBlocked(blockers)

    def run_correctness(self) -> dict:
        """Route non-performance diagnostics through the same integrated simulator."""
        if not isinstance(self.simulator, ER01HistoricalSimulator):
            raise ER01PerformanceRunBlocked(("typed_integrated_historical_simulator_required",))
        return self.simulator.run_correctness()

    def run(self) -> ER01PerformanceResult:
        self.assert_can_run()
        simulation = self.simulator.execute(
            be_tolerance_cash=self.protocol.metrics.be_tolerance_cash)
        if not simulation.complete:
            raise ER01PerformanceRunBlocked(simulation.blockers or
                                            ("integrated_simulation_incomplete",))
        if self.protocol.sample.mode == "MINIMUM_CANDIDATES":
            minimum = self.protocol.sample.minimum_candidates
            short = [v.route_id for v in simulation.scenario_metrics
                     if v.funnel.candidates < minimum]
            if short:
                raise ER01PerformanceRunBlocked((
                    f"D20_minimum_candidates_not_met:{minimum}",))
        return ER01PerformanceResult(
            self.manifest.run_id, self.manifest.fingerprint,
            self.manifest.execution_fingerprint, self.protocol.fingerprint,
            self.package.fingerprint, self.admission.fingerprint,
            self.authorization.fingerprint, simulation)


__all__ = [
    "HISTORICAL_ADAPTER_BLOCKERS", "ER01PerformanceRunBlocked",
    "ER01PerformanceResult", "ER01OfflinePerformanceRunner",
]
