"""Deterministic volatility / market-conditions calculations (Task 4).

Pure functions over closed candles (architecture §11, decisions D-f):
ATR(14) reuses the existing `trading.indicators.atr` exactly — no substitute
calculation. The classification reference is the median of ATR(14) values
computed at each of the trailing 100 closed M5 bars; `relative_atr_m5` is
the latest ATR(14) divided by that median. Bands are the approved
*provisional* thresholds (D-f): ``<0.7 suppressed``, ``0.7–1.3 normal``,
``1.3–2.0 elevated``, ``>2.0 abnormal`` — originating labels "unusually low /
normal / elevated / unusually high". They classify context for later
analysis only; nothing here gates, delays, or influences any trade.

No MT5 access, no database, no I/O in the pure layer. `snapshot_from_stream`
only copies lists out of a scanner-owned `BarsStream` the caller already has.
"""
from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta
from typing import Callable, Mapping, Sequence

from trading import time_utils as tu
from trading.indicators import atr as _indicators_atr

from .contracts import MarketConditions

ATR_PERIOD = 14
REFERENCE_POINTS = 100
#: ATR(14) needs 14 bars; the 100th reference point needs 100 bars beyond it.
MIN_M5_BARS = ATR_PERIOD + REFERENCE_POINTS - 1  # 113
STALE_AFTER_MINUTES = 15  # §11: >15 min since last M5 close ⇒ stale
TIMEFRAME_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "H1": 60}

LABEL_SUPPRESSED = "suppressed"
LABEL_NORMAL = "normal"
LABEL_ELEVATED = "elevated"
LABEL_ABNORMAL = "abnormal"

SNAPSHOT_BARS = {"M1": 200, "M5": 220, "M15": 120, "H1": 120}


def classify(relative_atr: float) -> str:
    """Provisional D-f bands. Boundaries: 0.7 and 1.3 are normal, 2.0 elevated."""
    if relative_atr < 0.7:
        return LABEL_SUPPRESSED
    if relative_atr <= 1.3:
        return LABEL_NORMAL
    if relative_atr <= 2.0:
        return LABEL_ELEVATED
    return LABEL_ABNORMAL


def _is_valid_ohlc(c) -> bool:
    try:
        o, h, l, cl = float(c.open), float(c.high), float(c.low), float(c.close)
    except (TypeError, ValueError, AttributeError):
        return False
    if not all(math.isfinite(v) for v in (o, h, l, cl)):
        return False
    if o <= 0 or h <= 0 or l <= 0 or cl <= 0:
        return False
    return h >= max(o, cl) and l <= min(o, cl) and h >= l


def clean_candles(candles: Sequence, timeframe_minutes: int,
                  now_utc: datetime) -> tuple[list, dict]:
    """Sort, de-duplicate and validate candles; exclude still-forming bars.

    Returns (valid_closed_candles, provenance_counts). A candle counts as
    closed only when `t_utc + timeframe <= now_utc`. Duplicates keep the
    first occurrence per timestamp. Invalid OHLC rows are dropped, counted.
    """
    stats = {"input": len(candles), "forming_excluded": 0,
             "invalid_dropped": 0, "duplicates_dropped": 0}
    timed = []
    for c in candles:
        t = getattr(c, "t_utc", None)
        if not isinstance(t, datetime):
            stats["invalid_dropped"] += 1
            continue
        timed.append(c)
    timed.sort(key=lambda c: c.t_utc)
    valid: list = []
    seen: set[datetime] = set()
    span = timedelta(minutes=timeframe_minutes)
    for c in timed:
        if c.t_utc in seen:
            stats["duplicates_dropped"] += 1
            continue
        seen.add(c.t_utc)
        if c.t_utc + span > now_utc:      # still forming — never measured
            stats["forming_excluded"] += 1
            continue
        if not _is_valid_ohlc(c):
            stats["invalid_dropped"] += 1
            continue
        valid.append(c)
    stats["valid"] = len(valid)
    return valid, stats


def atr_at(candles: Sequence, end_index: int, period: int = ATR_PERIOD) -> float:
    """ATR(14) ending at `end_index`, via the existing indicators.atr."""
    window = list(candles[max(0, end_index - period + 1):end_index + 1])
    return float(_indicators_atr(window, period))


def atr_series(candles: Sequence, period: int = ATR_PERIOD) -> list[float | None]:
    """ATR(14) at every bar (None until enough history exists)."""
    return [atr_at(candles, i, period) if i >= period - 1 else None
            for i in range(len(candles))]


def _tf_atr(candles: Sequence) -> float | None:
    if len(candles) < ATR_PERIOD:
        return None
    value = atr_at(candles, len(candles) - 1)
    return value if value and math.isfinite(value) and value > 0 else None


def compute_market_conditions(
        asset: str, candles_by_tf: Mapping[str, Sequence], *,
        now_utc: datetime, spread_points: float | None = None) -> MarketConditions:
    """Compute one snapshot from closed candles per timeframe.

    `candles_by_tf` maps timeframe keys ("M1"/"M5"/"M15"/"H1") to closed
    candle sequences. Classification uses M5 only (per §11); other
    timeframes contribute their ATR(14) informatively. Missing/zero ATR is
    reported as absent evidence, never as a measurement.
    """
    cleaned: dict[str, list] = {}
    provenance: dict[str, dict] = {}
    for tf, minutes in TIMEFRAME_MINUTES.items():
        raw = list(candles_by_tf.get(tf, ()) or ())
        valid, stats = clean_candles(raw, minutes, now_utc)
        cleaned[tf] = valid
        provenance[tf] = stats

    atr_by_tf = {tf: _tf_atr(cleaned[tf]) for tf in TIMEFRAME_MINUTES}
    m5 = cleaned["M5"]
    as_of = m5[-1].t_utc if m5 else None
    detail = {
        "atr_period": ATR_PERIOD,
        "reference_points": REFERENCE_POINTS,
        "reference_statistic": "median_of_trailing_atr14",
        "bands_provisional_d_f": {"suppressed": "<0.7", "normal": "0.7-1.3",
                                  "elevated": "1.3-2.0", "abnormal": ">2.0"},
        "candles": provenance,
    }

    def _result(status, relative=None, label=None, expansion=None):
        return MarketConditions(
            asset=asset, computed_at_utc=now_utc, as_of_candle_utc=as_of,
            atr_by_tf=atr_by_tf, relative_atr_m5=relative,
            volatility_label=label, range_expansion=expansion,
            spread_points=spread_points, status=status, detail=detail)

    if not m5:
        return _result("unavailable")
    if provenance["M5"]["invalid_dropped"] and len(m5) < MIN_M5_BARS:
        return _result("invalid_data")
    last_close = m5[-1].t_utc + timedelta(minutes=5)
    if now_utc - last_close > timedelta(minutes=STALE_AFTER_MINUTES):
        detail["stale_after_minutes"] = STALE_AFTER_MINUTES
        return _result("stale")
    if len(m5) < MIN_M5_BARS:
        detail["required_m5_bars"] = MIN_M5_BARS
        return _result("insufficient_data")

    series = atr_series(m5)
    current = series[-1]
    reference_points = [v for v in series if v is not None][-REFERENCE_POINTS:]
    detail["reference_points_used"] = len(reference_points)
    if current is None or not math.isfinite(current) or current <= 0:
        return _result("unavailable")
    median_ref = statistics.median(reference_points)
    detail["reference_median_atr14_m5"] = median_ref
    if not median_ref or not math.isfinite(median_ref) or median_ref <= 0:
        return _result("unavailable")  # zero reference is not a measurement
    relative = current / median_ref
    last_range = float(m5[-1].high) - float(m5[-1].low)
    expansion = (last_range / current) if current > 0 else None
    return _result("ok", relative=relative, label=classify(relative),
                   expansion=expansion)


def relative_atr_series(candles: Sequence, *,
                        now_utc: datetime | None = None) -> list[float]:
    """Rolling relative-ATR values over one M5 series (distribution analysis).

    Each value uses only data up to that bar (no look-ahead): ATR(14) at bar
    i over the median of the trailing 100 ATR(14) values ending at i.
    """
    now = now_utc or tu.now_utc()
    valid, _ = clean_candles(list(candles), 5, now)
    series = atr_series(valid)
    out: list[float] = []
    history: list[float] = []
    for value in series:
        if value is None:
            continue
        history.append(value)
        if len(history) >= REFERENCE_POINTS:
            median_ref = statistics.median(history[-REFERENCE_POINTS:])
            if median_ref and median_ref > 0 and value > 0:
                out.append(value / median_ref)
    return out


def snapshot_from_stream(stream, *, timeframes=("M5", "H1", "M1")) -> dict[str, list]:
    """Copy recent closed candles out of a scanner-owned BarsStream.

    Read-only: lists are sliced (candle objects are shared but never
    mutated). The caller must own the stream in-process — this helper never
    opens MT5 and is never called from a Flask request thread.
    """
    out: dict[str, list] = {}
    for tf in timeframes:
        try:
            series = stream.tf(tf)
        except Exception:
            series = []
        out[tf] = list(series[-SNAPSHOT_BARS.get(tf, 200):])
    return out


class VolatilityService:
    """Compute + persist snapshots. The only writer is the caller's thread."""

    def __init__(self, repo, *, now_fn: Callable[[], datetime] = tu.now_utc):
        self.repo = repo
        self._now = now_fn

    def snapshot_and_store(self, asset: str, candles_by_tf: Mapping[str, Sequence],
                           *, spread_points: float | None = None) -> MarketConditions:
        conditions = compute_market_conditions(
            asset, candles_by_tf, now_utc=self._now(),
            spread_points=spread_points)
        self.repo.save_market_condition_snapshot(conditions.as_row_fields())
        return conditions
