"""Reproducible, hash-addressed manifests for future Model 2 offline runs."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from trading.model2_stage3.contracts import identity, utc


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("Manifest mapping keys must be strings")
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class FileDigest:
    path: str
    bytes: int
    sha256: str
    role: str = "unspecified"

    def __post_init__(self):
        identity(self.path)
        identity(self.role)
        if not isinstance(self.bytes, int) or self.bytes < 0:
            raise ValueError("Invalid file byte count")
        digest = self.sha256.lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError("Invalid file SHA-256")
        object.__setattr__(self, "sha256", digest)

    @classmethod
    def from_path(cls, path: str | Path, *, label: str | None = None,
                  role: str = "unspecified") -> "FileDigest":
        file_path = Path(path)
        raw = file_path.read_bytes()
        return cls(label or file_path.as_posix(), len(raw), sha256(raw).hexdigest(), role)

    def as_dict(self) -> dict:
        return {"path": self.path, "bytes": self.bytes, "sha256": self.sha256,
                "role": self.role}


@dataclass(frozen=True)
class BacktestManifest:
    run_id: str
    created_at_utc: datetime
    route_ids: tuple[str, ...]
    specification: str
    policy: str
    authorization: str
    mode: str
    datasets: tuple[FileDigest, ...]
    code: tuple[FileDigest, ...]
    cost_model: Mapping[str, Any]
    protocol: Mapping[str, Any]
    seed: int = 0
    manifest_version: str = "model2-stage4-prep-v2"
    authorization_status: str = "NOT_AUTHORIZED"
    references: tuple[FileDigest, ...] = ()

    def __post_init__(self):
        for name in ("run_id", "specification", "policy", "authorization", "manifest_version"):
            identity(getattr(self, name))
        utc(self.created_at_utc)
        routes = tuple(self.route_ids)
        if not routes or any(route not in {"ER01", "ER02", "ER03"} for route in routes):
            raise ValueError("Manifest routes must be ER01/ER02/ER03")
        if len(set(routes)) != len(routes):
            raise ValueError("Duplicate route in manifest")
        object.__setattr__(self, "route_ids", routes)
        if self.mode not in {"PREP_ONLY", "AUTHORIZED_OFFLINE"}:
            raise ValueError("Unsupported manifest mode")
        if self.authorization_status not in {"NOT_AUTHORIZED", "GRANTED"}:
            raise ValueError("Unsupported authorization status")
        for name in ("datasets", "code"):
            values = tuple(getattr(self, name))
            if not values or any(not isinstance(item, FileDigest) for item in values):
                raise ValueError(f"Manifest {name} digests are required")
            if len({item.path for item in values}) != len(values):
                raise ValueError(f"Duplicate {name} path")
            object.__setattr__(
                self, name, tuple(sorted(values, key=lambda item: (item.role, item.path))))
        references = tuple(self.references)
        if any(not isinstance(item, FileDigest) for item in references):
            raise ValueError("Manifest references must be file digests")
        if len({item.path for item in references}) != len(references):
            raise ValueError("Duplicate references path")
        object.__setattr__(
            self, "references", tuple(sorted(references, key=lambda item: (item.role, item.path))))
        if not isinstance(self.cost_model, Mapping) or not isinstance(self.protocol, Mapping):
            raise ValueError("Cost model and protocol mappings are required")
        object.__setattr__(self, "cost_model", _freeze(self.cost_model))
        object.__setattr__(self, "protocol", _freeze(self.protocol))
        if not isinstance(self.seed, int):
            raise ValueError("Manifest seed must be an integer")
        _canonical(self.payload())

    def payload(self) -> dict:
        return {
            "manifest_version": self.manifest_version,
            "run_id": self.run_id,
            "created_at_utc": self.created_at_utc.isoformat(),
            "route_ids": list(self.route_ids),
            "specification": self.specification,
            "policy": self.policy,
            "authorization": self.authorization,
            "authorization_status": self.authorization_status,
            "mode": self.mode,
            "datasets": [item.as_dict() for item in self.datasets],
            "code": [item.as_dict() for item in self.code],
            "references": [item.as_dict() for item in self.references],
            "cost_model": _thaw(self.cost_model),
            "protocol": _thaw(self.protocol),
            "seed": self.seed,
        }

    def execution_payload(self) -> dict:
        """Fingerprint the exact run inputs without creating an authorization loop.

        A D21.c grant names this payload.  The final manifest may then include the
        grant file itself without changing the target that was reviewed.
        """
        row = self.payload()
        row["mode"] = "AUTHORIZED_OFFLINE"
        row["authorization"] = "D21C_PENDING"
        row["authorization_status"] = "NOT_AUTHORIZED"
        row["references"] = [item for item in row["references"]
                             if item["role"] != "d21c_authorization"]
        return row

    @property
    def execution_fingerprint(self) -> str:
        return sha256(_canonical(self.execution_payload())).hexdigest()

    @property
    def fingerprint(self) -> str:
        return sha256(_canonical(self.payload())).hexdigest()

    def as_dict(self) -> dict:
        row = self.payload()
        row["execution_fingerprint"] = self.execution_fingerprint
        row["fingerprint"] = self.fingerprint
        return row

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True, indent=2,
                          ensure_ascii=False, allow_nan=False) + "\n"
