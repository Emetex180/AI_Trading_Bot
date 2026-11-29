"""Active simplified Model 2: session liquidity -> M15 purge -> M5 CISD -> M1 FVG.

The preserved route-based implementation remains in :mod:`trading.model2` for
research and historical compatibility. This module is the active strategy and
contains only the five selected rules: session-liquidity purge, CISD, FVG entry,
structural stop and liquidity target. Broker submission remains independently
blocked unless both MODEL_2_ENABLED and the shared AUTO_TRADING gate are on.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite

from config import Settings, get_settings, model_enabled

from . import model2_sessions as m2, time_utils as tu
from .asset_manager import Asset
from .bars import Candle, aggregate_candles
from .model2 import Model2RiskManager
from .signal_engine import APPROVED, MODEL_2, Signal, build_setup_id
from .stream import BarsStream

MODEL2_SIMPLE_VERSION = "2.1"
PURGE_TIMEFRAME = "M15"
CISD_TIMEFRAME = "M5"
ENTRY_TIMEFRAME = "M1"
PRODUCTION_BLOCKERS: tuple[str, ...] = ()

WAITING_FOR_LIQUIDITY = "WAITING_FOR_LIQUIDITY"
LIQUIDITY_PURGED = "LIQUIDITY_PURGED"
WAITING_FOR_M5_CISD = "WAITING_FOR_M5_CISD"
M5_CISD_CONFIRMED = "M5_CISD_CONFIRMED"
WAITING_FOR_M1_FVG = "WAITING_FOR_M1_FVG"
WAITING_FOR_FVG_RETRACEMENT = "WAITING_FOR_FVG_RETRACEMENT"
TRADE_EXECUTION = "TRADE_EXECUTION"
INVALIDATED = "INVALIDATED"
EXPIRED = "EXPIRED"


@dataclass(frozen=True)
class SessionLiquidity:
    kind: str  # SESSION_HIGH | SESSION_LOW
    price: float
    session_key: str
    session_label: str
    session_date: str
    trading_date: str
    formed_at_ny: datetime

    @property
    def identity(self) -> str:
        return f"{self.session_date}/{self.session_key}/{self.kind}"

    @property
    def buy_side(self) -> bool:
        return self.kind == "SESSION_HIGH"


@dataclass(frozen=True)
class OneMinuteFVG:
    direction: str  # bullish | bearish
    lower: float
    upper: float
    formed_at_utc: datetime
    first_candle_utc: datetime

    @property
    def entry_price(self) -> float:
        # Approved simplified policy: first retracement to the nearest edge.
        return self.upper if self.direction == "bullish" else self.lower


@dataclass
class SimplifiedSetup:
    direction: str
    origin: SessionLiquidity
    origin_ids: tuple[str, ...]
    purge: Candle
    purge_closed_at_utc: datetime
    destinations: tuple[SessionLiquidity, ...]
    expires_at_utc: datetime
    phase: str = LIQUIDITY_PURGED
    cisd: Candle | None = None
    cisd_confirmed_at_utc: datetime | None = None
    fvg: OneMinuteFVG | None = None

    @property
    def stop_price(self) -> float:
        # Approved for this active profile: qualifying M15 purge-candle extreme.
        return self.purge.low if self.direction == "buy" else self.purge.high


class SimplifiedModel2Strategy:
    """Causal closed-bar implementation of the active five-rule Model 2."""

    def __init__(self, asset: Asset, *, settings: Settings | None = None,
                 server_offset_hours: float | None = None, log=None,
                 quote_entries: bool = False):
        cfg = settings or get_settings()
        self.asset = asset
        self.enabled = model_enabled(cfg, MODEL_2, asset)
        self.quote_entries = quote_entries
        self.log = log
        self.trading_days = frozenset(range(5))
        self.stream = BarsStream(server_offset_hours=server_offset_hours)
        self.m1 = self.stream.m1
        self.setup: SimplifiedSetup | None = None
        self._consumed: dict[str, datetime] = {}
        self._emitted: set[str] = set()
        self._last_quote_key: tuple[datetime, float, float] | None = None
        self._last_state: dict[str, str] = {}

        def setting(key):
            return asset.settings_value(key, getattr(cfg, key), cfg)

        self.cisd_wait = timedelta(minutes=5 * int(setting("max_cisd_candles")))
        self.fvg_wait = timedelta(minutes=int(setting("fvg_wait_m1")))
        self.retrace_wait = timedelta(minutes=int(setting("retrace_wait_m1")))
        self.risk = Model2RiskManager(settings=cfg, spec=asset.spec,
                                      min_rr=max(cfg.min_rr, float(setting("min_rr"))))
        if tu.NY_TZ is None:
            raise ValueError("Simplified Model 2 requires America/New_York timezone data")

    # ------------------------------------------------------------------
    # Public engine contract
    # ------------------------------------------------------------------
    def feed(self, candle: Candle) -> list[Signal]:
        if not self.enabled:
            return []
        if not isinstance(candle, Candle):
            raise ValueError("Simplified Model 2 requires typed closed M1 candles")
        if self.m1 and candle.t_utc <= self.m1[-1].t_utc:
            return []
        if candle.t_utc.second or candle.t_utc.microsecond:
            raise ValueError("Simplified Model 2 requires minute-aligned M1 candles")
        if self.setup and self.m1 and candle.t_utc != self.m1[-1].t_utc + timedelta(minutes=1):
            # Missing price history cannot prove the pending setup survived.
            self._finish(EXPIRED)
        self.stream.add(candle)

        signals = self._on_closed_m1(candle)
        m15 = self._aggregate_closed(15)
        if m15 is not None:
            self._on_closed_m15(m15)
        m5 = self._aggregate_closed(5)
        if m5 is not None:
            self._on_closed_m5(m5)
        return signals

    def feed_quote(self, *, t_utc: datetime, bid: float, ask: float) -> list[Signal]:
        if not self.enabled or not self.quote_entries:
            return []
        if t_utc.tzinfo is not None or not (isfinite(ask) and isfinite(bid) and ask >= bid > 0):
            raise ValueError("Invalid true-UTC bid/ask quote")
        if self.m1 and t_utc < self.m1[-1].t_utc + timedelta(minutes=1):
            return []
        key = (t_utc, float(bid), float(ask))
        if self._last_quote_key is not None and (
                key == self._last_quote_key or t_utc < self._last_quote_key[0]):
            return []
        self._last_quote_key = key
        setup = self.setup
        if setup is None or self._expired(t_utc):
            return []
        if self._pre_entry_invalidated(setup, bid=bid, ask=ask):
            return []
        if setup.phase != WAITING_FOR_FVG_RETRACEMENT or t_utc <= setup.fvg.formed_at_utc:
            return []
        ny = tu.utc_to_ny(t_utc)
        window = m2.session_at(ny)
        price = ask if setup.direction == "buy" else bid
        if window is None or not setup.fvg.lower <= price <= setup.fvg.upper:
            return []
        return self._enter(setup, t_utc, ny, window.key, "live_quote", price)

    def _finish(self, state: str) -> None:
        self.setup.phase = state
        self._last_state = {self.setup.direction: state}
        self.setup = None

    def _expired(self, at_utc: datetime) -> bool:
        if at_utc <= self.setup.expires_at_utc:
            return False
        self._finish(EXPIRED)
        return True

    def states(self) -> dict[str, str]:
        return {d: self.state(d) for d in ("buy", "sell")}

    def state(self, direction: str) -> str:
        if self.setup is not None:
            return self.setup.phase if self.setup.direction == direction else WAITING_FOR_LIQUIDITY
        return self._last_state.get(direction, WAITING_FOR_LIQUIDITY)

    @property
    def pending_setups(self) -> int:
        return int(self.setup is not None)

    def consumption_state(self) -> dict:
        return {
            "version": "model2-simple-consumption-v1",
            "consumed": {key: value.isoformat() for key, value in self._consumed.items()},
            "emitted": sorted(self._emitted),
            "as_of_utc": None if not self.m1 else self.m1[-1].t_utc.isoformat(),
        }

    def restore_consumption(self, value: dict) -> None:
        if not isinstance(value, dict) or value.get("version") != "model2-simple-consumption-v1":
            raise ValueError("Unsupported simplified Model 2 state")
        consumed = value.get("consumed", {})
        if not isinstance(consumed, dict) or not isinstance(value.get("emitted", []), list):
            raise ValueError("Malformed simplified Model 2 state")
        self._consumed = {str(key): datetime.fromisoformat(stamp)
                          for key, stamp in consumed.items()}
        self._emitted = set(map(str, value["emitted"]))

    # ------------------------------------------------------------------
    # Timeframe sequence
    # ------------------------------------------------------------------
    def _on_closed_m1(self, candle: Candle) -> list[Signal]:
        setup = self.setup
        closed = candle.t_utc + timedelta(minutes=1)
        if setup is None or self._expired(closed):
            return []
        if self._pre_entry_invalidated(setup, low=candle.low, high=candle.high):
            return []
        if setup.phase == LIQUIDITY_PURGED:
            setup.phase = WAITING_FOR_M5_CISD
        elif setup.phase == M5_CISD_CONFIRMED:
            setup.phase = WAITING_FOR_M1_FVG
        if setup.phase == WAITING_FOR_M1_FVG:
            gap = self._first_post_cisd_fvg(setup)
            if gap is not None:
                setup.fvg = gap
                setup.phase = WAITING_FOR_FVG_RETRACEMENT
                setup.expires_at_utc = gap.formed_at_utc + self.retrace_wait
        elif setup.phase == WAITING_FOR_FVG_RETRACEMENT and not self.quote_entries:
            gap = setup.fvg
            if candle.t_utc >= gap.formed_at_utc and candle.low <= gap.upper and candle.high >= gap.lower:
                window = m2.session_at(candle.t_ny)
                ny = tu.utc_to_ny(closed)
                if window is not None and m2.session_key_at(ny) == window.key:
                    # Bar-only scenario: first contact from the open, never a
                    # fill at a gap edge which the candle never traded.
                    price = min(max(candle.open, gap.lower), gap.upper)
                    return self._enter(setup, closed, ny, window.key, "closed_M1_OHLC_contact", price)
        return []

    def _on_closed_m15(self, candle: Candle) -> None:
        closed_at = candle.t_utc + timedelta(minutes=15)
        levels = self._eligible_levels(candle.t_ny)
        crossed = [level for level in levels if (
            candle.high > level.price if level.buy_side else candle.low < level.price)]
        try:
            if self.setup is None and crossed:
                buy_levels = [v for v in crossed if not v.buy_side]
                sell_levels = [v for v in crossed if v.buy_side]
                candidates = []
                # In this profile "down-close" names the SSL purge and
                # "up-close" the BSL purge, not the OHLC body polarity.
                if candle.is_bullish and buy_levels:
                    candidates.append(("buy", buy_levels))
                if candle.is_bearish and sell_levels:
                    candidates.append(("sell", sell_levels))
                if len(candidates) == 1:
                    direction, origins = candidates[0]
                    prices = {v.price for v in origins}
                    if len(prices) == 1:
                        origin = sorted(origins, key=lambda v: v.identity)[0]
                        current_day = self._inventory_day(candle.t_ny)
                        prior = set(m2.previous_trading_days(
                            current_day, 3, self.trading_days))
                        destinations = tuple(v for v in levels
                            if date.fromisoformat(v.trading_date) in prior
                            and (v.price > candle.close if direction == "buy"
                                 else v.price < candle.close)
                            and v.buy_side == (direction == "buy"))
                        if destinations:
                            self.setup = SimplifiedSetup(
                                direction, origin,
                                tuple(sorted(v.identity for v in origins)), candle,
                                closed_at, destinations, closed_at + self.cisd_wait)
        finally:
            for level in crossed:
                self._consumed.setdefault(level.identity, closed_at)

    def _on_closed_m5(self, candle: Candle) -> None:
        setup = self.setup
        if setup is None or setup.phase != WAITING_FOR_M5_CISD:
            return
        if candle.t_utc < setup.purge_closed_at_utc:
            return
        # P is the immutable purge opening. A wick strictly through it is
        # sufficient, but the breach is known only when this later M5 closes.
        confirmed = (candle.high > setup.purge.open if setup.direction == "buy"
                     else candle.low < setup.purge.open)
        if confirmed:
            setup.cisd = candle
            setup.cisd_confirmed_at_utc = candle.t_utc + timedelta(minutes=5)
            setup.expires_at_utc = setup.cisd_confirmed_at_utc + self.fvg_wait
            setup.phase = M5_CISD_CONFIRMED

    # ------------------------------------------------------------------
    # Session liquidity
    # ------------------------------------------------------------------
    def _inventory_day(self, ny: datetime) -> date:
        window = m2.session_at(ny)
        if window is None:
            return ny.date()
        return m2.trading_day_for_session(ny.date(), window.key,
                                          self.trading_days) or ny.date()

    def _eligible_levels(self, as_of_ny: datetime) -> tuple[SessionLiquidity, ...]:
        current = self._inventory_day(as_of_ny)
        days = {current, *m2.previous_trading_days(current, 3, self.trading_days)}
        values: list[SessionLiquidity] = []
        first_day = min(days) - timedelta(days=1)
        for offset in range((as_of_ny.date() - first_day).days + 1):
            session_day = first_day + timedelta(days=offset)
            for window in m2.MODEL_2_SESSIONS:
                trading_day = m2.trading_day_for_session(
                    session_day, window.key, self.trading_days)
                if trading_day is None or trading_day not in days:
                    continue
                start, end = m2.session_bounds_ny(session_day, window)
                if end > as_of_ny:
                    continue
                rows = [c for c in self.m1 if start <= c.t_ny < end]
                expected = window.end - window.start
                if len(rows) != expected:
                    continue
                rows.sort(key=lambda c: c.t_utc)
                if any(right.t_utc != left.t_utc + timedelta(minutes=1)
                       for left, right in zip(rows, rows[1:])):
                    continue
                high, low = max(c.high for c in rows), min(c.low for c in rows)
                for kind, price in (("SESSION_HIGH", high), ("SESSION_LOW", low)):
                    item = SessionLiquidity(
                        kind, price, window.key, window.label,
                        session_day.isoformat(), trading_day.isoformat(), end)
                    consumed = self._consumed.get(item.identity)
                    if consumed is None:
                        values.append(item)
        return tuple(values)

    # ------------------------------------------------------------------
    # FVG, invalidation, target and signal
    # ------------------------------------------------------------------
    def _first_post_cisd_fvg(self, setup: SimplifiedSetup) -> OneMinuteFVG | None:
        known = setup.cisd_confirmed_at_utc
        if known is None:
            return None
        rows = self.m1[-3:]
        if len(rows) < 3 or rows[0].t_utc < known:
            return None
        first, _middle, third = rows
        if third.t_utc != first.t_utc + timedelta(minutes=2):
            return None
        formed = third.t_utc + timedelta(minutes=1)
        if setup.direction == "buy" and first.high < third.low:
            return OneMinuteFVG("bullish", first.high, third.low, formed, first.t_utc)
        if setup.direction == "sell" and first.low > third.high:
            return OneMinuteFVG("bearish", third.high, first.low, formed, first.t_utc)
        return None

    def _pre_entry_invalidated(self, setup: SimplifiedSetup, *, low=None, high=None,
                               bid=None, ask=None) -> bool:
        invalid = False
        if setup.direction == "buy":
            observed = bid if bid is not None else low
            invalid = observed is not None and observed < setup.stop_price
        else:
            observed = ask if ask is not None else high
            invalid = observed is not None and observed > setup.stop_price
        for target in setup.destinations:
            if setup.direction == "buy":
                crossed = ((high is not None and high > target.price)
                           or (bid is not None and bid > target.price))
            else:
                crossed = ((low is not None and low < target.price)
                           or (ask is not None and ask < target.price))
            if crossed:
                observed_at = (self._last_quote_key[0]
                               if bid is not None and self._last_quote_key is not None
                               else self.m1[-1].t_utc + timedelta(minutes=1)
                               if self.m1 else setup.purge_closed_at_utc)
                self._consumed.setdefault(target.identity, observed_at)
        target_prices = [v.price for v in setup.destinations
                         if v.identity not in self._consumed]
        if not target_prices:
            invalid = True
        if invalid:
            self._finish(INVALIDATED)
        return invalid

    def _enter(self, setup: SimplifiedSetup, at_utc: datetime, at_ny: datetime,
               session_key: str, basis: str, entry: float) -> list[Signal]:
        targets = [v for v in setup.destinations
                   if v.identity not in self._consumed and
                   (v.price > entry if setup.direction == "buy" else v.price < entry)]
        if not targets:
            self._finish(INVALIDATED)
            return []
        distance = min(abs(v.price - entry) for v in targets)
        selected = [v for v in targets if abs(v.price - entry) == distance]
        target_price = selected[0].price
        setup_id = build_setup_id(
            self.asset.name, setup.direction, setup.purge.t_utc,
            setup.cisd.t_utc if setup.cisd else None,
            setup.fvg.first_candle_utc, model=f"MODEL_2_SIMPLE_{MODEL2_SIMPLE_VERSION}")
        decision = self.risk.approve(entry, setup.stop_price, target_price, setup.direction)
        if not decision.approved or setup_id in self._emitted:
            self._finish(INVALIDATED)
            return []
        self._emitted.add(setup_id)
        meta = {
            "model": MODEL_2,
            "active_strategy": "SESSION_M15_PURGE_M5_CISD_M1_FVG",
            "version": MODEL2_SIMPLE_VERSION,
            "entry_basis": basis,
            "origin_ids": list(setup.origin_ids),
            "origin_session": setup.origin.session_key,
            "origin_trading_date": setup.origin.trading_date,
            "purge_timeframe": PURGE_TIMEFRAME,
            "liquidity_side": "SSL" if setup.direction == "buy" else "BSL",
            "purge_candle_term": "down-close" if setup.direction == "buy" else "up-close",
            "purge_open": setup.purge.open,
            "purge_high": setup.purge.high,
            "purge_low": setup.purge.low,
            "cisd_timeframe": CISD_TIMEFRAME,
            "fvg_timeframe": ENTRY_TIMEFRAME,
            "fvg_selection": "FIRST_DIRECTIONAL_AFTER_CISD",
            "fvg_entry": "FIRST_IN_ZONE_RETRACEMENT",
            "stop_rule": "M15_PURGE_EXTREME",
            "target_rule": "NEAREST_UNCONSUMED_OPPOSING_SESSION_LEVEL_PRIOR_3_TRADING_DAYS",
            "target_ids": sorted(v.identity for v in selected),
            "production_executable": True,
        }
        signal = Signal(
            asset=self.asset.name, direction=setup.direction, entry=entry,
            sl=setup.stop_price, tp=target_price, entry_time_utc=at_utc,
            entry_time_ny=at_ny, session_keys=[session_key],
            session_primary=session_key, liquidity_type=setup.origin.kind,
            liquidity_price=setup.origin.price, purge_time_ny=setup.purge.t_ny,
            cisd_tf=CISD_TIMEFRAME,
            cisd_confirm_time_ny=tu.utc_to_ny(setup.cisd_confirmed_at_utc),
            fvg_direction=setup.fvg.direction, fvg_lower=setup.fvg.lower,
            fvg_upper=setup.fvg.upper,
            fvg_formation_time_ny=tu.utc_to_ny(setup.fvg.formed_at_utc),
            structure_extreme_price=setup.stop_price,
            structure_time_ny=setup.purge.t_ny,
            target_kind="SESSION_HIGH" if setup.direction == "buy" else "SESSION_LOW",
            target_price=target_price, risk_points=float(decision.risk_per_trade),
            reward_points=float(decision.reward_per_trade), setup_id=setup_id, state=TRADE_EXECUTION,
            digits=int(getattr(self.asset, "digits", 0) or 0), rr=float(decision.rr),
            status=APPROVED, risk_approved=decision.approved, alert_only=True,
            model=MODEL_2, model_meta=json.dumps(meta, sort_keys=True))
        self._finish(TRADE_EXECUTION)
        return [signal]

    def _aggregate_closed(self, minutes: int) -> Candle | None:
        if len(self.m1) < minutes:
            return None
        rows = self.m1[-minutes:]
        start = rows[0]
        if start.t_utc.minute % minutes or any(
                row.t_utc != start.t_utc + timedelta(minutes=index)
                for index, row in enumerate(rows)):
            return None
        values = aggregate_candles(rows, minutes)
        return values[-1] if values and values[-1].t_utc == start.t_utc else None


def active_model2_strategy(*args, **kwargs) -> SimplifiedModel2Strategy:
    return SimplifiedModel2Strategy(*args, **kwargs)


def production_blockers() -> tuple[str, ...]:
    return PRODUCTION_BLOCKERS


__all__ = [
    "MODEL2_SIMPLE_VERSION", "PURGE_TIMEFRAME", "CISD_TIMEFRAME",
    "ENTRY_TIMEFRAME", "PRODUCTION_BLOCKERS", "SessionLiquidity",
    "OneMinuteFVG", "SimplifiedSetup", "SimplifiedModel2Strategy",
    "active_model2_strategy", "production_blockers",
]
