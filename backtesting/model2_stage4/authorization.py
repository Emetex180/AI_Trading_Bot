"""Typed ER01 dataset-admission and D21.c authorization records.

These records describe external review decisions.  Constructing them does not
approve data or authorize a run; the authorized runner verifies an explicit
``approved``/``granted`` record against exact immutable fingerprints.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from trading.model2_stage3.contracts import identity, utc


_REQUIRED_ADMISSION_ROLES = (
    "bars", "ticks", "annotations", "news", "contract", "cost",
    "timestamp_authority", "calendar", "state_boundary", "execution_scenarios",
)


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _fingerprint(value: str, name: str) -> str:
    identity(value)
    result = value.lower()
    if len(result) != 64 or any(ch not in "0123456789abcdef" for ch in result):
        raise ValueError(f"Invalid {name} fingerprint")
    return result


@dataclass(frozen=True)
class DatasetAdmissionRecord:
    admission_id: str
    package_fingerprint: str
    protocol_fingerprint: str
    admitted_roles: tuple[str, ...]
    timestamp_validation_reference: str
    gap_disposition_reference: str
    reviewed_at_utc: datetime | None
    reviewed_by: str | None
    reference: str
    approved: bool = False
    data_quality_certified: bool = False

    def __post_init__(self):
        identity(self.admission_id)
        object.__setattr__(self, "package_fingerprint",
                           _fingerprint(self.package_fingerprint, "package"))
        object.__setattr__(self, "protocol_fingerprint",
                           _fingerprint(self.protocol_fingerprint, "protocol"))
        for value in (self.timestamp_validation_reference,
                      self.gap_disposition_reference, self.reference):
            identity(value)
        roles = tuple(self.admitted_roles)
        if len(set(roles)) != len(roles):
            raise ValueError("Duplicate admitted dataset role")
        if any(role not in _REQUIRED_ADMISSION_ROLES for role in roles):
            raise ValueError("Unknown admitted dataset role")
        object.__setattr__(self, "admitted_roles", roles)
        for name in ("approved", "data_quality_certified"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be boolean")
        if self.reviewed_at_utc is not None:
            utc(self.reviewed_at_utc)
        if self.reviewed_by is not None:
            identity(self.reviewed_by)
        if self.approved:
            if not self.data_quality_certified:
                raise ValueError("Approved admission requires data-quality certification")
            if self.reviewed_at_utc is None or self.reviewed_by is None:
                raise ValueError("Approved admission requires reviewer and review time")
            if set(roles) != set(_REQUIRED_ADMISSION_ROLES):
                raise ValueError("Approved admission requires every ER01 dataset role")

    @property
    def complete(self) -> bool:
        return (self.approved and self.data_quality_certified
                and set(self.admitted_roles) == set(_REQUIRED_ADMISSION_ROLES))

    def as_dict(self) -> dict:
        return {
            "admission_id": self.admission_id,
            "package_fingerprint": self.package_fingerprint,
            "protocol_fingerprint": self.protocol_fingerprint,
            "admitted_roles": list(self.admitted_roles),
            "timestamp_validation_reference": self.timestamp_validation_reference,
            "gap_disposition_reference": self.gap_disposition_reference,
            "reviewed_at_utc": (None if self.reviewed_at_utc is None
                                else self.reviewed_at_utc.isoformat()),
            "reviewed_by": self.reviewed_by,
            "reference": self.reference,
            "approved": self.approved,
            "data_quality_certified": self.data_quality_certified,
            "complete": self.complete,
        }

    @property
    def fingerprint(self) -> str:
        return sha256(_canonical(self.as_dict())).hexdigest()


@dataclass(frozen=True)
class D21cAuthorization:
    run_id: str
    execution_fingerprint: str
    protocol_fingerprint: str
    package_fingerprint: str
    admission_fingerprint: str
    granted_at_utc: datetime | None
    granted_by: str | None
    reference: str
    granted: bool = False

    def __post_init__(self):
        identity(self.run_id)
        for name in ("execution_fingerprint", "protocol_fingerprint",
                     "package_fingerprint", "admission_fingerprint"):
            object.__setattr__(self, name, _fingerprint(getattr(self, name), name))
        identity(self.reference)
        if type(self.granted) is not bool:
            raise ValueError("granted must be boolean")
        if self.granted_at_utc is not None:
            utc(self.granted_at_utc)
        if self.granted_by is not None:
            identity(self.granted_by)
        if self.granted and (self.granted_at_utc is None or self.granted_by is None):
            raise ValueError("Granted D21.c requires grant time and granting authority")

    def as_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "execution_fingerprint": self.execution_fingerprint,
            "protocol_fingerprint": self.protocol_fingerprint,
            "package_fingerprint": self.package_fingerprint,
            "admission_fingerprint": self.admission_fingerprint,
            "granted_at_utc": (None if self.granted_at_utc is None
                               else self.granted_at_utc.isoformat()),
            "granted_by": self.granted_by,
            "reference": self.reference,
            "granted": self.granted,
        }

    @property
    def fingerprint(self) -> str:
        return sha256(_canonical(self.as_dict())).hexdigest()


__all__ = [
    "DatasetAdmissionRecord", "D21cAuthorization", "_REQUIRED_ADMISSION_ROLES",
]
