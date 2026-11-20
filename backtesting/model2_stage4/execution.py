"""Explicit spread, commission, slippage and funding inputs for offline replay.

Costs are supplied facts or named scenarios. Nothing here selects values from a
symbol name, current broker settings, or production configuration.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from trading.model2_stage3.contracts import LinearContract, Quote, identity, number, utc


_COST_STATUSES = {"VERIFIED", "SCENARIO", "PROVISIONAL"}


@dataclass(frozen=True)
class ExecutionCostModel:
    asset: str
    account_currency: str
    source: str
    recorded_at_utc: datetime
    effective_from_utc: datetime
    effective_to_utc: datetime
    commission_per_quantity_per_side: Decimal
    fixed_fee_per_fill: Decimal
    adverse_slippage_price: Decimal
    funding_per_quantity_per_day: Decimal
    verification_status: str = "PROVISIONAL"

    def __post_init__(self):
        identity(self.asset)
        identity(self.account_currency)
        identity(self.source)
        utc(self.recorded_at_utc)
        utc(self.effective_from_utc)
        utc(self.effective_to_utc)
        if self.effective_to_utc <= self.effective_from_utc:
            raise ValueError("Cost effective interval end must follow its start")
        if self.verification_status not in _COST_STATUSES:
            raise ValueError("Unsupported cost verification status")
        for name in ("commission_per_quantity_per_side", "fixed_fee_per_fill",
                     "adverse_slippage_price", "funding_per_quantity_per_day"):
            object.__setattr__(self, name, number(getattr(self, name), nonnegative=True))

    @property
    def scenario(self) -> bool:
        return self.verification_status == "SCENARIO"

    @property
    def usable(self) -> bool:
        return self.verification_status in {"VERIFIED", "SCENARIO"}

    def effective_at(self, at_utc: datetime) -> bool:
        utc(at_utc)
        return self.effective_from_utc <= at_utc < self.effective_to_utc

    def as_dict(self) -> dict:
        return {
            "asset": self.asset,
            "account_currency": self.account_currency,
            "source": self.source,
            "recorded_at_utc": self.recorded_at_utc.isoformat(),
            "effective_from_utc": self.effective_from_utc.isoformat(),
            "effective_to_utc": self.effective_to_utc.isoformat(),
            "commission_per_quantity_per_side": str(self.commission_per_quantity_per_side),
            "fixed_fee_per_fill": str(self.fixed_fee_per_fill),
            "adverse_slippage_price": str(self.adverse_slippage_price),
            "funding_per_quantity_per_day": str(self.funding_per_quantity_per_day),
            "verification_status": self.verification_status,
            "scenario": self.scenario,
            "usable": self.usable,
        }


@dataclass(frozen=True)
class CostedFill:
    side: str
    quantity: Decimal
    quote_bid: Decimal
    quote_ask: Decimal
    base_price: Decimal
    fill_price: Decimal
    commission_cash: Decimal
    spread_cash_from_mid: Decimal
    slippage_cash: Decimal
    reported_transaction_cost_cash: Decimal
    cost_source: str
    scenario: bool

    def as_dict(self) -> dict:
        return {name: (str(value) if isinstance(value, Decimal) else value)
                for name in self.__dataclass_fields__
                for value in [getattr(self, name)]}


def estimate_fill(contract: LinearContract, quote: Quote, *, side: str, quantity,
                  costs: ExecutionCostModel) -> CostedFill:
    """Estimate one adverse fill from an observed bid/ask quote.

    Spread and slippage are embedded in ``fill_price``. ``commission_cash`` is
    the separate fee to post to a ledger; adding the reported total again would
    double-count spread/slippage.
    """
    if not isinstance(contract, LinearContract) or not isinstance(quote, Quote):
        raise ValueError("Typed contract and quote are required")
    if not isinstance(costs, ExecutionCostModel):
        raise ValueError("Typed execution costs are required")
    if quote.asset != contract.asset or costs.asset != contract.asset:
        raise ValueError("Execution inputs belong to different instruments")
    if costs.account_currency != contract.currency:
        raise ValueError("Execution inputs belong to different account currencies")
    if not costs.usable:
        raise ValueError("Execution cost model is provisional")
    if not costs.effective_at(quote.at_utc):
        raise ValueError("Execution cost model is not effective at quote time")
    if side not in {"buy", "sell"}:
        raise ValueError("side must be buy or sell")
    qty = contract.quantity(quantity)
    if costs.adverse_slippage_price % contract.tick_size:
        raise ValueError("Slippage must align with supplied tick size")
    base = quote.ask if side == "buy" else quote.bid
    fill = base + costs.adverse_slippage_price if side == "buy" else base - costs.adverse_slippage_price
    fill = contract.price(fill)
    commission = costs.fixed_fee_per_fill + costs.commission_per_quantity_per_side * qty
    half_spread = (quote.ask - quote.bid) / Decimal("2")
    spread_cash = half_spread * contract.cash_per_price_unit * qty
    slippage_cash = costs.adverse_slippage_price * contract.cash_per_price_unit * qty
    return CostedFill(
        side, qty, quote.bid, quote.ask, base, fill, commission, spread_cash,
        slippage_cash, commission + spread_cash + slippage_cash,
        costs.source, costs.scenario,
    )


def funding_cost(costs: ExecutionCostModel, *, quantity, days,
                 at_utc: datetime) -> Decimal:
    if not isinstance(costs, ExecutionCostModel) or not costs.usable:
        raise ValueError("Usable execution costs are required")
    if not costs.effective_at(at_utc):
        raise ValueError("Funding model is not effective at requested time")
    qty = number(quantity, positive=True)
    duration = number(days, nonnegative=True)
    return costs.funding_per_quantity_per_day * qty * duration


class ExecutionCostSchedule:
    """Non-overlapping dated execution-cost models by asset."""

    def __init__(self, entries):
        values = tuple(entries)
        if not values or any(not isinstance(item, ExecutionCostModel) for item in values):
            raise ValueError("Execution cost schedule requires typed entries")
        ordered = tuple(sorted(
            values, key=lambda item: (item.asset, item.effective_from_utc)))
        previous: dict[str, ExecutionCostModel] = {}
        for item in ordered:
            prior = previous.get(item.asset)
            if prior is not None and item.effective_from_utc < prior.effective_to_utc:
                raise ValueError("Execution cost schedule intervals overlap")
            previous[item.asset] = item
        self._entries = ordered

    @property
    def entries(self) -> tuple[ExecutionCostModel, ...]:
        return self._entries

    def resolve(self, asset: str, at_utc: datetime) -> ExecutionCostModel | None:
        identity(asset)
        utc(at_utc)
        matches = [item for item in self._entries
                   if item.asset == asset and item.effective_at(at_utc)]
        if len(matches) > 1:
            raise ValueError("Ambiguous execution cost schedule")
        return matches[0] if matches else None

    def as_dict(self) -> dict:
        return {"entries": [item.as_dict() for item in self._entries]}
