"""Read-only ER01 historical preparation checks, not a backtest runner.

Draft JSON envelopes may contain nulls. They are never coerced into approved
facts. Complete records are checked using the existing Batch 8 contracts;
this adapter does not change those contracts or grant D21.c authority.
"""
from __future__ import annotations

from dataclasses import fields
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from .data import parse_utc
from .data_package import (
    DataPackage, DataPackageArtifact, DataPackageInterval, baseline_warm_up_start,
)
from . import d20_protocol as d20
from .manifest import FileDigest
from .performance_runner import HISTORICAL_ADAPTER_BLOCKERS
from trading.model2_stage3.er01_policy import APPROVED_ER01_POLICY
from trading.model2_stage3.contracts import route_contract
from trading.model2_policy import execution_blockers

PREPARATION_VERSION = "er01-historical-preparation-v1"
PACKAGE_DIRECTORY = "research/model_2_reconstruction/stage4_er01_historical_preparation"
REQUIRED_ROLES = (
    "bars", "ticks", "annotations", "news", "contract", "cost",
    "timestamp_authority", "calendar", "state_boundary", "execution_scenarios",
)
SECTIONS = {
    "population": d20.D20Population, "splits": d20.D20Splits,
    "sample": d20.D20SampleRationale, "state_history": d20.D20StateHistory,
    "timestamp": d20.D20Timestamp, "gaps": d20.D20GapPolicy,
    "fills": d20.D20FillScenarios, "costs": d20.D20CostPolicy,
    "ambiguity": d20.D20AmbiguityPolicy, "news": d20.D20NewsPolicy,
    "annotations": d20.D20AnnotationPolicy, "metrics": d20.D20MetricsPolicy,
    "outliers": d20.D20OutlierPolicy, "authority": d20.D20Authority,
}


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def repository_path(root: Path, label: str) -> Path:
    """Only local research/history/code inputs; no secrets or production DB."""
    if not isinstance(label, str) or "\\" in label:
        raise ValueError("Use a repository-relative POSIX path")
    relative = Path(label)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Input path must remain inside the repository")
    permitted = (
        "research/model_2_reconstruction/", "data/history/",
        "backtesting/model2_stage4/", "trading/model2_stage3/",
        "tools/model2_", "tests/test_model2",
    )
    if not label.startswith(permitted) and label not in {
        "trading/model2_policy.py", "trading/model2.py", "trading/model2_sessions.py",
        "trading/time_utils.py", "trading/sessions.py", "trading/bars.py",
        "trading/asset_manager.py", "config.py", "requirements.txt",
        "backtesting/__init__.py", "trading/__init__.py",
    }:
        raise ValueError("Input is outside the offline preparation allowlist")
    result = (root / relative).resolve()
    if not result.is_relative_to(root.resolve()):
        raise ValueError("Input resolves outside the repository")
    return result


def read_json(root: Path, label: str) -> dict:
    value = json.loads(repository_path(root, label).read_text(encoding="utf-8-sig"),
                       object_pairs_hook=_unique_object,
                       parse_constant=lambda value: (_ for _ in ()).throw(
                           ValueError(f"Non-finite JSON number: {value}")))
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def digest_file(root: Path, label: str, role: str) -> FileDigest:
    """Stream large tick files without loading the tape into memory."""
    path = repository_path(root, label)
    digest = sha256()
    size = 0
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return FileDigest(label, size, digest.hexdigest(), role)


def _pending_paths(value: Any, prefix: str, *, optional_nulls: frozenset[str] = frozenset()) -> list[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return [] if prefix in optional_nulls else [prefix]
    if isinstance(value, dict):
        return [path for key, item in value.items()
                for path in _pending_paths(
                    item, f"{prefix}.{key}", optional_nulls=optional_nulls)]
    if isinstance(value, list):
        return [path for i, item in enumerate(value)
                for path in _pending_paths(
                    item, f"{prefix}[{i}]", optional_nulls=optional_nulls)]
    return []


def check_protocol(envelope: dict) -> tuple[d20.D20Protocol | None, list[str]]:
    blockers = []
    if envelope.get("status") != "DRAFT_NOT_FROZEN":
        blockers.append("d20:preparation_requires_draft_status")
    approval = envelope.get("freeze_review", {})
    if approval.get("approved") is not True or not approval.get("approval_reference"):
        blockers.append("d20:freeze_review_not_approved")
    if approval.get("prior_trial_ledger_complete") is not True:
        blockers.append("d20:prior_trial_ledger_unconfirmed")
    values = envelope.get("contract", {})
    if values.get("policy_id") != APPROVED_ER01_POLICY.policy_id:
        blockers.append("d20:policy_identity_mismatch")
    if values.get("policy_fingerprint") != APPROVED_ER01_POLICY.fingerprint:
        blockers.append("d20:policy_fingerprint_mismatch")
    for field in fields(d20.D20Protocol):
        if field.name not in values:
            blockers.append(f"d20:missing:{field.name}")
    # Run authority is deliberately separate from protocol completeness.
    content = {key: value for key, value in values.items() if key != "authority"}
    optional_nulls = frozenset({"contract.sample.minimum_candidates"}) \
        if values.get("sample", {}).get("mode") == "EXPLORATORY_ONLY" else frozenset()
    blockers.extend(
        f"d20:pending:{path}"
        for path in _pending_paths(content, "contract", optional_nulls=optional_nulls))
    if values.get("authority") != {
        "run_id": None, "d21c_reference": None, "granted": False,
    }:
        blockers.append("d20:run_authority_must_remain_absent")
    if any(reason.startswith(("d20:pending:", "d20:missing:")) for reason in blockers):
        return None, blockers
    try:
        converted = dict(values)
        for name, cls in SECTIONS.items():
            section = dict(values[name])
            for key, value in section.items():
                if key.endswith("_utc") and value is not None:
                    section[key] = parse_utc(value, "utc_iso")
            if name == "splits":
                section["trials"] = tuple(d20.D20TrialRecord(
                    **dict(trial, at_utc=parse_utc(trial["at_utc"], "utc_iso")))
                    for trial in section["trials"])
            converted[name] = cls(**section)
        protocol = d20.D20Protocol(**converted)
        blockers.extend(f"d20:{reason}" for reason in protocol.blockers)
        if protocol.timestamp.hypothesis == "OFFSET_ADJUSTED_PROVISIONAL":
            blockers.append("d20:timestamp_hypothesis_still_provisional")
        if (protocol.population.asset != "XAUUSD"
                or protocol.policy_fingerprint != APPROVED_ER01_POLICY.fingerprint):
            blockers.append("d20:restricted_profile_mismatch")
        return protocol, blockers
    except (KeyError, TypeError, ValueError) as exc:
        blockers.append(f"d20:invalid_contract:{exc}")
        return None, blockers


def inspect_preparation(root: Path, config_label: str) -> dict:
    """Hash and inspect files only. Never walks market events or computes P&L."""
    root = root.resolve()
    config = read_json(root, config_label)
    safe = {
        "mode": "PREP_ONLY", "routes": ["ER01"], "direction": "buy", "asset": "XAUUSD",
        "authorization_status": "NOT_AUTHORIZED", "acquire_data": False,
        "run_backtest": False, "compute_performance": False, "release_routes": False,
        "mt5_access": False, "production_access": False,
    }
    if config.get("version") != PREPARATION_VERSION:
        raise ValueError("Unsupported preparation configuration version")
    for key, expected in safe.items():
        actual = config.get(key)
        if actual != expected or type(actual) is not type(expected):
            raise ValueError(f"Preparation safety setting must remain {key}={expected!r}")
    if config.get("d21c_reference") is not None:
        raise ValueError("This preparation command cannot accept run authority")
    if config.get("policy_id") != APPROVED_ER01_POLICY.policy_id:
        raise ValueError("Configuration policy differs from approved ER01")

    protocol_label = config["d20_protocol"]
    manifest_label = config["dataset_manifest"]
    envelope = read_json(root, protocol_label)
    manifest = read_json(root, manifest_label)
    protocol, blockers = check_protocol(envelope)
    if manifest.get("status") != "DRAFT_INPUTS_PENDING":
        blockers.append("dataset:preparation_requires_draft_status")
    if manifest.get("performance_authorized") is not False:
        raise ValueError("Dataset draft must not authorize performance")
    if manifest.get("policy_id") != config["policy_id"]:
        blockers.append("dataset:policy_identity_mismatch")
    artifacts = manifest.get("required_artifacts", [])
    roles = [item["role"] for item in artifacts]
    if len(set(roles)) != len(roles):
        raise ValueError("Duplicate required artifact role")
    blockers.extend(f"dataset:missing_role:{role}" for role in REQUIRED_ROLES if role not in roles)
    pins = [digest_file(root, label, "preparation_input").as_dict()
            for label in (config_label, protocol_label, manifest_label)]
    verified = []
    observations = []
    for item in [*artifacts, *manifest.get("observation_only_artifacts", [])]:
        role = item["role"]
        path = item.get("path")
        if item in artifacts and (item.get("status") != "ADMITTED" or path is None):
            blockers.append(f"dataset:pending_artifact:{role}")
        if path is None:
            continue
        try:
            digest = digest_file(root, path, role)
            if digest.sha256 != item.get("sha256") or digest.bytes != item.get("bytes"):
                blockers.append(f"integrity:mismatch:{path}")
            pins.append(digest.as_dict())
            if item in artifacts:
                verified.append((item, digest))
            else:
                observations.append(dict(digest.as_dict(), use="OBSERVATION_ONLY_NOT_ADMITTED"))
        except (OSError, ValueError) as exc:
            blockers.append(f"integrity:unavailable:{path}:{exc}")

    interval_data = manifest.get("interval", {})
    pending_interval = _pending_paths(interval_data, "interval")
    interval_keys = {field.name for field in fields(DataPackageInterval)}
    pending_interval.extend(f"interval.{key}" for key in interval_keys - interval_data.keys())
    blockers.extend(f"dataset:pending:{path}" for path in pending_interval)
    package = None
    if not pending_interval and set(roles) >= set(REQUIRED_ROLES) and len(verified) == len(artifacts):
        try:
            interval = DataPackageInterval(**{
                key: parse_utc(value, "utc_iso") for key, value in interval_data.items()})
            if interval.warm_up_from_utc > baseline_warm_up_start(interval.evaluation_from_utc):
                blockers.append("dataset:warm_up_shorter_than_three_complete_months")
            package_artifacts = []
            for item, digest in verified:
                if item.get("status") != "ADMITTED":
                    blockers.append(f"dataset:artifact_not_admitted:{item['role']}")
                artifact = DataPackageArtifact(
                    item["role"], digest,
                    parse_utc(item["coverage_from_utc"], "utc_iso"),
                    parse_utc(item["coverage_to_utc"], "utc_iso"),
                    item["explains_gaps"])
                package_artifacts.append(artifact)
                # Exact persistent-state reconstruction is stricter than the
                # Batch 8 minimum (evaluation-only ticks/news/factual schedules).
                if item["role"] != "state_boundary" and not artifact.covers(
                        interval.warm_up_from_utc, interval.tail_to_utc):
                    blockers.append(f"dataset:full_state_coverage_missing:{item['role']}")
                for key in ("provenance", "license", "validation_reference"):
                    if not item.get(key):
                        blockers.append(f"dataset:missing_artifact_{key}:{item['role']}")
            package = DataPackage(
                manifest["package_id"], interval, tuple(package_artifacts),
                manifest["state_convergence"], manifest["calendar"],
                manifest["provenance"], manifest["license"], manifest["convergence_evidence"])
            blockers.extend(f"dataset:{reason}" for reason in package.blockers)
            if protocol is not None:
                population = protocol.population
                if (interval.evaluation_from_utc != population.evaluation_from_utc
                        or interval.evaluation_to_utc != population.evaluation_to_utc
                        or interval.warm_up_from_utc != protocol.state_history.warm_up_from_utc
                        or interval.tail_to_utc != protocol.state_history.tail_to_utc):
                    blockers.append("dataset:d20_interval_mismatch")
        except (KeyError, TypeError, ValueError) as exc:
            blockers.append(f"dataset:invalid_contract:{exc}")

    for label in config.get("references", []):
        pins.append(digest_file(root, label, "reference").as_dict())
    # Fingerprint the existing implementation, without invoking it.
    code_paths = set(config.get("code_dependencies", []))
    for folder in ("trading/model2_stage3", "backtesting/model2_stage4"):
        code_paths.update(path.relative_to(root).as_posix()
                          for path in (root / folder).glob("*.py"))
    for label in sorted(code_paths):
        pins.append(digest_file(root, label, "code").as_dict())
    route_states = {}
    for route in ("ER01", "ER02", "ER03"):
        contract = route_contract(route)
        route_states[route] = {"executable": contract.executable,
                               "blockers": list(contract.blockers)}
    blockers.extend(("run:D21.c_not_granted", "run:PREP_ONLY_no_performance_runner"))
    blockers.extend(HISTORICAL_ADAPTER_BLOCKERS)
    blockers.extend(f"production_hold:{reason}" for reason in execution_blockers())
    blockers.append("run:offline_route_release_requires_separate_review")
    report = {
        "version": PREPARATION_VERSION, "mode": "PREP_ONLY",
        "policy_id": APPROVED_ER01_POLICY.policy_id,
        "policy_fingerprint": APPROVED_ER01_POLICY.fingerprint,
        "d20_contract_constructed": protocol is not None,
        "d20_ready_for_freeze_review": protocol is not None and not any(
            reason.startswith("d20:") for reason in blockers),
        "data_package_constructed": package is not None,
        "offline_performance_adapter_ready": not HISTORICAL_ADAPTER_BLOCKERS,
        "offline_performance_adapter_blockers": list(HISTORICAL_ADAPTER_BLOCKERS),
        "historical_ready": False, "performance_authorized": False,
        "performance_computed": False, "data_acquired": False,
        "route_states": route_states, "blockers": sorted(set(blockers)),
        "observation_only_inventory": observations,
        "artifacts": sorted(pins, key=lambda item: (item["role"], item["path"])),
        "validation_scope": "JSON contracts and file hashes only; no market replay or data-quality certification",
    }
    report["preparation_fingerprint"] = sha256(_canonical(report)).hexdigest()
    return report
