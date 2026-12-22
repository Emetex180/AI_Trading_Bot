"""Phase 4 Task 5 — deterministic read-only research engine.

Builds a :class:`~market_intelligence.research.contracts.ResearchReport` by
investigating the stored evidence of Models 1, 2 and 3 through the Phase 4
foundations:

* **Trade outcomes** — :mod:`trading.intelligence` normalizers (finalized
  Phase 4 ``TradeOutcome`` rows where reliable, the Phase 2 legacy fallback
  otherwise) and :mod:`trading.performance` R-based metrics.
* **Model performance & health** — :mod:`trading.monitor` (reused for the
  environment-wide outcome accounting, evidence gates and health assessment).
* **Market regime** — :mod:`market_intelligence.regime.service` (reused for
  the local, hash-pinned, no-lookahead regime history; matched to trade entry
  times causally at the bar close).
* **Execution quality** — :mod:`trading.execution_intelligence` (broker-only
  execution evidence; kept separate from strategy findings).

The engine is deterministic, offline and read-only. It never writes to the
database, never touches MT5 or the network and never requires an AI provider.
Every statement it emits is classified as ``VERIFIED_OBSERVATION``,
``STATISTICAL_OBSERVATION``, ``HYPOTHESIS``, ``INSUFFICIENT_EVIDENCE`` or
``DATA_QUALITY_WARNING`` and carries the evidence references and metrics it
was derived from. A hypothesis is never presented as a verified finding.
"""
from __future__ import annotations

import bisect
import math
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import asdict, fields, is_dataclass
from datetime import datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from market_intelligence.regime import contracts as rc
from market_intelligence.regime.analysis import STALE_AFTER_BARS, TIMEFRAME_MINUTES
from market_intelligence.regime.service import (
    HISTORY_MAX_LIMIT, build_regime_report)
from trading import intelligence as intel
from trading import monitor as mon
from trading import time_utils as tu
from trading.execution_intelligence import (
    EXECUTION_ENVIRONMENT, MIN_EXECUTION_SAMPLES, QUALITY_DEGRADED,
    QUALITY_POOR, build_execution_intelligence_report)
from trading.performance import compute_metrics

from . import contracts as C

__all__ = [
    "MODELS", "ENVIRONMENTS", "ENVIRONMENT_LABELS", "REGIME_TIMEFRAMES",
    "DEFAULT_REGIME_TIMEFRAME", "CACHE_TTL_SECONDS", "CACHE_MAX_ENTRIES",
    "build_research_report", "report_to_dict", "clear_cache", "cache_info",
    "RESEARCH_METHODOLOGY",
]

MODELS = tuple(intel.KNOWN_MODELS)
ENVIRONMENTS = (intel.ENV_PAPER, intel.ENV_BROKER, intel.ENV_BACKTEST)
ENVIRONMENT_LABELS = dict(mon.SOURCE_LABELS)

#: Market-regime timeframes this research layer will match trade entries to.
#: ``M1`` is deliberately excluded: its per-bar volume adds no decision value
#: over M5/M15 and costs the most to analyse. ``H4`` is allowed and honestly
#: reports ``insufficient_data`` on the September exports (Task 3 rule).
REGIME_TIMEFRAMES = ("M5", "M15", "H1", "H4")
DEFAULT_REGIME_TIMEFRAME = "M15"

STRENGTH_MIN_TRADES = mon.STRENGTH_MIN_TRADES
MIN_CLOSED_TRADES = mon.MIN_CLOSED_TRADES
MIN_COMPLETENESS = mon.MIN_COMPLETENESS
RECENT_WINDOW_TRADES = mon.RECENT_WINDOW_TRADES
EXTENDED_LOSS_STREAK = mon.EXTENDED_LOSS_STREAK

_DIRECTION_ORDER = ("buy", "sell")
_REGIME_ORDER = tuple(rc.REGIMES)

#: Default local market-data root for Task 3 regime evidence. ``None`` means
#: the Task 3 default (``data/history``); tests patch it to a temporary tree so
#: the real exports are never read.
DEFAULT_DATA_ROOT = None

#: In-process TTL cache: repeated research requests must not re-run the
#: regime analysis (seconds) or re-scan the execution journal on every poll.
CACHE_TTL_SECONDS = 60
CACHE_MAX_ENTRIES = 8

_CACHE: "OrderedDict[tuple, tuple[float, C.ResearchReport]]" = OrderedDict()
_CACHE_LOCK = threading.Lock()

#: Deterministic operations only — no LLM, no network, no API key.
RESEARCH_METHODOLOGY = {
    "analysis_kind": "deterministic_read_only_research",
    "modifies_trading_behaviour": False,
    "writes_to_database": False,
    "touches_mt5": False,
    "network_calls": False,
    "ai_or_llm_used": False,
    "optional_provider_used": False,
    "optional_provider_available": False,
    "thresholds_are_engineering_defaults": True,
    "environments_never_merged": True,
    "finding_classifications": list(C.FINDING_CLASSES),
    "categories": list(C.CATEGORIES),
    "confidence_levels": list(C.CONFIDENCE_LEVELS),
    "evidence_traceability": (
        "Every finding carries evidence_refs locators into this report's own "
        "sections (evidence_sources:*, sample_sizes:*, models_research:*, "
        "regime_research:*, execution_research:*, supporting_metrics:*) and "
        "the exact metrics it was derived from."),
    "minimum_closed_trades": MIN_CLOSED_TRADES,
    "minimum_completeness": MIN_COMPLETENESS,
    "strength_min_trades": STRENGTH_MIN_TRADES,
    "recent_window_trades": RECENT_WINDOW_TRADES,
    "extended_loss_streak": EXTENDED_LOSS_STREAK,
    "regime_timeframes": list(REGIME_TIMEFRAMES),
    "default_regime_timeframe": DEFAULT_REGIME_TIMEFRAME,
    "regime_stale_after_bars": STALE_AFTER_BARS,
    "execution_min_samples": MIN_EXECUTION_SAMPLES,
    "causation_claims": False,
    "optimisation_or_auto_apply": False,
    "model2_q03_q11_holds_preserved": True,
    "strategy_or_execution_changes": False,
    "note": (
        "All research operations are deterministic local Python over stored "
        "evidence. No external AI provider or large language model is used, "
        "required or enabled; no network access is made. The engine only "
        "produces findings for human review and never changes strategy, "
        "risk, execution or settings."),
}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _finite(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _round(value, digits: int = 4):
    if value is None or not _finite(value):
        return None
    return round(float(value), digits)


def _ordered(records):
    """Metrics-engine order (identical to ``trading.monitor._ordered``)."""
    return [t for _, t in sorted(enumerate(records), key=lambda pair: (
        pair[1].sort_time, pair[1].entry_time or datetime.min,
        pair[1].pnl_r, pair[0]))]


def _strength(metrics) -> str:
    if metrics.n_trades == 0:
        return mon.STRENGTH_NO_DATA
    if metrics.n_trades < STRENGTH_MIN_TRADES:
        return mon.STRENGTH_INSUFFICIENT
    if metrics.expectancy_r is None:
        return mon.STRENGTH_INSUFFICIENT
    if metrics.expectancy_r > 0:
        return mon.STRENGTH_STRONGER
    if metrics.expectancy_r < 0:
        return mon.STRENGTH_WEAKER
    return mon.STRENGTH_NEUTRAL


def _core_metrics(metrics) -> dict:
    return {
        "n_trades": metrics.n_trades,
        "wins": metrics.wins,
        "losses": metrics.losses,
        "breakevens": metrics.breakevens,
        "sample_label": metrics.sample_label,
        "win_rate": metrics.win_rate,
        "gross_profit_r": metrics.gross_profit_r,
        "gross_loss_r": metrics.gross_loss_r,
        "total_r": metrics.total_r,
        "profit_factor": metrics.profit_factor,
        "expectancy_r": metrics.expectancy_r,
        "avg_win_r": metrics.avg_win_r,
        "avg_loss_r": metrics.avg_loss_r,
        "avg_achieved_r": metrics.avg_achieved_r,
        "payoff_ratio": metrics.payoff_ratio,
        "max_drawdown_r": metrics.max_drawdown_r,
        "longest_win_streak": metrics.longest_win_streak,
        "longest_loss_streak": metrics.longest_loss_streak,
    }


def _slice_outcome(dimension: str, key: str, label: str, records) -> C.SliceOutcome:
    metrics = compute_metrics(records)
    return C.SliceOutcome(
        dimension=dimension, key=key, label=label,
        n_trades=metrics.n_trades, wins=metrics.wins, losses=metrics.losses,
        breakevens=metrics.breakevens, win_rate=metrics.win_rate,
        expectancy_r=metrics.expectancy_r, total_r=metrics.total_r,
        sample_label=metrics.sample_label, strength=_strength(metrics))


def _pct(value) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _num(value, suffix: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{value:+.4f}".rstrip("0").rstrip(".") + suffix if value != 0 \
        else f"0{suffix}"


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


def report_to_dict(report: C.ResearchReport) -> dict:
    """The research report as a JSON-safe dict (datetimes gain a trailing Z)."""
    return _jsonify(report)


def _validate(value: str, allowed, kind: str) -> None:
    if value not in allowed:
        raise ValueError(f"invalid {kind}: {value!r}")


# --------------------------------------------------------------------------- #
# Cache (bounded, TTL, thread-safe)
# --------------------------------------------------------------------------- #
def _cache_key(repo, date_from, date_to, models, environments, timeframe,
               include_execution, as_of_utc, data_root):
    try:
        bind = repo.session.get_bind()
        engine_key = (str(getattr(bind, "url", "")), id(bind))
    except Exception:  # pragma: no cover - exotic session stubs
        engine_key = (id(repo), None)
    return (engine_key, date_from, date_to, tuple(models), tuple(environments),
            timeframe, bool(include_execution), as_of_utc,
            str(data_root) if data_root is not None else None)


def _cache_get(key):
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        expires_at, report = entry
        if expires_at <= now:
            _CACHE.pop(key, None)
            return None
        _CACHE.move_to_end(key)
        return report


def _cache_put(key, report) -> None:
    expires_at = time.monotonic() + CACHE_TTL_SECONDS
    with _CACHE_LOCK:
        _CACHE[key] = (expires_at, report)
        _CACHE.move_to_end(key)
        while len(_CACHE) > CACHE_MAX_ENTRIES:
            _CACHE.popitem(last=False)


def clear_cache() -> None:
    """Drop every cached research report (used by tests and operators)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def cache_info() -> dict:
    with _CACHE_LOCK:
        return {"entries": len(_CACHE), "ttl_seconds": CACHE_TTL_SECONDS,
                "max_entries": CACHE_MAX_ENTRIES}


# --------------------------------------------------------------------------- #
# Finding collector
# --------------------------------------------------------------------------- #
class _Collector:
    """Assigns deterministic IDs and enforces the classification vocabulary."""

    def __init__(self) -> None:
        self.findings: list[C.Finding] = []
        self.contradictions: list[C.Contradiction] = []
        self.gaps: list[C.DataGap] = []
        self._fseq = 0
        self._cseq = 0

    def add(self, classification: str, category: str, statement: str, *,
            environment=None, model=None, instruments=(), sample_size=None,
            evidence_refs=(), metrics=None, limitations=()) -> C.Finding:
        _validate(classification, C.FINDING_CLASSES, "classification")
        _validate(category, C.CATEGORIES, "category")
        self._fseq += 1
        finding = C.Finding(
            finding_id=f"F-{self._fseq:03d}",
            classification=classification, category=category,
            statement=statement, environment=environment, model=model,
            instruments=tuple(instruments), sample_size=sample_size,
            evidence_refs=tuple(evidence_refs),
            metrics=dict(metrics or {}), limitations=tuple(limitations))
        self.findings.append(finding)
        return finding

    def contradict(self, statement: str, against, *, classification=None,
                   environment=None, model=None, evidence_refs=(),
                   metrics=None) -> C.Contradiction:
        ids = tuple(f.finding_id for f in against if f is not None)
        if not ids:
            raise ValueError("a contradiction must reference a finding")
        classification = classification or C.STATISTICAL_OBSERVATION
        _validate(classification, C.FINDING_CLASSES, "classification")
        self._cseq += 1
        item = C.Contradiction(
            contradiction_id=f"C-{self._cseq:03d}", statement=statement,
            against_finding_ids=ids, classification=classification,
            environment=environment, model=model,
            evidence_refs=tuple(evidence_refs), metrics=dict(metrics or {}))
        self.contradictions.append(item)
        return item

    def gap(self, code: str, description: str, *, environment=None,
            model=None, affected_count=None, evidence_refs=(),
            classification: str = C.DATA_QUALITY_WARNING) -> C.DataGap:
        _validate(classification, C.FINDING_CLASSES, "classification")
        item = C.DataGap(
            code=code, description=description, environment=environment,
            model=model, affected_count=affected_count,
            evidence_refs=tuple(evidence_refs), classification=classification)
        self.gaps.append(item)
        return item


# --------------------------------------------------------------------------- #
# Evidence extraction helpers (all read-only)
# --------------------------------------------------------------------------- #
MAX_REGIME_ASSETS = 12
MATCH_STALE_AFTER_BARS = STALE_AFTER_BARS


def _configured_asset_names() -> list[str]:
    """Configured asset names from the existing registry (read-only)."""
    try:
        from trading.asset_manager import AssetManager
        return [asset.name for asset in AssetManager().list_assets()]
    except Exception:
        return []


def _in_range(record, date_from, date_to) -> bool:
    if date_from is None and date_to is None:
        return True
    when = record.entry_time
    if when is None:
        return False
    if date_from is not None and when < date_from:
        return False
    if date_to is not None and when >= date_to:
        return False
    return True


def _load_records(repo, envs, mods, date_from, date_to):
    """Normalized closed records per environment, filtered like the monitor."""
    normalizers = {
        intel.ENV_PAPER: intel.paper_closed_trades,
        intel.ENV_BROKER: intel.broker_closed_trades,
        intel.ENV_BACKTEST: intel.backtest_closed_trades,
    }
    out: dict[str, tuple] = {}
    for env in envs:
        normalized = normalizers[env](repo)
        out[env] = tuple(
            r for r in normalized.records
            if (r.model or "") in mods and _in_range(r, date_from, date_to))
    return out


def _record_sources(records) -> tuple[tuple[str, int], ...]:
    return tuple(sorted(Counter(
        (r.record_source or "legacy") for r in records).items()))


def _current_loss_streak(records) -> int:
    streak = 0
    for record in reversed(_ordered(records)):
        if record.pnl_r < 0:
            streak += 1
        else:
            break
    return streak


def _group_slices(dimension: str, records, *, key_of, label_of,
                  order=None) -> tuple[C.SliceOutcome, ...]:
    groups: dict[str, list] = {}
    for record in records:
        groups.setdefault(key_of(record), []).append(record)
    keys = list(order) if order else []
    keys = [k for k in keys if k in groups]
    for key in sorted(groups):
        if key not in keys:
            keys.append(key)
    return tuple(_slice_outcome(dimension, key, label_of(key), groups[key])
                 for key in keys)


def _direction_key(record) -> str:
    return record.direction or "unknown"


def _direction_label(key: str) -> str:
    if key in _DIRECTION_ORDER:
        return "Long (buy)" if key == "buy" else "Short (sell)"
    return "Unknown direction"


def _session_label(key: str) -> str:
    if not key:
        return "Unknown session"
    return mon._session_label(key)


def _recent_vs_earlier(records) -> dict:
    ordered = _ordered(records)
    recent_records = ordered[-RECENT_WINDOW_TRADES:]
    earlier_records = ordered[:-RECENT_WINDOW_TRADES]
    recent = compute_metrics(recent_records)
    earlier = compute_metrics(earlier_records)
    delta = None
    if recent.expectancy_r is not None and earlier.expectancy_r is not None:
        delta = _round(recent.expectancy_r - earlier.expectancy_r)
    return {
        "window": RECENT_WINDOW_TRADES,
        "total_trades": len(ordered),
        "recent": _core_metrics(recent),
        "earlier": _core_metrics(earlier),
        "delta_expectancy_r": delta,
        "note": (
            f"Recent = last {RECENT_WINDOW_TRADES} closed trades in the "
            "metrics engine's deterministic realization order; earlier = all "
            "other closed trades in the same slice."),
    }


def _metrics_summary(perf: mon.ModelPerformance, records) -> dict:
    metrics = perf.metrics
    value = _core_metrics(metrics)
    value.update({
        "loss_rate": perf.loss_rate,
        "current_loss_streak": _current_loss_streak(records),
        "duration_samples": perf.duration.samples,
        "duration_mean_minutes": perf.duration.mean_minutes,
        "duration_median_minutes": perf.duration.median_minutes,
        "money": (asdict(perf.money) if perf.money is not None else None),
        "record_sources": dict(perf.record_sources),
        "outcome_source_ratio": perf.outcome_source_ratio,
        "missing_asset_attribution": perf.missing_asset_attribution,
        "missing_session_attribution": perf.missing_session_attribution,
        "coverage": {
            "first_entry_utc": perf.coverage.first_entry_utc,
            "last_entry_utc": perf.coverage.last_entry_utc,
            "first_exit_utc": perf.coverage.first_exit_utc,
            "last_exit_utc": perf.coverage.last_exit_utc,
        },
    })
    return value


def _breakdown_values(rows) -> list[dict]:
    return [{
        "key": row.key,
        "label": row.label,
        "n_trades": row.metrics.n_trades,
        "wins": row.metrics.wins,
        "losses": row.metrics.losses,
        "breakevens": row.metrics.breakevens,
        "win_rate": row.metrics.win_rate,
        "expectancy_r": row.metrics.expectancy_r,
        "total_r": row.metrics.total_r,
        "gross_loss_r": row.metrics.gross_loss_r,
        "sample_label": row.metrics.sample_label,
        "strength": row.strength,
    } for row in rows]


def _execution_metrics_dict(metrics) -> dict:
    return {
        "signal_attempts": metrics.signal_attempts,
        "ineligible_attempts": metrics.ineligible_attempts,
        "prepared_unverified_attempts": metrics.prepared_unverified_attempts,
        "local_failure_attempts": metrics.local_failure_attempts,
        "submitted_attempts": metrics.submitted_attempts,
        "native_submissions": metrics.native_submissions,
        "broker_evidence_only": metrics.broker_evidence_only,
        "filled_attempts": metrics.filled_attempts,
        "partial_fill_attempts": metrics.partial_fill_attempts,
        "rejected_attempts": metrics.rejected_attempts,
        "no_fill_attempts": metrics.no_fill_attempts,
        "unconfirmed_attempts": metrics.unconfirmed_attempts,
        "execution_success_rate": metrics.execution_success_rate,
        "rejection_frequency": metrics.rejection_frequency,
        "execution_failure_frequency": metrics.execution_failure_frequency,
        "partial_fill_rate": metrics.partial_fill_rate,
        "unconfirmed_frequency": metrics.unconfirmed_frequency,
        "signal_to_submission_latency_ms": asdict(
            metrics.signal_to_submission_latency_ms),
        "submission_monotonic_latency_ms": asdict(
            metrics.submission_monotonic_latency_ms),
        "submission_to_response_latency_ms": asdict(
            metrics.submission_to_response_latency_ms),
        "submission_to_fill_latency_ms": asdict(
            metrics.submission_to_fill_latency_ms),
        "slippage": asdict(metrics.slippage),
        "volume": asdict(metrics.volume),
        "rejection_reasons": [
            {"reason": row.reason, "count": row.count}
            for row in metrics.rejection_reasons],
        "broker_statuses": [
            {"retcode": row.retcode, "count": row.count, "status": row.status}
            for row in metrics.broker_statuses],
    }


# --------------------------------------------------------------------------- #
# Market regime research (Task 3 reuse — causal, freshness-aware matching)
# --------------------------------------------------------------------------- #
class _RegimeTimeline:
    """Classified regime bars for one instrument at one timeframe."""

    def __init__(self, asset: str, timeframe: str, points, *, truncated: bool):
        self.asset = asset
        self.timeframe = timeframe
        self.tf_minutes = TIMEFRAME_MINUTES[timeframe]
        rows = []
        for point in points:
            regime = point.get("regime")
            if regime is None:
                continue
            close = point["t_utc"] + timedelta(minutes=self.tf_minutes)
            rows.append((close, regime, point.get("direction"),
                         point.get("volatility_label"), point["t_utc"]))
        rows.sort(key=lambda item: item[0])
        self.closes = [r[0] for r in rows]
        self.rows = rows
        self.truncated = truncated

    def match(self, entry_time):
        """Causally match an entry time to the latest bar closed by then.

        Returns ``(status, regime, detail)`` where status is one of
        ``matched``, ``stale``, ``outside_coverage``, ``no_classification``.
        Only bars whose close is at or before the entry time are consulted;
        a match older than ``MATCH_STALE_AFTER_BARS`` bar durations is
        refused as stale.
        """
        if entry_time is None:
            return "no_entry_time", None, None
        if not self.closes:
            return "no_classification", None, None
        if self.truncated and entry_time < self.closes[0]:
            return "outside_coverage", None, None
        index = bisect.bisect_right(self.closes, entry_time) - 1
        if index < 0:
            return "outside_coverage", None, None
        close, regime, direction, volatility, _open = self.rows[index]
        age_minutes = (entry_time - close).total_seconds() / 60.0
        if age_minutes > MATCH_STALE_AFTER_BARS * self.tf_minutes:
            return "stale", None, {
                "last_bar_close_utc": close,
                "age_minutes": _round(age_minutes, 3),
                "stale_after_minutes": MATCH_STALE_AFTER_BARS * self.tf_minutes,
            }
        return "matched", regime, {
            "bar_close_utc": close,
            "bar_direction": direction,
            "bar_volatility_label": volatility,
            "age_minutes": _round(age_minutes, 3),
        }


def _regime_research(repo, *, timeframe, instruments, trade_counts, now,
                     data_root):
    """Run Task 3's regime report and build causal match timelines."""
    configured = _configured_asset_names()
    configured_set = set(configured)
    notes: list[str] = list((
        "Market-regime evidence reuses the Phase 4 Task 3 deterministic, "
        "no-lookahead regime analysis over the local hash-pinned exports.",
        "A trade entry is matched to the latest classified bar whose close "
        "is at or before the entry time (bar-close decision; no lookahead).",
        f"A match is refused as stale when the last classified bar closed "
        f"more than {MATCH_STALE_AFTER_BARS} bar durations before the entry "
        f"time ({timeframe}).",
        "Regime labels describe observable conditions; any association with "
        "outcomes is correlation, not causation.",
    ))

    # Instruments with evidence that the regime layer can actually analyse.
    candidates = [a for a in instruments if a in configured_set]
    skipped_unconfigured = sorted(a for a in instruments
                                  if a not in configured_set)
    ranked = sorted(candidates,
                    key=lambda a: (-int(trade_counts.get(a, 0)), a))
    selected = sorted(ranked[:MAX_REGIME_ASSETS])
    skipped_limit = sorted(ranked[MAX_REGIME_ASSETS:])

    asset_contexts: list[C.RegimeAssetContext] = []
    timelines: dict[str, _RegimeTimeline] = {}
    missing_assets: list[dict] = []
    report = None
    snapshot_context_unavailable = False
    if selected:
        try:
            report = build_regime_report(
                repo, as_of_utc=now, assets=selected, timeframes=[timeframe],
                include_history=True, history_limit=HISTORY_MAX_LIMIT,
                segment_limit=1, data_root=data_root)
        except SQLAlchemyError:
            # The optional stored Phase 3 snapshot context could not be read
            # (e.g. the table does not exist on an older database). The regime
            # analysis itself needs no database: retry without it.
            try:
                repo.session.rollback()
            except Exception:  # pragma: no cover - defensive
                pass
            snapshot_context_unavailable = True
            report = build_regime_report(
                None, as_of_utc=now, assets=selected, timeframes=[timeframe],
                include_history=True, history_limit=HISTORY_MAX_LIMIT,
                segment_limit=1, data_root=data_root)
            notes.append(
                "The optional stored Phase 3 volatility snapshot could not be "
                "read; regime analysis used the local exports only.")

    if report is not None:
        for asset_ctx in report.assets:
            ctx = asset_ctx.timeframes.get(timeframe)
            source = asset_ctx.source
            history = asset_ctx.histories.get(timeframe)
            if ctx is not None:
                fresh = ctx.freshness or {}
                usable_current = bool(
                    ctx.classification_available
                    and ctx.status in (rc.STATUS_VALID, rc.STATUS_INCOMPLETE)
                    and not fresh.get("is_stale", True))
                note = (
                    "Current-condition context evaluated at the report's "
                    "as_of instant. Historical bars from this source are "
                    "used causally for trade matching (bar close <= entry).")
                if source.timestamp_verification_status and \
                        source.timestamp_verification_status != "VERIFIED":
                    note += (
                        f" Source timestamps are "
                        f"{source.timestamp_verification_status} (provisional; "
                        "not first-party verified).")
                asset_contexts.append(C.RegimeAssetContext(
                    asset=asset_ctx.asset,
                    source_status=source.status,
                    source_reason=source.reason,
                    source_kind=source.source_kind,
                    timestamp_verification_status=(
                        source.timestamp_verification_status),
                    timeframe=timeframe,
                    timeframe_status=ctx.status,
                    classification_available=ctx.classification_available,
                    regime=ctx.regime,
                    regime_label=ctx.regime_label,
                    trend_direction=ctx.trend_direction,
                    age_minutes=fresh.get("age_minutes"),
                    stale_after_minutes=fresh.get("stale_after_minutes"),
                    as_of_utc=ctx.as_of_utc,
                    last_bar_close_utc=ctx.last_bar_close_utc,
                    unavailable_reason=ctx.unavailable_reason,
                    usable_as_current_evidence=usable_current,
                    note=note,
                ))
            if history is None:
                missing_assets.append({
                    "asset": asset_ctx.asset,
                    "reason": ctx.unavailable_reason if ctx is not None
                    else "no_history",
                    "source_status": source.status,
                })
                continue
            points = history.get("points") or []
            classified = [p for p in points if p.get("regime") is not None]
            if not classified:
                # No bar could be classified (e.g. insufficient history): the
                # asset has no usable regime timeline and is reported missing.
                missing_assets.append({
                    "asset": asset_ctx.asset,
                    "reason": (ctx.unavailable_reason if ctx is not None
                               else "no_classified_points"),
                    "source_status": source.status,
                })
                continue
            truncated = bool(history.get("points_truncated"))
            if truncated:
                notes.append(
                    f"{asset_ctx.asset}: regime history was truncated to the "
                    "last points; earlier entries are treated as outside "
                    "coverage.")
            timelines[asset_ctx.asset] = _RegimeTimeline(
                asset_ctx.asset, timeframe, points, truncated=truncated)

    def _missing_context(asset: str, reason: str, source_status: str):
        asset_contexts.append(C.RegimeAssetContext(
            asset=asset, source_status=source_status, source_reason=reason,
            source_kind="none", timestamp_verification_status=None,
            timeframe=timeframe, timeframe_status="missing",
            classification_available=False, regime=None, regime_label=None,
            trend_direction=None, age_minutes=None, stale_after_minutes=None,
            as_of_utc=now, last_bar_close_utc=None,
            unavailable_reason=reason, usable_as_current_evidence=False,
            note=("No market-regime evidence is available for this instrument; "
                  "none is invented and its trades are excluded from regime "
                  "matching.")))

    for asset in skipped_unconfigured:
        missing_assets.append({"asset": asset,
                               "reason": "asset_not_configured_for_regime",
                               "source_status": "not_applicable"})
        _missing_context(asset, "asset_not_configured_for_regime",
                         "not_applicable")
    for asset in skipped_limit:
        missing_assets.append({"asset": asset,
                               "reason": "regime_asset_limit_reached",
                               "source_status": "not_analysed"})
        _missing_context(asset, "regime_asset_limit_reached", "not_analysed")

    status = "analysed" if timelines else "no_regime_data"
    return {
        "status": status,
        "timeframe": timeframe,
        "timeframe_minutes": TIMEFRAME_MINUTES[timeframe],
        "as_of_utc": now,
        "assets_requested": selected,
        "assets_analysed": sorted(timelines),
        "assets_missing": sorted(missing_assets,
                                 key=lambda item: (item["asset"], item["reason"])),
        "asset_contexts": tuple(asset_contexts),
        "matching": {
            "rule": ("latest classified bar whose close <= trade entry time; "
                     "stale if the last classified bar closed more than "
                     f"{MATCH_STALE_AFTER_BARS} bar durations before entry"),
            "stale_after_bars": MATCH_STALE_AFTER_BARS,
            "stale_after_minutes": MATCH_STALE_AFTER_BARS
            * TIMEFRAME_MINUTES[timeframe],
            "lookahead": False,
            "max_assets": MAX_REGIME_ASSETS,
        },
        "unavailable_metrics": [
            {"metric": "regime_at_entry_from_live_market_data",
             "reason": ("No live candle stream is owned by the research "
                        "layer; regime evidence comes from local exports "
                        "(provisional timestamps) and is matched causally.")},
        ],
        "notes": tuple(notes),
        "snapshot_context_unavailable": snapshot_context_unavailable,
        "timelines": timelines,
    }


def _match_records_to_regime(records, timelines, timeframe, status):
    """Per-regime outcome slices and unmatched accounting for one slice."""
    slices_records: dict[str, list] = {}
    unmatched = Counter()
    matched = 0
    for record in records:
        asset = record.asset or ""
        timeline = timelines.get(asset)
        if timeline is None:
            unmatched["no_data"] += 1
            continue
        match_status, regime, _detail = timeline.match(record.entry_time)
        if match_status == "matched":
            matched += 1
            slices_records.setdefault(regime, []).append(record)
        elif match_status == "stale":
            unmatched["stale"] += 1
        elif match_status == "no_entry_time":
            unmatched["no_entry_time"] += 1
        elif match_status == "outside_coverage":
            unmatched["outside_coverage"] += 1
        else:
            unmatched["no_classification"] += 1
    ordered_keys = [r for r in _REGIME_ORDER if r in slices_records]
    for key in sorted(slices_records):
        if key not in ordered_keys:
            ordered_keys.append(key)
    slices = tuple(
        _slice_outcome("regime", key, rc.REGIME_LABELS.get(key, key),
                       slices_records[key])
        for key in ordered_keys)
    total = len(records)
    return {
        "timeframe": timeframe,
        "status": status,
        "matched_trades": matched,
        "unmatched_trades": total - matched,
        "matched_share": _round(matched / total, 4) if total else None,
        "unmatched": {k: int(unmatched[k]) for k in sorted(unmatched)},
        "slices": slices,
        "note": (
            "Regime labels are matched causally at bar close and are "
            "descriptive only; no causal claim is made and stale or "
            "unavailable regime data is never used as reliable evidence."),
    }, matched


# --------------------------------------------------------------------------- #
# Evidence-source descriptors
# --------------------------------------------------------------------------- #
def _evidence_sources(records_by_env, monitor_report, outcome_row_count,
                      execution_report, regime_state):
    sources: list[C.EvidenceSource] = []
    normalizers = (
        (intel.ENV_PAPER, "trading.intelligence.paper_closed_trades",
         "Paper forward-test closed trades (simulated fills)"),
        (intel.ENV_BROKER, "trading.intelligence.broker_closed_trades",
         "Broker-observed closed positions (verified deal evidence)"),
        (intel.ENV_BACKTEST, "trading.intelligence.backtest_closed_trades",
         "Historical backtest simulation trades"),
    )
    for env, name, description in normalizers:
        records = records_by_env.get(env, ())
        sources.append(C.EvidenceSource(
            name=name, module="trading.intelligence", description=description,
            status=C.SOURCE_USED if records else C.SOURCE_NOT_USED,
            read_only=True, record_count=len(records),
            note=mon.SOURCE_LABELS.get(env, env)))
    sources.append(C.EvidenceSource(
        name="trading.outcomes.trade_outcomes",
        module="trading.outcomes",
        description=("Phase 4 Task 1 TradeOutcome rows (finalized CLOSED rows "
                     "preferred by the normalizers; others disclosed)"),
        status=C.SOURCE_USED if outcome_row_count else C.SOURCE_UNAVAILABLE,
        read_only=True, record_count=outcome_row_count,
        note=("Outcome rows are read only; capture stays disabled unless "
              "configured by the operator.")))
    sources.append(C.EvidenceSource(
        name="trading.monitor.build_monitor_report",
        module="trading.monitor",
        description=("Phase 4 Task 2 performance & health monitor (health "
                     "assessment, breakdowns, loss concentration, data quality)"),
        status=C.SOURCE_USED, read_only=True,
        record_count=sum(
            perf.metrics.n_trades for perf in monitor_report.model_performance),
        note="Reused unchanged for accounting, evidence gates and health."))
    if regime_state["status"] == "analysed":
        status = C.SOURCE_PARTIAL
    else:
        status = C.SOURCE_UNAVAILABLE
    sources.append(C.EvidenceSource(
        name="market_intelligence.regime.service.build_regime_report",
        module="market_intelligence.regime.service",
        description=("Phase 4 Task 3 deterministic, no-lookahead market "
                     "regime history from local hash-pinned exports"),
        status=status, read_only=True,
        record_count=len(regime_state.get("assets_analysed", ())),
        note=("Timestamps in the local exports are provisional; matching is "
              "causal at bar close and stale bars are refused.")))
    if execution_report is not None:
        dq = execution_report.data_quality
        status = C.SOURCE_USED if dq.attempts_total else C.SOURCE_NOT_USED
        sources.append(C.EvidenceSource(
            name="trading.execution_intelligence.build_execution_intelligence_report",
            module="trading.execution_intelligence",
            description=("Phase 4 Task 4 broker execution diagnostics from the "
                         "live execution journal and broker observations"),
            status=status, read_only=True, record_count=dq.attempts_total,
            note=("Broker execution evidence only; paper and backtest carry "
                  "no execution facts and stay excluded.")))
    else:
        sources.append(C.EvidenceSource(
            name="trading.execution_intelligence.build_execution_intelligence_report",
            module="trading.execution_intelligence",
            description="Phase 4 Task 4 broker execution diagnostics",
            status=C.SOURCE_UNAVAILABLE, read_only=True, record_count=None,
            note="Execution evidence not requested for this report."))
    return tuple(sources)


# --------------------------------------------------------------------------- #
# Main builder
# --------------------------------------------------------------------------- #
def build_research_report(
    repo, *, date_from: datetime | None = None, date_to: datetime | None = None,
    models=None, environments=None,
    timeframe: str = DEFAULT_REGIME_TIMEFRAME,
    as_of_utc: datetime | None = None,
    data_root=None,
    include_execution: bool = True,
    use_cache: bool = True,
    refresh: bool = False,
) -> C.ResearchReport:
    """Build the read-only research report.

    ``date_from``/``date_to`` form the same half-open naive-UTC entry-time
    range the Task 2 monitor uses. ``models``/``environments`` restrict the
    view; invalid values raise ``ValueError``. ``timeframe`` selects the
    Task 3 regime timeframe matched to trade entries. ``use_cache=False``
    bypasses the cache for this call only; ``refresh=True`` bypasses it and
    also stores the freshly built report under its key. Nothing is written
    and MT5 is never touched.
    """
    if date_from is not None and date_to is not None and date_to <= date_from:
        raise ValueError("date_to must be after date_from (half-open range)")
    for label, value in (("date_from", date_from), ("date_to", date_to)):
        if value is not None and not isinstance(value, datetime):
            raise ValueError(f"{label} must be a datetime or None")
    if models is None:
        mods = tuple(MODELS)
    else:
        mods = tuple(models)
        for model in mods:
            _validate(model, MODELS, "model")
        mods = tuple(m for m in MODELS if m in set(mods))
        if not mods:
            raise ValueError("no models selected")
    if environments is None:
        envs = tuple(ENVIRONMENTS)
    else:
        envs = tuple(environments)
        for env in envs:
            _validate(env, ENVIRONMENTS, "environment")
        envs = tuple(e for e in ENVIRONMENTS if e in set(envs))
        if not envs:
            raise ValueError("no environments selected")
    tf_text = str(timeframe or "").strip().upper()
    if tf_text not in REGIME_TIMEFRAMES:
        raise ValueError(f"invalid timeframe: {timeframe!r}")
    timeframe = tf_text
    if as_of_utc is not None:
        if not isinstance(as_of_utc, datetime) or as_of_utc.tzinfo is not None:
            raise ValueError("as_of_utc must be a naive UTC datetime or None")
    if data_root is None:
        data_root = DEFAULT_DATA_ROOT
    now = as_of_utc or tu.now_utc()
    # When no explicit as_of is supplied, bucket the cache key to the current
    # minute so repeated polls share one bounded report (TTL still applies).
    cache_as_of = (as_of_utc if as_of_utc is not None
                   else now.replace(second=0, microsecond=0))

    key = _cache_key(repo, date_from, date_to, mods, envs, timeframe,
                     include_execution, cache_as_of, data_root)
    if use_cache and not refresh:
        cached = _cache_get(key)
        if cached is not None:
            return cached

    # --- Task 2 monitor (reused for accounting, gates and health) ------ #
    monitor_report = mon.build_monitor_report(
        repo, date_from=date_from, date_to=date_to,
        environments=envs, models=mods)
    perf_lookup = {(p.environment, p.model): p
                   for p in monitor_report.model_performance}
    quality_lookup = {q.environment: q for q in monitor_report.data_quality}
    session_lookup: dict[tuple[str, str], list] = {}
    for row in monitor_report.session_performance:
        if 0 < row.metrics.n_trades:
            session_lookup.setdefault((row.environment, row.model), []).append(row)
    asset_lookup: dict[tuple[str, str], list] = {}
    for row in monitor_report.asset_performance:
        if 0 < row.metrics.n_trades:
            asset_lookup.setdefault((row.environment, row.model), []).append(row)
    concentration_lookup = {(c.environment, c.model): c
                            for c in monitor_report.loss_concentration}
    comparison_lookup = {c.environment: c for c in monitor_report.comparisons}

    # --- normalized closed records (separate per environment) ---------- #
    records_by_env = _load_records(repo, envs, mods, date_from, date_to)
    all_records = [r for env in envs for r in records_by_env.get(env, ())]
    try:
        outcome_row_count = len(list(repo.trade_outcomes()))
    except SQLAlchemyError:
        raise
    except Exception:  # pragma: no cover - non-database stub fallback
        outcome_row_count = 0

    # --- Task 4 execution intelligence (broker only) -------------------- #
    execution_report = None
    # Execution evidence exists for the broker environment only: when the view
    # excludes broker evidence, no execution report is attached.
    if include_execution and intel.ENV_BROKER in envs:
        execution_report = build_execution_intelligence_report(
            repo, date_from=date_from, date_to=date_to, through=now,
            models=mods, include_attempts=False)
    exec_model_lookup = {}
    if execution_report is not None:
        exec_model_lookup = {row.model: row
                             for row in execution_report.models_report}

    # --- Task 3 market-regime evidence (causal matching) ---------------- #
    instruments_counts = Counter()
    for record in all_records:
        if record.asset:
            instruments_counts[record.asset] += 1
    if execution_report is not None:
        for row in execution_report.by_instrument:
            instruments_counts.setdefault(row.key, 0)
    instruments = tuple(sorted(instruments_counts))
    regime_state = _regime_research(
        repo, timeframe=timeframe, instruments=instruments,
        trade_counts=instruments_counts, now=now, data_root=data_root)
    timelines = regime_state.pop("timelines", {})

    collector = _Collector()
    model_research: list[C.ModelResearch] = []
    samples: list[C.ModelSample] = []
    metric_groups: list[C.MetricGroup] = []
    regime_models: dict[str, dict] = {}
    execution_models: dict[str, dict] = {}
    regime_matched_total = 0

    # Environment-wide findings are added once, before the model loop.
    _environment_findings(collector, envs, quality_lookup, monitor_report)
    for env in envs:
        q = quality_lookup.get(env)
        if q is not None:
            metric_groups.append(C.MetricGroup(
                name=f"environment_data_quality:{env}", scope=env,
                values=asdict(q)))

    for environment in envs:
        env_quality = quality_lookup.get(environment)
        env_considered = env_quality.considered if env_quality else 0
        env_excluded = env_quality.excluded_total if env_quality else 0
        completeness = env_quality.completeness_ratio if env_quality else None
        for model in mods:
            perf = perf_lookup.get((environment, model))
            records = [r for r in records_by_env.get(environment, ())
                       if (r.model or "") == model]
            metrics = perf.metrics if perf is not None else compute_metrics(())
            health = perf.health if perf is not None else None
            health_status = health.status if health is not None else mon.HEALTH_INSUFFICIENT
            health_flags = health.flags if health is not None else ()

            # Direction / recent / regime breakdowns (models kept isolated).
            direction_slices = _group_slices(
                "direction", records, key_of=_direction_key,
                label_of=_direction_label, order=_DIRECTION_ORDER)
            recent_vs_earlier = _recent_vs_earlier(records)
            regime_section, matched = _match_records_to_regime(
                records, timelines, timeframe, regime_state["status"])
            regime_matched_total += matched

            # Execution view is broker-only; paper/backtest have no execution facts.
            exec_model = exec_model_lookup.get(model) if (
                execution_report is not None
                and environment == EXECUTION_ENVIRONMENT) else None
            exec_dict = None
            if exec_model is not None:
                exec_dict = {
                    "quality": {
                        "classification": exec_model.quality.classification,
                        "reasons": list(exec_model.quality.reasons),
                        "inputs": dict(exec_model.quality.inputs),
                    },
                    "metrics": _execution_metrics_dict(exec_model.metrics),
                }
                execution_models[model] = exec_dict
            elif execution_report is not None and environment == EXECUTION_ENVIRONMENT:
                execution_models[model] = {
                    "quality": {"classification": "insufficient_evidence",
                                "reasons": ["no execution report row for model"],
                                "inputs": {}},
                    "metrics": None,
                }

            sample = C.ModelSample(
                environment=environment, model=model,
                closed_trades=metrics.n_trades,
                sample_label=metrics.sample_label,
                wins=metrics.wins, losses=metrics.losses,
                breakevens=metrics.breakevens,
                environment_considered=env_considered,
                environment_excluded_total=env_excluded,
                environment_completeness_ratio=completeness,
                outcome_source_ratio=(perf.outcome_source_ratio
                                      if perf is not None else None),
                record_sources=(perf.record_sources if perf is not None else ()),
                broker_execution_submitted_attempts=(
                    exec_model.metrics.submitted_attempts
                    if exec_model is not None else None),
                regime_matched_trades=(matched if regime_state["status"] == "analysed"
                                       else None),
            )
            samples.append(sample)

            model_metrics = (_metrics_summary(perf, records)
                             if perf is not None else _core_metrics(metrics))
            slice_values = {
                "instruments": _breakdown_values(asset_lookup.get((environment, model), ())),
                "sessions": _breakdown_values(session_lookup.get((environment, model), ())),
                "directions": [asdict(s) for s in direction_slices],
                "recent_vs_earlier": recent_vs_earlier,
                "loss_concentration": (
                    asdict(concentration_lookup[(environment, model)])
                    if (environment, model) in concentration_lookup else None),
            }

            prefix = f"{environment}:{model}"
            metric_groups.append(C.MetricGroup(
                name=f"outcome_metrics:{prefix}", scope=prefix,
                values={"metrics": model_metrics,
                        "health_status": health_status,
                        "health_flags": list(health_flags),
                        "health_explanation": (list(health.explanation)
                                               if health is not None else []),
                        "data_quality": {
                            "environment_considered": env_considered,
                            "environment_excluded_total": env_excluded,
                            "environment_completeness_ratio": completeness,
                        }}))
            metric_groups.append(C.MetricGroup(
                name=f"breakdowns:{prefix}", scope=prefix, values=slice_values))
            metric_groups.append(C.MetricGroup(
                name=f"regime_outcomes:{prefix}", scope=prefix,
                values={
                    "timeframe": timeframe,
                    "matched_trades": matched,
                    "unmatched_trades": len(records) - matched,
                    "slices": [asdict(s) for s in regime_section["slices"]],
                }))
            regime_models[prefix] = regime_section

            finding_ids: list[str] = []
            max_instruments = tuple(sorted({
                r.asset for r in records if r.asset}))
            context = {
                "collector": collector, "environment": environment,
                "model": model, "prefix": prefix, "records": records,
                "metrics": metrics, "perf": perf, "health": health,
                "env_quality": env_quality, "sample": sample,
                "asset_rows": asset_lookup.get((environment, model), ()),
                "session_rows": session_lookup.get((environment, model), ()),
                "direction_slices": direction_slices,
                "recent_vs_earlier": recent_vs_earlier,
                "concentration": concentration_lookup.get((environment, model)),
                "regime": regime_section, "timelines": timelines,
                "exec_model": exec_model, "exec_dict": exec_dict,
                "instruments": max_instruments,
            }

            if environment == intel.ENV_BACKTEST:
                _model_findings_backtest(context)
            else:
                _model_findings_live(context)
            model_research.append(C.ModelResearch(
                environment=environment, model=model, sample=sample,
                metrics=model_metrics, health_status=health_status,
                health_flags=tuple(health_flags),
                direction_breakdown=direction_slices,
                recent_vs_earlier=recent_vs_earlier,
                regime=regime_section, execution=exec_dict,
                finding_ids=()))

    # --- cross-model comparison findings (within each environment) ------- #
    _comparison_findings(collector, envs, comparison_lookup, perf_lookup)

    # --- execution cross-model findings (broker) ------------------------- #
    if execution_report is not None:
        _execution_findings(collector, execution_report, exec_model_lookup,
                            perf_lookup, mods)

    # --- regime-level data-quality / insufficient findings --------------- #
    _regime_findings(collector, regime_state, regime_models, envs, mods,
                     samples, timeframe)

    # --- evidence sources ------------------------------------------------ #
    evidence_sources = _evidence_sources(
        records_by_env, monitor_report, outcome_row_count, execution_report,
        {"status": regime_state["status"],
         "assets_analysed": regime_state.get("assets_analysed", ())})

    # --- date range ------------------------------------------------------ #
    entries = [r.entry_time for r in all_records if r.entry_time is not None]
    exits = [r.exit_time for r in all_records if r.exit_time is not None]
    date_range = C.DateRange(
        date_from_utc=date_from, date_to_utc=date_to,
        filter_active=(date_from is not None or date_to is not None),
        observed_first_entry_utc=min(entries) if entries else None,
        observed_last_entry_utc=max(entries) if entries else None,
        observed_first_exit_utc=min(exits) if exits else None,
        observed_last_exit_utc=max(exits) if exits else None,
        note=("Date filter is a half-open entry-time range [date_from, date_to) "
              "in naive UTC, identical to the Task 2 monitor. Observed "
              "coverage is reported over the closed trades included in the "
              "research view; execution evidence is filtered by signal "
              "observation time."))

    # --- supporting metrics for regime / execution / env quality -------- #
    metric_groups.append(C.MetricGroup(
        name="regime_summary", scope=timeframe,
        values={
            "status": regime_state["status"],
            "timeframe": timeframe,
            "assets_requested": list(regime_state.get("assets_requested", ())),
            "assets_analysed": list(regime_state.get("assets_analysed", ())),
            "assets_missing": list(regime_state.get("assets_missing", ())),
        }))
    if execution_report is not None:
        metric_groups.append(C.MetricGroup(
            name="execution_summary", scope=execution_report.execution_environment,
            values={
                "models": {
                    model: (execution_models.get(model) or {})
                    for model in mods
                },
                "data_quality": asdict(execution_report.data_quality),
                "unavailable_metrics": [dict(item) for item
                                        in execution_report.unavailable_metrics],
            }))

    # --- link finding ids back to each model research row ---------------- #
    linked_research: list[C.ModelResearch] = []
    for row in model_research:
        ids = tuple(f.finding_id for f in collector.findings
                    if f.environment == row.environment
                    and f.model == row.model)
        linked_research.append(C.ModelResearch(
            environment=row.environment, model=row.model, sample=row.sample,
            metrics=row.metrics, health_status=row.health_status,
            health_flags=row.health_flags,
            direction_breakdown=row.direction_breakdown,
            recent_vs_earlier=row.recent_vs_earlier, regime=row.regime,
            execution=row.execution, finding_ids=ids))

    # --- confidence, limitations, further investigation ------------------ #
    confidence = _confidence_and_limitations(
        samples, quality_lookup, envs, mods, regime_state, execution_report,
        collector)
    further = _further_investigation(samples, quality_lookup, envs, mods,
                                     regime_state, execution_report,
                                     collector, timeframe)

    # --- assemble report ------------------------------------------------- #
    findings = tuple(collector.findings)
    verified = tuple(f for f in findings
                     if f.classification == C.VERIFIED_OBSERVATION)
    statistical = tuple(f for f in findings
                        if f.classification == C.STATISTICAL_OBSERVATION)
    hypotheses = tuple(f for f in findings if f.classification == C.HYPOTHESIS)
    insufficient = tuple(f for f in findings
                         if f.classification == C.INSUFFICIENT_EVIDENCE)
    warnings = tuple(f for f in findings
                     if f.classification == C.DATA_QUALITY_WARNING)

    regime_research_dict = {
        "status": regime_state["status"],
        "timeframe": timeframe,
        "timeframe_minutes": regime_state["timeframe_minutes"],
        "as_of_utc": regime_state["as_of_utc"],
        "assets_requested": tuple(regime_state.get("assets_requested", ())),
        "assets_analysed": tuple(regime_state.get("assets_analysed", ())),
        "assets_missing": tuple(regime_state.get("assets_missing", ())),
        "asset_contexts": tuple(regime_state.get("asset_contexts", ())),
        "matching": dict(regime_state["matching"]),
        "unavailable_metrics": list(regime_state.get("unavailable_metrics", ())),
        "notes": tuple(regime_state.get("notes", ())),
        "models": regime_models,
    }

    execution_research_dict = None
    if execution_report is not None:
        execution_research_dict = {
            "execution_environment": execution_report.execution_environment,
            "environments": tuple(execution_report.environments),
            "models": execution_models,
            "by_instrument": tuple(execution_report.by_instrument),
            "by_session": tuple(execution_report.by_session),
            "by_direction": tuple(execution_report.by_direction),
            "other_environments": tuple(execution_report.other_environments),
            "data_quality": asdict(execution_report.data_quality),
            "unavailable_metrics": tuple(
                dict(item) for item in execution_report.unavailable_metrics),
            "methodology": dict(execution_report.methodology),
            "broker_offset_hours": execution_report.broker_offset_hours,
            "broker_offset_source": execution_report.broker_offset_source,
            "separate_from_strategy": True,
            "note": (
                "Execution quality is broker-only and reported separately "
                "from strategy findings. Poor execution is never presented "
                "as evidence that a strategy is poor."),
        }

    filters = {
        "date_from_utc": date_from,
        "date_to_utc": date_to,
        "models": list(mods),
        "environments": list(envs),
        "timeframe": timeframe,
        "as_of_utc": now,
        "include_execution": bool(include_execution),
        "cached": False,
    }

    report = C.ResearchReport(
        title=(
            "3rader AI Research Report — Models 1, 2 and 3: outcome, "
            "performance, market-regime and execution evidence investigation"),
        research_question=(
            "Using the stored Phase 4 evidence only: why do trades win or "
            "lose, which instruments, sessions, directions and market "
            "regimes are associated with stronger or weaker Model 1/2/3 "
            "outcomes, does execution quality contribute to poor outcomes, "
            "and what recurring patterns are supported by sufficient "
            "samples?"),
        models_examined=mods,
        instruments_examined=instruments,
        date_range=date_range,
        evidence_sources=evidence_sources,
        sample_sizes=tuple(samples),
        verified_observations=verified,
        statistical_observations=statistical,
        supporting_metrics=tuple(metric_groups),
        hypotheses=hypotheses,
        contradictory_evidence=tuple(collector.contradictions),
        missing_or_unreliable_data=tuple(collector.gaps),
        insufficient_evidence=insufficient,
        data_quality_warnings=warnings,
        confidence_and_limitations=confidence,
        further_investigation_required=further,
        findings=findings,
        models_research=tuple(linked_research),
        regime_research=regime_research_dict,
        execution_research=execution_research_dict,
        methodology=dict(RESEARCH_METHODOLOGY),
        filters=filters,
        generated_at_utc=now,
    )
    if use_cache or refresh:
        _cache_put(key, report)
    return report


# --------------------------------------------------------------------------- #
# Finding generators — environment-wide data quality
# --------------------------------------------------------------------------- #
def _environment_findings(collector: _Collector, envs, quality_lookup,
                          monitor_report) -> None:
    for env in envs:
        q = quality_lookup.get(env)
        if q is None:
            continue
        refs = ("evidence_sources:trading.monitor.build_monitor_report",
                f"supporting_metrics:environment_data_quality:{env}")
        cats = q.exclusion_categories
        inventory = q.outcome_inventory
        label = ENVIRONMENT_LABELS.get(env, env)
        # Excluded attempts are never counted as outcomes.
        if q.excluded_total:
            collector.add(
                C.DATA_QUALITY_WARNING, C.CATEGORY_DATA_QUALITY,
                (f"{label}: {q.excluded_total} of {q.considered} candidate "
                 f"attempt(s) were excluded by the Phase 2 normalizer and are "
                 f"not counted as closed outcomes (still open {cats.still_open}, "
                 f"not settled {cats.not_settled}, incomplete {cats.incomplete}, "
                 f"ambiguous {cats.ambiguous}, duplicate {cats.duplicate}, "
                 f"attribution-only {cats.attribution}, other {cats.other})."),
                environment=env, sample_size=q.considered,
                evidence_refs=refs,
                metrics={
                    "considered": q.considered,
                    "eligible_closed": q.eligible_closed,
                    "excluded_total": q.excluded_total,
                    "still_open": cats.still_open,
                    "not_settled": cats.not_settled,
                    "incomplete": cats.incomplete,
                    "ambiguous": cats.ambiguous,
                    "duplicate": cats.duplicate,
                    "attribution": cats.attribution,
                    "other": cats.other,
                },
                limitations=(
                    "Open, skipped, rejected and unverified attempts are not "
                    "closed outcomes and never enter any metric.",))
        if cats.incomplete + cats.ambiguous > 0:
            collector.add(
                C.DATA_QUALITY_WARNING, C.CATEGORY_DATA_QUALITY,
                (f"{label}: {cats.incomplete + cats.ambiguous} settled "
                 "candidate(s) were excluded as incomplete or ambiguous "
                 "evidence; they are disclosed but not counted in metrics."),
                environment=env,
                sample_size=cats.incomplete + cats.ambiguous,
                evidence_refs=refs,
                metrics={"incomplete": cats.incomplete,
                         "ambiguous": cats.ambiguous})
        if q.completeness_ratio is not None and q.completeness_ratio < MIN_COMPLETENESS:
            collector.add(
                C.DATA_QUALITY_WARNING, C.CATEGORY_DATA_QUALITY,
                (f"{label}: outcome completeness is {_pct(q.completeness_ratio)} "
                 f"(below the {MIN_COMPLETENESS * 100:.0f}% evidence-gate "
                 "minimum), so excluded incomplete or ambiguous attempts could "
                 "materially change any result."),
                environment=env, sample_size=q.completeness_denominator,
                evidence_refs=refs,
                metrics={"completeness_ratio": q.completeness_ratio,
                         "min_completeness": MIN_COMPLETENESS,
                         "completeness_denominator": q.completeness_denominator})
        elif q.completeness_ratio is None:
            collector.gap(
                "outcome_completeness_unavailable",
                (f"{label}: no settled attempts in scope, so source outcome "
                 "completeness cannot be computed."),
                environment=env, affected_count=0, evidence_refs=refs)
        if env != intel.ENV_BACKTEST and q.missing_model_attribution:
            collector.add(
                C.DATA_QUALITY_WARNING, C.CATEGORY_DATA_QUALITY,
                (f"{label}: {q.missing_model_attribution} closed record(s) "
                 "lack model attribution and are never attributed to a model."),
                environment=env, sample_size=q.missing_model_attribution,
                evidence_refs=refs,
                metrics={"missing_model_attribution": q.missing_model_attribution})
        if env == intel.ENV_BACKTEST and q.legacy_backtest_records:
            collector.add(
                C.DATA_QUALITY_WARNING, C.CATEGORY_DATA_QUALITY,
                (f"{label}: {q.legacy_backtest_records} legacy backtest "
                 "record(s) carry no model attribution and are not attributed "
                 "to any model."),
                environment=env, sample_size=q.legacy_backtest_records,
                evidence_refs=refs,
                metrics={"legacy_backtest_records": q.legacy_backtest_records})
        if q.missing_asset_attribution or q.missing_session_attribution:
            collector.add(
                C.DATA_QUALITY_WARNING, C.CATEGORY_DATA_QUALITY,
                (f"{label}: {q.missing_asset_attribution} closed record(s) "
                 f"lack asset attribution and {q.missing_session_attribution} "
                 "lack session attribution; those records form no slice on that "
                 "dimension but still count in model metrics."),
                environment=env,
                sample_size=q.missing_asset_attribution
                + q.missing_session_attribution,
                evidence_refs=refs,
                metrics={
                    "missing_asset_attribution": q.missing_asset_attribution,
                    "missing_session_attribution": q.missing_session_attribution})
        if inventory.open_rows or inventory.open_ambiguous_claims \
                or inventory.open_unverified_offset:
            collector.add(
                C.DATA_QUALITY_WARNING, C.CATEGORY_DATA_QUALITY,
                (f"{label}: {inventory.open_rows} outcome row(s) remain OPEN "
                 f"({inventory.open_ambiguous_claims} ambiguous broker claims, "
                 f"{inventory.open_unverified_offset} unverified broker "
                 "offset); none is treated as a closed outcome."),
                environment=env, sample_size=inventory.open_rows,
                evidence_refs=refs,
                metrics={"open_rows": inventory.open_rows,
                         "open_ambiguous_claims": inventory.open_ambiguous_claims,
                         "open_unverified_offset": inventory.open_unverified_offset})
        if inventory.closed_path_incomplete:
            collector.add(
                C.DATA_QUALITY_WARNING, C.CATEGORY_DATA_QUALITY,
                (f"{label}: {inventory.closed_path_incomplete} closed "
                 "outcome(s) have an INCOMPLETE MFE/MAE path; their realised R "
                 "is counted, but excursion statistics are not summarised."),
                environment=env, sample_size=inventory.closed_path_incomplete,
                evidence_refs=refs,
                metrics={"closed_rows": inventory.closed_rows,
                         "closed_path_complete": inventory.closed_path_complete,
                         "closed_path_incomplete": inventory.closed_path_incomplete})
        if env == intel.ENV_BACKTEST:
            collector.add(
                C.STATISTICAL_OBSERVATION, C.CATEGORY_DATA_QUALITY,
                ("Backtest evidence is historical strategy simulation; it is "
                 "kept separate from paper and broker evidence and is never "
                 "treated as live performance."),
                environment=env,
                sample_size=sum(p.metrics.n_trades
                                for p in monitor_report.model_performance
                                if p.environment == env),
                evidence_refs=refs,
                metrics={"environment": env, "simulation": True})
        elif env == intel.ENV_PAPER:
            collector.add(
                C.STATISTICAL_OBSERVATION, C.CATEGORY_TRADE_OUTCOMES,
                ("Paper evidence uses simulated fills from the paper-forward "
                 "executors; it is kept separate from broker evidence and is "
                 "not broker performance."),
                environment=env,
                sample_size=sum(p.metrics.n_trades
                                for p in monitor_report.model_performance
                                if p.environment == env),
                evidence_refs=refs,
                metrics={"environment": env, "simulated_fills": True})
        else:
            collector.add(
                C.STATISTICAL_OBSERVATION, C.CATEGORY_TRADE_OUTCOMES,
                ("Broker evidence comes from broker-observed closed positions "
                 "with verified deal evidence; it is kept separate from paper "
                 "and backtest evidence."),
                environment=env,
                sample_size=sum(p.metrics.n_trades
                                for p in monitor_report.model_performance
                                if p.environment == env),
                evidence_refs=refs,
                metrics={"environment": env})


# --------------------------------------------------------------------------- #
# Finding generators — one model x environment slice
# --------------------------------------------------------------------------- #
def _model_refs(prefix: str) -> dict:
    return {
        "metrics": f"supporting_metrics:outcome_metrics:{prefix}",
        "breakdowns": f"supporting_metrics:breakdowns:{prefix}",
        "regime": f"supporting_metrics:regime_outcomes:{prefix}",
        "sample": f"sample_sizes:{prefix}",
        "research": f"models_research:{prefix}",
    }


def _model_findings_backtest(ctx: dict) -> None:
    collector = ctx["collector"]
    prefix = ctx["prefix"]
    refs = _model_refs(prefix)
    metrics = ctx["metrics"]
    env = ctx["environment"]
    model = ctx["model"]
    label = ENVIRONMENT_LABELS.get(env, env)
    if metrics.n_trades == 0:
        collector.add(
            C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MODEL_PERFORMANCE,
            (f"{model} ({label}): no closed simulated trades in scope; "
             "backtest performance cannot be assessed."),
            environment=env, model=model, sample_size=0,
            evidence_refs=(refs["metrics"], refs["sample"]),
            metrics={"n_trades": 0})
        return
    collector.add(
        C.STATISTICAL_OBSERVATION, C.CATEGORY_MODEL_PERFORMANCE,
        (f"{model} ({label}): {metrics.n_trades} closed simulated trade(s) "
        f"({metrics.sample_label}): {metrics.wins} win(s), {metrics.losses} "
        f"loss(es), {metrics.breakevens} breakeven(s); win rate "
        f"{_pct(metrics.win_rate)}, expectancy {_num(metrics.expectancy_r, ' R')}, "
        f"net {_num(metrics.total_r, ' R')}, max drawdown "
        f"{_num(metrics.max_drawdown_r, ' R')}. Historical simulation only — "
        "never used for live health classification."),
        environment=env, model=model, instruments=ctx["instruments"],
        sample_size=metrics.n_trades,
        evidence_refs=(refs["metrics"], refs["sample"]),
        metrics=_core_metrics(metrics),
        limitations=(
            "Backtest results are historical simulations and are kept "
            "separate from paper and broker evidence.",))
    if metrics.n_trades < MIN_CLOSED_TRADES:
        collector.add(
            C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MODEL_PERFORMANCE,
            (f"{model} ({label}): {metrics.n_trades} closed simulated trade(s) "
             f"is below the {MIN_CLOSED_TRADES}-trade evidence floor; no "
             "reliable performance conclusion is drawn."),
            environment=env, model=model, sample_size=metrics.n_trades,
            evidence_refs=(refs["metrics"], refs["sample"]),
            metrics={"n_trades": metrics.n_trades,
                     "min_closed_trades": MIN_CLOSED_TRADES})
    _slice_patterns(ctx, backtest=True)


def _model_findings_live(ctx: dict) -> None:
    collector = ctx["collector"]
    prefix = ctx["prefix"]
    refs = _model_refs(prefix)
    metrics = ctx["metrics"]
    env = ctx["environment"]
    model = ctx["model"]
    label = ENVIRONMENT_LABELS.get(env, env)
    perf = ctx["perf"]
    health = ctx["health"]
    sample = ctx["sample"]
    env_quality = ctx["env_quality"]

    if metrics.n_trades == 0:
        collector.add(
            C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MODEL_PERFORMANCE,
            (f"{model} ({label}): no closed verified trades in scope; "
             "performance cannot be assessed and no profitable or "
             "unprofitable conclusion is drawn."),
            environment=env, model=model, sample_size=0,
            evidence_refs=(refs["metrics"], refs["sample"]),
            metrics={"n_trades": 0})
        collector.gap(
            "no_closed_outcomes",
            f"{model} ({label}): no closed verified trade outcome exists in "
            "the research window.",
            environment=env, model=model, affected_count=0,
            evidence_refs=(refs["metrics"], refs["sample"]))
        return

    # Verified observation: the exact outcome distribution from the Task 2 engine.
    collector.add(
        C.VERIFIED_OBSERVATION, C.CATEGORY_TRADE_OUTCOMES,
        (f"{model} ({label}): {metrics.n_trades} closed verified trade(s) "
         f"({metrics.sample_label}): {metrics.wins} win(s), {metrics.losses} "
         f"loss(es), {metrics.breakevens} breakeven(s); win rate "
         f"{_pct(metrics.win_rate)}, average win {_num(metrics.avg_win_r, ' R')}, "
         f"average loss {_num(metrics.avg_loss_r, ' R')}, expectancy "
         f"{_num(metrics.expectancy_r, ' R')}, net {_num(metrics.total_r, ' R')}, "
         f"longest loss streak {metrics.longest_loss_streak}, current loss "
         f"streak {_current_loss_streak(ctx['records'])}."),
        environment=env, model=model, instruments=ctx["instruments"],
        sample_size=metrics.n_trades,
        evidence_refs=(refs["metrics"], refs["sample"], refs["research"]),
        metrics=_core_metrics(metrics),
        limitations=(
            "Counts and R-multiples are taken verbatim from the Phase 2 "
            "normalizers and Phase 4 Task 1 outcomes; breakevens remain in "
            "the win-rate and expectancy denominators.",))

    # Evidence gate: never label a small sample.
    if metrics.n_trades < MIN_CLOSED_TRADES:
        collector.add(
            C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MODEL_PERFORMANCE,
            (f"{model} ({label}): {metrics.n_trades} closed verified trade(s) "
             f"is below the {MIN_CLOSED_TRADES}-trade evidence floor "
             f"(sample tier: {metrics.sample_label}); profitability or "
             "underperformance is not concluded from this sample."),
            environment=env, model=model, sample_size=metrics.n_trades,
            evidence_refs=(refs["metrics"], refs["sample"]),
            metrics={"n_trades": metrics.n_trades,
                     "min_closed_trades": MIN_CLOSED_TRADES,
                     "sample_label": metrics.sample_label},
            limitations=("Small samples cannot separate edge from noise.",))
    completeness = (env_quality.completeness_ratio
                    if env_quality is not None else None)
    if metrics.n_trades >= MIN_CLOSED_TRADES and (
            completeness is None or completeness < MIN_COMPLETENESS):
        collector.add(
            C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MODEL_PERFORMANCE,
            (f"{model} ({label}): outcome completeness "
             f"{_pct(completeness)} is below the "
             f"{MIN_COMPLETENESS * 100:.0f}% evidence-gate minimum; excluded "
             "incomplete or ambiguous attempts could change the result, so no "
             "performance conclusion is drawn."),
            environment=env, model=model, sample_size=metrics.n_trades,
            evidence_refs=(refs["metrics"], refs["sample"]),
            metrics={"completeness_ratio": completeness,
                     "min_completeness": MIN_COMPLETENESS})

    # Health classification, reused verbatim from Task 2.
    if health is not None and health.status != mon.HEALTH_INSUFFICIENT:
        health_text = {
            mon.HEALTH_HEALTHY: "healthy (positive expectancy, no risk flags)",
            mon.HEALTH_UNHEALTHY: "unhealthy (negative expectancy)",
            mon.HEALTH_CAUTION: ("caution (positive expectancy with risk flags, "
                                 "or zero expectancy)"),
        }.get(health.status, health.status)
        flags = ", ".join(health.flags) if health.flags else "none"
        collector.add(
            C.STATISTICAL_OBSERVATION, C.CATEGORY_MODEL_PERFORMANCE,
            (f"{model} ({label}): Task 2 health status is {health_text}; risk "
             f"flags: {flags}. This is a statistical description of stored "
             "closed outcomes, not a diagnosis of cause."),
            environment=env, model=model, sample_size=metrics.n_trades,
            evidence_refs=(refs["metrics"], refs["research"]),
            metrics={"health_status": health.status,
                     "health_flags": list(health.flags),
                     "expectancy_r": metrics.expectancy_r,
                     "n_trades": metrics.n_trades})
        if health.status == mon.HEALTH_UNHEALTHY:
            collector.add(
                C.HYPOTHESIS, C.CATEGORY_MODEL_PERFORMANCE,
                (f"{model} ({label}): negative expectancy over "
                 f"{metrics.n_trades} closed trades raises the hypothesis "
                 "that the model is underperforming in this environment; "
                 "possible explanations require further investigation (entry "
                 "quality, execution, market regime or sample bias)."),
                environment=env, model=model, sample_size=metrics.n_trades,
                evidence_refs=(refs["metrics"], refs["breakdowns"]),
                metrics={"expectancy_r": metrics.expectancy_r,
                         "n_trades": metrics.n_trades},
                limitations=(
                    "A hypothesis only; the stored evidence does not establish "
                    "why expectancy is negative."))
        if "extended_loss_streak" in health.flags:
            collector.add(
                C.STATISTICAL_OBSERVATION, C.CATEGORY_RECURRING_PATTERN,
                (f"{model} ({label}): the longest losing streak is "
                 f"{metrics.longest_loss_streak} closed trade(s), at or above "
                 f"the {EXTENDED_LOSS_STREAK}-trade attention threshold."),
                environment=env, model=model, sample_size=metrics.n_trades,
                evidence_refs=(refs["metrics"],),
                metrics={"longest_loss_streak": metrics.longest_loss_streak,
                         "threshold": EXTENDED_LOSS_STREAK})
        if "recent_negative_expectancy" in health.flags:
            recent = ctx["recent_vs_earlier"]["recent"]
            collector.add(
                C.STATISTICAL_OBSERVATION, C.CATEGORY_RECURRING_PATTERN,
                (f"{model} ({label}): the most recent "
                 f"{recent['n_trades']} closed trade(s) have negative "
                 f"expectancy ({_num(recent['expectancy_r'], ' R')}), a sign of "
                 "deterioration versus earlier closed trades."),
                environment=env, model=model, sample_size=recent["n_trades"],
                evidence_refs=(refs["breakdowns"],),
                metrics={"recent": recent,
                         "earlier": ctx["recent_vs_earlier"]["earlier"],
                         "delta_expectancy_r": ctx["recent_vs_earlier"][
                             "delta_expectancy_r"]})

    # Recent vs earlier (statistical, always reported when enough trades).
    rve = ctx["recent_vs_earlier"]
    if rve["total_trades"] > rve["window"]:
        delta = rve["delta_expectancy_r"]
        direction_word = ("improved" if delta is not None and delta > 0
                          else "deteriorated" if delta is not None and delta < 0
                          else "was unchanged")
        collector.add(
            C.STATISTICAL_OBSERVATION, C.CATEGORY_MODEL_PERFORMANCE,
            (f"{model} ({label}): recent {rve['window']} closed trades "
             f"expectancy {_num(rve['recent']['expectancy_r'], ' R')} versus "
             f"{_num(rve['earlier']['expectancy_r'], ' R')} for the earlier "
             f"{rve['earlier']['n_trades']} closed trade(s) — expectancy "
             f"{direction_word} by {_num(delta, ' R')}."),
            environment=env, model=model,
            sample_size=rve["total_trades"],
            evidence_refs=(refs["breakdowns"],),
            metrics={"window": rve["window"],
                     "recent": rve["recent"], "earlier": rve["earlier"],
                     "delta_expectancy_r": delta},
            limitations=(
                "Recent/earlier windows are deterministic slices of the same "
                "closed outcomes; the difference is not a significance test.",))
    _slice_patterns(ctx, backtest=False)


def _slice_patterns(ctx: dict, *, backtest: bool) -> None:
    """Instrument / session / direction / concentration pattern findings."""
    collector = ctx["collector"]
    prefix = ctx["prefix"]
    refs = _model_refs(prefix)
    env = ctx["environment"]
    model = ctx["model"]
    label = ENVIRONMENT_LABELS.get(env, env)
    kind = "simulated" if backtest else "closed verified"

    for dimension, rows in (("instrument", ctx["asset_rows"]),
                            ("session", ctx["session_rows"])):
        for row in rows:
            if row.metrics.n_trades == 0:
                continue
            if row.strength in (mon.STRENGTH_STRONGER, mon.STRENGTH_WEAKER):
                word = "stronger" if row.strength == mon.STRENGTH_STRONGER \
                    else "weaker"
                slice_finding = collector.add(
                    C.STATISTICAL_OBSERVATION, C.CATEGORY_RECURRING_PATTERN,
                    (f"{model} ({label}): {dimension} {row.label} is {word} "
                     f"across {row.metrics.n_trades} {kind} trade(s) "
                     f"({row.metrics.sample_label}): expectancy "
                     f"{_num(row.metrics.expectancy_r, ' R')}, win rate "
                     f"{_pct(row.metrics.win_rate)}, net "
                     f"{_num(row.metrics.total_r, ' R')}."),
                    environment=env, model=model,
                    instruments=((row.key,) if dimension == "instrument"
                                 else ctx["instruments"]),
                    sample_size=row.metrics.n_trades,
                    evidence_refs=(refs["breakdowns"],),
                    metrics={"dimension": dimension, "key": row.key,
                             "label": row.label,
                             "metrics": _core_metrics(row.metrics),
                             "strength": row.strength},
                    limitations=(
                        f"Descriptive slice with n >= {STRENGTH_MIN_TRADES}; "
                        "not a significance test and not evidence of cause.",))
                if row.strength == mon.STRENGTH_WEAKER:
                    hypothesis = collector.add(
                        C.HYPOTHESIS, C.CATEGORY_RECURRING_PATTERN,
                        (f"{model} ({label}): repeated weaker outcomes on "
                         f"{dimension} {row.label} may indicate an "
                         f"{dimension}-specific weakness in how the model "
                         "behaves in that context; this is a hypothesis for "
                         "further investigation, not a verified cause."),
                        environment=env, model=model,
                        instruments=((row.key,) if dimension == "instrument"
                                     else ctx["instruments"]),
                        sample_size=row.metrics.n_trades,
                        evidence_refs=(refs["breakdowns"], refs["metrics"]),
                        metrics={"dimension": dimension, "key": row.key,
                                 "metrics": _core_metrics(row.metrics)},
                        limitations=(
                            "A hypothesis only; the stored evidence does not "
                            "establish why this slice is weaker.",))
                    overall = ctx["metrics"]
                    if (overall.expectancy_r is not None
                            and overall.expectancy_r > 0
                            and overall.n_trades >= MIN_CLOSED_TRADES):
                        collector.contradict(
                            (f"{model} ({label}): the overall expectancy "
                             f"({_num(overall.expectancy_r, ' R')} over "
                             f"{overall.n_trades} trade(s)) is positive, so "
                             f"the weaker {dimension} {row.label} slice "
                             "qualifies rather than establishes a general "
                             "model weakness."),
                            [slice_finding, hypothesis], environment=env,
                            model=model,
                            evidence_refs=(refs["metrics"], refs["breakdowns"]),
                            metrics={"overall": _core_metrics(overall),
                                     "slice": _core_metrics(row.metrics)})
                elif (ctx["metrics"].expectancy_r is not None
                      and ctx["metrics"].expectancy_r < 0
                      and ctx["metrics"].n_trades >= MIN_CLOSED_TRADES):
                    collector.contradict(
                        (f"{model} ({label}): the overall expectancy "
                         f"({_num(ctx['metrics'].expectancy_r, ' R')} over "
                         f"{ctx['metrics'].n_trades} trade(s)) is negative, so "
                         f"the stronger {dimension} {row.label} slice does not "
                         "establish a general positive edge."),
                        [slice_finding], environment=env, model=model,
                        evidence_refs=(refs["metrics"], refs["breakdowns"]),
                        metrics={"overall": _core_metrics(ctx["metrics"]),
                                 "slice": _core_metrics(row.metrics)})
            elif 0 < row.metrics.n_trades < STRENGTH_MIN_TRADES:
                collector.add(
                    C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MODEL_PERFORMANCE,
                    (f"{model} ({label}): {dimension} {row.label} has only "
                     f"{row.metrics.n_trades} {kind} trade(s), below the "
                     f"{STRENGTH_MIN_TRADES}-trade breakdown floor; no "
                     "stronger/weaker label is assigned."),
                    environment=env, model=model,
                    instruments=((row.key,) if dimension == "instrument"
                                 else ctx["instruments"]),
                    sample_size=row.metrics.n_trades,
                    evidence_refs=(refs["breakdowns"],),
                    metrics={"dimension": dimension, "key": row.key,
                             "n_trades": row.metrics.n_trades,
                             "min_trades": STRENGTH_MIN_TRADES})

    # Long versus short.
    for slice_outcome in ctx["direction_slices"]:
        if slice_outcome.n_trades == 0:
            continue
        if slice_outcome.n_trades < STRENGTH_MIN_TRADES:
            collector.add(
                C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MODEL_PERFORMANCE,
                (f"{model} ({label}): direction {slice_outcome.label} has only "
                 f"{slice_outcome.n_trades} {kind} trade(s), below the "
                 f"{STRENGTH_MIN_TRADES}-trade floor; no conclusion is drawn."),
                environment=env, model=model,
                sample_size=slice_outcome.n_trades,
                evidence_refs=(refs["breakdowns"],),
                metrics=asdict(slice_outcome))
        else:
            collector.add(
                C.STATISTICAL_OBSERVATION, C.CATEGORY_MODEL_PERFORMANCE,
                (f"{model} ({label}): {slice_outcome.label} trades "
                 f"({slice_outcome.n_trades} {kind}, "
                 f"{slice_outcome.sample_label}) have expectancy "
                 f"{_num(slice_outcome.expectancy_r, ' R')}, win rate "
                 f"{_pct(slice_outcome.win_rate)}, net "
                 f"{_num(slice_outcome.total_r, ' R')}."),
                environment=env, model=model,
                sample_size=slice_outcome.n_trades,
                evidence_refs=(refs["breakdowns"],),
                metrics=asdict(slice_outcome),
                limitations=("Descriptive slice; not a significance test.",))

    # Loss concentration (reused from Task 2).
    concentration = ctx["concentration"]
    if concentration is not None and concentration.top_loss_asset:
        collector.add(
            C.STATISTICAL_OBSERVATION, C.CATEGORY_RECURRING_PATTERN,
            (f"{model} ({label}): {concentration.top_loss_asset} accounts for "
             f"{_pct(concentration.top_loss_share)} of gross loss R across "
             f"{len(concentration.assets_with_losses)} losing instrument(s)."),
            environment=env, model=model,
            instruments=(concentration.top_loss_asset,),
            sample_size=None,
            evidence_refs=(refs["breakdowns"],),
            metrics={"top_loss_asset": concentration.top_loss_asset,
                     "top_loss_share": concentration.top_loss_share,
                     "total_gross_loss_r": concentration.total_gross_loss_r,
                     "assets_with_losses": list(concentration.assets_with_losses),
                     "insufficiently_sampled_assets": list(
                         concentration.insufficiently_sampled_assets)},
            limitations=(
                "Loss concentration is arithmetic over stored closed outcomes "
                "and does not establish why losses occurred.",))
    if concentration is not None and concentration.insufficiently_sampled_assets:
        collector.add(
            C.INSUFFICIENT_EVIDENCE, C.CATEGORY_RECURRING_PATTERN,
            (f"{model} ({label}): instrument(s) "
             f"{', '.join(concentration.insufficiently_sampled_assets)} have "
             f"fewer than {STRENGTH_MIN_TRADES} closed trade(s); repeated-loss "
             "patterns on them are not concluded."),
            environment=env, model=model,
            instruments=tuple(concentration.insufficiently_sampled_assets),
            sample_size=None, evidence_refs=(refs["breakdowns"],),
            metrics={"insufficiently_sampled_assets": list(
                concentration.insufficiently_sampled_assets),
                "min_trades": STRENGTH_MIN_TRADES})


# --------------------------------------------------------------------------- #
# Finding generators — cross-model comparison (within one environment)
# --------------------------------------------------------------------------- #
def _comparison_findings(collector: _Collector, envs, comparison_lookup,
                         perf_lookup) -> None:
    for env in envs:
        comparison = comparison_lookup.get(env)
        if comparison is None:
            continue
        label = ENVIRONMENT_LABELS.get(env, env)
        if env == intel.ENV_BACKTEST:
            continue  # backtest comparisons are not used for live ranking
        sufficient = [row for row in comparison.rows if row.evidence_sufficient]
        if comparison.ranking_available:
            ranked = comparison.ranked_models
            parts = []
            for model in ranked:
                row = next(r for r in comparison.rows if r.model == model)
                parts.append(
                    f"{model} expectancy {_num(row.metrics.expectancy_r, ' R')} "
                    f"over {row.metrics.n_trades} trade(s)")
            collector.add(
                C.STATISTICAL_OBSERVATION, C.CATEGORY_MODEL_COMPARISON,
                (f"{label}: models meeting the evidence gate ranked by "
                 f"expectancy R — " + "; ".join(parts) + ". Models with "
                 "different sample sizes or sample tiers are not established "
                 "as meaningfully different by this ranking alone."),
                environment=env, sample_size=sum(
                    r.metrics.n_trades for r in sufficient),
                evidence_refs=(f"supporting_metrics:outcome_metrics:{env}:*",),
                metrics={"ranked_models": list(ranked),
                         "ranking_basis": comparison.ranking_basis,
                         "rows": [
                             {"model": r.model,
                              "n_trades": r.metrics.n_trades,
                              "expectancy_r": r.metrics.expectancy_r,
                              "win_rate": r.metrics.win_rate,
                              "evidence_sufficient": r.evidence_sufficient,
                              "evidence_note": r.evidence_note}
                             for r in comparison.rows]},
                limitations=(
                    "Ranking is descriptive within one environment only; "
                    "paper, broker and backtest results are never merged.",))
        else:
            collector.add(
                C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MODEL_COMPARISON,
                (f"{label}: fewer than two models meet the evidence gate, so "
                 "no cross-model ranking is reported. " +
                 " ".join(comparison.notes)),
                environment=env, sample_size=sum(
                    r.metrics.n_trades for r in comparison.rows),
                evidence_refs=(f"supporting_metrics:outcome_metrics:{env}:*",),
                metrics={"rows": [
                    {"model": r.model, "n_trades": r.metrics.n_trades,
                     "evidence_sufficient": r.evidence_sufficient}
                    for r in comparison.rows]})
        # Models that fail the gate are explicitly not compared.
        for row in comparison.rows:
            if not row.evidence_sufficient:
                collector.add(
                    C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MODEL_COMPARISON,
                    (f"{label}: {row.model} is not ranked or compared — "
                     f"{row.evidence_note}"),
                    environment=env, model=row.model,
                    sample_size=row.metrics.n_trades,
                    evidence_refs=(f"supporting_metrics:outcome_metrics:{env}:{row.model}",),
                    metrics={"n_trades": row.metrics.n_trades,
                             "evidence_note": row.evidence_note})


# --------------------------------------------------------------------------- #
# Finding generators — execution quality (Task 4 reuse; broker only)
# --------------------------------------------------------------------------- #
def _execution_findings(collector: _Collector, execution_report,
                        exec_model_lookup, perf_lookup, mods) -> None:
    dq = execution_report.data_quality
    env = execution_report.execution_environment
    refs_summary = "supporting_metrics:execution_summary"
    for model in mods:
        row = exec_model_lookup.get(model)
        if row is None:
            continue
        metrics = row.metrics
        quality = row.quality.classification
        refs = (refs_summary, f"models_research:{env}:{model}")
        if metrics.submitted_attempts < MIN_EXECUTION_SAMPLES:
            collector.add(
                C.INSUFFICIENT_EVIDENCE, C.CATEGORY_EXECUTION_QUALITY,
                (f"{model}: only {metrics.submitted_attempts} submitted broker "
                 f"execution attempt(s), below the {MIN_EXECUTION_SAMPLES}-"
                 "attempt execution floor; execution quality is not "
                 f"classified ({quality})."),
                environment=env, model=model,
                sample_size=metrics.submitted_attempts,
                evidence_refs=refs,
                metrics={"submitted_attempts": metrics.submitted_attempts,
                         "min_execution_samples": MIN_EXECUTION_SAMPLES,
                         "quality": quality})
            continue
        collector.add(
            C.STATISTICAL_OBSERVATION, C.CATEGORY_EXECUTION_QUALITY,
            (f"{model}: execution quality classification is {quality} over "
             f"{metrics.submitted_attempts} submitted broker attempt(s) "
             f"(filled {metrics.filled_attempts}, rejected "
             f"{metrics.rejected_attempts}, partial "
             f"{metrics.partial_fill_attempts}, unconfirmed "
             f"{metrics.unconfirmed_attempts}); execution success rate "
             f"{_pct(metrics.execution_success_rate)}, rejection frequency "
             f"{_pct(metrics.rejection_frequency)}, mean absolute slippage "
             f"{metrics.slippage.mean_abs_bps if metrics.slippage.mean_abs_bps is not None else 'n/a'} bps "
             f"({metrics.slippage.samples} sample(s)), p95 fill latency "
             f"{metrics.submission_to_fill_latency_ms.p95_ms if metrics.submission_to_fill_latency_ms.p95_ms is not None else 'n/a'} ms."),
            environment=env, model=model,
            sample_size=metrics.submitted_attempts,
            evidence_refs=refs,
            metrics={"quality": quality,
                     "reasons": list(row.quality.reasons),
                     "inputs": dict(row.quality.inputs),
                     "metrics": _execution_metrics_dict(metrics)},
            limitations=(
                "Execution classification uses engineering-default thresholds "
                "and describes broker execution only; it does not attribute "
                "P/L to execution and is kept separate from strategy findings.",))

        if quality in (QUALITY_POOR, QUALITY_DEGRADED):
            finding = collector.add(
                C.STATISTICAL_OBSERVATION, C.CATEGORY_EXECUTION_QUALITY,
                (f"{model}: broker execution conditions show {quality} "
                 f"({'; '.join(row.quality.reasons)}). This is an execution "
                 "observation and is not by itself evidence that the model's "
                 "strategy is poor."),
                environment=env, model=model,
                sample_size=metrics.submitted_attempts,
                evidence_refs=refs,
                metrics={"quality": quality,
                         "reasons": list(row.quality.reasons),
                         "inputs": dict(row.quality.inputs)},
                limitations=(
                    "Execution defects are kept separate from strategy "
                    "defects; a poor strategy is not inferred from poor "
                    "execution."))
            perf = perf_lookup.get((env, model))
            hypothesis = collector.add(
                C.HYPOTHESIS, C.CATEGORY_EXECUTION_QUALITY,
                (f"{model}: {quality} broker execution may be contributing to "
                 "observed outcomes (slippage, rejections, partial fills, "
                 "unconfirmed evidence or latency). This requires further "
                 "investigation to separate execution effects from strategy "
                 "effects."),
                environment=env, model=model,
                sample_size=metrics.submitted_attempts,
                evidence_refs=refs,
                metrics={"quality": quality,
                         "expectancy_r": (perf.metrics.expectancy_r
                                          if perf is not None else None),
                         "n_trades": (perf.metrics.n_trades
                                      if perf is not None else 0)},
                limitations=(
                    "Correlation only: execution conditions and outcomes are "
                    "measured separately and are not linked per trade here.",))
            # Contradictory evidence: is there strategy-side evidence that
            # argues against execution being the sole driver?
            counter = []
            paper = perf_lookup.get((intel.ENV_PAPER, model))
            if paper is not None and paper.metrics.n_trades >= MIN_CLOSED_TRADES \
                    and paper.metrics.expectancy_r is not None \
                    and paper.metrics.expectancy_r < 0:
                counter.append(("paper_expectancy_negative", {
                    "paper_n_trades": paper.metrics.n_trades,
                    "paper_expectancy_r": paper.metrics.expectancy_r}))
            if perf is not None and perf.metrics.n_trades >= MIN_CLOSED_TRADES \
                    and perf.metrics.expectancy_r is not None \
                    and perf.metrics.expectancy_r > 0:
                counter.append(("positive_expectancy_despite_execution", {
                    "n_trades": perf.metrics.n_trades,
                    "expectancy_r": perf.metrics.expectancy_r}))
            if counter:
                parts = []
                extra_refs: list[str] = []
                for name, values in counter:
                    if name == "paper_expectancy_negative":
                        parts.append(
                            "paper (simulated-fill) evidence for the same model "
                            "also shows negative expectancy "
                            f"({_num(values['paper_expectancy_r'], ' R')} over "
                            f"{values['paper_n_trades']} paper trade(s)), which "
                            "suggests the weakness is not solely a broker "
                            "execution effect")
                        # Only reachable when paper is part of this report's
                        # view, in which case the paper metric group exists.
                        extra_refs.append(
                            f"supporting_metrics:outcome_metrics:"
                            f"{intel.ENV_PAPER}:{model}")
                    elif name == "positive_expectancy_despite_execution":
                        parts.append(
                            "the broker closed outcomes still show positive "
                            f"expectancy ({_num(values['expectancy_r'], ' R')} "
                            f"over {values['n_trades']} trade(s)) despite "
                            "degraded execution, which argues against execution "
                            "being the dominant driver")
                collector.contradict(
                    (f"{model}: evidence qualifying the execution hypothesis — "
                     + "; ".join(parts) + "."),
                    [finding, hypothesis], environment=env, model=model,
                    evidence_refs=refs + tuple(extra_refs),
                    metrics=dict(counter))

        if metrics.rejected_attempts or metrics.unconfirmed_attempts \
                or metrics.partial_fill_attempts:
            collector.add(
                C.DATA_QUALITY_WARNING, C.CATEGORY_EXECUTION_QUALITY,
                (f"{model}: broker execution recorded "
                 f"{metrics.rejected_attempts} rejection(s), "
                 f"{metrics.unconfirmed_attempts} unconfirmed attempt(s) and "
                 f"{metrics.partial_fill_attempts} partial fill(s); these are "
                 "execution evidence, not closed trade outcomes."),
                environment=env, model=model,
                sample_size=metrics.submitted_attempts,
                evidence_refs=refs,
                metrics={"rejected_attempts": metrics.rejected_attempts,
                         "unconfirmed_attempts": metrics.unconfirmed_attempts,
                         "partial_fill_attempts": metrics.partial_fill_attempts})

    if dq.attempts_total == 0:
        collector.gap(
            "no_execution_evidence",
            ("No broker execution journal attempts exist in scope; execution "
             "quality cannot be investigated."),
            environment=env, affected_count=0, evidence_refs=(refs_summary,))
    else:
        gap_fields = {
            "unverified_offset_fills": dq.unverified_offset_fills,
            "missing_fill_timestamp": dq.missing_fill_timestamp,
            "missing_submission_timestamp": dq.missing_submission_timestamp,
            "missing_reply_timestamp": dq.missing_reply_timestamp,
            "invalid_prices": dq.invalid_prices,
            "unmatched_observations": dq.unmatched_observations,
            "unmatched_deals": dq.unmatched_deals,
            "detached_order_observations": dq.detached_order_observations,
        }
        affected = {k: v for k, v in gap_fields.items() if v}
        if affected:
            collector.add(
                C.DATA_QUALITY_WARNING, C.CATEGORY_EXECUTION_QUALITY,
                ("Broker execution evidence has data-quality gaps: " +
                 ", ".join(f"{k}={v}" for k, v in sorted(affected.items())) +
                 "; affected attempts are disclosed and never estimated."),
                environment=env, sample_size=sum(affected.values()),
                evidence_refs=(refs_summary,),
                metrics=affected)
        for item in execution_report.unavailable_metrics:
            collector.gap(
                f"execution_unavailable:{item.get('metric')}",
                f"Execution metric unavailable: {item.get('reason')}",
                environment=env, affected_count=None,
                evidence_refs=(refs_summary,))
    collector.add(
        C.STATISTICAL_OBSERVATION, C.CATEGORY_EXECUTION_QUALITY,
        ("Execution evidence covers the broker environment only; paper and "
         "backtest records carry no execution facts and are excluded from "
         "execution metrics."),
        environment=env,
        sample_size=dq.attempts_included,
        evidence_refs=(refs_summary,),
        metrics={"attempts_included": dq.attempts_included,
                 "other_environments": [
                     {"environment": e.environment, "record_count": e.record_count}
                     for e in execution_report.other_environments]})


# --------------------------------------------------------------------------- #
# Finding generators — market regime associations
# --------------------------------------------------------------------------- #
def _regime_findings(collector: _Collector, regime_state, regime_models, envs,
                     mods, samples, timeframe) -> None:
    analysed = regime_state["status"] == "analysed"
    missing = regime_state.get("assets_missing") or ()
    if not analysed:
        collector.add(
            C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MARKET_REGIME,
            ("No usable local market-regime data exists for the instruments in "
             "scope; no regime/outcome relationship can be investigated."),
            sample_size=0,
            evidence_refs=("supporting_metrics:regime_summary",),
            metrics={"timeframe": timeframe,
                     "assets_missing": list(missing)})
        collector.gap(
            "market_regime_data_unavailable",
            ("Market-regime evidence is unavailable for the instruments in "
             "scope; regime/outcome associations are not investigated."),
            affected_count=len(missing),
            evidence_refs=("supporting_metrics:regime_summary",))
        return
    for item in missing:
        collector.gap(
            f"regime_data_missing:{item.get('reason')}",
            (f"{item.get('asset')}: no usable market-regime history "
             f"({item.get('reason')}); trades on this instrument are excluded "
             "from regime matching and never assigned a guessed regime."),
            affected_count=None,
            evidence_refs=("regime_research", "supporting_metrics:regime_summary"))

    for environment in envs:
        for model in mods:
            prefix = f"{environment}:{model}"
            section = regime_models.get(prefix)
            if section is None:
                continue
            label = ENVIRONMENT_LABELS.get(environment, environment)
            slices = [s for s in section["slices"] if s.n_trades > 0]
            matched = section["matched_trades"]
            total = matched + section["unmatched_trades"]
            refs = (f"supporting_metrics:regime_outcomes:{prefix}", "regime_research")
            if matched == 0:
                collector.add(
                    C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MARKET_REGIME,
                    (f"{model} ({label}): no closed trade could be matched to a "
                     f"fresh, classified {timeframe} regime bar "
                     f"({section['unmatched']}); no regime/outcome "
                     "relationship is reported."),
                    environment=environment, model=model,
                    sample_size=total, evidence_refs=refs,
                    metrics={"matched_trades": 0,
                             "unmatched": section["unmatched"],
                             "timeframe": timeframe})
                if section["unmatched"].get("stale"):
                    collector.gap(
                        "regime_data_stale",
                        (f"{model} ({label}): {section['unmatched']['stale']} "
                         f"trade(s) had only stale {timeframe} regime bars and "
                         "were refused."),
                        environment=environment, model=model,
                        affected_count=section["unmatched"]["stale"],
                        evidence_refs=refs)
                continue
            if matched < STRENGTH_MIN_TRADES:
                collector.add(
                    C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MARKET_REGIME,
                    (f"{model} ({label}): only {matched} closed trade(s) matched "
                     f"fresh {timeframe} regime bars, below the "
                     f"{STRENGTH_MIN_TRADES}-trade floor; regime/outcome "
                     "associations are not concluded."),
                    environment=environment, model=model, sample_size=matched,
                    evidence_refs=refs,
                    metrics={"matched_trades": matched,
                             "unmatched": section["unmatched"],
                             "timeframe": timeframe})
            else:
                collector.add(
                    C.STATISTICAL_OBSERVATION, C.CATEGORY_MARKET_REGIME,
                    (f"{model} ({label}): {matched} of {total} closed trade(s) "
                     f"matched a fresh {timeframe} regime bar "
                     f"({_pct(section['matched_share'])}); matched outcome "
                     "distribution by regime: " +
                     "; ".join(
                         f"{s.label} n={s.n_trades} expectancy "
                         f"{_num(s.expectancy_r, ' R')}"
                         for s in slices) +
                     ". Descriptive association only — no causal claim."),
                    environment=environment, model=model, sample_size=matched,
                    evidence_refs=refs,
                    metrics={"matched_trades": matched,
                             "unmatched": section["unmatched"],
                             "matched_share": section["matched_share"],
                             "timeframe": timeframe,
                             "slices": [asdict(s) for s in slices]},
                    limitations=(
                        "Regime labels are descriptive, derived from local "
                        "exports with provisional timestamps, and matched "
                        "causally at bar close; association is not causation.",))
            for slice_outcome in slices:
                if slice_outcome.n_trades < STRENGTH_MIN_TRADES:
                    collector.add(
                        C.INSUFFICIENT_EVIDENCE, C.CATEGORY_MARKET_REGIME,
                        (f"{model} ({label}): regime {slice_outcome.label} has "
                         f"{slice_outcome.n_trades} matched trade(s), below the "
                         f"{STRENGTH_MIN_TRADES}-trade floor; no stronger/"
                         "weaker label is assigned."),
                        environment=environment, model=model,
                        sample_size=slice_outcome.n_trades,
                        evidence_refs=refs, metrics=asdict(slice_outcome))
                elif slice_outcome.strength in (mon.STRENGTH_STRONGER,
                                                mon.STRENGTH_WEAKER):
                    word = ("stronger" if slice_outcome.strength ==
                            mon.STRENGTH_STRONGER else "weaker")
                    regime_finding = collector.add(
                        C.STATISTICAL_OBSERVATION, C.CATEGORY_MARKET_REGIME,
                        (f"{model} ({label}): trades matched to "
                         f"{slice_outcome.label} ({timeframe}) are {word} across "
                         f"{slice_outcome.n_trades} closed trade(s): expectancy "
                         f"{_num(slice_outcome.expectancy_r, ' R')}, win rate "
                         f"{_pct(slice_outcome.win_rate)}, net "
                         f"{_num(slice_outcome.total_r, ' R')}. Association "
                         "only; not evidence that the regime caused the "
                         "outcome."),
                        environment=environment, model=model,
                        sample_size=slice_outcome.n_trades,
                        evidence_refs=refs, metrics=asdict(slice_outcome),
                        limitations=(
                            "Descriptive association; no causal claim and no "
                            "strategy change is implied.",))
                    # Hypothesis + contradiction when the slice conflicts with
                    # the model's overall result or another regime slice.
                    conflicting = [
                        s for s in slices
                        if s.key != slice_outcome.key
                        and s.n_trades >= STRENGTH_MIN_TRADES
                        and s.strength != slice_outcome.strength
                        and s.strength in (mon.STRENGTH_STRONGER,
                                           mon.STRENGTH_WEAKER)]
                    if conflicting:
                        collector.contradict(
                            (f"{model} ({label}): the {slice_outcome.label} "
                             f"slice is {word}, but other sufficiently sampled "
                             f"{timeframe} regime slice(s) show a different "
                             "direction (" +
                             ", ".join(f"{s.label} n={s.n_trades} "
                                       f"expectancy {_num(s.expectancy_r, ' R')}"
                                       for s in conflicting) +
                             "); the association is not uniform across regimes."),
                            [regime_finding], environment=environment,
                            model=model, evidence_refs=refs,
                            metrics={"slice": asdict(slice_outcome),
                                     "conflicting_slices": [
                                         asdict(s) for s in conflicting]})
            # Contradiction: overall vs slice when overall sign opposes a
            # strong/weak label is covered above; also record stale refusals.
            if section["unmatched"].get("stale"):
                collector.add(
                    C.DATA_QUALITY_WARNING, C.CATEGORY_MARKET_REGIME,
                    (f"{model} ({label}): {section['unmatched']['stale']} "
                     f"closed trade(s) had only stale {timeframe} regime bars "
                     "and were excluded from regime matching."),
                    environment=environment, model=model,
                    sample_size=section["unmatched"]["stale"],
                    evidence_refs=refs,
                    metrics={"unmatched": section["unmatched"]})


# --------------------------------------------------------------------------- #
# Confidence, limitations and further investigation
# --------------------------------------------------------------------------- #
def _confidence_and_limitations(samples, quality_lookup, envs, mods,
                                regime_state, execution_report,
                                collector) -> C.ConfidenceAndLimitations:
    basis: list[str] = []
    limitations: list[str] = [
        "All findings are descriptive statistics over stored evidence; none "
        "establishes causation.",
        "Engineering-default thresholds (sample floors, evidence gate, "
        "execution thresholds, regime stale window) are not optimised "
        "parameters.",
        "Paper, broker and backtest evidence are kept strictly separate and "
        "are never merged or ranked against each other.",
        "Hypotheses are explicitly classified as HYPOTHESIS and are never "
        "presented as verified findings.",
    ]
    live_sufficient = 0
    live_total = 0
    for sample in samples:
        if sample.environment == intel.ENV_BACKTEST:
            continue
        live_total += 1
        if (sample.closed_trades >= MIN_CLOSED_TRADES
                and sample.environment_completeness_ratio is not None
                and sample.environment_completeness_ratio >= MIN_COMPLETENESS):
            live_sufficient += 1
    if live_sufficient == 0:
        level = C.CONFIDENCE_NOT_ASSESSABLE
        basis.append(
            "No live (paper or broker) environment x model slice meets the "
            f"{MIN_CLOSED_TRADES}-trade and {MIN_COMPLETENESS * 100:.0f}% "
            "completeness evidence gate.")
    elif live_sufficient < live_total:
        level = C.CONFIDENCE_LOW
        basis.append(
            f"{live_sufficient} of {live_total} live environment x model "
            "slices meet the evidence gate; the rest are insufficient "
            "evidence.")
    else:
        level = C.CONFIDENCE_MODERATE
        basis.append(
            f"All {live_total} live environment x model slices meet the "
            "evidence gate; moderate confidence is the ceiling because the "
            "evidence is observational.")
    if any(s.closed_trades > 0 for s in samples):
        basis.append(
            "Sample sizes and data-quality limitations travel with every "
            "finding in sample_sizes, missing_or_unreliable_data and the "
            "findings' own limitations.")
    if regime_state["status"] != "analysed":
        limitations.append("Market-regime evidence was unavailable.")
    else:
        limitations.append(
            "Market-regime evidence comes from local exports with provisional "
            "timestamps and is matched causally at bar close.")
    if execution_report is None:
        limitations.append("Execution evidence was not requested.")
    else:
        limitations.append(
            "Execution evidence is broker-only and is kept separate from "
            "strategy findings.")
    limitations.append(
        "No external AI provider, large language model or network call is "
        "used; the research is deterministic local Python.")
    return C.ConfidenceAndLimitations(
        level=level, basis=tuple(basis), limitations=tuple(limitations))


def _further_investigation(samples, quality_lookup, envs, mods, regime_state,
                           execution_report, collector, timeframe) -> tuple[str, ...]:
    items: list[str] = []
    for sample in samples:
        prefix = f"{sample.environment}:{sample.model}"
        if sample.environment == intel.ENV_BACKTEST:
            continue
        if sample.closed_trades < MIN_CLOSED_TRADES:
            items.append(
                f"{prefix}: collect more closed verified outcomes "
                f"({sample.closed_trades} now; {MIN_CLOSED_TRADES} required "
                "before any performance conclusion).")
        elif (sample.environment_completeness_ratio is not None
              and sample.environment_completeness_ratio < MIN_COMPLETENESS):
            items.append(
                f"{prefix}: improve outcome completeness "
                f"({_pct(sample.environment_completeness_ratio)} now; "
                f"{MIN_COMPLETENESS * 100:.0f}% required) before drawing "
                "performance conclusions.")
        elif (sample.outcome_source_ratio is not None
              and sample.outcome_source_ratio < 1.0):
            items.append(
                f"{prefix}: {sample.record_sources} record source(s) — "
                "finalized Task 1 outcomes are not yet the sole evidence "
                "source; enabling outcome capture would strengthen provenance.")
        if sample.regime_matched_trades is not None and \
                sample.regime_matched_trades < STRENGTH_MIN_TRADES and \
                sample.closed_trades > 0:
            items.append(
                f"{prefix}: only {sample.regime_matched_trades} closed trade(s) "
                f"matched fresh {timeframe} regime data; more regime-matched "
                "history is required before investigating regime effects.")
    for env in envs:
        q = quality_lookup.get(env)
        if q is not None and q.exclusion_categories.incomplete + \
                q.exclusion_categories.ambiguous > 0:
            items.append(
                f"{ENVIRONMENT_LABELS.get(env, env)}: investigate "
                f"{q.exclusion_categories.incomplete + q.exclusion_categories.ambiguous} "
                "excluded incomplete/ambiguous settled candidate(s).")
    if regime_state["status"] != "analysed":
        items.append(
            "Provide usable local market-regime exports for the instruments "
            "in scope to investigate regime/outcome relationships.")
    if execution_report is not None and execution_report.data_quality.attempts_total:
        items.append(
            "Link execution quality per trade (not only per model) to closed "
            "outcomes to separate execution effects from strategy effects.")
    if any(f.classification == C.HYPOTHESIS for f in collector.findings):
        items.append(
            "Investigate each HYPOTHESIS against additional evidence before "
            "any change is considered; this agent makes no strategy change.")
    if not items:
        items.append(
            "No further investigation is flagged by the current evidence.")
    return tuple(items)


# --------------------------------------------------------------------------- #
# Re-export of the frozen contracts for convenience
# --------------------------------------------------------------------------- #
VERIFIED_OBSERVATION = C.VERIFIED_OBSERVATION
STATISTICAL_OBSERVATION = C.STATISTICAL_OBSERVATION
HYPOTHESIS = C.HYPOTHESIS
INSUFFICIENT_EVIDENCE = C.INSUFFICIENT_EVIDENCE
DATA_QUALITY_WARNING = C.DATA_QUALITY_WARNING
