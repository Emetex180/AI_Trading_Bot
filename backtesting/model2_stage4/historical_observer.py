"""Offline calendar ports around the unchanged Model 2 detector.

The detector, purge/CISD/G/D rules, consumption logic and shared NY session
windows remain the protected public implementation. This module only supplies
dated trading-day/session/closure evidence and full observer restart. It never
detects a zone, selects a stop/target or emits an executable signal.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from trading import model2_sessions as m2, time_utils as tu
from trading.model2 import (
    INVALIDATED, Model2Strategy, PURGE_CANDLE_IDENTIFIED, REASSESSMENT_REQUIRED,
    SessionLevel, _Setup,
)
from trading.model2_policy import GapEvidence, Model2Context
from trading.model2_stage3.contracts import identity, utc


@dataclass(frozen=True)
class CalendarSession:
    session_date: str
    session_key: str
    trading_date: str
    from_utc: datetime
    to_utc: datetime

    def __post_init__(self):
        day, trade = date.fromisoformat(self.session_date), date.fromisoformat(self.trading_date)
        utc(self.from_utc); utc(self.to_utc)
        windows = [v for v in m2.MODEL_2_SESSIONS if v.key == self.session_key]
        if len(windows) != 1:
            raise ValueError("Unknown approved NY session")
        start, end = m2.session_bounds_ny(day, windows[0])
        if self.from_utc != tu.ny_to_utc(start) or not self.from_utc < self.to_utc <= tu.ny_to_utc(end):
            raise ValueError("Calendar alters approved session boundaries")
        if trade < day:
            raise ValueError("Invalid trading-day attribution")


@dataclass(frozen=True)
class HistoricalCalendar:
    from_utc: datetime
    to_utc: datetime
    trading_dates: tuple[str, ...]
    sessions: tuple[CalendarSession, ...]
    closures: tuple[tuple[datetime, datetime], ...]
    source: str
    verified: bool
    unlisted_time: str

    def __post_init__(self):
        utc(self.from_utc); utc(self.to_utc); identity(self.source)
        if self.to_utc <= self.from_utc or self.verified is not True or self.unlisted_time != "OPEN":
            raise ValueError("Complete verified calendar disposition required")
        days = tuple(self.trading_dates)
        if not days or list(days) != sorted(set(days)):
            raise ValueError("Ordered unique trading dates required")
        for value in days:
            date.fromisoformat(value)
        for value in self.sessions:
            if not isinstance(value, CalendarSession) or value.trading_date not in days:
                raise ValueError("Invalid calendar session mapping")
        if len({(v.session_date, v.session_key) for v in self.sessions}) != len(self.sessions):
            raise ValueError("Duplicate calendar session")
        previous_end: datetime | None = None
        for start, end in self.closures:
            utc(start); utc(end)
            if end <= start or (previous_end is not None and start < previous_end):
                raise ValueError("Invalid closure interval")
            previous_end = end

    def session(self, day: date, key: str):
        return next((v for v in self.sessions
                     if v.session_date == day.isoformat() and v.session_key == key), None)

    def previous(self, today: date, count: int) -> list[date]:
        return [date.fromisoformat(v) for v in self.trading_dates
                if date.fromisoformat(v) < today][-count:]

    def open_at(self, at: datetime) -> bool:
        if not self.from_utc <= at <= self.to_utc:
            raise ValueError("Calendar does not cover event")
        return not any(start <= at < end for start, end in self.closures)

    def explains(self, start: datetime, end: datetime) -> bool:
        cursor = start
        for left, right in self.closures:
            if left <= cursor < right:
                cursor = right
            if cursor >= end:
                return True
        return cursor >= end


class CalendarObserver(Model2Strategy):
    """Model 2 detector fed only verified calendar sessions and dates.

    ``trading_days`` is widened so the protected weekday filter never guesses;
    every bar is pre-gated by the explicit calendar. The third-previous trading
    day, session pool and level cache come from the same dated evidence.
    """
    def __init__(self, *args, calendar: HistoricalCalendar, **kwargs):
        self.calendar = calendar
        self.release_permission = False
        super().__init__(*args, **kwargs)
        self.trading_days = frozenset(range(7))

    def _pool_days(self, today: date) -> list[date]:
        return [today, *self.calendar.previous(today, 3)]

    def _inventory_day(self, ny_dt: datetime) -> date:
        window = m2.session_at(ny_dt)
        item = None if window is None else self.calendar.session(ny_dt.date(), window.key)
        return date.fromisoformat(item.trading_date) if item else ny_dt.date()

    def _rebuild_level_cache(self) -> None:
        if not self._closed_m15:
            self._level_cache = []
            return
        last = self._closed_m15[-1].t_utc
        buckets = {v.t_utc for v in self._closed_m15}
        cached: list[SessionLevel] = []
        for session in self.calendar.sessions:
            if session.to_utc > last + timedelta(minutes=15):
                continue
            if self.stream.m1[0].t_utc > session.from_utc:
                continue
            count = int((session.to_utc - session.from_utc).total_seconds() // 900)
            if not count or session.from_utc + timedelta(minutes=15 * count) != session.to_utc:
                continue
            if any(session.from_utc + timedelta(minutes=15 * i) not in buckets for i in range(count)):
                continue  # incomplete session is unknown, not a smaller extreme
            bars = [v for v in self._closed_m15 if session.from_utc <= v.t_utc < session.to_utc]
            window = next(v for v in m2.MODEL_2_SESSIONS if v.key == session.session_key)
            close_ny = tu.utc_to_ny(session.to_utc)
            cached.append(SessionLevel("SESSION_HIGH", max(v.high for v in bars), window.key,
                                       window.label, session.session_date, close_ny, session.trading_date))
            cached.append(SessionLevel("SESSION_LOW", min(v.low for v in bars), window.key,
                                       window.label, session.session_date, close_ny, session.trading_date))
        self._level_cache = cached

    def _on_m5_closed(self, candle):
        window = m2.session_at(candle.t_ny)
        if window is None or self.calendar.session(candle.t_ny.date(), window.key) is None:
            self._bucket_purges.pop(candle.t_utc, None)
            return
        super()._on_m5_closed(candle)

    def _start_setup(self, direction, level, candle, window):
        if self._setups:
            old = next(iter(self._setups.values()))
            if (self.release_permission and old.state == REASSESSMENT_REQUIRED
                    and old.session_date != candle.t_ny.date()):
                self._setups.clear()  # resolved narrative; later window may hold a fresh setup
            if self._setups:
                self._holds.add("competing_narrative_Q20")
                return
        closed = candle.t_utc + timedelta(minutes=5)
        previous = {v.isoformat() for v in
                    self.calendar.previous(self._inventory_day(candle.t_ny), 3)}
        destinations = [item for item in self._levels_as_of(tu.utc_to_ny(closed))
                        if item.trading_date in previous and (
                            item.buy_side and item.price > candle.close if direction == "buy"
                            else not item.buy_side and item.price < candle.close)]
        if not destinations:
            self._last_state[direction] = INVALIDATED
            self._reject("R03 no unused opposing prior-day destination at framing")
            return
        gap = None
        context = self._context
        if context and context.available(self.asset.name, closed):
            gaps = [item for item in context.gaps
                    if item.timeframe == "M5"
                    and item.direction == ("bearish" if direction == "buy" else "bullish")
                    and item.known_at <= closed and item.formed_at <= candle.t_utc]
            if len(gaps) == 1:
                gap = gaps[0]
            elif len(gaps) > 1:
                self._holds.add("opposing_gap_selection_Q12")
        self._setups[direction] = _Setup(
            direction=direction, level=level, purge_high=candle.high, purge_low=candle.low,
            purge_open=candle.open, observed_high=candle.high, observed_low=candle.low,
            purge_time_utc=candle.t_utc, purge_time_ny=candle.t_ny, purge_close_utc=closed,
            session_key=window.key, session_date=candle.t_ny.date(), stop_price=None,
            destinations=destinations, opposing_gap=gap)
        self._last_state[direction] = PURGE_CANDLE_IDENTIFIED

    def record_simulated_event(self, direction, **kwargs):
        changed = super().record_simulated_event(direction, **kwargs)
        if kwargs.get("kind") in {"destination_reached", "origin_breached"}:
            self._holds.discard("competing_narrative_Q20")
        return changed


def observer_context(inputs):
    gap = inputs.opposing_gap
    return Model2Context(
        inputs.asset, inputs.snapshot_at_utc,
        min(inputs.governing_range.valid_until_utc, inputs.daily_zone.valid_until_utc),
        inputs.source,
        float(inputs.governing_range.low), float(inputs.governing_range.high),
        (GapEvidence("bearish", float(gap.lower), float(gap.upper), gap.candle_open_times_utc[-1],
                     gap.known_at_utc, gap.source, "M5", float(gap.associated_d)),))
