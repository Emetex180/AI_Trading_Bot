"""Dated contract, margin and FX facts for offline Model 2 evaluation.

Nothing here queries a terminal or derives a tradable value from a symbol name.
Captured broker fields can be internally inconsistent; only an explicit, sourced
cash-per-price-unit value can produce a LinearContract.  Provisional facts remain
inspectable but fail closed for sizing/P&L.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping

from trading.model2_stage3.contracts import LinearContract, identity, number, utc

_FACT_STATUSES = {"VERIFIED", "SCENARIO", "PROVISIONAL"}
_VALUATION_METHODS = {
    "EXPLICIT_VERIFIED",
    "EXPLICIT_SCENARIO",
    "REPORTED_TICK_VALUE",
    "LINEAR_CONTRACT_SIZE",
    "UNRESOLVED",
}


def _status(value: str) -> str:
    if value not in _FACT_STATUSES:
        raise ValueError("Unsupported fact verification status")
    return value


def _interval(recorded_at_utc: datetime, effective_from_utc: datetime,
              effective_to_utc: datetime) -> None:
    utc(recorded_at_utc)
    utc(effective_from_utc)
    utc(effective_to_utc)
    if effective_to_utc <= effective_from_utc:
        raise ValueError("Effective interval end must follow its start")


def _optional_positive(value, name: str) -> Decimal | None:
    if value is None:
        return None
    try:
        return number(value, positive=True)
    except ValueError as exc:
        raise ValueError(f"Invalid {name}") from exc


@dataclass(frozen=True)
class ContractValuationReport:
    blockers: tuple[str, ...]
    warnings: tuple[str, ...]
    reported_cash_per_price_unit: Decimal | None
    contract_implied_cash_per_price_unit: Decimal | None
    explicit_cash_per_price_unit: Decimal | None

    @property
    def usable(self) -> bool:
        return not self.blockers and self.explicit_cash_per_price_unit is not None

    def as_dict(self) -> dict:
        return {
            "blockers": list(self.blockers),
            "warnings": list(self.warnings),
            "reported_cash_per_price_unit": (
                None if self.reported_cash_per_price_unit is None
                else str(self.reported_cash_per_price_unit)),
            "contract_implied_cash_per_price_unit": (
                None if self.contract_implied_cash_per_price_unit is None
                else str(self.contract_implied_cash_per_price_unit)),
            "explicit_cash_per_price_unit": (
                None if self.explicit_cash_per_price_unit is None
                else str(self.explicit_cash_per_price_unit)),
            "usable": self.usable,
        }


@dataclass(frozen=True)
class DatedContractFacts:
    asset: str
    account_currency: str
    profit_currency: str
    margin_currency: str
    tick_size: Decimal
    reported_tick_value: Decimal | None
    contract_size: Decimal | None
    quantity_min: Decimal
    quantity_step: Decimal
    quantity_max: Decimal
    cash_per_price_unit: Decimal | None
    valuation_method: str
    recorded_at_utc: datetime
    effective_from_utc: datetime
    effective_to_utc: datetime
    source: str
    verification_status: str = "PROVISIONAL"
    profit_to_account_fx: Decimal | None = None

    def __post_init__(self):
        for value in (self.asset, self.account_currency, self.profit_currency,
                      self.margin_currency, self.source):
            identity(value)
        _interval(self.recorded_at_utc, self.effective_from_utc, self.effective_to_utc)
        object.__setattr__(self, "verification_status", _status(self.verification_status))
        if self.valuation_method not in _VALUATION_METHODS:
            raise ValueError("Unsupported valuation method")
        for name in ("tick_size", "quantity_min", "quantity_step", "quantity_max"):
            object.__setattr__(self, name, number(getattr(self, name), positive=True))
        for name in ("reported_tick_value", "contract_size", "cash_per_price_unit",
                     "profit_to_account_fx"):
            object.__setattr__(
                self, name, _optional_positive(getattr(self, name), name))
        if self.quantity_max < self.quantity_min or self.quantity_min % self.quantity_step:
            raise ValueError("Unsupported quantity bounds/grid")
        if self.verification_status == "VERIFIED" and self.valuation_method != "EXPLICIT_VERIFIED":
            raise ValueError("Verified contract facts require explicit verified valuation")
        if self.verification_status == "SCENARIO" and self.valuation_method != "EXPLICIT_SCENARIO":
            raise ValueError("Scenario contract facts require explicit scenario valuation")
        if self.verification_status == "PROVISIONAL" and self.valuation_method not in {
                "UNRESOLVED", "REPORTED_TICK_VALUE", "LINEAR_CONTRACT_SIZE"}:
            raise ValueError("Provisional contract facts cannot claim an explicit approved valuation")

    @classmethod
    def from_symbol_snapshot(
            cls, snapshot: Mapping[str, Any], *, account_currency: str,
            recorded_at_utc: datetime, effective_from_utc: datetime,
            effective_to_utc: datetime, source: str,
            verification_status: str = "PROVISIONAL",
            cash_per_price_unit=None, valuation_method: str = "UNRESOLVED",
            profit_to_account_fx=None) -> "DatedContractFacts":
        if not isinstance(snapshot, Mapping):
            raise ValueError("Symbol snapshot must be a mapping")
        required = ("name", "currency_profit", "currency_margin", "tick_size",
                    "trade_contract_size", "volume_min", "volume_step", "volume_max")
        missing = [name for name in required if snapshot.get(name) in (None, "")]
        if missing:
            raise ValueError("Symbol snapshot is missing: " + ", ".join(missing))
        return cls(
            asset=str(snapshot["name"]), account_currency=account_currency,
            profit_currency=str(snapshot["currency_profit"]),
            margin_currency=str(snapshot["currency_margin"]),
            tick_size=snapshot["tick_size"],
            reported_tick_value=(snapshot.get("tick_value")
                                 if snapshot.get("tick_value") is not None
                                 else snapshot.get("trade_tick_value")),
            contract_size=snapshot["trade_contract_size"],
            quantity_min=snapshot["volume_min"], quantity_step=snapshot["volume_step"],
            quantity_max=snapshot["volume_max"],
            cash_per_price_unit=cash_per_price_unit,
            valuation_method=valuation_method, recorded_at_utc=recorded_at_utc,
            effective_from_utc=effective_from_utc, effective_to_utc=effective_to_utc,
            source=source, verification_status=verification_status,
            profit_to_account_fx=profit_to_account_fx,
        )

    def effective_at(self, at_utc: datetime) -> bool:
        utc(at_utc)
        return self.effective_from_utc <= at_utc < self.effective_to_utc

    @property
    def valuation(self) -> ContractValuationReport:
        blockers: list[str] = []
        warnings: list[str] = []
        reported = (None if self.reported_tick_value is None
                    else self.reported_tick_value / self.tick_size)
        fx = self.profit_to_account_fx
        if self.profit_currency == self.account_currency:
            if fx is not None and fx != Decimal("1"):
                blockers.append("same_currency_fx_must_equal_one")
            fx = Decimal("1")
        elif fx is None:
            blockers.append("profit_to_account_fx_missing")
        implied = (None if self.contract_size is None or fx is None
                   else self.contract_size * fx)

        if reported is not None and implied is not None and reported != implied:
            message = "reported_tick_value_conflicts_with_contract_size"
            (warnings if self.verification_status == "SCENARIO" else blockers).append(message)
        if self.cash_per_price_unit is None:
            blockers.append("cash_per_price_unit_missing")
        else:
            if reported is not None and self.cash_per_price_unit != reported:
                (warnings if self.verification_status == "SCENARIO" else blockers).append(
                    "explicit_cash_value_conflicts_with_reported_tick_value")
            if implied is not None and self.cash_per_price_unit != implied:
                (warnings if self.verification_status == "SCENARIO" else blockers).append(
                    "explicit_cash_value_conflicts_with_contract_size")
        if self.verification_status == "PROVISIONAL":
            blockers.append("contract_facts_provisional")
        return ContractValuationReport(
            tuple(dict.fromkeys(blockers)), tuple(dict.fromkeys(warnings)),
            reported, implied, self.cash_per_price_unit)

    @property
    def usable(self) -> bool:
        return self.valuation.usable

    def to_linear_contract(self) -> LinearContract:
        report = self.valuation
        if not report.usable:
            raise ValueError("Contract valuation is not usable: " + "; ".join(report.blockers))
        return LinearContract(
            self.asset, self.account_currency, self.tick_size,
            self.quantity_min, self.quantity_step, self.quantity_max,
            self.cash_per_price_unit,
            f"{self.source} [{self.verification_status} {self.valuation_method}]",
        )

    def as_dict(self) -> dict:
        return {
            "asset": self.asset,
            "account_currency": self.account_currency,
            "profit_currency": self.profit_currency,
            "margin_currency": self.margin_currency,
            "tick_size": str(self.tick_size),
            "reported_tick_value": (None if self.reported_tick_value is None
                                    else str(self.reported_tick_value)),
            "contract_size": None if self.contract_size is None else str(self.contract_size),
            "quantity_min": str(self.quantity_min),
            "quantity_step": str(self.quantity_step),
            "quantity_max": str(self.quantity_max),
            "cash_per_price_unit": (None if self.cash_per_price_unit is None
                                    else str(self.cash_per_price_unit)),
            "valuation_method": self.valuation_method,
            "recorded_at_utc": self.recorded_at_utc.isoformat(),
            "effective_from_utc": self.effective_from_utc.isoformat(),
            "effective_to_utc": self.effective_to_utc.isoformat(),
            "source": self.source,
            "verification_status": self.verification_status,
            "profit_to_account_fx": (None if self.profit_to_account_fx is None
                                     else str(self.profit_to_account_fx)),
            "valuation": self.valuation.as_dict(),
        }


@dataclass(frozen=True)
class DatedMarginFacts:
    asset: str
    account_currency: str
    margin_per_quantity: Decimal | None
    recorded_at_utc: datetime
    effective_from_utc: datetime
    effective_to_utc: datetime
    source: str
    verification_status: str = "PROVISIONAL"

    def __post_init__(self):
        identity(self.asset)
        identity(self.account_currency)
        identity(self.source)
        _interval(self.recorded_at_utc, self.effective_from_utc, self.effective_to_utc)
        object.__setattr__(self, "verification_status", _status(self.verification_status))
        object.__setattr__(
            self, "margin_per_quantity",
            _optional_positive(self.margin_per_quantity, "margin_per_quantity"))

    @property
    def usable(self) -> bool:
        return (self.verification_status in {"VERIFIED", "SCENARIO"}
                and self.margin_per_quantity is not None)

    def effective_at(self, at_utc: datetime) -> bool:
        utc(at_utc)
        return self.effective_from_utc <= at_utc < self.effective_to_utc


@dataclass(frozen=True)
class DatedFXRate:
    base_currency: str
    quote_currency: str
    rate: Decimal
    recorded_at_utc: datetime
    effective_from_utc: datetime
    effective_to_utc: datetime
    source: str
    verification_status: str = "PROVISIONAL"

    def __post_init__(self):
        identity(self.base_currency)
        identity(self.quote_currency)
        identity(self.source)
        if self.base_currency == self.quote_currency:
            raise ValueError("FX rate requires different currencies")
        _interval(self.recorded_at_utc, self.effective_from_utc, self.effective_to_utc)
        object.__setattr__(self, "rate", number(self.rate, positive=True))
        object.__setattr__(self, "verification_status", _status(self.verification_status))

    @property
    def usable(self) -> bool:
        return self.verification_status in {"VERIFIED", "SCENARIO"}

    def effective_at(self, at_utc: datetime) -> bool:
        utc(at_utc)
        return self.effective_from_utc <= at_utc < self.effective_to_utc


class ContractSchedule:
    """Non-overlapping dated contract facts for one or more assets."""

    def __init__(self, entries):
        values = tuple(entries)
        if not values or any(not isinstance(item, DatedContractFacts) for item in values):
            raise ValueError("Contract schedule requires dated contract facts")
        ordered = tuple(sorted(values, key=lambda item: (item.asset, item.effective_from_utc)))
        previous: dict[str, DatedContractFacts] = {}
        for item in ordered:
            prior = previous.get(item.asset)
            if prior is not None and item.effective_from_utc < prior.effective_to_utc:
                raise ValueError("Contract schedule intervals overlap")
            previous[item.asset] = item
        self._entries = ordered

    @property
    def entries(self) -> tuple[DatedContractFacts, ...]:
        return self._entries

    def resolve(self, asset: str, at_utc: datetime) -> DatedContractFacts | None:
        identity(asset)
        utc(at_utc)
        matches = [item for item in self._entries
                   if item.asset == asset and item.effective_at(at_utc)]
        if len(matches) > 1:
            raise ValueError("Ambiguous contract schedule")
        return matches[0] if matches else None

    def as_dict(self) -> dict:
        return {"entries": [item.as_dict() for item in self._entries]}
