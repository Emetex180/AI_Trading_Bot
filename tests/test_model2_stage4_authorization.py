"""Synthetic exact-run contract/hold tests. Never replay or compute performance."""
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
import json

import pytest

from backtesting.model2_stage4.authorization import (
    D21cAuthorization, DatasetAdmissionRecord, _REQUIRED_ADMISSION_ROLES,
)
from backtesting.model2_stage4.data import DataSourceManifest, HistoricalDataset, DataQualityReport
from backtesting.model2_stage4.data_package import DataPackage, DataPackageArtifact, DataPackageInterval
from backtesting.model2_stage4.manifest import BacktestManifest, FileDigest
from backtesting.model2_stage4.performance_runner import (
    ER01OfflinePerformanceRunner, ER01PerformanceRunBlocked, HISTORICAL_ADAPTER_BLOCKERS,
)
from test_model2_stage4_d20_protocol import _full_protocol
from test_model2_stage4_er01_replay import _annotation, _bars, _contract, _quotes, ER01MergedReplay

T = datetime(2026, 11, 19)


def digest(role, name=None):
    name = name or role
    return FileDigest(f"synthetic/{name}.json", 1, sha256(name.encode()).hexdigest(), role)


@pytest.fixture
def runner():
    """Hypothetically reviewed objects, not actual data or real grant records."""
    protocol = _full_protocol()
    protocol = replace(protocol, splits=replace(protocol.splits, frozen_at_utc=T - timedelta(days=1)))
    interval = DataPackageInterval(
        protocol.state_history.warm_up_from_utc,
        protocol.population.evaluation_from_utc,
        protocol.population.evaluation_to_utc,
        protocol.state_history.tail_to_utc)
    package = DataPackage(
        "synthetic-only", interval,
        tuple(DataPackageArtifact(role, digest(role), interval.warm_up_from_utc,
                                  interval.tail_to_utc, True) for role in _REQUIRED_ADMISSION_ROLES),
        "CONVERGED_BY_EVIDENCE", "synthetic-calendar", "synthetic fixture",
        "tests only", "synthetic-boundary-evidence")
    admission = DatasetAdmissionRecord(
        "synthetic-only", package.fingerprint, protocol.fingerprint,
        _REQUIRED_ADMISSION_ROLES, "synthetic-timestamp-review", "synthetic-gaps-review",
        T + timedelta(days=1), "synthetic-reviewer", "synthetic/dataset_admission.json",
        approved=True, data_quality_certified=True)
    references = tuple(item.digest for item in package.artifacts if item.role not in {"bars", "ticks"})
    references += tuple(digest(role) for role in
                        ("specification", "policy", "d20_protocol", "dataset_admission"))
    manifest = BacktestManifest(
        "synthetic-run-only", T, ("ER01",), "synthetic-spec", "synthetic-policy",
        "pending", "PREP_ONLY", (package.artifact("bars").digest, package.artifact("ticks").digest),
        (digest("code"),), {"source": "synthetic"},
        {"d20_protocol_fingerprint": protocol.fingerprint,
         "data_package_fingerprint": package.fingerprint,
         "dataset_admission_fingerprint": admission.fingerprint},
        seed=protocol.seed, references=references)
    authorization = D21cAuthorization(
        manifest.run_id, manifest.execution_fingerprint, protocol.fingerprint,
        package.fingerprint, admission.fingerprint, T + timedelta(days=2),
        "synthetic-grantor", "synthetic/d21c_authorization.json", granted=True)
    manifest = replace(manifest, mode="AUTHORIZED_OFFLINE", authorization_status="GRANTED",
                       authorization=authorization.reference,
                       references=(*manifest.references, digest("d21c_authorization")))
    replay = ER01MergedReplay(contract=_contract(), bars=_bars(), quotes=_quotes(), inputs=_annotation())
    datasets = []
    for role, rows in (("bars", replay.bars), ("ticks", replay.quotes)):
        source = DataSourceManifest(
            "synthetic-" + role, "XAUUSD", protocol.population.contract,
            "synthetic", "tests only, not real verified history",
            "M1" if role == "bars" else "TICK", "utc_iso",
            "bid" if role == "bars" else "bid_ask", "synthetic calendar",
            timestamp_interpretation="MT5_DOCUMENTED_UTC", timestamp_verification_status="VERIFIED",
            timestamp_authority="hypothetical authority fixture, not vendor evidence")
        quality = DataQualityReport(len(rows), interval.warm_up_from_utc, interval.tail_to_utc,
                                    (), (), (), (), (), (), ())
        datasets.append(HistoricalDataset(source, package.artifact(role).digest.sha256,
                                          bars=rows if role == "bars" else (),
                                          quotes=rows if role == "ticks" else (), quality=quality))
    return ER01OfflinePerformanceRunner(manifest=manifest, protocol=protocol,
                                       package=package, admission=admission, authorization=authorization,
                                       datasets=datasets, replay=replay)


def test_matching_hypothetical_grants_cannot_run_legacy_replay(runner, monkeypatch):
    assert runner.manifest.execution_fingerprint == runner.authorization.execution_fingerprint
    blockers = runner.blockers()
    assert "legacy_ER01MergedReplay_is_not_a_performance_runner" in blockers
    assert "typed_integrated_historical_simulator_required" in blockers
    def forbidden(*args, **kwargs):
        raise AssertionError("Legacy replay must never run from performance runner")
    monkeypatch.setattr(runner.legacy_replay, "run", forbidden)
    with pytest.raises(ER01PerformanceRunBlocked) as exc:
        runner.run()
    assert "legacy_ER01MergedReplay_is_not_a_performance_runner" in exc.value.blockers


@pytest.mark.parametrize("field,value,expected", [
    ("mode", "PREP_ONLY", "manifest_mode_not_AUTHORIZED_OFFLINE"),
    ("authorization_status", "NOT_AUTHORIZED", "manifest_authorization_not_GRANTED"),
    ("route_ids", ("ER01", "ER02"), "manifest_must_name_only_ER01"),
    ("run_id", "different-run", "d21c_run_id_mismatch"),
    ("seed", 99, "manifest_d20_seed_mismatch"),
])
def test_manifest_drift_is_explicit_before_replay(runner, field, value, expected):
    runner.manifest = replace(runner.manifest, **{field: value})
    assert expected in runner.blockers()
    if field not in {"mode", "authorization_status"}:
        assert "d21c_execution_fingerprint_mismatch" in runner.blockers()


@pytest.mark.parametrize("field,expected", [
    ("execution_fingerprint", "d21c_execution_fingerprint_mismatch"),
    ("protocol_fingerprint", "d21c_protocol_fingerprint_mismatch"),
    ("package_fingerprint", "d21c_package_fingerprint_mismatch"),
    ("admission_fingerprint", "d21c_admission_fingerprint_mismatch"),
])
def test_authority_cannot_name_different_inputs(runner, field, expected):
    runner.authorization = replace(runner.authorization, **{field: "0" * 64})
    assert expected in runner.blockers()


def test_revoked_or_unapproved_records_do_not_authorize(runner):
    runner.authorization = replace(runner.authorization, granted=False)
    runner.admission = replace(runner.admission, approved=False, data_quality_certified=False)
    assert "d21c_not_granted" in runner.blockers()
    assert "dataset_admission_incomplete" in runner.blockers()


@pytest.mark.parametrize("role", _REQUIRED_ADMISSION_ROLES)
def test_package_role_hashes_must_match_manifest(runner, role):
    item = runner.package.artifact(role)
    changed = replace(item, digest=replace(item.digest, sha256="0" * 64))
    runner.package = replace(runner.package, artifacts=tuple(
        changed if value.role == role else value for value in runner.package.artifacts))
    assert f"manifest_package_digest_mismatch:{role}" in runner.blockers()


@pytest.mark.parametrize("role", [role for role in _REQUIRED_ADMISSION_ROLES if role != "state_boundary"])
def test_full_state_coverage_is_required_even_when_batch8_minimum_passes(runner, role):
    item = runner.package.artifact(role)
    changed = replace(item, coverage_from_utc=runner.package.interval.evaluation_from_utc)
    runner.package = replace(runner.package, artifacts=tuple(
        changed if value.role == role else value for value in runner.package.artifacts))
    assert f"package_full_state_coverage_missing:{role}" in runner.blockers()


def test_synthetic_timestamp_verification_is_not_historical_admission(runner):
    dataset = runner.datasets[0]
    source = replace(dataset.manifest, timestamp_interpretation="SYNTHETIC_UTC",
                     timestamp_verification_status="SYNTHETIC_VERIFIED")
    runner.datasets = (replace(dataset, manifest=source), runner.datasets[1])
    assert "historical_dataset_not_real_timestamp_verified" in runner.blockers()
    assert "historical_dataset_d20_timestamp_mismatch" in runner.blockers()


def test_untyped_simulator_and_datasets_report_blockers_not_attribute_errors(runner):
    runner.legacy_replay = None
    runner.simulator = object()
    assert "typed_integrated_historical_simulator_required" in runner.blockers()
    runner.datasets = (object(),)
    assert "typed_historical_datasets_required" in runner.blockers()


def test_swapped_bar_and_tick_digest_cannot_pass_membership_check(runner):
    bars, ticks = runner.datasets
    runner.datasets = (replace(bars, source_sha256=ticks.source_sha256),
                       replace(ticks, source_sha256=bars.source_sha256))
    assert "bar_dataset_digest_role_mismatch" in runner.blockers()
    assert "tick_dataset_digest_role_mismatch" in runner.blockers()


def test_grant_and_admission_clocks_are_review_clocks_not_market_dates(runner):
    runner.admission = replace(runner.admission, reviewed_at_utc=datetime(2026, 1, 1))
    assert "admission_predates_protocol_freeze" in runner.blockers()
    runner.authorization = replace(runner.authorization, granted_at_utc=datetime(2025, 1, 1))
    assert "d21c_predates_dataset_admission" in runner.blockers()
    assert "d21c_predates_manifest_creation" in runner.blockers()


def test_manifest_nested_inputs_are_deeply_immutable_and_json_round_trips(runner):
    costs = {"source": "synthetic", "nested": {"values": ["1", "2"]}}
    protocol = {"scenarios": [{"name": "synthetic"}]}
    manifest = replace(runner.manifest, cost_model=costs, protocol=protocol)
    before = manifest.fingerprint
    costs["nested"]["values"].append("3")
    protocol["scenarios"][0]["name"] = "changed"
    assert manifest.fingerprint == before
    with pytest.raises(TypeError):
        manifest.cost_model["nested"]["values"] = ()
    with pytest.raises(TypeError):
        manifest.protocol["scenarios"][0]["name"] = "changed"
    assert json.loads(manifest.to_json())["cost_model"]["nested"]["values"] == ["1", "2"]
    payload = manifest.payload()
    payload["protocol"]["scenarios"][0]["name"] = "changed"
    assert manifest.fingerprint == before


def test_authorization_loop_excludes_only_grant_reference_and_approval_flags(runner):
    prep = replace(runner.manifest, mode="PREP_ONLY", authorization_status="NOT_AUTHORIZED",
                   authorization="pending", references=tuple(
                       item for item in runner.manifest.references if item.role != "d21c_authorization"))
    assert prep.execution_fingerprint == runner.manifest.execution_fingerprint
    assert prep.fingerprint != runner.manifest.fingerprint
    changed = replace(prep, references=(*prep.references, digest("annotations_extra")))
    assert changed.execution_fingerprint != prep.execution_fingerprint


def test_approval_records_require_strict_flags_all_roles_and_traceable_review(runner):
    with pytest.raises(ValueError):
        replace(runner.admission, admitted_roles=("bars",))
    with pytest.raises(ValueError):
        replace(runner.admission, data_quality_certified=False)
    with pytest.raises(ValueError):
        replace(runner.admission, reviewed_at_utc=None)
    with pytest.raises(ValueError):
        replace(runner.admission, approved=1)
    with pytest.raises(ValueError):
        replace(runner.authorization, granted_at_utc=None)
    with pytest.raises(ValueError):
        replace(runner.authorization, granted="true")
    with pytest.raises(ValueError):
        replace(runner.authorization, execution_fingerprint="not-a-hash")
