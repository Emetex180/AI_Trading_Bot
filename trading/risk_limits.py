"""Execution-time portfolio limits; independent of each strategy's trade sizing."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from math import fsum, isfinite

from . import time_utils as tu

ACCOUNT_LIMITS = ("daily_loss", "weekly_loss", "drawdown", "open_positions",
                  "concurrent_exposure")
COUNT_LIMITS = {"open_positions", "trades_per_model"}
MAX_EXPOSURE_QUOTE_AGE_SECONDS = 10.0


class RiskUnavailable(RuntimeError):
    """Inputs for a configured limit could not be verified."""


@dataclass(frozen=True)
class LimitBreach:
    limit: str
    detail: str


def configured_limits(settings) -> dict:
    return {name: getattr(settings, f"risk_max_{name}", None)
            for name in (*ACCOUNT_LIMITS, "trades_per_model")}


def validate_limits(limits: dict) -> None:
    for name, value in limits.items():
        if value is None:
            continue
        expected = (int,) if name in COUNT_LIMITS else (int, float)
        if (type(value) not in expected or value <= 0
                or (type(value) is float and not isfinite(value))):
            raise RiskUnavailable(f"invalid configuration: risk_max_{name}")


def ny_period_starts(now_utc: datetime) -> tuple[datetime, datetime]:
    """Start of NY day and Monday-based NY week, as naive UTC instants."""
    midnight = tu.utc_to_ny(now_utc).replace(hour=0, minute=0, second=0, microsecond=0)
    monday = midnight - timedelta(days=midnight.weekday())
    return tu.ny_to_utc(midnight), tu.ny_to_utc(monday)


def _number(value) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(value):
        raise RiskUnavailable("invalid numeric input from broker or risk store")
    return float(value)


def account_key(account) -> str:
    login = getattr(account, "login", None)
    server = getattr(account, "server", None)
    currency = getattr(account, "currency", None)
    if (type(login) is not int or login <= 0 or not isinstance(server, str) or not server.strip()
            or not isinstance(currency, str) or not currency.strip()):
        raise RiskUnavailable("broker account identity unavailable")
    return sha256(f"{login}|{server.strip().casefold()}|{currency.strip().upper()}".encode()).hexdigest()


def observe_peak(repo, account) -> float:
    """Persist a monotonic high-water mark in the caller's risk transaction."""
    key, equity = account_key(account), _number(account.equity)
    row = repo.get_risk_state(key, create=True)
    if row.peak_equity is None or equity > _number(row.peak_equity):
        row.peak_equity = equity
    return row.peak_equity


def observed_drawdown(repo, account) -> float:
    """Distance from the persisted peak using this verified account sample."""
    return _number(observe_peak(repo, account) - _number(account.equity))


def realized_losses(broker, day: datetime, week: datetime, now: datetime,
                    *, include_week: bool) -> tuple[float, float]:
    """Net booked trading losses (including execution costs, not cash transfers)."""
    start = week if include_week else day
    daily, weekly, tickets = [], [], set()
    for deal in broker.trade_deals(start, now.replace(microsecond=0)):
        stamp = tu.utc_epoch_to_naive(_number(deal.time))
        if not start <= stamp <= now or type(deal.ticket) is not int or deal.ticket <= 0:
            raise RiskUnavailable("deal history outside requested range or missing a ticket")
        if deal.ticket in tickets:
            raise RiskUnavailable("duplicate deal in broker history")
        tickets.add(deal.ticket)
        # MT5 ENUM_DEAL_TYPE: BUY/SELL (0/1), commissions (7–11), interest (12).
        # Balance, credit, bonus and other nontrade adjustments are excluded.
        if type(deal.type) is not int or not 0 <= deal.type <= 17:
            raise RiskUnavailable("unrecognized deal type in broker history")
        if deal.type not in {0, 1, 7, 8, 9, 10, 11, 12}:
            continue
        net = fsum(_number(getattr(deal, field))
                   for field in ("profit", "commission", "swap", "fee"))
        if include_week:
            weekly.append(net)
        if stamp >= day:
            daily.append(net)
    return max(0.0, -fsum(daily)), max(0.0, -fsum(weekly))


def loss_to_stop(broker, direction: str, symbol: str, volume: float,
                 price: float, stop: float) -> float:
    volume, price, stop = _number(volume), _number(price), _number(stop)
    if (not isinstance(symbol, str) or not symbol or volume <= 0 or min(price, stop) <= 0
            or direction not in {"buy", "sell"}
            or (direction == "buy" and stop >= price)
            or (direction == "sell" and stop <= price)):
        raise RiskUnavailable("missing or invalid protective stop for exposure calculation")
    result = _number(broker.profit_at_price(direction, symbol, volume, price, stop))
    if result > 0:
        raise RiskUnavailable("broker reported a profit for an adverse price move")
    return -result


def projected_exposure(broker, positions, orders, *, direction, symbol, lots, entry, sl) -> float:
    """Gross account-currency loss to SL, with no netting or hedge credit."""
    quote = broker.symbol_tick(symbol)
    stamp = quote.get("time_utc") if quote is not None else None
    if (not isinstance(stamp, datetime) or stamp.tzinfo is not None
            or not 0 <= (tu.now_utc() - stamp).total_seconds() <= MAX_EXPOSURE_QUOTE_AGE_SECONDS):
        raise RiskUnavailable("fresh executable quote unavailable for exposure calculation")
    bid, ask, entry = _number(quote.get("bid")), _number(quote.get("ask")), _number(entry)
    if bid <= 0 or ask < bid:
        raise RiskUnavailable("invalid executable quote for exposure calculation")
    # A market order may execute away from the strategy's reference price.
    # Use the worse of the requested price and the current executable side.
    entry = max(entry, ask) if direction == "buy" else min(entry, bid)
    amounts = [loss_to_stop(broker, direction, symbol, lots, entry, sl)]
    for p in positions:
        if p.type not in (0, 1):
            raise RiskUnavailable("unrecognized open position direction")
        side = "buy" if p.type == 0 else "sell"
        amounts.append(loss_to_stop(broker, side, p.symbol, p.volume, p.price_current, p.sl))
    for order in orders:
        if order.type not in range(8):
            raise RiskUnavailable("unrecognized working order type")
        side = "buy" if order.type % 2 == 0 else "sell"
        price = _number(order.price_open)
        if order.type in (6, 7):  # stop-limit; use the more adverse entry reference
            limit = _number(order.price_stoplimit)
            if min(price, limit) <= 0:
                raise RiskUnavailable("missing stop-limit entry price")
            price = max(price, limit) if side == "buy" else min(price, limit)
        amounts.append(loss_to_stop(broker, side, order.symbol, order.volume_current, price, order.sl))
    return fsum(amounts)


def evaluate_limits(limits: dict, repo, broker, signal, *, symbol: str, lots: float,
                    entry: float, sl: float, now: datetime) -> tuple[list[LimitBreach], str | None, tuple]:
    """Evaluate configured limits and retain the broker book used for capacity."""
    breaches: list[LimitBreach] = []
    positions: tuple = ()
    if tu.NY_TZ is None and any(limits[name] is not None for name in
                                 ("daily_loss", "weekly_loss", "trades_per_model")):
        raise RiskUnavailable("America/New_York timezone data unavailable")
    day, week = ny_period_starts(now)
    key = None

    def check(name, amount, *, projected=False):
        limit = limits[name]
        if limit is not None and (amount > limit if projected else amount >= limit):
            breaches.append(LimitBreach(name, f"{name}={amount:.8g}, limit={limit:.8g}"))

    if any(limits[name] is not None for name in ACCOUNT_LIMITS):
        account = broker.account_info()
        key = account_key(account)
        if limits["daily_loss"] is not None or limits["weekly_loss"] is not None:
            daily, weekly = realized_losses(broker, day, week, now,
                                            include_week=limits["weekly_loss"] is not None)
            check("daily_loss", daily)
            check("weekly_loss", weekly)
        if limits["drawdown"] is not None:
            check("drawdown", observed_drawdown(repo, account))
        if limits["open_positions"] is not None or limits["concurrent_exposure"] is not None:
            # Read working orders first so a fill between reads is counted at
            # least once, possibly twice. Budget one slot for this candidate even
            # in netting mode; do not assume it will reduce an existing position.
            orders = broker.working_orders()
            positions = tuple(broker.open_positions())
            check("open_positions", len(positions) + len(orders) + 1, projected=True)
            if limits["concurrent_exposure"] is not None:
                check("concurrent_exposure", projected_exposure(
                    broker, positions, orders, direction=signal.direction,
                    symbol=symbol, lots=lots, entry=entry, sl=sl), projected=True)

    if limits["trades_per_model"] is not None:
        check("trades_per_model", repo.model_submissions_since(signal.model, day))
    return breaches, key, positions
