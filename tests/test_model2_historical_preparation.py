"""ER01 preparation package/validator/CLI tests; all admitted fixtures are synthetic.

No market replay, acquisition, terminal, network or performance calculation.
The one repository-inventory check hashes existing files but does not certify them.
"""
from copy import deepcopy
from dataclasses import fields
from hashlib import sha256
import json
from pathlib import Path
import runpy
import shutil
import socket
import sys

import pytest

from backtesting.model2_stage4 import d20_protocol as d20
from backtesting.model2_stage4 import historical_preparation as prep
from trading.model2_stage3.contracts import route_contract
from trading.model2_stage3.er01_policy import APPROVED_ER01_POLICY
from trading.model2_policy import execution_blockers

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = prep.PACKAGE_DIRECTORY
CONFIG = f"{DIRECTORY}/offline_backtest_config.json"
PROTOCOL = f"{DIRECTORY}/d20_protocol_draft.json"
MANIFEST = f"{DIRECTORY}/dataset_manifest.json"
DOCS = ("historical_data_requirements.md", "d20_protocol_draft.md")


def _read(label):
    return prep.read_json(ROOT, label)


def _write(root, label, value):
    path = root / label
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


@pytest.fixture
def repository(tmp_path):
    """Independent tiny repository; fake CSV is never parsed as market history."""
    root = tmp_path / "fixture-repository"
    for label in (CONFIG, PROTOCOL, MANIFEST, *(f"{DIRECTORY}/{name}" for name in DOCS)):
        destination = root / label
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / label, destination)
    config = prep.read_json(root, CONFIG)
    config.update(references=[f"{DIRECTORY}/{name}" for name in DOCS], code_dependencies=[])
    _write(root, CONFIG, config)
    manifest = prep.read_json(root, MANIFEST)
    path = "data/history/synthetic-preparation/input.csv"
    raw = b"synthetic fixture, not historical facts\n"
    destination = root / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(raw)
    manifest["observation_only_artifacts"] = [{
        "role": "synthetic_observation", "path": path, "bytes": len(raw),
        "sha256": sha256(raw).hexdigest(), "status": "OBSERVATION_ONLY_NOT_ADMITTED",
    }]
    _write(root, MANIFEST, manifest)
    return root


def _synthetic_protocol():
    """Complete design fixture only; dates/facts are NOT the proposed real run."""
    envelope = deepcopy(_read(PROTOCOL))
    envelope["freeze_review"] = {
        "approved": True, "approval_reference": "synthetic-review-only",
        "prior_trial_ledger_complete": True,
    }
    contract = envelope["contract"]
    contract["population"].update(
        contract="SYNTHETIC-XAUUSD-CFD", feed="synthetic-fixture",
        evaluation_from_utc="2030-09-01T00:00:00Z",
        evaluation_to_utc="2030-09-05T00:00:00Z",
    )
    contract["splits"].update(
        development_from_utc="2030-06-01T00:00:00Z",
        development_to_utc="2030-07-01T00:00:00Z",
        validation_from_utc="2030-07-01T00:00:00Z",
        validation_to_utc="2030-08-01T00:00:00Z",
        untouched_test_from_utc="2030-09-01T00:00:00Z",
        untouched_test_to_utc="2030-09-05T00:00:00Z",
        frozen_at_utc="2029-12-01T00:00:00Z", declared_trial_count=0,
    )
    contract["sample"].update(mode="MINIMUM_CANDIDATES", minimum_candidates=100,
                               rationale="synthetic contract-validation fixture")
    contract["state_history"].update(warm_up_from_utc="2030-06-01T00:00:00Z",
                                     tail_to_utc="2030-09-06T00:00:00Z")
    contract["timestamp"].update(hypothesis="MT5_DOCUMENTED_UTC_RAW_EPOCH",
                                authority="synthetic timestamp-authority label, not verification")
    contract["gaps"]["closure_evidence"] = "synthetic gap evidence"
    contract["fills"]["execution_model"] = "synthetic supplied-fill scenarios"
    contract["costs"].update(commission_label="synthetic dated commission",
                              slippage_label="synthetic slippage scenario",
                              funding_label="synthetic funding",
                              valuation_method="synthetic linear cash contract")
    contract["news"].update(provider="synthetic-news", provider_version="fixture-v1",
                             stale_threshold_hours="2")
    contract["annotations"].update(creator="synthetic-annotator", annotation_version="fixture-v1")
    contract["metrics"]["be_tolerance_cash"] = "0.01"
    return envelope


def _complete_synthetic_package(root):
    manifest = prep.read_json(root, MANIFEST)
    manifest["interval"] = {
        "warm_up_from_utc": "2030-06-01T00:00:00Z",
        "evaluation_from_utc": "2030-09-01T00:00:00Z",
        "evaluation_to_utc": "2030-09-05T00:00:00Z",
        "tail_to_utc": "2030-09-06T00:00:00Z",
    }
    manifest.update(state_convergence="CONVERGED_BY_EVIDENCE", calendar="synthetic calendar",
                    provenance="synthetic fixture", license="synthetic testing only",
                    convergence_evidence="synthetic-prefix-evidence")
    observation = manifest["observation_only_artifacts"][0]
    for item in manifest["required_artifacts"]:
        item.update(status="ADMITTED", path=observation["path"], bytes=observation["bytes"],
                    sha256=observation["sha256"], coverage_from_utc="2030-06-01T00:00:00Z",
                    coverage_to_utc="2030-09-06T00:00:00Z", explains_gaps=True,
                    provenance="synthetic supplied record", license="synthetic tests only",
                    validation_reference="synthetic validation, no historical certification")
    _write(root, MANIFEST, manifest)
    _write(root, PROTOCOL, _synthetic_protocol())
    return manifest


@pytest.fixture
def cli(repository, monkeypatch):
    """Exercise unchanged CLI main with restorable child-process guard effects."""
    script = runpy.run_path(str(ROOT / "tools/model2_er01_prepare.py"))
    main = script["main"]
    monkeypatch.setitem(main.__globals__, "ROOT", repository)
    for key in ("PYTHON_DOTENV_DISABLED", "AUTO_TRADING", "MODEL_2_ENABLED", "AI_ENABLED",
                "TELEGRAM_ENABLED", "EMAIL_ENABLED", "ENGINE_AUTOSTART", "PYTHONDONTWRITEBYTECODE"):
        monkeypatch.setenv(key, "unchanged-parent-fixture")
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)
    monkeypatch.setitem(sys.modules, "MetaTrader5", sys.modules.get("MetaTrader5"))
    for target, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                         (socket, "create_connection")):
        monkeypatch.setattr(target, name, getattr(target, name))
    return main, repository


def test_concrete_json_matches_existing_dataclass_shapes_and_approved_policy():
    envelope = _read(PROTOCOL)
    contract = envelope["contract"]
    assert set(contract) == {field.name for field in fields(d20.D20Protocol)}
    for name, cls in prep.SECTIONS.items():
        assert set(contract[name]) == {field.name for field in fields(cls)}
    assert contract["policy_id"] == APPROVED_ER01_POLICY.policy_id
    assert contract["policy_fingerprint"] == APPROVED_ER01_POLICY.fingerprint
    assert _read(MANIFEST)["policy_fingerprint"] == APPROVED_ER01_POLICY.fingerprint
    assert envelope["freeze_review"] == {
        "approved": False, "approval_reference": None, "prior_trial_ledger_complete": False,
    }
    assert contract["authority"] == {"run_id": None, "d21c_reference": None, "granted": False}
    assert contract["splits"]["frozen_at_utc"] is None
    assert contract["splits"]["declared_trial_count"] is None
    assert contract["splits"]["trials"] == []


def test_draft_has_explicit_unknown_facts_and_no_invented_numeric_defaults():
    contract = _read(PROTOCOL)["contract"]
    for section, names in {
        "population": ("contract", "feed", "evaluation_from_utc", "evaluation_to_utc"),
        "sample": ("mode", "minimum_candidates"),
        "timestamp": ("hypothesis", "authority"),
        "news": ("provider", "provider_version", "stale_threshold_hours"),
        "metrics": ("be_tolerance_cash",),
        "annotations": ("creator", "annotation_version"),
    }.items():
        assert all(contract[section][name] is None for name in names)
    assert contract["costs"]["zero_cost_used"] is False
    assert contract["annotations"]["outcome_blind"] is True
    assert contract["annotations"]["known_at_required"] is True
    assert all(value is None for value in _read(MANIFEST)["interval"].values())


def test_manifest_has_all_ten_pending_roles_without_certification():
    manifest = _read(MANIFEST)
    items = manifest["required_artifacts"]
    assert {item["role"] for item in items} == set(prep.REQUIRED_ROLES)
    assert len(items) == len(prep.REQUIRED_ROLES)
    assert manifest["status"] == "DRAFT_INPUTS_PENDING"
    assert manifest["performance_authorized"] is False
    assert manifest["admission_review"]["approved"] is False
    assert manifest["admission_review"]["data_quality_certified"] is False
    for item in items:
        assert item["status"] == "PENDING_NOT_ADMITTED"
        for key in ("path", "bytes", "sha256", "coverage_from_utc", "coverage_to_utc",
                    "provenance", "license", "validation_reference"):
            assert item[key] is None
        assert item["explains_gaps"] is False


def test_documents_cover_scope_state_history_facts_and_contamination():
    text = (ROOT / DIRECTORY / DOCS[0]).read_text(encoding="utf-8")
    assert all(f"`{role}`" in text for role in prep.REQUIRED_ROLES)
    for phrase in ("three complete calendar month", "convergence", "F1", "F2", "F3",
                   "outcome-blind", "observation-only", "untouched", "D21.c", "PREP_ONLY"):
        assert phrase.lower() in text.lower()
    draft = (ROOT / DIRECTORY / DOCS[1]).read_text(encoding="utf-8")
    for phrase in ("DRAFT_NOT_FROZEN", "not a complete", "retrodate", "EXPLORATORY_ONLY",
                   "RETAIN_FEASIBLE_PATHS", "REPORT_ONLY_NEVER_DELETE", "OPEN/CENSORED/AMBIGUOUS"):
        assert phrase in draft


def test_prior_observation_inventory_is_not_a_fabricated_trial_ledger():
    envelope = _read(PROTOCOL)
    assert len(envelope["prior_observation_inventory"]) == 4
    for record in envelope["prior_observation_inventory"]:
        assert record["at_utc"] is None and record["artifact_fingerprint"] is None
        assert "NOT_AN_UNTOUCHED_TEST" in record["status"]
        assert prep.repository_path(ROOT, record["reference"]).is_file()
    assert set(record["reference"] for record in envelope["prior_observation_inventory"]) <= set(
        _read(CONFIG)["references"])


def test_existing_observation_inventory_hashes_without_admitting_or_replaying(monkeypatch):
    from backtesting.model2_stage4 import data, er01_replay, replay

    def forbidden(*args, **kwargs):
        raise AssertionError("Preparation must not ingest or replay market data")

    for module, name in ((data, "load_bar_csv"), (data, "load_quote_csv"),
                         (er01_replay, "run_er01_merged_replay"), (replay, "run_historical_replay")):
        monkeypatch.setattr(module, name, forbidden)
    report = prep.inspect_preparation(ROOT, CONFIG)
    assert not any(reason.startswith("integrity:") for reason in report["blockers"])
    assert len(report["observation_only_inventory"]) == 3
    assert all(item["use"] == "OBSERVATION_ONLY_NOT_ADMITTED"
               for item in report["observation_only_inventory"])
    assert report["historical_ready"] is False
    assert report["data_package_constructed"] is False
    assert report["performance_authorized"] is False
    assert report["performance_computed"] is False
    assert report["data_acquired"] is False
    assert all(not state["executable"] for state in report["route_states"].values())
    pins = {item["path"] for item in report["artifacts"]}
    assert set(_read(CONFIG)["references"] + _read(CONFIG)["code_dependencies"]) <= pins
    assert {CONFIG, PROTOCOL, MANIFEST} <= pins
    assert all(item["coverage_from_utc"] is None and item["coverage_to_utc"] is None
               for item in _read(MANIFEST)["observation_only_artifacts"])


def test_pending_draft_reports_all_roles_and_freeze_authority_blockers(repository):
    report = prep.inspect_preparation(repository, CONFIG)
    blockers = report["blockers"]
    assert all(f"dataset:pending_artifact:{role}" in blockers for role in prep.REQUIRED_ROLES)
    assert "d20:freeze_review_not_approved" in blockers
    assert "d20:prior_trial_ledger_unconfirmed" in blockers
    assert "d20:pending:contract.timestamp.hypothesis" in blockers
    assert "run:D21.c_not_granted" in blockers
    assert "run:PREP_ONLY_no_performance_runner" in blockers
    assert report["d20_ready_for_freeze_review"] is False
    assert report["d20_contract_constructed"] is False
    assert blockers == sorted(set(blockers))


@pytest.mark.parametrize("key,value", [
    ("mode", "AUTHORIZED_OFFLINE"), ("routes", ["ER01", "ER02"]),
    ("routes", ["ER03"]), ("direction", "sell"), ("asset", "EURUSD"),
    ("authorization_status", "AUTHORIZED"), ("acquire_data", True),
    ("run_backtest", True), ("compute_performance", True), ("release_routes", True),
    ("mt5_access", True), ("production_access", True), ("run_backtest", 0),
    ("compute_performance", "false"), ("d21c_reference", "not-accepted"),
    ("version", "unknown-version"), ("policy_id", "different-policy"),
])
def test_unsafe_configuration_is_refused(repository, key, value):
    config = prep.read_json(repository, CONFIG)
    config[key] = value
    _write(repository, CONFIG, config)
    with pytest.raises(ValueError):
        prep.inspect_preparation(repository, CONFIG)


@pytest.mark.parametrize("path", [
    "../config.py", "research/model_2_reconstruction/../../.env", ".env", "data/trading.db",
    "https://example.invalid/history.json", "C:/Windows/config.json", "/tmp/data.json",
    "research\\model_2_reconstruction\\config.json", "production/settings.json",
])
def test_paths_refuse_traversal_secrets_database_remote_and_production(repository, path):
    with pytest.raises(ValueError):
        prep.repository_path(repository, path)


@pytest.mark.parametrize("raw", [
    '{"run_backtest":false,"run_backtest":true}', '{"x":NaN}', '{"x":Infinity}',
    '{"x":-Infinity}', '[]', 'null', '"object required"', '{incomplete',
])
def test_malformed_duplicate_and_nonfinite_json_is_refused(repository, raw):
    (repository / CONFIG).write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError):
        prep.read_json(repository, CONFIG)


def test_observation_digest_mismatch_is_blocker_not_admission(repository):
    manifest = prep.read_json(repository, MANIFEST)
    manifest["observation_only_artifacts"][0]["sha256"] = "0" * 64
    _write(repository, MANIFEST, manifest)
    report = prep.inspect_preparation(repository, CONFIG)
    assert any(reason.startswith("integrity:mismatch:") for reason in report["blockers"])
    assert report["historical_ready"] is False
    assert report["data_package_constructed"] is False


def test_missing_observation_is_visible_blocker(repository):
    manifest = prep.read_json(repository, MANIFEST)
    manifest["observation_only_artifacts"][0]["path"] = "data/history/nonexistent/file.csv"
    _write(repository, MANIFEST, manifest)
    report = prep.inspect_preparation(repository, CONFIG)
    assert any(reason.startswith("integrity:unavailable:") for reason in report["blockers"])
    assert report["observation_only_inventory"] == []


def test_missing_role_duplicate_role_and_performance_promotion_are_not_silent(repository):
    original = prep.read_json(repository, MANIFEST)
    manifest = deepcopy(original)
    manifest["required_artifacts"].pop()
    _write(repository, MANIFEST, manifest)
    assert "dataset:missing_role:execution_scenarios" in prep.inspect_preparation(
        repository, CONFIG)["blockers"]
    manifest = deepcopy(original)
    manifest["required_artifacts"].append(deepcopy(manifest["required_artifacts"][0]))
    _write(repository, MANIFEST, manifest)
    with pytest.raises(ValueError, match="Duplicate required artifact role"):
        prep.inspect_preparation(repository, CONFIG)
    original["performance_authorized"] = True
    _write(repository, MANIFEST, original)
    with pytest.raises(ValueError, match="must not authorize performance"):
        prep.inspect_preparation(repository, CONFIG)


def test_fingerprint_is_repeatable_and_tracks_config_document_code_and_observation(repository):
    original = prep.inspect_preparation(repository, CONFIG)
    assert prep.inspect_preparation(repository, CONFIG) == original
    path = repository / DIRECTORY / DOCS[0]
    path.write_text(path.read_text(encoding="utf-8") + "\nSynthetic review note.\n", encoding="utf-8")
    changed = prep.inspect_preparation(repository, CONFIG)
    assert changed["preparation_fingerprint"] != original["preparation_fingerprint"]
    config = prep.read_json(repository, CONFIG)
    config["notes"].append("synthetic configuration note")
    _write(repository, CONFIG, config)
    changed_config = prep.inspect_preparation(repository, CONFIG)
    assert changed_config["preparation_fingerprint"] != changed["preparation_fingerprint"]
    code = repository / "backtesting/model2_stage4/synthetic_test_only.py"
    code.parent.mkdir(parents=True, exist_ok=True)
    code.write_text("# synthetic pinned code; never imported\n", encoding="utf-8")
    changed_code = prep.inspect_preparation(repository, CONFIG)
    assert changed_code["preparation_fingerprint"] != changed_config["preparation_fingerprint"]
    observation = prep.read_json(repository, MANIFEST)["observation_only_artifacts"][0]
    (repository / observation["path"]).write_bytes(b"changed synthetic fixture\n")
    changed_observation = prep.inspect_preparation(repository, CONFIG)
    assert changed_observation["preparation_fingerprint"] != changed_code["preparation_fingerprint"]
    assert any(reason.startswith("integrity:mismatch:") for reason in changed_observation["blockers"])


def test_complete_synthetic_contract_constructs_but_never_authorizes_history(repository):
    _complete_synthetic_package(repository)
    report = prep.inspect_preparation(repository, CONFIG)
    assert report["d20_contract_constructed"] is True
    assert report["d20_ready_for_freeze_review"] is True
    assert report["data_package_constructed"] is True
    assert not any(reason.startswith(("d20:", "dataset:", "integrity:")) for reason in report["blockers"])
    assert report["historical_ready"] is False
    assert report["performance_authorized"] is False
    assert report["performance_computed"] is False
    assert "run:offline_route_release_requires_separate_review" in report["blockers"]
    # Constructible hash/coverage envelopes are deliberately not quality certification.
    assert "no market replay or data-quality certification" in report["validation_scope"]


@pytest.mark.parametrize("role", [role for role in prep.REQUIRED_ROLES if role != "state_boundary"])
def test_full_persistent_state_coverage_required_beyond_batch8_minimum(repository, role):
    manifest = _complete_synthetic_package(repository)
    item = next(item for item in manifest["required_artifacts"] if item["role"] == role)
    item["coverage_from_utc"] = "2030-09-01T00:00:00Z"
    _write(repository, MANIFEST, manifest)
    report = prep.inspect_preparation(repository, CONFIG)
    assert f"dataset:full_state_coverage_missing:{role}" in report["blockers"]
    assert report["historical_ready"] is False


def test_short_warmup_and_protocol_interval_mismatch_are_blocked(repository):
    manifest = _complete_synthetic_package(repository)
    manifest["interval"]["warm_up_from_utc"] = "2030-08-01T00:00:00Z"
    _write(repository, MANIFEST, manifest)
    blockers = prep.inspect_preparation(repository, CONFIG)["blockers"]
    assert "dataset:warm_up_shorter_than_three_complete_months" in blockers
    assert "dataset:d20_interval_mismatch" in blockers


@pytest.mark.parametrize("key", ["provenance", "license", "validation_reference"])
def test_missing_admission_reference_does_not_turn_into_valid_facts(repository, key):
    manifest = _complete_synthetic_package(repository)
    manifest["required_artifacts"][0][key] = None
    _write(repository, MANIFEST, manifest)
    assert f"dataset:missing_artifact_{key}:bars" in prep.inspect_preparation(repository, CONFIG)["blockers"]


@pytest.mark.parametrize("section,key,value,expected", [
    ("timestamp", "hypothesis", "OFFSET_ADJUSTED_PROVISIONAL", "d20:timestamp_hypothesis_still_provisional"),
    ("population", "route_id", "ER02", "d20:population_route_must_be_ER01"),
    ("population", "direction", "sell", "d20:population_direction_must_be_long_only"),
    ("annotations", "outcome_blind", False, "d20:annotations_not_outcome_blind"),
    ("costs", "zero_cost_used", True, "d20:zero_cost_policy_not_allowed"),
    ("outliers", "extreme_spread", "DELETE", "d20:extreme_spread_not_report_only"),
    ("splits", "declared_trial_count", 1, "d20:trial_ledger_incomplete"),
])
def test_synthetic_protocol_contradictions_are_preserved_as_blockers(section, key, value, expected):
    envelope = _synthetic_protocol()
    envelope["contract"][section][key] = value
    _, blockers = prep.check_protocol(envelope)
    assert expected in blockers


def test_exploratory_optional_null_is_not_a_fabricated_minimum_or_authority():
    envelope = _synthetic_protocol()
    envelope["contract"]["sample"].update(mode="EXPLORATORY_ONLY", minimum_candidates=None)
    protocol, blockers = prep.check_protocol(envelope)
    assert protocol is not None and blockers == []
    assert protocol.sample.minimum_candidates is None
    assert protocol.authority.granted is False


def test_retrospective_freeze_uses_actual_review_clock_not_market_start():
    envelope = _synthetic_protocol()
    envelope["contract"]["splits"]["frozen_at_utc"] = "2031-01-01T00:00:00Z"
    protocol, blockers = prep.check_protocol(envelope)
    assert protocol is not None and blockers == []
    assert protocol.splits.frozen_at_utc.year == 2031
    assert protocol.authority.granted is False


def test_post_freeze_trial_blocks_without_backdating_or_dropping_it():
    envelope = _synthetic_protocol()
    envelope["contract"]["splits"].update(trials=[{
        "trial_id": "synthetic-post-freeze-trial", "at_utc": "2031-01-01T00:00:00Z",
        "purpose": "synthetic contradiction", "artifact_fingerprint": "a" * 64,
    }], declared_trial_count=1)
    protocol, blockers = prep.check_protocol(envelope)
    assert protocol is not None
    assert "d20:trial_record_after_protocol_freeze" in blockers
    assert len(protocol.splits.trials) == 1


def test_protocol_missing_field_policy_identity_and_authority_are_blockers():
    envelope = _synthetic_protocol()
    envelope["contract"].pop("metrics")
    assert "d20:missing:metrics" in prep.check_protocol(envelope)[1]
    envelope = _synthetic_protocol()
    envelope["contract"]["policy_fingerprint"] = "0" * 64
    assert "d20:policy_fingerprint_mismatch" in prep.check_protocol(envelope)[1]
    envelope["contract"]["policy_id"] = "ER02"
    assert "d20:policy_identity_mismatch" in prep.check_protocol(envelope)[1]
    envelope = _synthetic_protocol()
    envelope["contract"]["authority"] = {"run_id": "fake", "d21c_reference": "fake", "granted": True}
    blockers = prep.check_protocol(envelope)[1]
    assert "d20:run_authority_must_remain_absent" in blockers
    assert "d20:d20_must_not_grant_run_authority" in blockers


def test_synthetic_trial_record_utc_conversion_and_count_are_checked():
    envelope = _synthetic_protocol()
    envelope["contract"]["splits"].update(trials=[{
        "trial_id": "synthetic-trial", "at_utc": "2029-11-01T00:00:00Z",
        "purpose": "synthetic test of ledger conversion", "artifact_fingerprint": "a" * 64,
    }], declared_trial_count=1)
    protocol, blockers = prep.check_protocol(envelope)
    assert blockers == []
    assert protocol.splits.trials[0].at_utc.tzinfo is None
    assert protocol.splits.declared_trial_count == 1


def test_cli_returns_inspection_not_readiness_and_blocks_network_and_mt5(cli, capsys):
    main, _ = cli
    assert main([]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "PREP_ONLY" and report["historical_ready"] is False
    for callback in (socket.create_connection, socket.socket.connect,
                     socket.socket.connect_ex, sys.modules["MetaTrader5"].initialize,
                     sys.modules["MetaTrader5"].order_send):
        with pytest.raises(AssertionError, match="forbidden"):
            callback()


def test_cli_snapshot_is_exclusive_local_json_and_does_not_change_inputs(cli, capsys):
    main, root = cli
    before = {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    label = f"{DIRECTORY}/synthetic_snapshot.json"
    assert main(["--write-snapshot", label]) == 0
    summary = json.loads(capsys.readouterr().out)
    snapshot = prep.read_json(root, label)
    assert summary["preparation_fingerprint"] == snapshot["preparation_fingerprint"]
    assert snapshot["historical_ready"] is False and snapshot["performance_computed"] is False
    initial = (root / label).read_bytes()
    assert main(["--write-snapshot", label]) == 2
    assert "Preparation refused" in capsys.readouterr().err
    assert (root / label).read_bytes() == initial
    assert all((root / path).read_bytes() == raw for path, raw in before.items())
    assert {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()} == set(before) | {label}


@pytest.mark.parametrize("path", [
    "data/history/snapshot.json", f"{DIRECTORY}/nested/snapshot.json",
    f"{DIRECTORY}/snapshot.txt", "../snapshot.json",
])
def test_cli_rejects_nonlocal_nested_nonjson_snapshot(cli, capsys, path):
    main, _ = cli
    assert main(["--write-snapshot", path]) == 2
    assert "Preparation refused" in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--execute", "--acquire", "--authorize", "--mt5", "--run-backtest"])
def test_cli_has_no_execution_authority_or_acquisition_option(cli, flag):
    main, _ = cli
    with pytest.raises(SystemExit) as exc:
        main([flag])
    assert exc.value.code == 2


def test_cli_unsafe_config_returns_two_without_snapshot(cli, capsys):
    main, root = cli
    config = prep.read_json(root, CONFIG)
    config["run_backtest"] = True
    _write(root, CONFIG, config)
    label = f"{DIRECTORY}/must_not_exist.json"
    assert main(["--write-snapshot", label]) == 2
    assert not (root / label).exists()
    assert "Preparation safety setting" in capsys.readouterr().err


def test_existing_policy_and_all_route_holds_remain_unchanged(repository):
    policy = APPROVED_ER01_POLICY.as_dict()
    routes = {route: route_contract(route) for route in ("ER01", "ER02", "ER03")}
    holds = execution_blockers()
    prep.inspect_preparation(repository, CONFIG)
    assert APPROVED_ER01_POLICY.as_dict() == policy
    assert execution_blockers() == holds
    assert all(route_contract(route) == contract and not contract.executable
               for route, contract in routes.items())


def test_concrete_manifest_population_matches_protocol_and_offline_scope():
    config = _read(CONFIG)
    manifest = _read(MANIFEST)
    population = _read(PROTOCOL)["contract"]["population"]
    assert config["routes"] == [manifest["population"]["route_id"]] == [population["route_id"]]
    for key in ("direction", "asset"):
        assert config[key] == manifest["population"][key] == population[key]
    for key in ("contract", "feed"):
        assert manifest["population"][key] is None and population[key] is None
    assert manifest["population"]["account_currency"] is None
    assert manifest["requirements_reference"] in config["references"]
    assert all(manifest[key] is None for key in (
        "state_convergence", "calendar", "provenance", "license", "convergence_evidence"))
    assert manifest["admission_review"]["reference"] is None


@pytest.mark.parametrize("value", [
    "2030-09-01T00:00:00", "2030-09-01T03:00:00+03:00", "2030-09-01", "not-a-time",
])
def test_protocol_invalid_or_nonutc_timestamp_is_blocker_not_inferred(value):
    envelope = _synthetic_protocol()
    envelope["contract"]["population"]["evaluation_from_utc"] = value
    protocol, blockers = prep.check_protocol(envelope)
    assert protocol is None
    assert any(reason.startswith("d20:invalid_contract:") for reason in blockers)


@pytest.mark.parametrize("value", [
    "2030-09-01T00:00:00", "2030-09-01T03:00:00+03:00", "2030-09-01", "not-a-time",
])
def test_dataset_invalid_or_nonutc_timestamp_is_blocker_not_inferred(repository, value):
    manifest = _complete_synthetic_package(repository)
    manifest["interval"]["evaluation_from_utc"] = value
    _write(repository, MANIFEST, manifest)
    report = prep.inspect_preparation(repository, CONFIG)
    assert report["data_package_constructed"] is False
    assert any(reason.startswith("dataset:invalid_contract:") for reason in report["blockers"])
    assert report["historical_ready"] is False and report["performance_computed"] is False


def test_explicit_zero_offset_is_accepted_without_changing_utc_meaning(repository):
    manifest = _complete_synthetic_package(repository)
    envelope = prep.read_json(repository, PROTOCOL)
    for key, value in manifest["interval"].items():
        manifest["interval"][key] = value.replace("Z", "+00:00")
    for section in envelope["contract"].values():
        if isinstance(section, dict):
            for key, value in section.items():
                if key.endswith("_utc") and isinstance(value, str):
                    section[key] = value.replace("Z", "+00:00")
    _write(repository, MANIFEST, manifest)
    _write(repository, PROTOCOL, envelope)
    report = prep.inspect_preparation(repository, CONFIG)
    assert report["data_package_constructed"] is True and report["d20_contract_constructed"] is True
    assert not any(reason.startswith(("d20:", "dataset:", "integrity:")) for reason in report["blockers"])
    assert report["historical_ready"] is False and report["performance_authorized"] is False


@pytest.mark.parametrize("failure", ["hash", "bytes", "missing"])
def test_required_artifact_integrity_failure_never_implies_admission(repository, failure):
    manifest = _complete_synthetic_package(repository)
    item = manifest["required_artifacts"][0]
    if failure == "hash":
        item["sha256"] = "0" * 64
    elif failure == "bytes":
        item["bytes"] += 1
    else:
        item["path"] = "data/history/synthetic-preparation/missing.csv"
    _write(repository, MANIFEST, manifest)
    report = prep.inspect_preparation(repository, CONFIG)
    expected = "integrity:unavailable:" if failure == "missing" else "integrity:mismatch:"
    assert any(reason.startswith(expected) for reason in report["blockers"])
    assert report["historical_ready"] is False and report["performance_authorized"] is False
    assert report["performance_computed"] is False and report["data_acquired"] is False


@pytest.mark.parametrize("coverage", [None, "2030-09-07T00:00:00Z"])
def test_required_artifact_missing_or_reversed_coverage_is_not_certified(repository, coverage):
    manifest = _complete_synthetic_package(repository)
    manifest["required_artifacts"][0]["coverage_from_utc"] = coverage
    _write(repository, MANIFEST, manifest)
    report = prep.inspect_preparation(repository, CONFIG)
    assert report["data_package_constructed"] is False
    assert any(reason.startswith("dataset:invalid_contract:") for reason in report["blockers"])
    assert report["historical_ready"] is False


@pytest.mark.parametrize("label,status,expected", [
    (PROTOCOL, "FROZEN", "d20:preparation_requires_draft_status"),
    (MANIFEST, "VALIDATED", "dataset:preparation_requires_draft_status"),
])
def test_editing_draft_status_does_not_promote_preparation_to_readiness(repository, label, status, expected):
    value = prep.read_json(repository, label)
    value["status"] = status
    _write(repository, label, value)
    report = prep.inspect_preparation(repository, CONFIG)
    assert expected in report["blockers"]
    assert report["historical_ready"] is False and report["performance_authorized"] is False


def test_documented_freeze_compatibility_changes_keep_real_draft_unapproved():
    draft = (ROOT / DIRECTORY / DOCS[1]).read_text(encoding="utf-8")
    for phrase in ("retrospective", "prior trials", "EXPLORATORY_ONLY", "null minimum",
                   "no timestamp is backdated", "fake minimum inserted"):
        assert phrase in draft
    contract = _read(PROTOCOL)["contract"]
    assert contract["splits"]["frozen_at_utc"] is None
    assert contract["sample"]["mode"] is None and contract["sample"]["minimum_candidates"] is None


@pytest.mark.parametrize("failure", ["malformed", "missing"])
def test_cli_unreadable_input_returns_two_without_writing_snapshot(cli, capsys, failure):
    main, root = cli
    if failure == "malformed":
        (root / PROTOCOL).write_text("{incomplete", encoding="utf-8")
    else:
        (root / PROTOCOL).unlink()
    label = f"{DIRECTORY}/must_not_exist.json"
    assert main(["--write-snapshot", label]) == 2
    assert not (root / label).exists()
    assert "Preparation refused" in capsys.readouterr().err
