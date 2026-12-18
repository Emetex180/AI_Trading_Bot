"""Deterministic market-regime analysis (Phase 4 Task 3).

Pure functions over closed candles: no MT5, network, database or filesystem
I/O. Everything here only *describes* observable market conditions; nothing
is a trade signal, a filter, or a profitability claim, and nothing can change
how Models 1–3 trade.

Reuse
-----
* True Range / ATR(14) and its rolling series: ``market_intelligence.volatility``
  (which itself calls ``trading.indicators.atr``).
* Volatility bands: ``market_intelligence.volatility.classify``
  (``relative ATR = ATR(14) / median of trailing ATR(14) values``).
* Swing highs/lows: ``trading.liquidity.find_swings``.
* Sessions, New York clock and calendar: ``trading.sessions`` /
  ``trading.time_utils`` (``CORE_SESSIONS`` is the single definition).
* UTC-aligned bucket keys: ``trading.bars.epoch_minute``.

No-lookahead guarantee
----------------------
A classification at bar ``i`` (open time ``t``) uses only bars ``0..i`` —
the bar is closed at ``t + timeframe``. Every rolling reference window ends
at ``i``; swing pivots only count once their right-hand ``SWING_LOOKBACK``
candles are closed. Higher timeframes are aggregated from closed M1 bars and
a bucket is released only when complete (or explicitly marked incomplete and
excluded), so a partially formed bucket never contributes.

Regime precedence (first match wins, evaluated at the close of one bar):
1. volatility expansion  — ATR(14) >= 1.25x its value 10 bars earlier;
2. volatility contraction— ATR(14) <= 0.80x its value 10 bars earlier;
3. trending              — 20-bar efficiency ratio >= 0.45 and |displacement| >= 1.5 ATR
                           (the volatility level is still reported alongside);
4. high volatility       — relative ATR > 1.3 and change is not expanding/contracting;
5. low volatility        — relative ATR < 0.7 and change is not expanding/contracting;
6. ranging               — efficiency ratio <= 0.30 and |displacement| < 1.0 ATR;
7. unclear / mixed       — none of the above.

Trending outranks the volatility-level labels so a directional market with
elevated relative ATR is described as Trending with its volatility level
reported alongside (the spec's own example), while volatility expansion /
contraction still take precedence as the dominant observable event.

Every threshold is a documented engineering default, not an optimised
trading parameter; see docs/PHASE_4_TASK_3_MARKET_INTELLIGENCE.md.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache

from trading import sessions as sess
from trading import time_utils as tu
from trading.bars import Candle, epoch_minute, make_candle
from trading.liquidity import find_swings

from ..volatility import (
    ATR_PERIOD, REFERENCE_POINTS, atr_series, classify as classify_volatility,
    clean_candles,
)
from .contracts import (
    REGIME_HIGH_VOLATILITY, REGIME_LABELS, REGIME_LOW_VOLATILITY,
    REGIME_RANGING, REGIME_TRENDING, REGIME_UNCLEAR,
    REGIME_VOLATILITY_CONTRACTION, REGIME_VOLATILITY_EXPANSION, REGIMES,
    SESSION_OUTSIDE_KEY, STATUS_INCOMPLETE, STATUS_INSUFFICIENT,
    STATUS_INVALID, STATUS_MISSING, STATUS_STALE, STATUS_VALID,
)

# --------------------------------------------------------------------------- #
# Timeframes (handled independently; never mixed)
# --------------------------------------------------------------------------- #
TIMEFRAME_MINUTES: dict[str, int] = {"M1": 1, "M5": 5, "M15": 15, "H1": 60,
                                     "H4": 240}
TIMEFRAMES: tuple[str, ...] = ("M1", "M5", "M15", "H1", "H4")
#: Sessions are whole NY-clock hours; a bar can be attributed to one session
#: only when its period divides an hour (so the bar lies wholly inside it).
SESSION_TIMEFRAMES: tuple[str, ...] = ("M1", "M5", "M15", "H1")

# --------------------------------------------------------------------------- #
# Documented engineering defaults (not optimised trading parameters)
# --------------------------------------------------------------------------- #
#: Trailing ATR(14) values required before a relative-volatility level is
#: computed (the reference is the median of up to REFERENCE_POINTS values).
MIN_REFERENCE_POINTS = 20
#: Bars of ATR history needed for both the relative-ATR reference and the
#: expansion/contraction change window.
VOLATILITY_CHANGE_BARS = 10
#: Bars in the directional-movement / displacement lookback.
TREND_LOOKBACK_BARS = 20
#: Directional tests (20-bar close-to-close move):
TREND_ER_THRESHOLD = 0.45       # efficiency ratio (|net move| / price path)
TREND_DISPLACEMENT_ATR = 1.5    # |net move| in current ATR(14) units
RANGE_ER_THRESHOLD = 0.30
RANGE_DISPLACEMENT_ATR = 1.0
#: ATR change over VOLATILITY_CHANGE_BARS bars.
EXPANSION_RATIO = 1.25
CONTRACTION_RATIO = 0.80
#: Volatility levels derived from the Phase 3 relative-ATR bands
#: (``volatility.classify``: suppressed <0.7, normal 0.7-1.3, elevated
#: 1.3-2.0, abnormal >2.0): suppressed -> low, normal -> normal,
#: elevated/abnormal -> high.
VOLATILITY_HIGH_ABOVE = 1.3
VOLATILITY_LOW_BELOW = 0.7
#: Swing pivot lookback on each side (``liquidity.find_swings`` default).
SWING_LOOKBACK = 3
#: Swing structure (counts and the last/previous confirmed pivots) describes a
#: bounded recent window ending at the classified bar, so the statement is
#: about recent structure and is independent of how far the loaded history
#: reaches back.
STRUCTURE_WINDOW_BARS = 120
#: Bars required before any classification: ATR(14) plus enough trailing ATR
#: values for its reference median, plus the directional lookback (the last
#: is the binding one: 20 + 1).
MIN_BARS = max(ATR_PERIOD, ATR_PERIOD + MIN_REFERENCE_POINTS - 1,
               TREND_LOOKBACK_BARS + 1)
#: A timeframe is stale when the last closed bar ended more than this many
#: bars before the evaluation instant.
STALE_AFTER_BARS = 3
#: Session aggregates are only reported with at least this many bars.
SESSION_MIN_BARS = 10


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _r(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    if not math.isfinite(value):
        return None
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0 else rounded


def _bar_close(t_utc: datetime, tf_minutes: int) -> datetime:
    return t_utc + timedelta(minutes=tf_minutes)


# --------------------------------------------------------------------------- #
# Aggregation of closed M1 bars into a higher timeframe (complete buckets only)
# --------------------------------------------------------------------------- #
def aggregate_complete(m1: list[Candle], tf_minutes: int, *,
                       as_of_utc: datetime) -> tuple[list[Candle], dict]:
    """Aggregate closed M1 bars into ``tf_minutes`` buckets, without lookahead.

    A bucket is emitted only when every one of its ``tf_minutes`` M1 bars is
    present *and* the bucket has closed by ``as_of_utc``. Buckets with missing
    minutes are counted as ``incomplete`` and excluded — never interpolated.
    Buckets still forming at ``as_of_utc`` are counted separately.
    """
    stats = {"buckets_seen": 0, "complete": 0, "incomplete": 0,
             "forming_excluded": 0, "incomplete_bucket_starts": []}
    if tf_minutes == 1:
        stats["complete"] = len(m1)
        return list(m1), stats
    buckets: dict[int, list[Candle]] = {}
    starts: dict[int, datetime] = {}
    for candle in m1:
        key = epoch_minute(candle.t_utc) // tf_minutes * tf_minutes
        if key not in buckets:
            buckets[key] = []
            starts[key] = datetime(1970, 1, 1) + timedelta(minutes=key)
        buckets[key].append(candle)
    out: list[Candle] = []
    for key in sorted(buckets):
        start = starts[key]
        stats["buckets_seen"] += 1
        if start + timedelta(minutes=tf_minutes) > as_of_utc:
            stats["forming_excluded"] += 1
            continue
        group = buckets[key]
        if len(group) < tf_minutes:
            stats["incomplete"] += 1
            if len(stats["incomplete_bucket_starts"]) < 20:
                stats["incomplete_bucket_starts"].append(start)
            continue
        out.append(make_candle(
            start, group[0].open, max(c.high for c in group),
            min(c.low for c in group), group[-1].close,
            sum(max(0, int(c.volume or 0)) for c in group)))
    stats["complete"] = len(out)
    return out, stats


# --------------------------------------------------------------------------- #
# Gap detection and session attribution (existing NY-clock definitions)
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=262144)
def session_key_for_utc(utc_dt: datetime) -> str:
    """Session key of the NY instant, or ``outside_session``.

    Uses the single shared definition in ``trading.sessions`` and the
    Mon–Fri trading calendar, via ``trading.time_utils``.
    """
    ny = tu.utc_to_ny(utc_dt)
    if not sess.is_trading_day(ny):
        return SESSION_OUTSIDE_KEY
    window = sess.primary_session(tu.minute_of_day(ny))
    return window.key if window is not None else SESSION_OUTSIDE_KEY


def detect_gaps(valid_m1: list[Candle]) -> dict:
    """Missing-minute accounting between consecutive valid M1 bars.

    Missing slots that fall on a weekday inside a core session are
    ``within_session`` (potential feed/data loss); all others are
    ``outside_session`` (overnight/weekend closures) — neither is filled.
    """
    missing_minutes = 0
    within = 0
    outside = 0
    gaps = 0
    max_gap = 0
    first_gap_at = None
    for prev, nxt in zip(valid_m1, valid_m1[1:]):
        delta = int(round((nxt.t_utc - prev.t_utc).total_seconds() / 60.0))
        if delta <= 1:
            continue
        slots = delta - 1
        gaps += 1
        missing_minutes += slots
        max_gap = max(max_gap, slots)
        if first_gap_at is None:
            first_gap_at = prev.t_utc + timedelta(minutes=1)
        for k in range(1, slots + 1):
            if session_key_for_utc(prev.t_utc + timedelta(minutes=k)) != SESSION_OUTSIDE_KEY:
                within += 1
            else:
                outside += 1
    return {"gaps": gaps, "missing_minutes": missing_minutes,
            "within_session_missing_minutes": within,
            "outside_session_missing_minutes": outside,
            "max_gap_minutes": max_gap, "first_gap_at_utc": first_gap_at}


# --------------------------------------------------------------------------- #
# Feature / classification series (strictly causal per bar)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class BarFeatures:
    """Everything known about one bar's market context at its close."""

    index: int
    t_utc: datetime
    close_time_utc: datetime
    close: float
    atr: float | None
    reference_points: int
    reference_atr_median: float | None
    relative_atr: float | None
    volatility_label: str | None
    volatility_level: str | None
    atr_change_ratio: float | None
    volatility_change: str | None
    net_change: float | None
    price_path: float | None
    efficiency_ratio: float | None
    displacement_atr: float | None
    trend_state: str | None
    trend_direction: str | None
    recent_high: float | None
    recent_low: float | None
    consolidation_range_atr: float | None
    structure: dict
    regime: str | None
    unavailable_reason: str | None


def _empty_structure() -> dict:
    return {
        "swing_lookback": SWING_LOOKBACK,
        "window_bars": STRUCTURE_WINDOW_BARS,
        "swings_high_count": 0,
        "swings_low_count": 0,
        "last_swing_high": None,
        "prev_swing_high": None,
        "last_swing_low": None,
        "prev_swing_low": None,
        "higher_high": None,
        "higher_low": None,
        "structure_bias": "insufficient_swings",
    }


def _median(values: list[float]) -> float:
    """Median of a non-empty float list (same result as statistics.median)."""
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _volatility_level(relative_atr: float | None) -> tuple[str | None, str | None]:
    """Phase 3 band label and the three-level description it maps to."""
    if relative_atr is None:
        return None, None
    label = classify_volatility(relative_atr)
    if relative_atr > VOLATILITY_HIGH_ABOVE:
        level = "high"
    elif relative_atr < VOLATILITY_LOW_BELOW:
        level = "low"
    else:
        level = "normal"
    return label, level


def compute_feature_series(bars: list[Candle], tf_minutes: int, *,
                           atrs: list[float | None] | None = None,
                           structure_indices: set[int] | None = None
                           ) -> list[BarFeatures]:
    """One causal :class:`BarFeatures` per bar (index 0..n-1).

    ``atrs`` may carry a precomputed ``atr_series`` for the same bars.
    ``structure_indices`` limits the (per-bar) swing-structure preview to the
    listed bar indexes; ``None`` computes it for every bar.
    """
    n = len(bars)
    if n == 0:
        return []
    if atrs is None:
        atrs = atr_series(bars, ATR_PERIOD)
    closes = [float(c.close) for c in bars]
    # prefix[i] = sum_{k=1..i} |close_k - close_{k-1}|
    prefix = [0.0] * n
    for i in range(1, n):
        prefix[i] = prefix[i - 1] + abs(closes[i] - closes[i - 1])

    # Confirmed swings: ``find_swings`` only returns pivots that already have
    # SWING_LOOKBACK candles on each side; pivot j is confirmed once bar
    # j + SWING_LOOKBACK has closed.
    raw_swings = find_swings(bars, lookback=SWING_LOOKBACK)
    swing_ptr = 0
    highs: list = []
    lows: list = []

    def _swing_info(swing) -> dict:
        return {
            "price": _r(swing.price),
            "bar_open_utc": bars[swing.index].t_utc,
            "confirmed_at_utc": _bar_close(
                bars[swing.index + SWING_LOOKBACK].t_utc, tf_minutes),
        }

    def _structure(at_index: int) -> dict:
        info = _empty_structure()
        info["window_bars"] = STRUCTURE_WINDOW_BARS
        first_allowed = at_index - STRUCTURE_WINDOW_BARS + 1
        recent_highs = [s for s in highs if s.index >= first_allowed]
        recent_lows = [s for s in lows if s.index >= first_allowed]
        info["swings_high_count"] = len(recent_highs)
        info["swings_low_count"] = len(recent_lows)
        if recent_highs:
            info["last_swing_high"] = _swing_info(recent_highs[-1])
        if len(recent_highs) >= 2:
            info["prev_swing_high"] = _swing_info(recent_highs[-2])
        if recent_lows:
            info["last_swing_low"] = _swing_info(recent_lows[-1])
        if len(recent_lows) >= 2:
            info["prev_swing_low"] = _swing_info(recent_lows[-2])
        if len(recent_highs) >= 2 and len(recent_lows) >= 2:
            higher_high = recent_highs[-1].price > recent_highs[-2].price
            higher_low = recent_lows[-1].price > recent_lows[-2].price
            lower_high = recent_highs[-1].price < recent_highs[-2].price
            lower_low = recent_lows[-1].price < recent_lows[-2].price
            info["higher_high"] = higher_high
            info["higher_low"] = higher_low
            if higher_high and higher_low:
                info["structure_bias"] = "higher_high_and_higher_low"
            elif lower_high and lower_low:
                info["structure_bias"] = "lower_high_and_lower_low"
            else:
                info["structure_bias"] = "mixed"
        return info

    out: list[BarFeatures] = []
    window: list[float] = []
    for i in range(n):
        # Confirmed pivots as of the close of bar i.
        while (swing_ptr < len(raw_swings)
               and raw_swings[swing_ptr].index + SWING_LOOKBACK <= i):
            swing = raw_swings[swing_ptr]
            (highs if swing.kind == "H" else lows).append(swing)
            swing_ptr += 1
        atr_value = atrs[i]
        atr_ok = atr_value is not None and math.isfinite(atr_value) and atr_value > 0
        atr_use = float(atr_value) if atr_ok else None

        # Rolling reference window: the last REFERENCE_POINTS ATR values up
        # to and including bar i (identical to a fresh slice + median).
        if atr_use is not None:
            window.append(atr_use)
            if len(window) > REFERENCE_POINTS:
                del window[0]
        ref_points = len(window)
        ref_median = None
        relative = None
        vol_label = None
        vol_level = None
        if ref_points >= MIN_REFERENCE_POINTS and atr_use is not None:
            median_value = _median(window)
            if median_value and median_value > 0:
                ref_median = float(median_value)
                relative = atr_use / ref_median
                vol_label, vol_level = _volatility_level(relative)

        change_ratio = None
        change_state = None
        j = i - VOLATILITY_CHANGE_BARS
        if j >= 0 and atr_use is not None:
            prior = atrs[j]
            if prior is not None and math.isfinite(prior) and prior > 0:
                change_ratio = atr_use / float(prior)
                if change_ratio >= EXPANSION_RATIO:
                    change_state = "expansion"
                elif change_ratio <= CONTRACTION_RATIO:
                    change_state = "contraction"
                else:
                    change_state = "stable"

        net_change = path = er = displacement = None
        trend_state = None
        direction = None
        recent_high = recent_low = consolidation = None
        if i >= TREND_LOOKBACK_BARS:
            net_change = closes[i] - closes[i - TREND_LOOKBACK_BARS]
            path = prefix[i] - prefix[i - TREND_LOOKBACK_BARS]
            er = (abs(net_change) / path) if path > 0 else 0.0
            if atr_use is not None:
                displacement = net_change / atr_use
            recent_slice = bars[i - TREND_LOOKBACK_BARS + 1:i + 1]
            recent_high = max(float(c.high) for c in recent_slice)
            recent_low = min(float(c.low) for c in recent_slice)
            if atr_use is not None:
                consolidation = (recent_high - recent_low) / atr_use
            if displacement is not None:
                if (er >= TREND_ER_THRESHOLD
                        and abs(displacement) >= TREND_DISPLACEMENT_ATR):
                    trend_state = "trending"
                    direction = "up" if net_change > 0 else "down"
                elif (er <= RANGE_ER_THRESHOLD
                      and abs(displacement) < RANGE_DISPLACEMENT_ATR):
                    trend_state = "ranging"
                else:
                    trend_state = "unclear"

        regime = None
        reason = None
        if atr_use is None:
            reason = "warmup_insufficient_history" if i < MIN_BARS - 1 else "zero_atr"
        elif relative is None:
            reason = ("warmup_insufficient_history" if i < MIN_BARS - 1
                      else "volatility_reference_unavailable")
        elif trend_state is None:
            reason = "warmup_insufficient_history"
        elif change_state == "expansion":
            regime = REGIME_VOLATILITY_EXPANSION
        elif change_state == "contraction":
            regime = REGIME_VOLATILITY_CONTRACTION
        elif trend_state == "trending":
            regime = REGIME_TRENDING
        elif vol_level == "high":
            regime = REGIME_HIGH_VOLATILITY
        elif vol_level == "low":
            regime = REGIME_LOW_VOLATILITY
        elif trend_state == "ranging":
            regime = REGIME_RANGING
        else:
            regime = REGIME_UNCLEAR

        out.append(BarFeatures(
            index=i, t_utc=bars[i].t_utc,
            close_time_utc=_bar_close(bars[i].t_utc, tf_minutes),
            close=closes[i], atr=_r(atr_use), reference_points=ref_points,
            reference_atr_median=_r(ref_median), relative_atr=_r(relative),
            volatility_label=vol_label, volatility_level=vol_level,
            atr_change_ratio=_r(change_ratio), volatility_change=change_state,
            net_change=_r(net_change), price_path=_r(path),
            efficiency_ratio=_r(er), displacement_atr=_r(displacement),
            trend_state=trend_state,
            trend_direction=direction if trend_state == "trending" else None,
            recent_high=_r(recent_high), recent_low=_r(recent_low),
            consolidation_range_atr=_r(consolidation),
            structure=(_structure(i) if (structure_indices is None
                                         or i in structure_indices)
                       else _empty_structure()),
            regime=regime,
            unavailable_reason=reason))
    return out


# --------------------------------------------------------------------------- #
# Observations ("why was this classification produced?")
# --------------------------------------------------------------------------- #
def build_observations(features: BarFeatures | None, *, status: str,
                       quality: dict, freshness: dict) -> tuple[str, ...]:
    """Plain-language, deterministic evidence statements for one timeframe."""
    lines: list[str] = []
    if status == STATUS_MISSING:
        lines.append("Classification unavailable: no closed bars are available "
                     "for this timeframe.")
        return tuple(lines)
    if status == STATUS_INVALID:
        lines.append("Classification unavailable: the source rows failed price "
                     "or timestamp validation.")
        return tuple(lines)
    if status == STATUS_INSUFFICIENT:
        lines.append(
            f"Classification unavailable: {quality.get('bars_used', 0)} closed "
            f"bar(s) available; at least {quality.get('required_bars', MIN_BARS)} "
            "are required for ATR(14), a 20-point volatility reference and a "
            "20-bar directional lookback.")
        return tuple(lines)
    if status == STATUS_STALE:
        lines.append(
            "Classification unavailable: data is stale — the last closed bar "
            f"ended {freshness.get('age_minutes')} minute(s) before the "
            f"evaluation instant (stale after "
            f"{freshness.get('stale_after_minutes')}).")
        return tuple(lines)
    if features is None or features.regime is None:
        lines.append(
            "Classification unavailable: "
            f"{features.unavailable_reason if features else 'no_features'}.")
        return tuple(lines)

    label = REGIME_LABELS.get(features.regime, features.regime)
    if features.regime == REGIME_TRENDING:
        lines.append(
            f"{label}: directional movement with sustained price displacement "
            f"({features.trend_direction}) — 20-bar efficiency ratio "
            f"{features.efficiency_ratio} (>= {TREND_ER_THRESHOLD}) and net "
            f"displacement {features.displacement_atr} ATR "
            f"(>= {TREND_DISPLACEMENT_ATR}).")
    elif features.regime == REGIME_RANGING:
        lines.append(
            f"{label}: price moved back and forth without sustained "
            f"displacement — 20-bar efficiency ratio "
            f"{features.efficiency_ratio} (<= {RANGE_ER_THRESHOLD}) and net "
            f"displacement {features.displacement_atr} ATR "
            f"(< {RANGE_DISPLACEMENT_ATR}).")
    elif features.regime == REGIME_VOLATILITY_EXPANSION:
        lines.append(
            f"{label}: ATR(14) is {features.atr_change_ratio}x its value "
            f"{VOLATILITY_CHANGE_BARS} bars earlier (expansion threshold >= "
            f"{EXPANSION_RATIO}).")
    elif features.regime == REGIME_VOLATILITY_CONTRACTION:
        lines.append(
            f"{label}: ATR(14) is {features.atr_change_ratio}x its value "
            f"{VOLATILITY_CHANGE_BARS} bars earlier (contraction threshold <= "
            f"{CONTRACTION_RATIO}).")
    elif features.regime == REGIME_HIGH_VOLATILITY:
        lines.append(
            f"{label}: relative ATR {features.relative_atr} is in the high "
            f"band (> {VOLATILITY_HIGH_ABOVE}; Phase 3 label "
            f"'{features.volatility_label}') and ATR change is not expanding "
            "or contracting.")
    elif features.regime == REGIME_LOW_VOLATILITY:
        lines.append(
            f"{label}: relative ATR {features.relative_atr} is in the low "
            f"band (< {VOLATILITY_LOW_BELOW}; Phase 3 label "
            f"'{features.volatility_label}') and ATR change is not expanding "
            "or contracting.")
    else:
        lines.append(
            f"{label}: none of the volatility-change, volatility-level, "
            f"trending or ranging conditions was met (efficiency ratio "
            f"{features.efficiency_ratio}, displacement "
            f"{features.displacement_atr} ATR, relative ATR "
            f"{features.relative_atr}, ATR change {features.atr_change_ratio}).")

    lines.append(
        f"Volatility: relative ATR {features.relative_atr} "
        f"(ATR(14) {features.atr} vs median of {features.reference_points} "
        f"trailing ATR values {features.reference_atr_median}); "
        f"level {features.volatility_level or 'unavailable'}; "
        f"ATR change over {VOLATILITY_CHANGE_BARS} bars "
        f"{features.atr_change_ratio} ({features.volatility_change or 'unavailable'}).")
    if features.trend_state is not None:
        direction = f" ({features.trend_direction})" if features.trend_direction else ""
        lines.append(
            f"Direction: 20-bar net change {features.net_change} "
            f"({features.efficiency_ratio} efficiency ratio, "
            f"{features.displacement_atr} ATR displacement) -> "
            f"{features.trend_state}{direction}.")
    bias = features.structure.get("structure_bias")
    if bias == "higher_high_and_higher_low":
        lines.append("Structure: confirmed swing highs and lows are rising "
                     "(higher high and higher low).")
    elif bias == "lower_high_and_lower_low":
        lines.append("Structure: confirmed swing highs and lows are falling "
                     "(lower high and lower low).")
    elif bias == "mixed":
        lines.append("Structure: confirmed swing highs and lows give mixed "
                     "signals.")
    else:
        lines.append("Structure: fewer than two confirmed swing highs and "
                     "two confirmed swing lows in the series.")
    if status == STATUS_INCOMPLETE:
        issues = ", ".join(quality.get("issues") or ()) or "integrity flags"
        lines.append(
            "Data quality: incomplete (" + issues + ") — the classification "
            "uses the available closed bars only; missing values were not "
            "filled.")
    else:
        lines.append("Data quality: valid for the evaluated window.")
    return tuple(lines)


# --------------------------------------------------------------------------- #
# Session behaviour
# --------------------------------------------------------------------------- #
def _session_bars(bars: list[Candle]) -> dict[str, list[Candle]]:
    grouped: dict[str, list[Candle]] = {}
    for candle in bars:
        grouped.setdefault(session_key_for_utc(candle.t_utc), []).append(candle)
    return grouped


def session_summaries(bars: list[Candle], tf_minutes: int,
                      atrs: list[float | None] | None = None
                      ) -> tuple[tuple[dict, ...], int]:
    """Per-session range/volatility/behaviour on one timeframe.

    Returns ``(summaries, outside_session_bars)``. Sessions come from
    ``trading.sessions.CORE_SESSIONS`` (no change to their definitions) and
    bar assignment uses the New York clock via ``trading.time_utils``.
    """
    from trading.sessions import CORE_SESSIONS

    if tf_minutes not in (1, 5, 15, 60):
        return (), 0
    grouped = _session_bars(bars)
    outside = len(grouped.get(SESSION_OUTSIDE_KEY, []))
    if atrs is None:
        atrs = atr_series(bars, ATR_PERIOD)
    atr_by_id = {id(c): (atrs[i] if i < len(atrs) else None)
                 for i, c in enumerate(bars)}
    all_ranges = [c.high - c.low for c in bars if c.high - c.low > 0]
    overall_mean_range = (sum(all_ranges) / len(all_ranges)) if all_ranges else None
    summaries = []
    for window in CORE_SESSIONS:
        candles = grouped.get(window.key, [])
        enough = len(candles) >= SESSION_MIN_BARS
        item = {
            "key": window.key, "label": window.label,
            "window_ny": window.range_12h,
            "start_ny": window.start_hhmm, "end_ny": window.end_hhmm,
            "bars": len(candles), "sufficient": enough,
            "status": "ok" if enough else "insufficient_data",
            "mean_range": None, "median_range": None, "mean_range_atr": None,
            "range_ratio_vs_overall": None, "up_bar_fraction": None,
            "body_to_range_ratio": None,
        }
        if enough:
            ranges = [c.high - c.low for c in candles]
            mean_range = sum(ranges) / len(ranges)
            ratios = []
            body_ratios = []
            ups = 0
            for c in candles:
                rng = c.high - c.low
                if c.close > c.open:
                    ups += 1
                if rng > 0:
                    body_ratios.append(abs(c.close - c.open) / rng)
                a = atr_by_id.get(id(c))
                if a is not None and a > 0:
                    ratios.append(rng / a)
            item.update({
                "mean_range": _r(mean_range),
                "median_range": _r(statistics.median(ranges)),
                "mean_range_atr": _r(sum(ratios) / len(ratios)) if ratios else None,
                "range_ratio_vs_overall": (
                    _r(mean_range / overall_mean_range)
                    if overall_mean_range and overall_mean_range > 0 else None),
                "up_bar_fraction": _r(ups / len(candles)),
                "body_to_range_ratio": (
                    _r(sum(body_ratios) / len(body_ratios))
                    if body_ratios else None),
            })
        summaries.append(item)
    return tuple(summaries), outside


# --------------------------------------------------------------------------- #
# One timeframe context
# --------------------------------------------------------------------------- #
def validate_m1(m1_candles: list[Candle], as_of_utc: datetime, *,
                source_dropped: dict | None = None) -> dict:
    """Clean, sort, de-duplicate and validate the source M1 series (cached).

    ``source_dropped`` carries parse-time accounting from the data loader
    (rows skipped as unparseable, price-invalid or timestamp-inconsistent), so
    a source that lost rows before validation still reports them.
    """
    valid_m1, stats = clean_candles(list(m1_candles or []), 1, as_of_utc)
    dropped = dict(source_dropped or {})
    return {
        "input_rows": stats["input"],
        "valid_m1": len(valid_m1),
        "invalid_dropped": stats["invalid_dropped"],
        "duplicates_dropped": stats["duplicates_dropped"],
        "forming_excluded": stats["forming_excluded"],
        "source_parse_invalid": int(dropped.get("parse_invalid", 0)),
        "source_unparseable_timestamps": int(
            dropped.get("unparseable_timestamps", 0)),
        "source_timestamp_mismatch": int(dropped.get("timestamp_mismatch", 0)),
        "gaps": detect_gaps(valid_m1),
        "valid_m1_candles": valid_m1,
    }


def analyze_timeframe(asset: str, timeframe: str, m1_candles: list[Candle], *,
                      as_of_utc: datetime,
                      validation: dict | None = None,
                      include_features_history: bool = True
                      ) -> tuple[dict, list[Candle], list[BarFeatures], dict]:
    """Validate, aggregate and classify one timeframe for one asset.

    ``m1_candles`` is the shared M1 source; each timeframe is aggregated and
    classified independently (no cross-timeframe mixing). Returns
    ``(context_dict, bars, features, extra)`` where ``context_dict`` matches
    the :class:`~market_intelligence.regime.contracts.TimeframeContext`
    fields (datetimes are attached by the service layer).
    """
    if timeframe not in TIMEFRAME_MINUTES:
        raise ValueError(f"Unsupported timeframe: {timeframe!r}")
    tf_minutes = TIMEFRAME_MINUTES[timeframe]

    if validation is None:
        validation = validate_m1(m1_candles, as_of_utc)
    valid_m1: list[Candle] = validation["valid_m1_candles"]
    stats_invalid = int(validation.get("invalid_dropped", 0))
    stats_dups = int(validation.get("duplicates_dropped", 0))
    gaps = validation.get("gaps") or {}
    raw_loaded = int(validation.get("input_rows", 0))

    if timeframe == "M1":
        bars = list(valid_m1)
        agg = {"buckets_seen": len(bars), "complete": len(bars),
               "incomplete": 0, "forming_excluded": 0,
               "incomplete_bucket_starts": []}
    else:
        bars, agg = aggregate_complete(valid_m1, tf_minutes, as_of_utc=as_of_utc)

    required = MIN_BARS
    issues: list[str] = []
    if stats_dups:
        issues.append(f"duplicate_m1_timestamps_dropped:{stats_dups}")
    if stats_invalid:
        issues.append(f"invalid_m1_rows_dropped:{stats_invalid}")
    source_dropped = (int(validation.get("source_parse_invalid", 0))
                      + int(validation.get("source_unparseable_timestamps", 0))
                      + int(validation.get("source_timestamp_mismatch", 0)))
    if source_dropped:
        issues.append(f"source_rows_dropped_at_parse:{source_dropped}")
    if gaps.get("within_session_missing_minutes"):
        issues.append("missing_m1_minutes_within_trading_sessions:"
                      f"{gaps['within_session_missing_minutes']}")
    if agg.get("incomplete"):
        issues.append(f"incomplete_timeframe_buckets_excluded:{agg['incomplete']}")

    last_close = _bar_close(bars[-1].t_utc, tf_minutes) if bars else None
    stale_after = tf_minutes * STALE_AFTER_BARS
    age_minutes = ((as_of_utc - last_close).total_seconds() / 60.0
                   if last_close is not None else None)
    is_stale = age_minutes is not None and age_minutes > stale_after

    # ---- Data-quality status (documented precedence) -------------------- #
    unavailable_reason = None
    if not valid_m1:
        if stats_invalid > 0:
            status, unavailable_reason = STATUS_INVALID, "invalid_source_rows"
        else:
            status, unavailable_reason = STATUS_MISSING, "no_closed_bars"
    elif len(bars) < required:
        status, unavailable_reason = STATUS_INSUFFICIENT, "insufficient_history"
    elif is_stale:
        status, unavailable_reason = STATUS_STALE, "stale_data"
    elif issues:
        status = STATUS_INCOMPLETE
    else:
        status = STATUS_VALID

    atrs = atr_series(bars, ATR_PERIOD) if bars else []
    if not bars:
        features = []
    elif include_features_history:
        features = compute_feature_series(
            bars, tf_minutes, atrs=atrs, structure_indices={len(bars) - 1})
    else:
        # Current-condition mode: the last bar's features only depend on the
        # trailing window below, so the identical causal calculation runs on a
        # tail slice (keeps the result bit-for-bit equal to the full series).
        tail_len = max(REFERENCE_POINTS + ATR_PERIOD + TREND_LOOKBACK_BARS
                       + SWING_LOOKBACK + 5,
                       STRUCTURE_WINDOW_BARS + 2 * SWING_LOOKBACK + 5)
        start = max(0, len(bars) - tail_len)
        tail_bars = bars[start:]
        tail_atrs = atrs[start:]
        tail_features = compute_feature_series(
            tail_bars, tf_minutes, atrs=tail_atrs,
            structure_indices={len(tail_bars) - 1})
        features = [f for f in tail_features if f.index == len(tail_bars) - 1]
    last = features[-1] if features else None
    if status in (STATUS_VALID, STATUS_INCOMPLETE):
        if last is None or last.regime is None:
            unavailable_reason = (last.unavailable_reason if last else
                                  "no_features") or "unclassified"
            classification_available = False
        else:
            classification_available = True
    else:
        classification_available = False

    # ---- Per-timeframe quality and freshness ---------------------------- #
    quality = {
        "status": status,
        "bars_used": len(bars),
        "required_bars": required,
        "complete_buckets": agg.get("complete", 0),
        "incomplete_buckets": agg.get("incomplete", 0),
        "forming_buckets_excluded": agg.get("forming_excluded", 0),
        "incomplete_bucket_starts": list(agg.get("incomplete_bucket_starts") or ()),
        "source_input_rows": raw_loaded,
        "valid_m1_bars": len(valid_m1),
        "invalid_rows_dropped": stats_invalid,
        "source_rows_dropped_at_parse": source_dropped,
        "duplicate_timestamps_dropped": stats_dups,
        "forming_m1_excluded": int(validation.get("forming_excluded", 0)),
        "gaps": int(gaps.get("gaps", 0)),
        "missing_m1_minutes": int(gaps.get("missing_minutes", 0)),
        "within_session_missing_m1_minutes": int(
            gaps.get("within_session_missing_minutes", 0)),
        "outside_session_missing_m1_minutes": int(
            gaps.get("outside_session_missing_minutes", 0)),
        "max_gap_m1_minutes": int(gaps.get("max_gap_minutes", 0)),
        "issues": issues,
        "missing_values_filled": False,
        "unavailable_reason": unavailable_reason,
    }
    freshness = {
        "as_of_utc": as_of_utc,
        "last_bar_close_utc": last_close,
        "age_minutes": _r(age_minutes, 3),
        "stale_after_minutes": stale_after,
        "stale_after_bars": STALE_AFTER_BARS,
        "is_stale": bool(is_stale),
    }
    if status == STATUS_INCOMPLETE:
        quality["limitations"] = [
            "classification_uses_incomplete_data_limitation_disclosed"]
    else:
        quality["limitations"] = []

    sessions_summary, outside = session_summaries(bars, tf_minutes, atrs)
    if tf_minutes not in (1, 5, 15, 60):
        quality["session_breakdown"] = "not_applicable"
        quality["limitations"] = list(quality["limitations"]) + [
            "session_breakdown_not_applicable_to_timeframe"]
    else:
        quality["session_breakdown"] = "computed"

    metrics: dict = {
        "bars": len(bars),
        "first_bar_utc": bars[0].t_utc if bars else None,
        "last_bar_utc": bars[-1].t_utc if bars else None,
        "last_close": _r(bars[-1].close) if bars else None,
        "atr_period": ATR_PERIOD,
        "atr": last.atr if last else None,
        "atr_pct_of_price": (
            _r(last.atr / last.close * 100.0)
            if last and last.atr is not None and last.close else None),
        "reference_points": last.reference_points if last else 0,
        "reference_window": REFERENCE_POINTS,
        "minimum_reference_points": MIN_REFERENCE_POINTS,
        "reference_atr_median": last.reference_atr_median if last else None,
        "relative_atr": last.relative_atr if last else None,
        "volatility_label_phase3": last.volatility_label if last else None,
        "volatility_level": last.volatility_level if last else None,
        "atr_change_bars": VOLATILITY_CHANGE_BARS,
        "atr_change_ratio": last.atr_change_ratio if last else None,
        "volatility_change": last.volatility_change if last else None,
        "trend_lookback_bars": TREND_LOOKBACK_BARS,
        "net_change": last.net_change if last else None,
        "net_change_pct": (
            _r(last.net_change / (last.close - last.net_change) * 100.0)
            if last and last.net_change is not None
            and (last.close - last.net_change) else None),
        "price_path": last.price_path if last else None,
        "efficiency_ratio": last.efficiency_ratio if last else None,
        "displacement_atr": last.displacement_atr if last else None,
        "trend_state": last.trend_state if last else None,
        "recent_high": last.recent_high if last else None,
        "recent_low": last.recent_low if last else None,
        "consolidation_range_atr": last.consolidation_range_atr if last else None,
        "last_bar_range": (
            _r(bars[-1].high - bars[-1].low) if bars else None),
        "range_expansion": (
            _r((bars[-1].high - bars[-1].low) / last.atr)
            if bars and last and last.atr else None),
    }
    structure = dict(last.structure) if last else _empty_structure()

    context = {
        "asset": asset, "timeframe": timeframe, "status": status,
        "classification_available": classification_available,
        "regime": (last.regime if classification_available and last else None),
        "regime_label": (REGIME_LABELS.get(last.regime)
                         if classification_available and last else None),
        "trend_direction": (
            last.trend_direction
            if classification_available and last and last.regime == REGIME_TRENDING
            else None),
        "volatility_label": (last.volatility_level if last else None),
        "unavailable_reason": (None if classification_available
                               else unavailable_reason),
        "observations": build_observations(
            last, status=status, quality=quality, freshness=freshness),
        "metrics": metrics, "structure": structure, "data_quality": quality,
        "sessions": sessions_summary, "outside_session_bars": outside,
        "as_of_utc": as_of_utc, "last_bar_close_utc": last_close,
        "freshness": freshness,
    }
    extra = {"validation": validation, "bars": bars, "features": features,
             "aggregation": agg, "atrs": atrs}
    return context, bars, features, extra
