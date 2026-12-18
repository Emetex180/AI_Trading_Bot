"""Historical regime analysis without lookahead (Phase 4 Task 3).

Takes the causal per-bar feature series produced by
:func:`market_intelligence.regime.analysis.compute_feature_series` and
summarises how the observable regime changed over the loaded history:

* regime segments (consecutive bars with the same regime and, for trending,
  the same direction),
* transitions between consecutive segments (including a trending-up to
  trending-down direction switch),
* duration statistics per regime,
* volatility (relative ATR / label) distribution,
* session-specific regime counts (existing NY-clock session definitions),
* frequency of unclassified / unavailable observations by reason.

Every point is decided at the close of its own bar, so the analysis at time
``t`` is identical to the analysis an observer would have run at ``t``. These
are descriptions of past conditions, never evidence of future profitability.
"""
from __future__ import annotations

import statistics
from datetime import timedelta

from trading import sessions as sess

from .analysis import (
    REGIME_UNCLEAR, SESSION_TIMEFRAMES, TIMEFRAME_MINUTES, BarFeatures,
    SESSION_OUTSIDE_KEY, session_key_for_utc, _r,
)
from .contracts import SESSION_NOT_APPLICABLE_KEY


def _session_bucket(feat: BarFeatures, timeframe: str) -> str:
    """Session bucket of a classified bar.

    A bar whose timeframe does not divide a NY-clock hour (H4) cannot lie
    wholly inside a session window, so it is reported as ``not_applicable``
    rather than attributed by its open time.
    """
    if timeframe not in SESSION_TIMEFRAMES:
        return SESSION_NOT_APPLICABLE_KEY
    return session_key_for_utc(feat.t_utc)


def _regime_share_orders() -> tuple[str, ...]:
    return ("trending", "ranging", "high_volatility", "low_volatility",
            "volatility_expansion", "volatility_contraction",
            "unclear")


def build_history(*, asset: str, timeframe: str, bars, features: list[BarFeatures],
                  validation: dict, aggregation: dict, status: str) -> dict:
    """Build the :class:`~market_intelligence.regime.contracts.RegimeHistory`
    payload (dict; the service constructs the frozen dataclass)."""
    tf_minutes = TIMEFRAME_MINUTES[timeframe]
    bar_duration = tf_minutes

    # ---- per-bar points ------------------------------------------------ #
    points = []
    classified = 0
    unclassified = 0
    warmup = 0
    unavailable: dict[str, int] = {}
    trend_states: dict[str, int] = {}
    directional_bias: dict[str, int] = {}
    vol_labels: dict[str, int] = {}
    vol_levels: dict[str, int] = {}
    vol_changes: dict[str, int] = {}
    rel_values: list[float] = []
    for feat in features:
        reason = feat.unavailable_reason
        if feat.regime is not None and reason is None:
            classified += 1
        else:
            unclassified += 1
            if reason:
                unavailable[reason] = unavailable.get(reason, 0) + 1
                if reason == "warmup_insufficient_history":
                    warmup += 1
        if feat.trend_state is not None:
            trend_states[feat.trend_state] = trend_states.get(feat.trend_state, 0) + 1
        if feat.trend_state == "trending" and feat.trend_direction:
            directional_bias[feat.trend_direction] = (
                directional_bias.get(feat.trend_direction, 0) + 1)
        if feat.volatility_label is not None:
            vol_labels[feat.volatility_label] = (
                vol_labels.get(feat.volatility_label, 0) + 1)
        if feat.volatility_level is not None:
            vol_levels[feat.volatility_level] = (
                vol_levels.get(feat.volatility_level, 0) + 1)
        if feat.volatility_change is not None:
            vol_changes[feat.volatility_change] = (
                vol_changes.get(feat.volatility_change, 0) + 1)
        if feat.relative_atr is not None:
            rel_values.append(feat.relative_atr)
        points.append({
            "t_utc": feat.t_utc, "regime": feat.regime,
            "direction": (feat.trend_direction
                          if feat.regime == "trending" else None),
            "volatility_label": feat.volatility_level,
            "relative_atr": feat.relative_atr,
            "atr_change_ratio": feat.atr_change_ratio,
            "efficiency_ratio": feat.efficiency_ratio,
            "displacement_atr": feat.displacement_atr,
            "unavailable_reason": reason,
        })
    total = len(points)

    # ---- segments, transitions, durations ------------------------------ #
    segments: list[dict] = []
    transitions: list[dict] = []
    transition_counts: dict[str, int] = {}
    current = None
    for point in points:
        regime = point["regime"]
        if regime is None:
            # Unclassified bars break a run and are not a regime segment.
            if current is not None:
                current = None
            continue
        direction = point["direction"] if regime == "trending" else None
        if (current is not None and current["regime"] == regime
                and current["trend_direction"] == direction):
            current["end_utc"] = point["t_utc"] + timedelta(minutes=bar_duration)
            current["bars"] += 1
            continue
        if current is not None:
            key = f"{current['regime']}->{regime}"
            if current["regime"] == regime and regime == "trending":
                # Trending up -> trending down (or back): an observable
                # directional switch inside a trending market.
                key = (f"trending_{current['trend_direction']}"
                       f"->trending_{direction}")
            transition_counts[key] = transition_counts.get(key, 0) + 1
            transitions.append({
                "from_regime": current["regime"], "to_regime": regime,
                "from_direction": current["trend_direction"],
                "to_direction": direction,
                "at_utc": point["t_utc"],
            })
        current = {
            "regime": regime,
            "trend_direction": direction,
            "start_utc": point["t_utc"],
            "end_utc": point["t_utc"] + timedelta(minutes=bar_duration),
            "bars": 1,
        }
        segments.append(current)
    for seg in segments:
        seg["duration_minutes"] = seg["bars"] * bar_duration

    classified_points = [p["regime"] for p in points if p["regime"] is not None]
    regime_counts = {r: classified_points.count(r) for r in _regime_share_orders()}
    durations = []
    for regime in _regime_share_orders():
        reg_segments = [s for s in segments if s["regime"] == regime]
        lengths = [s["duration_minutes"] for s in reg_segments]
        count = regime_counts.get(regime, 0)
        durations.append({
            "regime": regime,
            "observations": count,
            "share_of_classified": (
                _r(count / len(classified_points)) if classified_points else None),
            "segments": len(reg_segments),
            "total_duration_minutes": sum(lengths),
            "mean_duration_minutes": (
                _r(sum(lengths) / len(lengths)) if lengths else None),
            "median_duration_minutes": (
                _r(statistics.median(lengths)) if lengths else None),
            "max_duration_minutes": max(lengths) if lengths else None,
        })

    # ---- volatility summary -------------------------------------------- #
    def _distribution(values: list[float]) -> dict:
        if not values:
            return {"count": 0, "min": None, "p10": None, "median": None,
                    "mean": None, "p90": None, "max": None}
        ordered = sorted(values)
        n = len(ordered)
        def _q(frac: float) -> float:
            return ordered[min(n - 1, max(0, int(round(frac * (n - 1)))))]
        return {
            "count": n, "min": _r(ordered[0]), "p10": _r(_q(0.10)),
            "median": _r(statistics.median(ordered)),
            "mean": _r(sum(ordered) / n), "p90": _r(_q(0.90)),
            "max": _r(ordered[-1]),
        }
    volatility = {
        "relative_atr_distribution": _distribution(rel_values),
        "label_counts": dict(sorted(vol_labels.items())),
        "level_counts": dict(sorted(vol_levels.items())),
        "change_counts": dict(sorted(vol_changes.items())),
    }

    # ---- session-specific regime counts -------------------------------- #
    session_regime_counts: dict[str, dict] = {}
    for window in sess.CORE_SESSIONS:
        for regime in _regime_share_orders():
            session_regime_counts[f"{window.key}:{regime}"] = 0
    session_regime_counts[f"{SESSION_OUTSIDE_KEY}:{REGIME_UNCLEAR}"] = 0
    if timeframe not in SESSION_TIMEFRAMES:
        for regime in _regime_share_orders():
            session_regime_counts[f"{SESSION_NOT_APPLICABLE_KEY}:{regime}"] = 0
    for feat in features:
        if feat.regime is None:
            continue
        label = _session_bucket(feat, timeframe)
        bucket = f"{label}:{feat.regime}"
        session_regime_counts[bucket] = session_regime_counts.get(bucket, 0) + 1
    session_windows = [
        {"key": w.key, "label": w.label, "window_ny": w.range_12h}
        for w in sess.CORE_SESSIONS
    ] + [{"key": SESSION_OUTSIDE_KEY, "label": "Outside session",
          "window_ny": "outside the five core NY sessions"}]
    if timeframe not in SESSION_TIMEFRAMES:
        session_windows.append({
            "key": SESSION_NOT_APPLICABLE_KEY, "label": "Not applicable",
            "window_ny": (f"{timeframe} bars do not lie wholly inside a "
                          "NY-clock session hour")})

    data_quality = {
        "timeframe": timeframe, "status": status,
        "bars": total, "classified_bars": classified, "unclassified_bars": unclassified,
        "warmup_bars": warmup,
        "unavailable_frequency": _r(unclassified / total) if total else None,
        "unavailable_by_reason": dict(sorted(unavailable.items())),
        "incomplete_buckets_excluded": int(aggregation.get("incomplete", 0)),
        "duplicate_timestamps_dropped": int(validation.get("duplicates_dropped", 0)),
        "invalid_rows_dropped": int(validation.get("invalid_dropped", 0)),
        "source_rows_dropped_at_parse": (
            int(validation.get("source_parse_invalid", 0))
            + int(validation.get("source_unparseable_timestamps", 0))
            + int(validation.get("source_timestamp_mismatch", 0))),
        "missing_values_filled": False,
        "lookahead": False,
        "note": ("Each point is decided from bars available at that bar's "
                 "close only; the 20-bar warm-up and missing-value counts "
                 "are reported separately and never filled."),
    }
    return {
        "asset": asset, "timeframe": timeframe,
        "bars": total, "classified_bars": classified,
        "unclassified_bars": unclassified, "warmup_bars": warmup,
        "unavailable_frequency": data_quality["unavailable_frequency"],
        "unavailable_by_reason": dict(sorted(unavailable.items())),
        "points": points, "segments": segments, "transitions": transitions,
        "transition_counts": dict(sorted(transition_counts.items())),
        "durations": durations, "volatility": volatility,
        "session_regime_counts": session_regime_counts,
        "session_windows": session_windows,
        "trend_state_counts": dict(sorted(trend_states.items())),
        "trend_direction_counts": dict(sorted(directional_bias.items())),
        "data_quality": data_quality,
    }
