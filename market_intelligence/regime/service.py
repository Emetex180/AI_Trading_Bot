"""Market-intelligence (regime) service layer — Phase 4 Task 3 (read-only).

Ties together the local data store (:mod:`market_intelligence.regime.data`),
the pure deterministic analysis (:mod:`market_intelligence.regime.analysis`),
the historical summaries (:mod:`market_intelligence.regime.history`) and the
optional stored Phase 3 volatility snapshot (read-only). It never writes to
the database, never opens MT5 or the network, and is never consulted by the
strategy, risk, scanner or executor.

The report carries two different "now"s on purpose:

* ``generated_at_utc`` / ``as_of_utc`` — the real instant the report is built.
  A timeframe is only classified as *current* when its last closed bar ended
  within ``STALE_AFTER_BARS`` bars of this instant; the local research exports
  (September 2026) are therefore honestly reported as ``stale`` today.
* per-timeframe history — every bar classified causally at its own close, so
  the historical record stays usable and is labelled with its last bar close
  time rather than being presented as a current reading.
"""
from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

from trading import time_utils as tu

from .analysis import (
    ATR_PERIOD, CONTRACTION_RATIO, EXPANSION_RATIO, MIN_BARS,
    MIN_REFERENCE_POINTS, RANGE_DISPLACEMENT_ATR, RANGE_ER_THRESHOLD,
    REFERENCE_POINTS, SESSION_MIN_BARS, STALE_AFTER_BARS, SWING_LOOKBACK,
    TIMEFRAMES, TREND_DISPLACEMENT_ATR, TREND_ER_THRESHOLD,
    TREND_LOOKBACK_BARS, VOLATILITY_CHANGE_BARS, VOLATILITY_HIGH_ABOVE,
    VOLATILITY_LOW_BELOW, analyze_timeframe, validate_m1,
)
from .contracts import (
    AssetContext, REGIME_LABELS, REGIMES, REGIME_RANGING, REGIME_TRENDING,
    REGIME_UNCLEAR, REGIME_HIGH_VOLATILITY, REGIME_LOW_VOLATILITY,
    REGIME_VOLATILITY_CONTRACTION, REGIME_VOLATILITY_EXPANSION,
    RegimeReport, StoredSnapshotContext, TimeframeContext,
)
from .data import LocalHistoryStore, summarize_spread
from .history import build_history

# --------------------------------------------------------------------------- #
# Report-level constants
# --------------------------------------------------------------------------- #
HISTORY_DEFAULT_LIMIT = 200
HISTORY_MAX_LIMIT = 5000
SEGMENT_DEFAULT_LIMIT = 100
SNAPSHOT_STALE_AFTER_MINUTES = 15   # same freshness rule as Phase 3 snapshots
MAX_ASSET_FILTER = 64


def methodology() -> dict:
    """The documented thresholds and their meaning — travels with every report."""
    return {
        "analysis_kind": "descriptive_market_regime",
        "signal_or_filter": False,
        "profitable_claim": False,
        "ai_or_llm_used": False,
        "thresholds_are_engineering_defaults": True,
        "regimes": list(REGIMES),
        "regime_labels": dict(REGIME_LABELS),
        "regime_precedence": [
            REGIME_VOLATILITY_EXPANSION, REGIME_VOLATILITY_CONTRACTION,
            REGIME_TRENDING, REGIME_HIGH_VOLATILITY, REGIME_LOW_VOLATILITY,
            REGIME_RANGING, REGIME_UNCLEAR,
        ],
        "timeframes": list(TIMEFRAMES),
        "atr_period": ATR_PERIOD,
        "atr_source": "market_intelligence.volatility.atr_series -> trading.indicators.atr",
        "volatility_reference_points": REFERENCE_POINTS,
        "minimum_reference_points": MIN_REFERENCE_POINTS,
        "relative_atr": "ATR(14) / median of trailing ATR(14) values ending at the bar",
        "volatility_bands": {
            "low": f"relative_atr < {VOLATILITY_LOW_BELOW}",
            "normal": f"{VOLATILITY_LOW_BELOW} <= relative_atr <= {VOLATILITY_HIGH_ABOVE}",
            "high": f"relative_atr > {VOLATILITY_HIGH_ABOVE}",
            "source": "market_intelligence.volatility.classify (Phase 3 provisional bands)",
        },
        "volatility_change_bars": VOLATILITY_CHANGE_BARS,
        "expansion_ratio": EXPANSION_RATIO,
        "contraction_ratio": CONTRACTION_RATIO,
        "trend_lookback_bars": TREND_LOOKBACK_BARS,
        "trend_efficiency_ratio_min": TREND_ER_THRESHOLD,
        "trend_displacement_atr_min": TREND_DISPLACEMENT_ATR,
        "range_efficiency_ratio_max": RANGE_ER_THRESHOLD,
        "range_displacement_atr_max": RANGE_DISPLACEMENT_ATR,
        "efficiency_ratio": "|close_i - close_{i-lookback}| / sum of |close-to-close changes|",
        "displacement_atr": "(close_i - close_{i-lookback}) / ATR(14)_i",
        "swing_lookback": SWING_LOOKBACK,
        "min_bars": MIN_BARS,
        "stale_after_bars": STALE_AFTER_BARS,
        "session_min_bars": SESSION_MIN_BARS,
        "session_source": "trading.sessions.CORE_SESSIONS on the New York clock",
        "timeframe_handling": (
            "Each timeframe is aggregated and classified independently from "
            "closed M1 bars; higher-timeframe buckets with missing minutes are "
            "excluded (never filled); no timeframe confirms or is mixed with "
            "another."),
        "data_statuses": ["valid", "incomplete", "stale", "missing", "invalid",
                          "insufficient_data"],
        "lookahead": False,
        "confidence": (
            "No numeric confidence score is calculated. Evidence is limited to "
            "the transparent data-quality status, the metrics behind each "
            "classification and the recorded thresholds."),
    }


# --------------------------------------------------------------------------- #
# JSON serialization
# --------------------------------------------------------------------------- #
def _jsonify(value):
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonify(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, datetime):
        return value.isoformat() + "Z"
    if isinstance(value, dict):
        return {str(k): _jsonify(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonify(v) for v in value]
    return value


def report_to_dict(report: RegimeReport) -> dict:
    """The report as a JSON-safe dict (datetimes become ISO-8601 + ``Z``)."""
    return _jsonify(report)


# --------------------------------------------------------------------------- #
# Stored Phase 3 snapshot (read-only, optional)
# --------------------------------------------------------------------------- #
def stored_snapshot_context(repo, asset: str, *, now_utc: datetime
                            ) -> StoredSnapshotContext:
    """Describe the latest stored Phase 3 volatility snapshot for ``asset``.

    Read-only. A missing row is reported as absent evidence — never invented.
    """
    row = None
    if repo is not None:
        rows = repo.latest_conditions_by_asset(asset)
        row = rows[0] if rows else None
    if row is None:
        return StoredSnapshotContext(
            asset=asset, present=False, status=None, volatility_label=None,
            relative_atr_m5=None, atr_by_tf={}, range_expansion=None,
            spread_points=None, as_of_candle_utc=None, computed_at_utc=None,
            age_minutes=None, stale=True,
            note=("No stored Phase 3 volatility snapshot exists for this "
                  "asset (the live publisher records one only while the engine "
                  "runs with INTELLIGENCE_ENABLED); none was fabricated."))
    computed = getattr(row, "computed_at_utc", None)
    age = ((now_utc - computed).total_seconds() / 60.0
           if computed is not None else None)
    is_stale = age is None or age > SNAPSHOT_STALE_AFTER_MINUTES
    note = ("Stored Phase 3 advisory snapshot (M5 volatility classification). "
            "It is shown as context only and does not replace this module's "
            "own per-timeframe calculations.")
    if is_stale:
        note += " It is stale relative to the evaluation instant."
    return StoredSnapshotContext(
        asset=asset, present=True, status=getattr(row, "status", None),
        volatility_label=getattr(row, "volatility_label", None),
        relative_atr_m5=getattr(row, "relative_atr_m5", None),
        atr_by_tf=dict(getattr(row, "atr", None) or {}),
        range_expansion=getattr(row, "range_expansion", None),
        spread_points=getattr(row, "spread_points", None),
        as_of_candle_utc=getattr(row, "as_of_candle_utc", None),
        computed_at_utc=computed,
        age_minutes=round(age, 3) if age is not None else None,
        stale=bool(is_stale), note=note)


# --------------------------------------------------------------------------- #
# Asset list (existing registry, read-only)
# --------------------------------------------------------------------------- #
def _configured_assets() -> list[tuple[str, bool]]:
    """``[(name, enabled)]`` from the existing asset registry (no changes)."""
    from trading.asset_manager import AssetManager
    manager = AssetManager()
    return [(asset.name, bool(asset.enabled)) for asset in manager.list_assets()]


# --------------------------------------------------------------------------- #
# Report builder
# --------------------------------------------------------------------------- #
def build_regime_report(repo=None, *, as_of_utc: datetime | None = None,
                        assets: Iterable[str] | None = None,
                        timeframes: Iterable[str] | None = None,
                        include_history: bool = True,
                        history_limit: int = HISTORY_DEFAULT_LIMIT,
                        segment_limit: int = SEGMENT_DEFAULT_LIMIT,
                        data_root: str | Path | None = None
                        ) -> RegimeReport:
    """Build the read-only market-intelligence report for the configured assets.

    ``as_of_utc`` is the evaluation instant for *current* conditions (default
    ``tu.now_utc()``); ``include_history`` adds the causal per-bar historical
    analysis (aggregates over the full loaded window, with the returned point
    / segment lists truncated to the last ``history_limit`` / ``segment_limit``).
    """
    now = as_of_utc or tu.now_utc()
    if not isinstance(now, datetime):
        raise ValueError("as_of_utc must be a datetime")
    if history_limit < 1 or history_limit > HISTORY_MAX_LIMIT:
        raise ValueError("history_limit out of range")
    if segment_limit < 1 or segment_limit > HISTORY_MAX_LIMIT:
        raise ValueError("segment_limit out of range")
    if timeframes is None:
        selected_timeframes = list(TIMEFRAMES)
    else:
        selected_timeframes = []
        for tf in timeframes:
            key = str(tf).strip().upper()
            if key not in TIMEFRAMES:
                raise ValueError(f"Unsupported timeframe: {tf!r}")
            if key not in selected_timeframes:
                selected_timeframes.append(key)
        if not selected_timeframes:
            raise ValueError("No timeframes selected")

    configured = _configured_assets()
    by_name = {name: enabled for name, enabled in configured}
    if assets is None:
        selected_assets = configured
    else:
        selected_assets = []
        for raw in assets:
            name = str(raw).strip().upper()
            if not name:
                continue
            if name not in by_name:
                raise ValueError(f"Asset is not configured: {raw!r}")
            if all(name != existing for existing, _ in selected_assets):
                selected_assets.append((name, by_name[name]))
        if not selected_assets:
            raise ValueError("No assets selected")

    store = LocalHistoryStore(data_root)
    contexts: list[AssetContext] = []
    for name, enabled in selected_assets:
        contexts.append(_build_asset_context(
            name, enabled, store, repo=repo, now=now,
            timeframes=selected_timeframes, include_history=include_history,
            history_limit=history_limit, segment_limit=segment_limit))

    notes = (
        "Market intelligence describes observable market conditions only. It "
        "is not a buy or sell signal, does not approve or reject any setup, "
        "and makes no claim about profitability or suitability for any model.",
        "Local research exports are timestamped provisionally "
        "(PROVISIONAL_UNRESOLVED): the +3h broker offset is bounded to the "
        "September 2026 export interval and is not first-party verified.",
        "No numeric confidence score is produced; each classification carries "
        "the metrics, thresholds and data-quality status behind it.",
    )
    return RegimeReport(
        generated_at_utc=now,
        data_root=_display_root(store.root),
        assets=tuple(contexts),
        methodology=methodology(),
        notes=notes)


def _display_root(root: Path) -> str:
    try:
        from config import BASE_DIR
        return Path(root).resolve().relative_to(Path(BASE_DIR).resolve()).as_posix()
    except Exception:
        return Path(root).as_posix()


def _build_asset_context(asset: str, enabled: bool, store: LocalHistoryStore, *,
                         repo, now: datetime, timeframes: list[str],
                         include_history: bool, history_limit: int,
                         segment_limit: int) -> AssetContext:
    loaded = store.load_m1(asset, enabled=enabled)
    snapshot = stored_snapshot_context(repo, asset, now_utc=now)
    spread = summarize_spread(asset, loaded.candles, loaded.spreads,
                              loaded.point_size)
    if loaded.source.status != "available" or not loaded.candles:
        # No usable source: every timeframe reports the explicit reason. A
        # file that was readable but had every row rejected at parse time is
        # invalid data, not a missing source.
        reason = loaded.source.reason
        source_invalid = loaded.source.status == "invalid" or bool(
            loaded.parse_invalid or loaded.unparseable_timestamps
            or loaded.timestamp_mismatch)
        if source_invalid and reason == "ok":
            reason = "all_source_rows_invalid"
        status_map = {"invalid": "invalid"}
        tf_status = "invalid" if source_invalid else status_map.get(
            loaded.source.status, "missing")
        tf_contexts: dict[str, TimeframeContext] = {}
        histories: dict[str, dict] = {}
        for tf in timeframes:
            context, bars, features, extra = analyze_timeframe(
                asset, tf, [], as_of_utc=now)
            if tf_status == "invalid" and context["status"] == "missing":
                # Re-label an unreadable/invalid source explicitly.
                context["status"] = "invalid"
                context["data_quality"]["status"] = "invalid"
                context["data_quality"]["unavailable_reason"] = (
                    f"source_{reason}")
                context["data_quality"]["issues"] = [f"source_{reason}"]
                context["unavailable_reason"] = f"source_{reason}"
                context["observations"] = (
                    "Classification unavailable: the local source for this "
                    f"asset is invalid ({reason}).",)
            tf_contexts[tf] = TimeframeContext(
                **_context_kwargs(context))
            if include_history:
                histories[tf] = _truncate_history(build_history(
                    asset=asset, timeframe=tf, bars=bars, features=features,
                    validation=extra["validation"],
                    aggregation=extra["aggregation"], status=context["status"]),
                    history_limit, segment_limit)
        return AssetContext(asset=asset, configured=True, enabled=enabled,
                            source=loaded.source, spread=spread,
                            timeframes=tf_contexts, stored_snapshot=snapshot,
                            histories=histories)

    validation = validate_m1(loaded.candles, now, source_dropped={
        "parse_invalid": loaded.parse_invalid,
        "unparseable_timestamps": loaded.unparseable_timestamps,
        "timestamp_mismatch": loaded.timestamp_mismatch,
    })
    tf_contexts = {}
    histories = {}
    for tf in timeframes:
        context, bars, features, extra = analyze_timeframe(
            asset, tf, loaded.candles, as_of_utc=now, validation=validation,
            include_features_history=include_history)
        tf_contexts[tf] = TimeframeContext(**_context_kwargs(context))
        if include_history:
            history = build_history(
                asset=asset, timeframe=tf, bars=bars, features=features,
                validation=validation, aggregation=extra["aggregation"],
                status=context["status"])
            histories[tf] = _truncate_history(history, history_limit,
                                              segment_limit)
    return AssetContext(asset=asset, configured=True, enabled=enabled,
                        source=loaded.source, spread=spread,
                        timeframes=tf_contexts, stored_snapshot=snapshot,
                        histories=histories)


_CONTEXT_FIELDS = {f.name for f in fields(TimeframeContext)}


def _context_kwargs(context: dict) -> dict:
    out = {}
    for key, value in context.items():
        if key not in _CONTEXT_FIELDS:
            continue
        if key == "sessions":
            from .contracts import SessionSummary
            out[key] = tuple(SessionSummary(**s) for s in value)
        else:
            out[key] = value
    return out


def _truncate_history(history: dict, point_limit: int, segment_limit: int) -> dict:
    """Keep aggregate statistics over the full window; truncate long lists."""
    out = dict(history)
    points = history["points"]
    out["points_total"] = len(points)
    out["points_truncated"] = len(points) > point_limit
    out["points"] = points[-point_limit:]
    segments = history["segments"]
    out["segments_total"] = len(segments)
    out["segments_truncated"] = len(segments) > segment_limit
    out["segments"] = segments[-segment_limit:]
    transitions = history["transitions"]
    out["transitions_total"] = len(transitions)
    out["transitions_truncated"] = len(transitions) > segment_limit
    out["transitions"] = transitions[-segment_limit:]
    return out
