"""Route-attributed metrics for explicit Model 2 simulation outcomes.

No outcome is inferred from candles. Callers supply closed/open/ambiguous results
from a future authorized event simulator; empty denominators remain ``None``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from trading.model2_stage3.contracts import identity, number, utc

_STATUSES = {"WIN", "LOSS", "BE", "OPEN", "CENSORED", "AMBIGUOUS"}


@dataclass(frozen=True)
class TradeOutcome:
    route_id: str
    narrative_id: str
    order_id: str
    direction: str
    opened_at_utc: datetime
    closed_at_utc: datetime | None
    quantity: Decimal
    gross_cash: Decimal
    costs_cash: Decimal
    planned_risk_cash: Decimal
    status: str

    def __post_init__(self):
        if self.route_id not in {"ER01", "ER02", "ER03"}:
            raise ValueError("Unknown route")
        identity(self.narrative_id)
        identity(self.order_id)
        if self.direction not in {"buy", "sell"} or self.status not in _STATUSES:
            raise ValueError("Invalid trade outcome identity")
        utc(self.opened_at_utc)
        if self.closed_at_utc is not None:
            utc(self.closed_at_utc)
            if self.closed_at_utc < self.opened_at_utc:
                raise ValueError("Trade closes before it opens")
        if self.status in {"WIN", "LOSS", "BE"} and self.closed_at_utc is None:
            raise ValueError("Resolved outcome needs close time")
        object.__setattr__(self, "quantity", number(self.quantity, positive=True))
        object.__setattr__(self, "gross_cash", number_signed(self.gross_cash))
        object.__setattr__(self, "costs_cash", number(self.costs_cash, nonnegative=True))
        object.__setattr__(self, "planned_risk_cash", number(self.planned_risk_cash, positive=True))

    @property
    def net_cash(self) -> Decimal:
        return self.gross_cash - self.costs_cash

    @property
    def realized_r(self) -> Decimal | None:
        return self.net_cash / self.planned_risk_cash if self.status in {"WIN", "LOSS", "BE"} else None


def number_signed(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise ValueError("Invalid signed decimal") from exc
    if not result.is_finite():
        raise ValueError("Invalid signed decimal")
    return result


@dataclass(frozen=True)
class FunnelCounts:
    candidates: int = 0
    blocked_missing_rule: int = 0
    blocked_missing_data: int = 0
    ineligible_known_rule: int = 0
    ambiguous: int = 0
    activated: int = 0
    cancelled: int = 0
    expired: int = 0
    unfilled: int = 0

    def __post_init__(self):
        if any(type(getattr(self, name)) is not int or getattr(self, name) < 0
               for name in self.__dataclass_fields__):
            raise ValueError("Funnel counts must be nonnegative integers")

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


@dataclass(frozen=True)
class RouteMetrics:
    route_id: str
    funnel: FunnelCounts
    n_outcomes: int
    n_closed: int
    n_open: int
    n_censored: int
    n_ambiguous: int
    n_wins: int
    n_losses: int
    n_be: int
    gross_cash: Decimal
    costs_cash: Decimal
    net_cash: Decimal
    expectancy_cash: Decimal | None
    expectancy_r: Decimal | None
    profit_factor: Decimal | None
    max_realized_drawdown_cash: Decimal
    max_marked_drawdown_cash: Decimal | None

    def as_dict(self) -> dict:
        def value(item):
            return str(item) if isinstance(item, Decimal) else item
        return {name: (self.funnel.as_dict() if name == "funnel" else value(getattr(self, name)))
                for name in self.__dataclass_fields__}


def compute_route_metrics(route_id: str, outcomes: list[TradeOutcome],
                          funnel: FunnelCounts | None = None,
                          marked_equity_cash=None) -> RouteMetrics:
    if route_id not in {"ER01", "ER02", "ER03"}:
        raise ValueError("Unknown route")
    if any(not isinstance(item, TradeOutcome) or item.route_id != route_id for item in outcomes):
        raise ValueError("Mixed or untyped route outcomes")
    funnel = funnel or FunnelCounts()
    closed = sorted((item for item in outcomes if item.status in {"WIN", "LOSS", "BE"}),
                    key=lambda item: (item.closed_at_utc, item.order_id))
    gross = sum((item.gross_cash for item in closed), Decimal("0"))
    costs = sum((item.costs_cash for item in closed), Decimal("0"))
    net = sum((item.net_cash for item in closed), Decimal("0"))
    total_r = sum((item.realized_r for item in closed), Decimal("0"))
    wins = [item for item in closed if item.status == "WIN"]
    losses = [item for item in closed if item.status == "LOSS"]
    gross_wins = sum((max(item.net_cash, Decimal("0")) for item in wins), Decimal("0"))
    gross_losses = sum((min(item.net_cash, Decimal("0")) for item in losses), Decimal("0"))
    profit_factor = None if not losses or gross_losses == 0 else gross_wins / abs(gross_losses)
    equity = peak = drawdown = Decimal("0")
    for item in closed:
        equity += item.net_cash
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    count = len(closed)
    marked_drawdown = None
    if marked_equity_cash is not None:
        values = [number_signed(value) for value in marked_equity_cash]
        marked_peak = marked_dd = Decimal("0")
        for value in values:
            marked_peak = max(marked_peak, value)
            marked_dd = max(marked_dd, marked_peak - value)
        marked_drawdown = marked_dd
    return RouteMetrics(
        route_id, funnel, len(outcomes), count,
        sum(item.status == "OPEN" for item in outcomes),
        sum(item.status == "CENSORED" for item in outcomes),
        sum(item.status == "AMBIGUOUS" for item in outcomes),
        len(wins), len(losses), sum(item.status == "BE" for item in closed),
        gross, costs, net,
        net / count if count else None,
        total_r / count if count else None,
        profit_factor, drawdown, marked_drawdown,
    )
