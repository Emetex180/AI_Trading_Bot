"""Phase 4 Task 6 — Strategy Evaluation Lab engine (read-only, deterministic).

Evaluates Models 1, 2 and 3 **independently** (per environment x model, never
merged) across the dimensions the Task 6 brief requires:

* **model** — the exact outcome distribution and Task 2 health/gate status;
* **instrument** — stronger/weaker/insufficient slices and significant
  differences in realised R;
* **session** — the existing stored session attribution (never re-derived);
* **direction** — long (buy) versus short (sell);
* **regime** — Task 3's no-lookahead regime history matched causally at bar
  close through Task 5's matcher (stale/missing refused, never guessed);
* **execution** — Task 4 broker execution diagnostics, kept strictly separate
  from strategy performance (no causation claimed);
* **period** — historical period A versus period B comparisons (see
  :func:`compare_periods`).

Reuse, never re-derive: closed verified records and exclusion accounting come
from the Task 1/2 normalizers and :func:`trading.monitor.build_monitor_report`
(metrics, health, evidence gate, completeness, breakdown labels); regime
history and causal matching from :mod:`market_intelligence.research.engine`
(Task 5 over Task 3); broker execution diagnostics from
:func:`trading.execution_intelligence.build_execution_intelligence_report`
(Task 4); the finding classification vocabulary from
:mod:`market_intelligence.research.contracts` (Task 5). All statistics use
:mod:`market_intelligence.evaluation.stats` (seeded bootstrap, permutation,
Fisher exact, Holm-Bonferroni).

The engine never writes to the database, never touches MT5 or the network,
never runs a backtest, never generates synthetic trades and never changes a
strategy, risk, lot, session, asset or execution setting.
"""
from __future__ import annotations

import math
import re
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import asdict, dataclass, fields, is_dataclass
from datetime import datetime

from market_intelligence.regime import contracts as regime_contracts
from market_intelligence.research import engine as research_engine
from trading import intelligence as intel
from trading import model2_sessions as m2s
from trading import monitor as mon
from trading import sessions as sess
from trading import time_utils as tu
from trading.execution_intelligence import (
    EXECUTION_ENVIRONMENT,
    MIN_EXECUTION_SAMPLES,
    QUALITY_DEGRADED,
    QUALITY_POOR,
    build_execution_intelligence_report,
)
from trading.performance import classify_sample, compute_metrics

from . import contracts as C
from . import stats

__all__ = [
    "MODELS", "ENVIRONMENTS", "ENVIRONMENT_LABELS", "DIRECTIONS",
    "REGIME_TIMEFRAMES", "DEFAULT_REGIME_TIMEFRAME", "VALID_SESSION_KEYS",
    "REGIME_FILTER_VALUES", "CACHE_TTL_SECONDS", "CACHE_MAX_ENTRIES",
    "build_evaluation_report", "compare_periods", "report_to_dict",
    "clear_cache", "cache_info", "EVALUATION_METHODOLOGY",
]

MODELS = tuple(intel.KNOWN_MODELS)
ENVIRONMENTS = (intel.ENV_PAPER, intel.ENV_BROKER, intel.ENV_BACKTEST)
ENVIRONMENT_LABELS = dict(mon.SOURCE_LABELS)

DIRECTIONS = ("buy", "sell")
TREND_DIRECTIONS = ("up", "down")

REGIME_TIMEFRAMES = research_engine.REGIME_TIMEFRAMES
DEFAULT_REGIME_TIMEFRAME = research_engine.DEFAULT_REGIME_TIMEFRAME
MAX_REGIME_ASSETS = research_engine.MAX_REGIME_ASSETS

STRENGTH_MIN_TRADES = mon.STRENGTH_MIN_TRADES          # 10
MIN_CLOSED_TRADES = mon.MIN_CLOSED_TRADES              # 30
MIN_COMPLETENESS = mon.MIN_COMPLETENESS                # 0.8
MIN_INFERENCE_TRADES = STRENGTH_MIN_TRADES             # 10 per compared slice

ALPHA = stats.ALPHA                                    # 0.05
STATS_CONFIDENCE = 0.95
BOOTSTRAP_ITERATIONS = stats.BOOTSTRAP_ITERATIONS
PERMUTATION_ITERATIONS = stats.PERMUTATION_ITERATIONS

#: Default local market-data root for Task 3 regime evidence (None = Task 3
#: default ``data/history``); tests patch it to a temporary tree.
DEFAULT_DATA_ROOT = None

CACHE_TTL_SECONDS = 60
CACHE_MAX_ENTRIES = 8
_CACHE: "OrderedDict[tuple, tuple[float, dict]]" = OrderedDict()
_CACHE_LOCK = threading.Lock()

_ASSET_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

# --------------------------------------------------------------------------- #
# Session vocabulary (existing definitions only — nothing invented)
# --------------------------------------------------------------------------- #
_SESSION_LABELS = {w.key: w.label for w in sess.CORE_SESSIONS}
_SESSION_LABELS.update({w.key: w.label for w in m2s.MODEL_2_SESSIONS})
_SESSION_LABELS["outside"] = "Outside sessions"
_SESSION_ORDER = [w.key for w in sess.CORE_SESSIONS]

_SHARED_BY_SPAN = {(w.start, w.end): w.key for w in sess.CORE_SESSIONS}
_SESSION_CANONICAL = {w.key: w.key for w in sess.CORE_SESSIONS}
for _window in m2s.MODEL_2_SESSIONS:
    _SESSION_CANONICAL[_window.key] = _SHARED_BY_SPAN.get(
        (_window.start, _window.end), _window.key)
_SESSION_CANONICAL["outside"] = "outside"
VALID_SESSION_KEYS = tuple(sorted(_SESSION_CANONICAL))

#: Regime filter values: the seven Task 3 regimes plus the two trending
#: directions Task 3 records on trending bars.
REGIME_FILTER_VALUES = tuple(regime_contracts.REGIMES) + (
    "trending_up", "trending_down")

_REGIME_SLICE_ORDER = (
    "trending_up", "trending_down", regime_contracts.REGIME_TRENDING,
    regime_contracts.REGIME_RANGING,
    regime_contracts.REGIME_HIGH_VOLATILITY,
    regime_contracts.REGIME_LOW_VOLATILITY,
    regime_contracts.REGIME_VOLATILITY_EXPANSION,
    regime_contracts.REGIME_VOLATILITY_CONTRACTION,
    regime_contracts.REGIME_UNCLEAR,
)
_REGIME_SLICE_LABELS = dict(regime_contracts.REGIME_LABELS)
_REGIME_SLICE_LABELS.update({"trending_up": "Trending up",
                             "trending_down": "Trending down"})

EVALUATION_METHODOLOGY = {
    "analysis_kind": "deterministic_read_only_strategy_evaluation",
    "modifies_trading_behaviour": False,
    "writes_to_database": False,
    "touches_mt5": False,
    "network_calls": False,
    "ai_or_llm_used": False,
    "optional_provider_used": False,
    "runs_backtests": False,
    "synthetic_trades_generated": False,
    "optimisation_or_auto_apply": False,
    "strategy_or_execution_changes": False,
    "model2_q03_q11_holds_preserved": True,
    "environments_never_merged": True,
    "models_never_merged": True,
    "thresholds_are_engineering_defaults": True,
    "causation_claims": False,
    "finding_classifications": list(C.FINDING_CLASSES),
    "dimensions": list(C.DIMENSIONS),
    "confidence_levels": list(C.CONFIDENCE_LEVELS),
    "minimum_closed_trades": MIN_CLOSED_TRADES,
    "minimum_completeness": MIN_COMPLETENESS,
    "strength_min_trades": STRENGTH_MIN_TRADES,
    "min_inference_trades_per_slice": MIN_INFERENCE_TRADES,
    "alpha": ALPHA,
    "multiple_comparison_adjustment": "holm_bonferroni within each dimension family",
    "statistical_methods": {
        "expectancy_ci": {
            "method": "seeded bootstrap percentile confidence interval for the mean realised R",
            "confidence": STATS_CONFIDENCE,
            "iterations": BOOTSTRAP_ITERATIONS,
            "assumption": "closed trades in one slice are an exchangeable (roughly i.i.d.) sample; no normality assumption; descriptive only, not adjusted for multiple comparisons; trades from the same market period or correlated instruments are not assumed independent (effective sample size may be smaller than n)",
            "gate": f"computed only when the slice has >= {MIN_CLOSED_TRADES} closed verified trades",
        },
        "difference_in_realised_r": {
            "method": "two-sided permutation test on the difference in mean realised R (exact enumeration when <= 5000 assignments, else seeded Monte Carlo with (extreme+1)/(iterations+1))",
            "iterations": PERMUTATION_ITERATIONS,
            "assumption": "under the null the two groups' labels are exchangeable (same distribution); no normality assumption; trades are treated as independent observations, so clustering (e.g. several trades in the same market period or instrument) is not corrected and p-values are approximate",
            "gate": f"both groups >= {MIN_INFERENCE_TRADES} closed verified trades; Holm-Bonferroni adjusted within the dimension family",
        },
        "difference_in_win_rate": {
            "method": "two-sided Fisher exact test on wins vs non-wins",
            "assumption": "independent trades, fixed margins; exact for small counts; no asymptotic approximation; trades from the same market period are not corrected for clustering",
            "gate": f"both groups >= {MIN_INFERENCE_TRADES} closed verified trades; Holm-Bonferroni adjusted within the dimension family",
        },
    },
    "evidence_gate": (
        f"A performance conclusion requires >= {MIN_CLOSED_TRADES} closed "
        f"verified trades AND environment completeness >= {MIN_COMPLETENESS:.0%} "
        "(the Task 2 monitor gate). Below it the model evaluation is "
        "INSUFFICIENT_EVIDENCE and no profitable/unprofitable label is given."
    ),
    "regime_matching": {
        "source": "Phase 4 Task 3 regime history via Task 5's causal matcher",
        "timeframes": list(REGIME_TIMEFRAMES),
        "default_timeframe": DEFAULT_REGIME_TIMEFRAME,
        "stale_after_bars": research_engine.MATCH_STALE_AFTER_BARS,
        "rule": (
            "latest classified bar whose close <= trade entry time; stale if "
            "the last classified bar closed more than "
            f"{research_engine.MATCH_STALE_AFTER_BARS} bar durations before "
            "entry"),
        "lookahead": False,
        "max_assets": MAX_REGIME_ASSETS,
    },
    "execution": {
        "source": "Phase 4 Task 4 broker execution diagnostics",
        "environment": EXECUTION_ENVIRONMENT,
        "min_execution_samples": MIN_EXECUTION_SAMPLES,
        "separate_from_strategy": True,
        "per_trade_execution_to_outcome_linkage": False,
        "causation_claimed": False,
    },
    "note": (
        "All evaluation is deterministic local Python over stored evidence. "
        "No external AI provider or large language model is used, required or "
        "enabled; no network access is made; no backtest is run and no "
        "synthetic trade is generated. Findings are for human review only and "
        "never change strategy, risk, execution or settings."),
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


def report_to_dict(report: dict) -> dict:
    """The evaluation report as a JSON-safe dict (datetimes gain a Z)."""
    return _jsonify(report)


def _validate(value: str, allowed, kind: str) -> None:
    if value not in allowed:
        raise ValueError(f"invalid {kind}: {value!r}")


def _pct(value) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _num(value, suffix: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{value:+.4f}".rstrip("0").rstrip(".") + suffix if value != 0 \
        else f"0{suffix}"


def _env_label(env: str) -> str:
    return ENVIRONMENT_LABELS.get(env, env)


def _session_label(key: str) -> str:
    if key in _SESSION_LABELS:
        return _SESSION_LABELS[key]
    return mon._session_label(key)


def _canonical_session(key: str | None) -> str:
    if not key:
        return ""
    return _SESSION_CANONICAL.get(key, key)


def _regime_filter_keys(regime: str) -> frozenset:
    if regime == regime_contracts.REGIME_TRENDING:
        return frozenset({"trending", "trending_up", "trending_down"})
    return frozenset({regime})


# --------------------------------------------------------------------------- #
# Cache (bounded, TTL, thread-safe)
# --------------------------------------------------------------------------- #
def _cache_key(repo, *, date_from, date_to, models, environments, instrument,
               session, direction, regime, timeframe, include_execution,
               as_of_utc, data_root):
    try:
        bind = repo.session.get_bind()
        engine_key = (str(getattr(bind, "url", "")), id(bind))
    except Exception:  # pragma: no cover - exotic session stubs
        engine_key = (id(repo), None)
    return (engine_key, date_from, date_to, tuple(models), tuple(environments),
            instrument, session, direction, regime, timeframe,
            bool(include_execution), as_of_utc,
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
    """Drop every cached evaluation report (used by tests and operators)."""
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
    """Assigns deterministic IDs and enforces the Task 5 classification set."""

    def __init__(self, prefix: str = "EVAL") -> None:
        self.prefix = prefix
        self.findings: list[C.EvaluationFinding] = []
        self._seq: dict[str, int] = {}

    def add(self, classification: str, dimension: str, *, observation: str,
            supporting_metrics=None, sample_size=None, evidence_refs=(),
            limitations=(), confidence: str, confidence_basis: str,
            environment=None, model=None) -> C.EvaluationFinding:
        _validate(classification, C.FINDING_CLASSES, "classification")
        _validate(confidence, C.CONFIDENCE_LEVELS, "confidence")
        key = f"{environment or 'ALL'}-{model or 'ALL'}-{dimension.upper()}"
        self._seq[key] = self._seq.get(key, 0) + 1
        finding = C.EvaluationFinding(
            finding_id=f"{self.prefix}-{key}-{self._seq[key]:02d}",
            classification=classification, dimension=dimension,
            environment=environment, model=model, observation=observation,
            supporting_metrics=dict(supporting_metrics or {}),
            sample_size=sample_size, evidence_refs=tuple(evidence_refs),
            limitations=tuple(limitations), confidence=confidence,
            confidence_basis=confidence_basis)
        self.findings.append(finding)
        return finding


def _refs(env: str, model: str) -> dict:
    base = f"evaluations:{env}:{model}"
    return {
        "model": f"{base}:model",
        "instrument": f"{base}:instrument",
        "session": f"{base}:session",
        "direction": f"{base}:direction",
        "regime": f"{base}:regime",
        "execution": f"{base}:execution",
        "sample": f"sample_sizes:{env}:{model}",
        "data_quality": f"data_quality:{env}",
        "comparison": f"model_comparisons:{env}",
    }


# --------------------------------------------------------------------------- #
# Regime matching (Task 3 history through Task 5's causal timeline matcher)
# --------------------------------------------------------------------------- #
def _match_records(records, timelines) -> tuple[list[tuple], Counter]:
    """Match each record's entry time to the causal regime timeline.

    Returns ``(pairs, unmatched)`` where pairs is ``[(record, regime_key)]``.
    Only fresh, classified matches count; stale, missing and out-of-coverage
    bars are counted as unmatched and never assigned a regime.
    """
    pairs: list[tuple] = []
    unmatched: Counter = Counter()
    for record in records:
        timeline = timelines.get(record.asset or "")
        if timeline is None:
            unmatched["no_data"] += 1
            continue
        status, regime, detail = timeline.match(record.entry_time)
        if status == "matched" and regime is not None:
            key = regime
            if regime == regime_contracts.REGIME_TRENDING and detail \
                    and detail.get("bar_direction") in TREND_DIRECTIONS:
                key = f"trending_{detail['bar_direction']}"
            pairs.append((record, key))
        elif status == "stale":
            unmatched["stale"] += 1
        elif status == "no_entry_time":
            unmatched["no_entry_time"] += 1
        elif status == "outside_coverage":
            unmatched["outside_coverage"] += 1
        else:
            unmatched["no_classification"] += 1
    return pairs, unmatched


# --------------------------------------------------------------------------- #
# Preparation context (shared by the report and period comparisons)
# --------------------------------------------------------------------------- #
@dataclass
class _Context:
    date_from: datetime | None
    date_to: datetime | None
    models: tuple
    environments: tuple
    instrument: str | None
    session: str | None
    direction: str | None
    regime: str | None
    timeframe: str
    now: datetime
    data_root: object
    include_execution: bool
    slice_filtered: bool
    monitor_report: object
    perf_lookup: dict
    quality_lookup: dict
    records_by_env: dict
    regime_matched: dict
    regime_unmatched: dict
    regime_state: dict
    execution_report: object


def _prepare(repo, *, date_from, date_to, mods, envs, instrument, session,
             direction, regime, timeframe, now, data_root,
             include_execution) -> _Context:
    monitor_report = mon.build_monitor_report(
        repo, date_from=date_from, date_to=date_to, environments=envs,
        models=mods)
    perf_lookup = {(p.environment, p.model): p
                   for p in monitor_report.model_performance}
    quality_lookup = {q.environment: q for q in monitor_report.data_quality}

    raw_records = research_engine._load_records(
        repo, envs, mods, date_from, date_to)
    slice_filtered = bool(instrument or session or direction or regime)
    session_canon = _canonical_session(session) if session else None

    def keep(record) -> bool:
        if instrument and (record.asset or "").upper() != instrument:
            return False
        if session_canon is not None:
            if not record.session_key:
                return False
            if _canonical_session(record.session_key) != session_canon:
                return False
        if direction and (record.direction or "") != direction:
            return False
        return True

    filtered = {env: [r for r in raw_records.get(env, ()) if keep(r)]
                for env in envs}

    # Regime timelines: Task 5's causal matcher over Task 3's history. Built
    # once over every instrument in the (slice-filtered) view, bounded to
    # MAX_REGIME_ASSETS.
    counts = Counter()
    for env in envs:
        for record in filtered[env]:
            if record.asset:
                counts[record.asset] += 1
    regime_state = research_engine._regime_research(
        repo, timeframe=timeframe, instruments=tuple(sorted(counts)),
        trade_counts=counts, now=now, data_root=data_root)
    timelines = regime_state.pop("timelines", {})
    history_coverage = {}
    for asset, timeline in timelines.items():
        closes = list(getattr(timeline, "closes", ()) or ())
        if closes:
            history_coverage[asset] = {
                "first_classified_bar_close_utc": min(closes),
                "last_classified_bar_close_utc": max(closes),
                "classified_bars": len(closes),
                "truncated": bool(getattr(timeline, "truncated", False)),
            }
    regime_state["history_coverage"] = history_coverage

    regime_matched: dict = {}
    regime_unmatched: dict = {}
    for env in envs:
        for model in mods:
            records = [r for r in filtered[env]
                       if (r.model or "") == model]
            matched, unmatched = _match_records(records, timelines)
            regime_matched[(env, model)] = matched
            regime_unmatched[(env, model)] = unmatched

    if regime:
        allowed = _regime_filter_keys(regime)
        records_by_env = {}
        for env in envs:
            kept = []
            for model in mods:
                kept.extend(r for r, key in regime_matched[(env, model)]
                            if key in allowed)
            records_by_env[env] = kept
    else:
        records_by_env = filtered

    execution_report = None
    if include_execution and intel.ENV_BROKER in envs:
        kwargs = {}
        if instrument:
            kwargs["assets"] = (instrument,)
        if direction:
            kwargs["directions"] = (direction,)
        # Task 4's session filter accepts the shared session keys only; a
        # session filter is applied to the execution view through its
        # per-session breakdown rows instead (see _evaluate_execution).
        execution_report = build_execution_intelligence_report(
            repo, date_from=date_from, date_to=date_to, through=now,
            models=mods, include_attempts=False, **kwargs)

    return _Context(
        date_from=date_from, date_to=date_to, models=mods,
        environments=envs, instrument=instrument, session=session,
        direction=direction, regime=regime, timeframe=timeframe, now=now,
        data_root=data_root, include_execution=include_execution,
        slice_filtered=slice_filtered, monitor_report=monitor_report,
        perf_lookup=perf_lookup, quality_lookup=quality_lookup,
        records_by_env=records_by_env, regime_matched=regime_matched,
        regime_unmatched=regime_unmatched, regime_state=regime_state,
        execution_report=execution_report)


def _records_for(ctx: _Context, env: str, model: str) -> list:
    return [r for r in ctx.records_by_env.get(env, ())
            if (r.model or "") == model]


def _metrics_for(ctx: _Context, env: str, model: str):
    """Model metrics: Task 2 monitor's when unfiltered, else Task 1 engine."""
    perf = ctx.perf_lookup.get((env, model))
    if perf is not None and not ctx.slice_filtered:
        return perf.metrics
    return compute_metrics(_records_for(ctx, env, model))


def _completeness(ctx: _Context, env: str):
    quality = ctx.quality_lookup.get(env)
    return quality.completeness_ratio if quality is not None else None


# --------------------------------------------------------------------------- #
# Shared statistics helpers
# --------------------------------------------------------------------------- #
def _metrics_dict(metrics) -> dict:
    return research_engine._core_metrics(metrics)


def _ci_for(records, *seed_parts):
    if len(records) < MIN_CLOSED_TRADES:
        return None
    return stats.bootstrap_mean_ci(
        [r.pnl_r for r in records], confidence=STATS_CONFIDENCE,
        iterations=BOOTSTRAP_ITERATIONS, seed=stats.seed_for(*seed_parts))


def _ci_excludes_zero(ci) -> bool:
    return bool(ci and (ci["low"] > 0 or ci["high"] < 0))


def _wins(records) -> int:
    return sum(1 for r in records if r.pnl_r > 0)


def _pairwise_tests(groups, *, seed_parts, extra_gate=None):
    """Permutation + Fisher tests for every eligible pair, Holm-adjusted.

    ``groups`` is a list of ``(key, records)``. Only groups with at least
    ``MIN_INFERENCE_TRADES`` closed trades are eligible. ``extra_gate`` (when
    given) is a ``(bool, reason)`` that must pass for comparisons to be made.
    Returns ``(pairs, eligible_keys, skipped_reason)``.
    """
    eligible = [(key, records) for key, records in groups
                if len(records) >= MIN_INFERENCE_TRADES]
    if extra_gate is not None and not extra_gate[0]:
        return [], eligible, extra_gate[1]
    if len(eligible) < 2:
        return [], eligible, (
            f"fewer than two slices have >= {MIN_INFERENCE_TRADES} closed "
            "verified trades")
    pairs = []
    for i in range(len(eligible)):
        key_a, recs_a = eligible[i]
        for j in range(i + 1, len(eligible)):
            key_b, recs_b = eligible[j]
            permutation = stats.permutation_test_mean_diff(
                [r.pnl_r for r in recs_a], [r.pnl_r for r in recs_b],
                iterations=PERMUTATION_ITERATIONS,
                seed=stats.seed_for(*seed_parts, key_a, key_b))
            fisher = stats.fisher_exact_two_sided(
                _wins(recs_a), len(recs_a), _wins(recs_b), len(recs_b))
            pairs.append({
                "a": key_a, "b": key_b,
                "n_a": len(recs_a), "n_b": len(recs_b),
                "wins_a": _wins(recs_a), "wins_b": _wins(recs_b),
                "permutation": permutation,
                "fisher_win_rate": fisher,
            })
    if pairs:
        perm_adj = stats.holm_bonferroni(
            [p["permutation"]["p_value"] for p in pairs])
        fisher_adj = stats.holm_bonferroni(
            [p["fisher_win_rate"] for p in pairs])
        for pair, p_adj, f_adj in zip(pairs, perm_adj, fisher_adj):
            pair["permutation"]["p_value_holm"] = p_adj
            pair["fisher_win_rate_holm"] = f_adj
            pair["significant_realised_r"] = bool(p_adj < ALPHA)
            pair["significant_win_rate"] = bool(f_adj < ALPHA)
            pair["alpha"] = ALPHA
    return pairs, eligible, None


# --------------------------------------------------------------------------- #
# A. Individual model evaluation
# --------------------------------------------------------------------------- #
def _evaluate_model(ctx: _Context, collector: _Collector, env: str,
                    model: str) -> dict:
    perf = ctx.perf_lookup.get((env, model))
    quality = ctx.quality_lookup.get(env)
    records = _records_for(ctx, env, model)
    completeness = quality.completeness_ratio if quality is not None else None
    metrics = _metrics_for(ctx, env, model)
    gate_passed, gate_reasons = mon._evidence_gate(metrics.n_trades,
                                                   completeness)
    ci = _ci_for(records, env, model, "model")
    refs = _refs(env, model)
    label = _env_label(env)

    limitations = [
        "Closed verified records come from the Phase 4 Task 1/2 normalizers "
        "(finalized TradeOutcome preferred, legacy derivation otherwise); "
        "open, skipped, rejected, unverified and duplicate attempts are "
        "excluded and never counted.",
        "Breakevens remain in the win-rate and expectancy denominators "
        "(Task 1 metric definitions).",
        "Outcome completeness is environment-wide (Task 2 monitor "
        "definition), not recomputed per model.",
        "Metrics are observational descriptions of stored evidence; no "
        "causation and no strategy change is implied.",
    ]
    if ctx.slice_filtered:
        limitations.append(
            "Slice filters (instrument/session/direction/regime) are active: "
            "the metrics are recomputed over the filtered closed records with "
            "the same Task 1 engine, while the Task 2 health status, outcome "
            "inventory and environment-wide completeness still describe the "
            "unfiltered environment/model view and are not recomputed for "
            "the slice.")
    supporting = {
        "metrics": _metrics_dict(metrics),
        "expectancy_ci": ci,
        "sample_label": metrics.sample_label,
        "verified_closed_trades": metrics.n_trades,
        "total_trades_considered": quality.considered if quality else None,
        "environment_eligible_closed": (quality.eligible_closed
                                        if quality else None),
        "environment_excluded_total": (quality.excluded_total
                                       if quality else None),
        "exclusion_categories": (asdict(quality.exclusion_categories)
                                 if quality else None),
        "outcome_inventory": (asdict(perf.outcome_inventory)
                              if perf is not None else None),
        "completeness_ratio": completeness,
        "completeness_denominator": (quality.completeness_denominator
                                     if quality else None),
        "outcome_source_ratio": (perf.outcome_source_ratio
                                 if perf is not None else None),
        "record_sources": (dict(perf.record_sources)
                           if perf is not None else None),
        "health_status": (perf.health.status
                          if perf is not None and not ctx.slice_filtered
                          else None),
        "health_flags": (list(perf.health.flags)
                         if perf is not None and not ctx.slice_filtered
                         else []),
        "health_explanation": (list(perf.health.explanation)
                               if perf is not None and not ctx.slice_filtered
                               else []),
        "evidence_gate_passed": gate_passed,
        "evidence_gate_reasons": list(gate_reasons),
        "profit_factor_valid": bool(metrics.gross_loss_r is not None
                                    and metrics.gross_loss_r < 0),
        "missing_asset_attribution": (perf.missing_asset_attribution
                                      if perf is not None else None),
        "missing_session_attribution": (perf.missing_session_attribution
                                        if perf is not None else None),
        "slice_filters_active": ctx.slice_filtered,
    }
    findings = []
    if metrics.n_trades == 0:
        findings.append(collector.add(
            C.INSUFFICIENT_EVIDENCE, C.DIM_MODEL, environment=env,
            model=model,
            observation=(
                f"{model} ({label}): no closed verified trades in scope; "
                "performance cannot be assessed and no profitable or "
                "unprofitable conclusion is drawn."),
            supporting_metrics=supporting, sample_size=0,
            evidence_refs=(refs["model"], refs["sample"],
                           refs["data_quality"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis=("No closed verified trades in scope; the "
                              "evidence gate cannot be evaluated.")))
        return _dimension_result(C.DIM_MODEL, env, model, findings,
                                 supporting, limitations)

    exact = collector.add(
        C.VERIFIED_OBSERVATION, C.DIM_MODEL, environment=env, model=model,
        observation=(
            f"{model} ({label}): {metrics.n_trades} closed verified "
            f"trade(s) ({metrics.sample_label}): {metrics.wins} win(s), "
            f"{metrics.losses} loss(es), {metrics.breakevens} breakeven(s); "
            f"win rate {_pct(metrics.win_rate)}, average win "
            f"{_num(metrics.avg_win_r, ' R')}, average loss "
            f"{_num(metrics.avg_loss_r, ' R')}, expectancy "
            f"{_num(metrics.expectancy_r, ' R')} per trade, net "
            f"{_num(metrics.total_r, ' R')}, profit factor "
            f"{metrics.profit_factor if metrics.profit_factor is not None else 'n/a (undefined: no losing trades)'}, "
            f"max observed losing streak {metrics.longest_loss_streak}."),
        supporting_metrics=supporting, sample_size=metrics.n_trades,
        evidence_refs=(refs["model"], refs["sample"]),
        limitations=tuple(limitations),
        confidence=(C.CONFIDENCE_MODERATE if completeness is not None
                    and completeness >= MIN_COMPLETENESS else C.CONFIDENCE_LOW),
        confidence_basis=(
            "Direct count and R-multiple facts from the stored closed "
            "verified outcomes; "
            + (f"environment completeness {_pct(completeness)}."
               if completeness is not None
               else "environment completeness is unavailable.")))
    findings.append(exact)

    if not gate_passed:
        findings.append(collector.add(
            C.INSUFFICIENT_EVIDENCE, C.DIM_MODEL, environment=env,
            model=model,
            observation=(
                f"{model} ({label}): the evidence gate is not met ("
                + " ".join(gate_reasons) + "). No performance verdict is "
                "drawn from this sample."),
            supporting_metrics={
                "n_trades": metrics.n_trades,
                "min_closed_trades": MIN_CLOSED_TRADES,
                "completeness_ratio": completeness,
                "min_completeness": MIN_COMPLETENESS,
                "sample_label": metrics.sample_label,
                "evidence_gate_passed": False,
            },
            sample_size=metrics.n_trades,
            evidence_refs=(refs["model"], refs["sample"],
                           refs["data_quality"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis="Evidence gate not met; no performance verdict."))
    else:
        health_status = (perf.health.status
                         if perf is not None and not ctx.slice_filtered
                         else None)
        flags = (list(perf.health.flags)
                 if perf is not None and not ctx.slice_filtered else [])
        ci_text = (f"95% bootstrap CI for mean R [{ci['low']:+.4f}, "
                   f"{ci['high']:+.4f}]" if ci is not None
                   else "expectancy CI not computed")
        ci_excludes_zero = _ci_excludes_zero(ci)
        findings.append(collector.add(
            C.STATISTICAL_OBSERVATION, C.DIM_MODEL, environment=env,
            model=model,
            observation=(
                f"{model} ({label}): evidence gate met ({metrics.n_trades} "
                f"closed verified trades, completeness {_pct(completeness)}). "
                f"Task 2 health status: {health_status}; risk flags: "
                f"{', '.join(flags) if flags else 'none'}. Expectancy "
                f"{_num(metrics.expectancy_r, ' R')}; {ci_text}"
                + (" (excludes zero)" if ci_excludes_zero
                   else " (includes zero)")
                + ". Descriptive statistics over stored closed outcomes, not "
                "a diagnosis of cause."),
            supporting_metrics={
                "health_status": health_status,
                "health_flags": flags,
                "expectancy_r": metrics.expectancy_r,
                "expectancy_ci": ci,
                "ci_excludes_zero": ci_excludes_zero,
                "n_trades": metrics.n_trades,
                "completeness_ratio": completeness,
            },
            sample_size=metrics.n_trades,
            evidence_refs=(refs["model"], refs["sample"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_MODERATE,
            confidence_basis=(
                "Evidence gate met; 95% seeded bootstrap percentile CI over "
                "the closed trades (exchangeability assumption, not adjusted "
                "for multiple comparisons).")))
        if metrics.expectancy_r is not None and metrics.expectancy_r < 0:
            findings.append(collector.add(
                C.HYPOTHESIS, C.DIM_MODEL, environment=env, model=model,
                observation=(
                    f"{model} ({label}): negative expectancy "
                    f"({_num(metrics.expectancy_r, ' R')} per closed trade) "
                    "over the gated sample raises the hypothesis that the "
                    "model is underperforming in this environment; possible "
                    "explanations (entry quality, execution, market regime "
                    "or sample bias) require further investigation."),
                supporting_metrics={
                    "expectancy_r": metrics.expectancy_r,
                    "n_trades": metrics.n_trades,
                    "health_status": health_status,
                },
                sample_size=metrics.n_trades,
                evidence_refs=(refs["model"], refs["instrument"],
                               refs["session"], refs["regime"]),
                limitations=tuple(limitations) + (
                    "A hypothesis only; the stored evidence does not "
                    "establish why expectancy is negative.",),
                confidence=C.CONFIDENCE_LOW,
                confidence_basis=("Observational evidence; the cause of the "
                                  "negative expectancy is not identified.")))
    return _dimension_result(C.DIM_MODEL, env, model, findings, supporting,
                             limitations)


def _dimension_result(dimension: str, env: str, model: str, findings,
                      metrics: dict, limitations, **extra) -> dict:
    result = {
        "dimension": dimension,
        "environment": env,
        "model": model,
        "findings": [f.as_dict() for f in findings],
        "finding_ids": [f.finding_id for f in findings],
        "finding_classes": sorted({f.classification for f in findings}),
        "metrics": metrics,
        "limitations": list(limitations),
    }
    result.update(extra)
    return result


# --------------------------------------------------------------------------- #
# B/C/D. Slice dimensions: instrument, session, direction
# --------------------------------------------------------------------------- #
def _slice_dimension(ctx: _Context, collector: _Collector, env: str,
                     model: str, dimension: str, records, *, key_of, label_of,
                     order, dimension_limitations, overall_gate, completeness,
                     extra_gate_for_comparison=None) -> dict:
    refs = _refs(env, model)
    label_env = _env_label(env)
    groups: dict[str, list] = {}
    missing = 0
    for record in records:
        key = key_of(record)
        if not key:
            missing += 1
            continue
        groups.setdefault(key, []).append(record)
    ordered = [k for k in (order or ()) if k in groups]
    ordered.extend(sorted(k for k in groups if k not in ordered))

    slices: dict[str, dict] = {}
    findings = []
    for key in ordered:
        recs = groups[key]
        metrics = compute_metrics(recs)
        strength = mon._strength(metrics)
        ci = _ci_for(recs, env, model, dimension, key)
        slice_label = label_of(key)
        slice_metrics = _metrics_dict(metrics)
        slice_metrics["expectancy_ci"] = ci
        slice_metrics["strength"] = strength
        slice_metrics["missing_attribution_excluded"] = missing
        slices[key] = {
            "key": key, "label": slice_label,
            "n_trades": metrics.n_trades,
            "metrics": slice_metrics,
            "sample_label": metrics.sample_label,
            "strength": strength,
            "ci_excludes_zero": _ci_excludes_zero(ci),
        }
        base_support = {
            "key": key, "label": slice_label,
            "metrics": slice_metrics,
            "overall_gate_passed": overall_gate,
            "completeness_ratio": completeness,
            "missing_attribution_excluded": missing,
        }
        if metrics.n_trades < STRENGTH_MIN_TRADES:
            findings.append(collector.add(
                C.INSUFFICIENT_EVIDENCE, dimension, environment=env,
                model=model,
                observation=(
                    f"{model} ({label_env}): {dimension} {slice_label} has "
                    f"only {metrics.n_trades} closed verified trade(s) — "
                    f"below the {STRENGTH_MIN_TRADES}-trade breakdown floor; "
                    "no stronger/weaker label is assigned and no "
                    "profitability claim is made."),
                supporting_metrics=base_support,
                sample_size=metrics.n_trades,
                evidence_refs=(refs[dimension], refs["sample"]),
                limitations=tuple(dimension_limitations),
                confidence=C.CONFIDENCE_NOT_ASSESSABLE,
                confidence_basis=(
                    f"Fewer than {STRENGTH_MIN_TRADES} closed verified "
                    "trades in the slice.")))
            continue
        word = {
            mon.STRENGTH_STRONGER: "stronger",
            mon.STRENGTH_WEAKER: "weaker",
            mon.STRENGTH_NEUTRAL: "neutral",
        }.get(strength, strength)
        ci_text = (f"; 95% bootstrap CI for mean R [{ci['low']:+.4f}, "
                   f"{ci['high']:+.4f}]" if ci is not None else "")
        gate_note = ("" if overall_gate else
                     f" Below the model-level {MIN_CLOSED_TRADES}-trade / "
                     f"{MIN_COMPLETENESS:.0%}-completeness evidence gate; "
                     "exploratory only.")
        moderate = (overall_gate and ci is not None
                    and _ci_excludes_zero(ci))
        findings.append(collector.add(
            C.STATISTICAL_OBSERVATION, dimension, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): {dimension} {slice_label} is "
                f"{word} across {metrics.n_trades} closed verified trade(s) "
                f"({metrics.sample_label}): expectancy "
                f"{_num(metrics.expectancy_r, ' R')}, win rate "
                f"{_pct(metrics.win_rate)}, net {_num(metrics.total_r, ' R')}"
                f"{ci_text}. Stronger/weaker describes the sign of expectancy "
                "in this sample relative to zero and is not a profitability "
                f"verdict.{gate_note}"),
            supporting_metrics=base_support,
            sample_size=metrics.n_trades,
            evidence_refs=(refs[dimension], refs["sample"]),
            limitations=tuple(dimension_limitations),
            confidence=(C.CONFIDENCE_MODERATE if moderate
                        else C.CONFIDENCE_LOW),
            confidence_basis=(
                "Descriptive slice statistic over stored closed outcomes"
                + ("; CI excludes zero and the evidence gate is met."
                   if moderate else
                   "; below the evidence gate or the CI includes zero."))))

    # Pairwise comparisons (permutation on realised R + Fisher on win rate).
    eligible = [(k, groups[k]) for k in ordered
                if len(groups[k]) >= MIN_INFERENCE_TRADES]
    gate_for_pair = None
    if extra_gate_for_comparison is not None:
        gate_for_pair = extra_gate_for_comparison
    elif not overall_gate:
        gate_for_pair = (
            False,
            f"the model evidence gate is not met (requires >= "
            f"{MIN_CLOSED_TRADES} closed verified trades and >= "
            f"{MIN_COMPLETENESS:.0%} environment completeness)")
    pairs, eligible, skipped = _pairwise_tests(
        [(k, groups[k]) for k in ordered], seed_parts=(env, model, dimension),
        extra_gate=gate_for_pair)

    pair_metrics = []
    if skipped is not None:
        findings.append(collector.add(
            C.INSUFFICIENT_EVIDENCE, dimension, environment=env, model=model,
            observation=(
                f"{model} ({label_env}): {dimension} comparison is not "
                f"concluded — {skipped}."),
            supporting_metrics={
                "eligible_slices": [k for k, _ in eligible],
                "min_inference_trades": MIN_INFERENCE_TRADES,
                "reason": skipped,
            },
            sample_size=sum(len(groups[k]) for k in ordered),
            evidence_refs=(refs[dimension], refs["sample"]),
            limitations=tuple(dimension_limitations),
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis="Insufficient sample or evidence gate not met."))
    else:
        for pair in pairs:
            perm = pair["permutation"]
            fisher = pair["fisher_win_rate"]
            sig = pair["significant_realised_r"]
            sig_wr = pair["significant_win_rate"]
            metrics_a = _metrics_dict(compute_metrics(groups[pair["a"]]))
            metrics_b = _metrics_dict(compute_metrics(groups[pair["b"]]))
            pair_metrics.append({
                "a": pair["a"], "b": pair["b"],
                "n_a": pair["n_a"], "n_b": pair["n_b"],
                "mean_diff_r": perm["observed_diff"],
                "permutation": perm,
                "fisher_win_rate": fisher,
                "significant_realised_r": sig,
                "significant_win_rate": sig_wr,
            })
            a_label = label_of(pair["a"])
            b_label = label_of(pair["b"])
            if sig:
                text = (
                    f"{model} ({label_env}): a statistically significant "
                    f"difference in realised R between {dimension} {a_label} "
                    f"(n={pair['n_a']}) and {b_label} (n={pair['n_b']}) is "
                    f"observed: mean difference "
                    f"{_num(perm['observed_diff'], ' R')} "
                    f"(permutation p={perm['p_value']}, Holm-adjusted "
                    f"p={perm['p_value_holm']}); win-rate difference Fisher "
                    f"p={fisher} (Holm-adjusted {pair['fisher_win_rate_holm']}).")
            else:
                text = (
                    f"{model} ({label_env}): no statistically detectable "
                    f"difference in realised R between {dimension} {a_label} "
                    f"(n={pair['n_a']}) and {b_label} (n={pair['n_b']}): "
                    f"observed mean difference "
                    f"{_num(perm['observed_diff'], ' R')} "
                    f"(permutation p={perm['p_value']}, Holm-adjusted "
                    f"p={perm['p_value_holm']}); the observed difference is "
                    "consistent with chance at the 5% level.")
            findings.append(collector.add(
                C.STATISTICAL_OBSERVATION, dimension, environment=env,
                model=model, observation=text,
                supporting_metrics={
                    "a": {"key": pair["a"], "label": a_label,
                          "n_trades": pair["n_a"], "metrics": metrics_a},
                    "b": {"key": pair["b"], "label": b_label,
                          "n_trades": pair["n_b"], "metrics": metrics_b},
                    "mean_diff_r": perm["observed_diff"],
                    "permutation": perm,
                    "fisher_win_rate": fisher,
                    "fisher_win_rate_holm": pair["fisher_win_rate_holm"],
                    "significant_realised_r": sig,
                    "significant_win_rate": sig_wr,
                    "alpha": ALPHA,
                    "multiple_comparison_adjustment":
                        "holm_bonferroni within this dimension family",
                },
                sample_size=pair["n_a"] + pair["n_b"],
                evidence_refs=(refs[dimension], refs["sample"]),
                limitations=tuple(dimension_limitations) + (
                    "Association only; a significant difference does not "
                    "establish why the slices differ.",),
                confidence=(C.CONFIDENCE_MODERATE if sig and overall_gate
                            else C.CONFIDENCE_LOW),
                confidence_basis=(
                    "Two-sided permutation test on realised R and Fisher "
                    "exact test on win rate, Holm-Bonferroni adjusted within "
                    "the dimension family"
                    + ("; evidence gate met." if overall_gate
                       else "; below the evidence gate."))))

    return _dimension_result(
        dimension, env, model, findings,
        {"slices": slices,
         "pairwise_comparisons": pair_metrics,
         "missing_attribution_excluded": missing,
         "eligible_slices": [k for k, _ in eligible],
         "min_inference_trades": MIN_INFERENCE_TRADES},
        dimension_limitations)


def _evaluate_instrument(ctx: _Context, collector: _Collector, env: str,
                         model: str, records) -> dict:
    metrics = _metrics_for(ctx, env, model)
    gate_passed, _ = mon._evidence_gate(metrics.n_trades,
                                        _completeness(ctx, env))
    limitations = [
        "Instruments are grouped by the stored closed-record asset "
        "attribution (never re-derived); records with missing asset "
        "attribution form no slice and are counted as excluded.",
        f"Instruments with fewer than {STRENGTH_MIN_TRADES} closed verified "
        "trades are INSUFFICIENT_EVIDENCE; no profitability claim is made "
        "from an inadequate sample.",
        "Differences are tested only when both instruments have at least "
        f"{MIN_INFERENCE_TRADES} closed verified trades and the model "
        "evidence gate is met; permutation p-values are Holm-Bonferroni "
        "adjusted within this dimension family.",
        "A stronger/weaker label describes expectancy relative to zero in "
        "this sample; it does not establish that an instrument is profitable "
        "or unprofitable.",
    ]
    return _slice_dimension(
        ctx, collector, env, model, C.DIM_INSTRUMENT, records,
        key_of=lambda r: r.asset or "", label_of=lambda k: k, order=None,
        dimension_limitations=limitations, overall_gate=gate_passed,
        completeness=_completeness(ctx, env))


def _evaluate_session(ctx: _Context, collector: _Collector, env: str,
                      model: str, records) -> dict:
    metrics = _metrics_for(ctx, env, model)
    gate_passed, _ = mon._evidence_gate(metrics.n_trades,
                                        _completeness(ctx, env))
    limitations = [
        "Session attribution is the stored session_primary written at signal "
        "time (backtests: derived by the existing normalizer helper); "
        "session boundaries are never re-derived or modified here.",
        "Session windows are the existing New York-clock definitions in "
        "trading.sessions (shared by Model 2 through its own key namespace); "
        "stored timestamps are naive UTC and timezone conversion follows the "
        "existing time_utils/session conventions. Where the stored "
        "attribution or a timestamp conversion is unverified, that "
        "limitation applies to the slice.",
        "Records with missing session attribution form no slice and are "
        "counted as excluded.",
        f"Sessions with fewer than {STRENGTH_MIN_TRADES} closed verified "
        "trades are INSUFFICIENT_EVIDENCE; no profitability claim is made.",
    ]
    return _slice_dimension(
        ctx, collector, env, model, C.DIM_SESSION, records,
        key_of=lambda r: r.session_key or "",
        label_of=_session_label, order=_SESSION_ORDER,
        dimension_limitations=limitations, overall_gate=gate_passed,
        completeness=_completeness(ctx, env))


def _evaluate_direction(ctx: _Context, collector: _Collector, env: str,
                        model: str, records) -> dict:
    metrics = _metrics_for(ctx, env, model)
    completeness = _completeness(ctx, env)
    gate_passed, gate_reasons = mon._evidence_gate(metrics.n_trades,
                                                   completeness)
    limitations = [
        "Long = buy, Short = sell, using the stored closed-record direction "
        "attribution (never re-derived).",
        f"A long-versus-short comparison is concluded only when each "
        f"direction has at least {MIN_INFERENCE_TRADES} closed verified "
        f"trades AND the model evidence gate is met (>= {MIN_CLOSED_TRADES} "
        f"closed verified trades and >= {MIN_COMPLETENESS:.0%} environment "
        "completeness).",
        "The comparison uses a two-sided permutation test on realised R and "
        "Fisher's exact test on win rate; a non-significant difference is "
        "not evidence of equality.",
        "Win rate alone does not establish an edge; expectancy and its "
        "confidence interval are the primary comparison metrics.",
    ]
    overall_gate = gate_passed
    if not overall_gate:
        gate_reason = ("the model evidence gate is not met ("
                       + " ".join(gate_reasons) + ")")
    else:
        gate_reason = None
    extra_gate = None
    if gate_reason is not None:
        extra_gate = (False, gate_reason)
    result = _slice_dimension(
        ctx, collector, env, model, C.DIM_DIRECTION, records,
        key_of=lambda r: (r.direction if r.direction in DIRECTIONS else ""),
        label_of=lambda k: "Long (buy)" if k == "buy" else "Short (sell)",
        order=DIRECTIONS, dimension_limitations=limitations,
        overall_gate=overall_gate, completeness=completeness,
        extra_gate_for_comparison=extra_gate)
    # Also flag the per-direction sample floor when the overall gate passed.
    n_buy = sum(1 for r in records if r.direction == "buy")
    n_sell = sum(1 for r in records if r.direction == "sell")
    result["metrics"]["long_trades"] = n_buy
    result["metrics"]["short_trades"] = n_sell
    result["metrics"]["overall_gate_passed"] = overall_gate
    result["metrics"]["direction_floor_met"] = bool(
        n_buy >= MIN_INFERENCE_TRADES and n_sell >= MIN_INFERENCE_TRADES)
    return result


# --------------------------------------------------------------------------- #
# E. Market regime evaluation
# --------------------------------------------------------------------------- #
def _evaluate_regime(ctx: _Context, collector: _Collector, env: str,
                     model: str) -> dict:
    refs = _refs(env, model)
    label_env = _env_label(env)
    matched_all = ctx.regime_matched.get((env, model), [])
    unmatched = ctx.regime_unmatched.get((env, model), Counter())
    if ctx.regime:
        allowed = _regime_filter_keys(ctx.regime)
        matched = [(r, key) for r, key in matched_all if key in allowed]
    else:
        matched = list(matched_all)

    groups: dict[str, list] = {}
    for record, key in matched:
        groups.setdefault(key, []).append(record)
    keys = [k for k in _REGIME_SLICE_ORDER if k in groups]
    keys.extend(sorted(k for k in groups if k not in keys))

    metrics = _metrics_for(ctx, env, model)
    completeness = _completeness(ctx, env)
    gate_passed, _ = mon._evidence_gate(metrics.n_trades, completeness)
    state_status = ctx.regime_state.get("status", "no_regime_data")
    timeframe = ctx.timeframe
    stale_after = (research_engine.MATCH_STALE_AFTER_BARS
                   * research_engine.TIMEFRAME_MINUTES[timeframe])

    limitations = [
        "Market-regime evidence reuses the Phase 4 Task 3 deterministic, "
        "no-lookahead regime analysis over the local hash-pinned exports.",
        "No look-ahead: each trade entry is matched to the latest classified "
        "bar whose close is at or before the entry time (bar-close "
        "decision); only regime information available at or before entry is "
        "used, and post-entry regime shifts are never assigned "
        "retroactively.",
        f"A match is refused as stale when the last classified bar closed "
        f"more than {research_engine.MATCH_STALE_AFTER_BARS} bar durations "
        f"({stale_after} minutes at {timeframe}) before the entry time; "
        "stale, missing and out-of-coverage regime data are never used as "
        "valid evidence.",
        "Regime labels describe observable conditions; any association with "
        "outcomes is correlation, not causation, and no causal claim is "
        "made.",
        "Local regime exports carry provisional timestamps; the source "
        "timestamp verification status is disclosed in the regime data.",
        "Regime evidence covers only the local export window reported in "
        "history_coverage; trades outside it are out-of-coverage and regime "
        "conclusions are limited to that short history and are not a "
        "statement about all market conditions.",
    ]
    supporting = {
        "timeframe": timeframe,
        "regime_status": state_status,
        "assets_analysed": list(ctx.regime_state.get("assets_analysed", ())),
        "assets_missing": list(ctx.regime_state.get("assets_missing", ())),
        "history_coverage": _jsonify(
            ctx.regime_state.get("history_coverage", {})),
        "matching_rule": dict(ctx.regime_state.get("matching", {})),
        "matched_trades": len(matched),
        "unmatched_trades": int(sum(unmatched.values())),
        "unmatched": {k: int(unmatched[k]) for k in sorted(unmatched)},
        "matched_share": (_round(len(matched) / (len(matched)
                                                 + sum(unmatched.values())), 4)
                          if (len(matched) + sum(unmatched.values())) else None),
        "slices": {},
        "pairwise_comparisons": [],
        "regime_filter": ctx.regime,
    }
    findings = []
    if state_status != "analysed":
        findings.append(collector.add(
            C.INSUFFICIENT_EVIDENCE, C.DIM_REGIME, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): no usable local market-regime data "
                f"exists for the instruments in scope at {timeframe}; no "
                "regime/outcome association can be evaluated and no regime "
                "is assigned by guesswork."),
            supporting_metrics=supporting, sample_size=0,
            evidence_refs=(refs["regime"], refs["sample"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis="No classified regime history in scope."))
        return _dimension_result(C.DIM_REGIME, env, model, findings,
                                 supporting, limitations)

    for key in keys:
        recs = groups[key]
        slice_metrics = compute_metrics(recs)
        strength = mon._strength(slice_metrics)
        ci = _ci_for(recs, env, model, "regime", key)
        slice_label = _REGIME_SLICE_LABELS.get(key, key)
        values = _metrics_dict(slice_metrics)
        values["expectancy_ci"] = ci
        values["strength"] = strength
        supporting["slices"][key] = {
            "key": key, "label": slice_label,
            "n_trades": slice_metrics.n_trades,
            "metrics": values,
            "sample_label": slice_metrics.sample_label,
            "strength": strength,
        }
        base = {"key": key, "label": slice_label, "metrics": values,
                "timeframe": timeframe,
                "overall_gate_passed": gate_passed}
        if slice_metrics.n_trades < STRENGTH_MIN_TRADES:
            findings.append(collector.add(
                C.INSUFFICIENT_EVIDENCE, C.DIM_REGIME, environment=env,
                model=model,
                observation=(
                    f"{model} ({label_env}): regime {slice_label} has "
                    f"{slice_metrics.n_trades} matched closed trade(s) at "
                    f"{timeframe}, below the {STRENGTH_MIN_TRADES}-trade "
                    "floor; no stronger/weaker label is assigned."),
                supporting_metrics=base,
                sample_size=slice_metrics.n_trades,
                evidence_refs=(refs["regime"], refs["sample"]),
                limitations=tuple(limitations),
                confidence=C.CONFIDENCE_NOT_ASSESSABLE,
                confidence_basis=(
                    f"Fewer than {STRENGTH_MIN_TRADES} matched trades in the "
                    "regime slice.")))
            continue
        word = {
            mon.STRENGTH_STRONGER: "stronger",
            mon.STRENGTH_WEAKER: "weaker",
            mon.STRENGTH_NEUTRAL: "neutral",
        }.get(strength, strength)
        ci_text = (f"; 95% bootstrap CI for mean R [{ci['low']:+.4f}, "
                   f"{ci['high']:+.4f}]" if ci is not None else "")
        moderate = gate_passed and ci is not None and _ci_excludes_zero(ci)
        findings.append(collector.add(
            C.STATISTICAL_OBSERVATION, C.DIM_REGIME, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): trades matched to {slice_label} "
                f"({timeframe}) are {word} across "
                f"{slice_metrics.n_trades} closed trade(s) "
                f"({slice_metrics.sample_label}): expectancy "
                f"{_num(slice_metrics.expectancy_r, ' R')}, win rate "
                f"{_pct(slice_metrics.win_rate)}, net "
                f"{_num(slice_metrics.total_r, ' R')}{ci_text}. Descriptive "
                "association only; not evidence that the regime caused the "
                "outcome."),
            supporting_metrics=base,
            sample_size=slice_metrics.n_trades,
            evidence_refs=(refs["regime"], refs["sample"]),
            limitations=tuple(limitations),
            confidence=(C.CONFIDENCE_MODERATE if moderate
                        else C.CONFIDENCE_LOW),
            confidence_basis=(
                "Causal bar-close regime match over stored closed outcomes"
                + ("; CI excludes zero and the evidence gate is met."
                   if moderate
                   else "; below the evidence gate or the CI includes zero."))))

    # Pairwise regime-slice differences, Holm-adjusted within the family.
    eligible = [(k, groups[k]) for k in keys
                if len(groups[k]) >= MIN_INFERENCE_TRADES]
    gate_for_pair = None
    if not gate_passed:
        gate_for_pair = (False,
                         "the model evidence gate is not met (requires >= "
                         f"{MIN_CLOSED_TRADES} closed verified trades and >= "
                         f"{MIN_COMPLETENESS:.0%} environment completeness)")
    pairs, eligible, skipped = _pairwise_tests(
        [(k, groups[k]) for k in keys], seed_parts=(env, model, "regime"),
        extra_gate=gate_for_pair)
    if skipped is not None:
        findings.append(collector.add(
            C.INSUFFICIENT_EVIDENCE, C.DIM_REGIME, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): regime comparison is not concluded "
                f"— {skipped}."),
            supporting_metrics={
                "eligible_slices": [k for k, _ in eligible],
                "min_inference_trades": MIN_INFERENCE_TRADES,
                "reason": skipped,
            },
            sample_size=len(matched),
            evidence_refs=(refs["regime"], refs["sample"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis="Insufficient matched sample or gate not met."))
    else:
        for pair in pairs:
            perm = pair["permutation"]
            fisher = pair["fisher_win_rate"]
            sig = pair["significant_realised_r"]
            supporting["pairwise_comparisons"].append({
                "a": pair["a"], "b": pair["b"],
                "n_a": pair["n_a"], "n_b": pair["n_b"],
                "mean_diff_r": perm["observed_diff"],
                "permutation": perm, "fisher_win_rate": fisher,
                "significant_realised_r": sig,
                "significant_win_rate": pair["significant_win_rate"],
            })
            a_label = _REGIME_SLICE_LABELS.get(pair["a"], pair["a"])
            b_label = _REGIME_SLICE_LABELS.get(pair["b"], pair["b"])
            if sig:
                text = (
                    f"{model} ({label_env}): a statistically significant "
                    f"difference in realised R between regime {a_label} "
                    f"(n={pair['n_a']}) and {b_label} (n={pair['n_b']}) is "
                    f"observed: mean difference "
                    f"{_num(perm['observed_diff'], ' R')} "
                    f"(permutation p={perm['p_value']}, Holm-adjusted "
                    f"p={perm['p_value_holm']}); win-rate Fisher "
                    f"p={fisher} (Holm-adjusted "
                    f"{pair['fisher_win_rate_holm']}). Association only.")
            else:
                text = (
                    f"{model} ({label_env}): no statistically detectable "
                    f"difference in realised R between regime {a_label} "
                    f"(n={pair['n_a']}) and {b_label} (n={pair['n_b']}): "
                    f"observed mean difference "
                    f"{_num(perm['observed_diff'], ' R')} "
                    f"(permutation p={perm['p_value']}, Holm-adjusted "
                    f"p={perm['p_value_holm']}); consistent with chance at "
                    "the 5% level.")
            findings.append(collector.add(
                C.STATISTICAL_OBSERVATION, C.DIM_REGIME, environment=env,
                model=model, observation=text,
                supporting_metrics={
                    "a": {"key": pair["a"], "label": a_label,
                          "n_trades": pair["n_a"]},
                    "b": {"key": pair["b"], "label": b_label,
                          "n_trades": pair["n_b"]},
                    "mean_diff_r": perm["observed_diff"],
                    "permutation": perm, "fisher_win_rate": fisher,
                    "fisher_win_rate_holm": pair["fisher_win_rate_holm"],
                    "significant_realised_r": sig,
                    "alpha": ALPHA,
                    "multiple_comparison_adjustment":
                        "holm_bonferroni within this dimension family",
                },
                sample_size=pair["n_a"] + pair["n_b"],
                evidence_refs=(refs["regime"], refs["sample"]),
                limitations=tuple(limitations),
                confidence=(C.CONFIDENCE_MODERATE if sig and gate_passed
                            else C.CONFIDENCE_LOW),
                confidence_basis=(
                    "Two-sided permutation test on realised R, Fisher exact "
                    "test on win rate, Holm-Bonferroni adjusted; causal "
                    "regime match.")))

    # Unmatched / stale / missing regime data disclosures.
    if len(matched) == 0:
        findings.append(collector.add(
            C.INSUFFICIENT_EVIDENCE, C.DIM_REGIME, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): no closed trade could be matched to "
                f"a fresh, classified {timeframe} regime bar (unmatched: "
                f"{supporting['unmatched']}); no regime/outcome relationship "
                "is reported."),
            supporting_metrics=supporting,
            sample_size=int(sum(unmatched.values())),
            evidence_refs=(refs["regime"], refs["sample"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis="No fresh classified regime match."))
    elif len(matched) < STRENGTH_MIN_TRADES:
        findings.append(collector.add(
            C.INSUFFICIENT_EVIDENCE, C.DIM_REGIME, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): only {len(matched)} closed trade(s) "
                f"matched fresh {timeframe} regime bars, below the "
                f"{STRENGTH_MIN_TRADES}-trade floor; regime/outcome "
                "associations are not concluded."),
            supporting_metrics=supporting, sample_size=len(matched),
            evidence_refs=(refs["regime"], refs["sample"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis="Matched regime sample below the breakdown floor."))
    if unmatched.get("stale"):
        findings.append(collector.add(
            C.DATA_QUALITY_WARNING, C.DIM_REGIME, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): {unmatched['stale']} closed "
                f"trade(s) had only stale {timeframe} regime bars (older "
                f"than {stale_after} minutes before entry) and were refused "
                "from regime evaluation."),
            supporting_metrics={"unmatched": supporting["unmatched"],
                                "stale_after_minutes": stale_after,
                                "timeframe": timeframe},
            sample_size=int(unmatched["stale"]),
            evidence_refs=(refs["regime"],),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_LOW,
            confidence_basis="Stale regime evidence is refused, not used."))
    other_unmatched = {k: int(v) for k, v in unmatched.items() if k != "stale"}
    if any(other_unmatched.values()):
        findings.append(collector.add(
            C.DATA_QUALITY_WARNING, C.DIM_REGIME, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): {sum(other_unmatched.values())} "
                "closed trade(s) could not be matched to regime evidence ("
                + ", ".join(f"{k}: {v}" for k, v in sorted(other_unmatched.items()))
                + "); they are excluded from regime evaluation and no regime "
                "is guessed."),
            supporting_metrics={"unmatched": other_unmatched,
                                "timeframe": timeframe},
            sample_size=sum(other_unmatched.values()),
            evidence_refs=(refs["regime"], refs["sample"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_LOW,
            confidence_basis="Missing or out-of-coverage regime data."))
    missing_assets = list(ctx.regime_state.get("assets_missing", ()))
    if missing_assets:
        findings.append(collector.add(
            C.DATA_QUALITY_WARNING, C.DIM_REGIME, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): {len(missing_assets)} instrument(s) "
                "have no usable market-regime history and are excluded from "
                "regime matching."),
            supporting_metrics={"assets_missing": missing_assets},
            sample_size=None,
            evidence_refs=(refs["regime"],),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_LOW,
            confidence_basis="Regime evidence missing for those instruments."))
    return _dimension_result(C.DIM_REGIME, env, model, findings, supporting,
                             limitations)


# --------------------------------------------------------------------------- #
# F. Execution-adjusted evaluation (Task 4 reuse, broker only)
# --------------------------------------------------------------------------- #
_EXEC_SEPARATION_STATEMENT = (
    "Two separate questions are kept apart: (1) how well did the strategy "
    "perform — measured from closed verified strategy outcomes (Task 1/2); "
    "and (2) how well did the broker execute the strategy — measured from "
    "the broker execution journal and broker observations (Task 4). The two "
    "are reported side by side and no causation is claimed between execution "
    "quality and strategy performance; per-trade execution-to-outcome "
    "linkage is not performed, so trading losses are never attributed to "
    "execution without sufficient supporting evidence.")


def _execution_summary(row) -> dict:
    return {
        "quality": {
            "classification": row.quality.classification,
            "reasons": list(row.quality.reasons),
            "inputs": dict(row.quality.inputs),
        },
        "metrics": research_engine._execution_metrics_dict(row.metrics),
    }


def _evaluate_execution(ctx: _Context, collector: _Collector, env: str,
                        model: str, strategy_metrics, strategy_gate) -> dict:
    refs = _refs(env, model)
    label_env = _env_label(env)
    limitations = [
        "Execution evidence exists for the broker environment only (the live "
        "execution journal and broker observations); paper-forward and "
        "backtest records carry simulated fills and no broker execution "
        "evidence.",
        "Strategy performance and broker execution quality are kept "
        "separate; no causation is claimed and trading losses are never "
        "attributed to execution without sufficient supporting evidence.",
        "Per-trade execution-to-outcome linkage is not performed; the two "
        "views are aggregate diagnostics over the same date range.",
        "Task 4 execution-quality thresholds are engineering defaults, not "
        "validated profitability boundaries; spread at execution is "
        "unavailable and never estimated.",
    ]
    if ctx.regime:
        limitations.append(
            "A regime filter does not filter execution diagnostics: the "
            "Task 4 execution view has no regime dimension, so execution "
            "figures describe the broker attempts in the same date range "
            "and instrument/direction/session scope, not the regime slice.")
    strategy_perf = {
        "metrics": _metrics_dict(strategy_metrics),
        "n_trades": strategy_metrics.n_trades,
        "evidence_gate_passed": strategy_gate,
    }
    if env != EXECUTION_ENVIRONMENT or ctx.execution_report is None:
        reason = (
            "execution evidence is broker-only and the broker environment "
            "is outside this view"
            if env != EXECUTION_ENVIRONMENT
            else "execution diagnostics were not requested")
        findings = [collector.add(
            C.INSUFFICIENT_EVIDENCE, C.DIM_EXECUTION, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): execution quality cannot be "
                f"evaluated for this environment — {reason}. Strategy "
                "performance is reported independently."),
            supporting_metrics={
                "applicable": False, "reason": reason,
                "strategy_performance": strategy_perf,
                "execution_quality": None,
            },
            sample_size=strategy_metrics.n_trades,
            evidence_refs=(refs["execution"], refs["model"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis="No broker execution evidence for this "
                             "environment.")]
        return _dimension_result(
            C.DIM_EXECUTION, env, model, findings,
            {"applicable": False, "reason": reason,
             "strategy_performance": strategy_perf,
             "execution_quality": None,
             "separation_statement": _EXEC_SEPARATION_STATEMENT},
            limitations)

    report = ctx.execution_report
    row = next((r for r in report.models_report if r.model == model), None)

    # A session filter is applied through Task 4's per-session breakdown rows
    # (Task 4's session filter accepts the shared keys only, while Model 2
    # stores its own key namespace).
    session_slice = None
    if ctx.session:
        canon = _canonical_session(ctx.session)
        session_slice = next(
            (s for s in report.by_session
             if s.model == model and _canonical_session(s.key) == canon),
            None)
        if session_slice is None:
            findings = [collector.add(
                C.INSUFFICIENT_EVIDENCE, C.DIM_EXECUTION, environment=env,
                model=model,
                observation=(
                    f"{model} ({label_env}): no broker execution attempts "
                    f"are recorded for session {ctx.session} in scope; "
                    "execution quality cannot be evaluated for this slice."),
                supporting_metrics={
                    "applicable": True, "session": ctx.session,
                    "strategy_performance": strategy_perf,
                    "execution_quality": None,
                },
                sample_size=0,
                evidence_refs=(refs["execution"],),
                limitations=tuple(limitations),
                confidence=C.CONFIDENCE_NOT_ASSESSABLE,
                confidence_basis="No submitted execution attempts for the "
                                 "session slice.")]
            return _dimension_result(
                C.DIM_EXECUTION, env, model, findings,
                {"applicable": True, "session": ctx.session,
                 "strategy_performance": strategy_perf,
                 "execution_quality": None,
                 "separation_statement": _EXEC_SEPARATION_STATEMENT},
                limitations)

    if session_slice is not None:
        exec_metrics = session_slice.metrics
        exec_quality = session_slice.quality
        exec_summary = {
            "quality": {
                "classification": exec_quality.classification,
                "reasons": list(exec_quality.reasons),
                "inputs": dict(exec_quality.inputs),
            },
            "metrics": research_engine._execution_metrics_dict(exec_metrics),
        }
        submitted = exec_metrics.submitted_attempts
    elif row is not None:
        exec_summary = _execution_summary(row)
        exec_quality = row.quality
        exec_metrics = row.metrics
        submitted = exec_metrics.submitted_attempts
    else:
        exec_summary = None
        exec_quality = None
        exec_metrics = None
        submitted = 0

    slices = {
        "by_instrument": [{
            "key": s.key, "label": s.label, "sample": s.sample,
            "quality": s.quality.classification,
            "rejection_frequency": s.metrics.rejection_frequency,
            "execution_success_rate": s.metrics.execution_success_rate,
            "mean_abs_slippage_bps": s.metrics.slippage.mean_abs_bps,
            "p95_fill_latency_ms":
                s.metrics.submission_to_fill_latency_ms.p95_ms,
        } for s in report.by_instrument if s.model == model],
        "by_session": [{
            "key": s.key, "label": s.label, "sample": s.sample,
            "quality": s.quality.classification,
            "rejection_frequency": s.metrics.rejection_frequency,
            "execution_success_rate": s.metrics.execution_success_rate,
            "mean_abs_slippage_bps": s.metrics.slippage.mean_abs_bps,
            "p95_fill_latency_ms":
                s.metrics.submission_to_fill_latency_ms.p95_ms,
        } for s in report.by_session if s.model == model],
        "by_direction": [{
            "key": s.key, "label": s.label, "sample": s.sample,
            "quality": s.quality.classification,
            "rejection_frequency": s.metrics.rejection_frequency,
            "execution_success_rate": s.metrics.execution_success_rate,
            "mean_abs_slippage_bps": s.metrics.slippage.mean_abs_bps,
            "p95_fill_latency_ms":
                s.metrics.submission_to_fill_latency_ms.p95_ms,
        } for s in report.by_direction if s.model == model],
    }
    data_quality = asdict(report.data_quality)
    supporting = {
        "applicable": True,
        "session": ctx.session,
        "strategy_performance": strategy_perf,
        "execution_quality": exec_summary,
        "execution_slices": slices,
        "execution_data_quality": data_quality,
        "unavailable_execution_metrics": [
            dict(item) for item in report.unavailable_metrics],
        "separation_statement": _EXEC_SEPARATION_STATEMENT,
    }
    findings = []
    if exec_summary is None or submitted == 0:
        findings.append(collector.add(
            C.INSUFFICIENT_EVIDENCE, C.DIM_EXECUTION, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): no submitted broker execution "
                "attempts exist in scope; execution quality cannot be "
                "evaluated. Strategy performance is reported independently."),
            supporting_metrics=supporting,
            sample_size=0,
            evidence_refs=(refs["execution"], refs["model"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis="No submitted execution attempts."))
        return _dimension_result(C.DIM_EXECUTION, env, model, findings,
                                 supporting, limitations)

    classification = exec_quality.classification
    slippage = exec_metrics.slippage
    fill_latency = exec_metrics.submission_to_fill_latency_ms
    if submitted < MIN_EXECUTION_SAMPLES:
        findings.append(collector.add(
            C.INSUFFICIENT_EVIDENCE, C.DIM_EXECUTION, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): only {submitted} submitted broker "
                f"attempt(s) in scope — below the {MIN_EXECUTION_SAMPLES}-"
                "sample floor for an execution-quality classification; no "
                "execution judgement is made."),
            supporting_metrics=supporting,
            sample_size=submitted,
            evidence_refs=(refs["execution"],),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis=(
                f"Fewer than {MIN_EXECUTION_SAMPLES} submitted attempts.")))
        return _dimension_result(C.DIM_EXECUTION, env, model, findings,
                                 supporting, limitations)

    findings.append(collector.add(
        C.STATISTICAL_OBSERVATION, C.DIM_EXECUTION, environment=env,
        model=model,
        observation=(
            f"{model} ({label_env}): broker execution quality is classified "
            f"{classification} over {submitted} submitted attempt(s) "
            f"(success rate {_pct(exec_metrics.execution_success_rate)}, "
            f"rejection frequency {_pct(exec_metrics.rejection_frequency)}, "
            f"mean absolute slippage {_num(slippage.mean_abs_bps, ' bps')} "
            f"over {slippage.samples} sample(s), p95 fill latency "
            f"{fill_latency.p95_ms if fill_latency.p95_ms is not None else 'n/a'} ms). "
            "This describes broker execution separately from strategy "
            "performance; it does not establish that execution caused any "
            "strategy outcome."),
        supporting_metrics=supporting,
        sample_size=submitted,
        evidence_refs=(refs["execution"],),
        limitations=tuple(limitations),
        confidence=C.CONFIDENCE_MODERATE,
        confidence_basis=(
            "Task 4 deterministic classification over submitted broker "
            "attempts (engineering-default thresholds).")))

    strategy_expectancy = strategy_metrics.expectancy_r
    if (classification in (QUALITY_DEGRADED, QUALITY_POOR)
            and strategy_gate and strategy_expectancy is not None
            and strategy_expectancy < 0):
        findings.append(collector.add(
            C.HYPOTHESIS, C.DIM_EXECUTION, environment=env, model=model,
            observation=(
                f"{model} ({label_env}): broker execution quality is "
                f"{classification} while gated strategy expectancy is "
                f"negative ({_num(strategy_expectancy, ' R')} over "
                f"{strategy_metrics.n_trades} closed verified trade(s)). "
                "Execution conditions may have contributed to the observed "
                "underperformance; this is a hypothesis for further "
                "investigation, not evidence of causation, and losses are "
                "not attributed to execution."),
            supporting_metrics={
                "strategy_performance": strategy_perf,
                "execution_quality": exec_summary,
                "execution_submitted_attempts": submitted,
                "strategy_gate_passed": strategy_gate,
            },
            sample_size=submitted,
            evidence_refs=(refs["execution"], refs["model"]),
            limitations=tuple(limitations) + (
                "Requires per-trade execution-to-outcome linkage to test; "
                "not performed here.",),
            confidence=C.CONFIDENCE_LOW,
            confidence_basis=(
                "Aggregate co-occurrence only; no per-trade causal link.")))
    elif classification in (QUALITY_DEGRADED, QUALITY_POOR):
        findings.append(collector.add(
            C.STATISTICAL_OBSERVATION, C.DIM_EXECUTION, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): broker execution quality is "
                f"{classification}, but the strategy evidence gate is not "
                "met or strategy expectancy is not negative; no "
                "execution-related performance attribution is made."),
            supporting_metrics={
                "strategy_performance": strategy_perf,
                "execution_quality": exec_summary,
            },
            sample_size=submitted,
            evidence_refs=(refs["execution"], refs["model"]),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_LOW,
            confidence_basis="No supporting strategy evidence for an "
                             "execution attribution."))
    else:
        findings.append(collector.add(
            C.STATISTICAL_OBSERVATION, C.DIM_EXECUTION, environment=env,
            model=model,
            observation=(
                f"{model} ({label_env}): broker execution quality is "
                f"{classification}; no execution-related performance "
                "difference is identified, and no causation is claimed."),
            supporting_metrics={
                "strategy_performance": strategy_perf,
                "execution_quality": exec_summary,
            },
            sample_size=submitted,
            evidence_refs=(refs["execution"],),
            limitations=tuple(limitations),
            confidence=C.CONFIDENCE_LOW,
            confidence_basis="Descriptive execution classification only."))
    return _dimension_result(C.DIM_EXECUTION, env, model, findings, supporting,
                             limitations)


# --------------------------------------------------------------------------- #
# Environment-wide data-quality findings
# --------------------------------------------------------------------------- #
def _environment_findings(collector: _Collector, envs, quality_lookup,
                          monitor_report) -> None:
    for env in envs:
        q = quality_lookup.get(env)
        if q is None:
            continue
        refs = ("evidence_sources:trading.monitor.build_monitor_report",
                f"data_quality:{env}")
        cats = q.exclusion_categories
        inventory = q.outcome_inventory
        label = _env_label(env)
        if q.excluded_total:
            collector.add(
                C.DATA_QUALITY_WARNING, C.DIM_DATA_QUALITY, environment=env,
                observation=(
                    f"{label}: {q.excluded_total} of {q.considered} candidate "
                    "attempt(s) were excluded by the Phase 2 normalizer and "
                    "are not counted as closed outcomes (still open "
                    f"{cats.still_open}, not settled {cats.not_settled}, "
                    f"incomplete {cats.incomplete}, ambiguous "
                    f"{cats.ambiguous}, duplicate {cats.duplicate}, "
                    f"attribution-only {cats.attribution}, other "
                    f"{cats.other})."),
                supporting_metrics={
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
                sample_size=q.considered, evidence_refs=refs,
                limitations=(
                    "Open, skipped, rejected and unverified attempts are not "
                    "closed outcomes and never enter any metric.",),
                confidence=C.CONFIDENCE_LOW,
                confidence_basis="Exclusion accounting from the Task 2 "
                                 "normalizers.")
        if cats.incomplete + cats.ambiguous > 0:
            collector.add(
                C.DATA_QUALITY_WARNING, C.DIM_DATA_QUALITY, environment=env,
                observation=(
                    f"{label}: {cats.incomplete + cats.ambiguous} settled "
                    "candidate(s) were excluded as incomplete or ambiguous "
                    "evidence; they are disclosed but not counted in "
                    "metrics."),
                supporting_metrics={"incomplete": cats.incomplete,
                                    "ambiguous": cats.ambiguous},
                sample_size=cats.incomplete + cats.ambiguous,
                evidence_refs=refs,
                limitations=("Excluded evidence is never reconstructed or "
                             "guessed.",),
                confidence=C.CONFIDENCE_LOW,
                confidence_basis="Exclusion accounting from the Task 2 "
                                 "normalizers.")
        if (q.completeness_ratio is not None
                and q.completeness_ratio < MIN_COMPLETENESS):
            collector.add(
                C.DATA_QUALITY_WARNING, C.DIM_DATA_QUALITY, environment=env,
                observation=(
                    f"{label}: outcome completeness is "
                    f"{_pct(q.completeness_ratio)} (below the "
                    f"{MIN_COMPLETENESS * 100:.0f}% evidence-gate minimum), "
                    "so excluded incomplete or ambiguous attempts could "
                    "materially change any result."),
                supporting_metrics={
                    "completeness_ratio": q.completeness_ratio,
                    "min_completeness": MIN_COMPLETENESS,
                    "completeness_denominator":
                        q.completeness_denominator,
                },
                sample_size=q.completeness_denominator,
                evidence_refs=refs,
                limitations=("No performance verdict is drawn for models in "
                             "this environment while completeness is below "
                             "the gate.",),
                confidence=C.CONFIDENCE_LOW,
                confidence_basis="Environment-wide completeness below gate.")
        elif q.completeness_ratio is None:
            collector.add(
                C.DATA_QUALITY_WARNING, C.DIM_DATA_QUALITY, environment=env,
                observation=(
                    f"{label}: no settled attempts are in scope, so source "
                    "outcome completeness cannot be computed."),
                supporting_metrics={"completeness_ratio": None},
                sample_size=0, evidence_refs=refs,
                limitations=("Missing completeness is not replaced by a "
                             "guessed value.",),
                confidence=C.CONFIDENCE_NOT_ASSESSABLE,
                confidence_basis="Completeness unavailable.")
        if env != intel.ENV_BACKTEST and q.missing_model_attribution:
            collector.add(
                C.DATA_QUALITY_WARNING, C.DIM_DATA_QUALITY, environment=env,
                observation=(
                    f"{label}: {q.missing_model_attribution} closed "
                    "record(s) lack model attribution and are never "
                    "attributed to a model."),
                supporting_metrics={
                    "missing_model_attribution": q.missing_model_attribution},
                sample_size=q.missing_model_attribution, evidence_refs=refs,
                limitations=("Unattributed records are never folded into a "
                             "model.",),
                confidence=C.CONFIDENCE_LOW,
                confidence_basis="Attribution accounting from Task 2.")
        if env == intel.ENV_BACKTEST and q.legacy_backtest_records:
            collector.add(
                C.DATA_QUALITY_WARNING, C.DIM_DATA_QUALITY, environment=env,
                observation=(
                    f"{label}: {q.legacy_backtest_records} legacy backtest "
                    "record(s) carry no model attribution and are not "
                    "attributed to any model."),
                supporting_metrics={
                    "legacy_backtest_records": q.legacy_backtest_records},
                sample_size=q.legacy_backtest_records, evidence_refs=refs,
                limitations=("Legacy unattributed backtests are never "
                             "assigned to a model.",),
                confidence=C.CONFIDENCE_LOW,
                confidence_basis="Attribution accounting from Task 2.")
        if q.missing_asset_attribution or q.missing_session_attribution:
            collector.add(
                C.DATA_QUALITY_WARNING, C.DIM_DATA_QUALITY, environment=env,
                observation=(
                    f"{label}: {q.missing_asset_attribution} closed "
                    f"record(s) lack asset attribution and "
                    f"{q.missing_session_attribution} lack session "
                    "attribution; those records form no slice on that "
                    "dimension but still count in model metrics."),
                supporting_metrics={
                    "missing_asset_attribution":
                        q.missing_asset_attribution,
                    "missing_session_attribution":
                        q.missing_session_attribution,
                },
                sample_size=(q.missing_asset_attribution
                             + q.missing_session_attribution),
                evidence_refs=refs,
                limitations=("Missing attribution is disclosed, never "
                             "guessed.",),
                confidence=C.CONFIDENCE_LOW,
                confidence_basis="Attribution accounting from Task 2.")
        if (inventory.open_rows or inventory.open_ambiguous_claims
                or inventory.open_unverified_offset):
            collector.add(
                C.DATA_QUALITY_WARNING, C.DIM_DATA_QUALITY, environment=env,
                observation=(
                    f"{label}: {inventory.open_rows} outcome row(s) remain "
                    f"OPEN ({inventory.open_ambiguous_claims} ambiguous "
                    f"broker claims, {inventory.open_unverified_offset} "
                    "unverified broker offset); none is treated as a closed "
                    "outcome."),
                supporting_metrics={
                    "open_rows": inventory.open_rows,
                    "open_ambiguous_claims":
                        inventory.open_ambiguous_claims,
                    "open_unverified_offset":
                        inventory.open_unverified_offset,
                },
                sample_size=inventory.open_rows, evidence_refs=refs,
                limitations=("Open outcomes are never counted as results.",),
                confidence=C.CONFIDENCE_LOW,
                confidence_basis="Outcome inventory from Task 2.")
        if env == intel.ENV_BACKTEST:
            collector.add(
                C.STATISTICAL_OBSERVATION, C.DIM_DATA_QUALITY,
                environment=env,
                observation=(
                    "Backtest evidence is historical strategy simulation; it "
                    "is kept separate from paper and broker evidence and is "
                    "never treated as live performance."),
                supporting_metrics={"environment": env, "simulation": True},
                sample_size=sum(p.metrics.n_trades
                                for p in monitor_report.model_performance
                                if p.environment == env),
                evidence_refs=refs,
                limitations=("Simulated results are not live results.",),
                confidence=C.CONFIDENCE_MODERATE,
                confidence_basis="Environment separation rule from Task 2/5.")
        elif env == intel.ENV_PAPER:
            collector.add(
                C.STATISTICAL_OBSERVATION, C.DIM_DATA_QUALITY,
                environment=env,
                observation=(
                    "Paper evidence uses simulated fills from the paper-"
                    "forward executors; it is kept separate from broker "
                    "evidence and is not broker performance."),
                supporting_metrics={"environment": env,
                                    "simulated_fills": True},
                sample_size=sum(p.metrics.n_trades
                                for p in monitor_report.model_performance
                                if p.environment == env),
                evidence_refs=refs,
                limitations=("Paper fills are simulated, not broker fills.",),
                confidence=C.CONFIDENCE_MODERATE,
                confidence_basis="Environment separation rule from Task 2/5.")
        else:
            collector.add(
                C.STATISTICAL_OBSERVATION, C.DIM_DATA_QUALITY,
                environment=env,
                observation=(
                    "Broker evidence comes from broker-observed closed "
                    "positions with verified deal evidence; it is kept "
                    "separate from paper and backtest evidence."),
                supporting_metrics={"environment": env},
                sample_size=sum(p.metrics.n_trades
                                for p in monitor_report.model_performance
                                if p.environment == env),
                evidence_refs=refs,
                limitations=("Broker account type (demo or real) is not "
                             "recorded and is never guessed.",),
                confidence=C.CONFIDENCE_MODERATE,
                confidence_basis="Environment separation rule from Task 2/5.")


# --------------------------------------------------------------------------- #
# Model comparisons (within one environment, pairwise, never merged)
# --------------------------------------------------------------------------- #
def _model_comparisons(ctx: _Context, collector: _Collector) -> dict:
    out = {}
    for env in ctx.environments:
        completeness = _completeness(ctx, env)
        rows = {}
        eligible = []
        for model in ctx.models:
            metrics = _metrics_for(ctx, env, model)
            gate_passed, gate_reasons = mon._evidence_gate(
                metrics.n_trades, completeness)
            rows[model] = {
                "metrics": _metrics_dict(metrics),
                "n_trades": metrics.n_trades,
                "evidence_gate_passed": gate_passed,
                "evidence_gate_reasons": list(gate_reasons),
            }
            if gate_passed and metrics.n_trades > 0:
                eligible.append(model)
        notes = [
            "Models are evaluated independently and never merged into one "
            "performance conclusion; this section compares models pairwise "
            "within the same environment only.",
            "A pairwise comparison is made only when both models meet the "
            f"evidence gate (>= {MIN_CLOSED_TRADES} closed verified trades "
            f"and >= {MIN_COMPLETENESS:.0%} environment completeness).",
        ]
        pairs_out = []
        findings = []
        if len(eligible) < 2:
            notes.append(
                "Fewer than two models meet the evidence gate in this "
                "environment; no model comparison is concluded.")
            findings.append(collector.add(
                C.INSUFFICIENT_EVIDENCE, C.DIM_MODEL, environment=env,
                model=None,
                observation=(
                    f"{_env_label(env)}: model comparison is not concluded — "
                    "fewer than two models meet the evidence gate in this "
                    "environment."),
                supporting_metrics={
                    "eligible_models": eligible,
                    "models": {m: {"n_trades": rows[m]["n_trades"],
                                   "evidence_gate_passed":
                                       rows[m]["evidence_gate_passed"]}
                               for m in ctx.models},
                },
                sample_size=None,
                evidence_refs=(f"model_comparisons:{env}",),
                limitations=tuple(notes),
                confidence=C.CONFIDENCE_NOT_ASSESSABLE,
                confidence_basis="Fewer than two gated models."))
        else:
            groups = [(m, _records_for(ctx, env, m)) for m in eligible]
            pairs, _eligible, _skipped = _pairwise_tests(
                groups, seed_parts=(env, "model_comparison"))
            for pair in pairs:
                perm = pair["permutation"]
                fisher = pair["fisher_win_rate"]
                sig = pair["significant_realised_r"]
                pairs_out.append({
                    "a": pair["a"], "b": pair["b"],
                    "n_a": pair["n_a"], "n_b": pair["n_b"],
                    "mean_diff_r": perm["observed_diff"],
                    "permutation": perm, "fisher_win_rate": fisher,
                    "fisher_win_rate_holm": pair["fisher_win_rate_holm"],
                    "significant_realised_r": sig,
                    "significant_win_rate": pair["significant_win_rate"],
                })
                if sig:
                    text = (
                        f"{_env_label(env)}: a statistically significant "
                        f"difference in realised R between {pair['a']} "
                        f"(n={pair['n_a']}) and {pair['b']} "
                        f"(n={pair['n_b']}) is observed: mean difference "
                        f"{_num(perm['observed_diff'], ' R')} (permutation "
                        f"p={perm['p_value']}, Holm-adjusted "
                        f"p={perm['p_value_holm']}); win-rate Fisher "
                        f"p={fisher} (Holm-adjusted "
                        f"{pair['fisher_win_rate_holm']}). Comparison only; "
                        "the models' results are never merged.")
                else:
                    text = (
                        f"{_env_label(env)}: no statistically detectable "
                        f"difference in realised R between {pair['a']} "
                        f"(n={pair['n_a']}) and {pair['b']} "
                        f"(n={pair['n_b']}): observed mean difference "
                        f"{_num(perm['observed_diff'], ' R')} (permutation "
                        f"p={perm['p_value']}, Holm-adjusted "
                        f"p={perm['p_value_holm']}); consistent with chance "
                        "at the 5% level.")
                findings.append(collector.add(
                    C.STATISTICAL_OBSERVATION, C.DIM_MODEL, environment=env,
                    model=None, observation=text,
                    supporting_metrics={
                        "a": {"model": pair["a"], "n_trades": pair["n_a"]},
                        "b": {"model": pair["b"], "n_trades": pair["n_b"]},
                        "mean_diff_r": perm["observed_diff"],
                        "permutation": perm, "fisher_win_rate": fisher,
                        "fisher_win_rate_holm":
                            pair["fisher_win_rate_holm"],
                        "significant_realised_r": sig,
                        "significant_win_rate":
                            pair["significant_win_rate"],
                        "alpha": ALPHA,
                        "multiple_comparison_adjustment":
                            "holm_bonferroni within this dimension family",
                    },
                    sample_size=pair["n_a"] + pair["n_b"],
                    evidence_refs=(f"model_comparisons:{env}",
                                   f"sample_sizes:{env}:{pair['a']}",
                                   f"sample_sizes:{env}:{pair['b']}"),
                    limitations=tuple(notes) + (
                        "Association only; a difference does not establish "
                        "why the models differ.",),
                    confidence=(C.CONFIDENCE_MODERATE if sig
                                else C.CONFIDENCE_LOW),
                    confidence_basis=(
                        "Two-sided permutation test on realised R and "
                        "Fisher exact test on win rate, Holm-Bonferroni "
                        "adjusted.")))
        out[env] = {
            "environment": env,
            "models": rows,
            "eligible_models": eligible,
            "pairwise_comparisons": pairs_out,
            "notes": notes,
            "findings": [f.as_dict() for f in findings],
            "finding_ids": [f.finding_id for f in findings],
        }
    return out


# --------------------------------------------------------------------------- #
# Evidence sources and sample sizes
# --------------------------------------------------------------------------- #
def _evidence_sources(ctx: _Context, records_by_env) -> list[dict]:
    sources = []
    normalizers = (
        (intel.ENV_PAPER, "trading.intelligence.paper_closed_trades",
         "Paper forward-test closed trades (simulated fills)"),
        (intel.ENV_BROKER, "trading.intelligence.broker_closed_trades",
         "Broker-observed closed positions (verified deal evidence)"),
        (intel.ENV_BACKTEST, "trading.intelligence.backtest_closed_trades",
         "Historical backtest simulation trades (stored runs only; no "
         "backtest is executed)"),
    )
    for env, name, description in normalizers:
        records = records_by_env.get(env, ())
        sources.append({
            "name": name, "module": "trading.intelligence",
            "description": description,
            "status": ("used" if records else
                       ("excluded_by_filter" if env not in ctx.environments
                        else "not_used")),
            "read_only": True, "record_count": len(records),
            "note": _env_label(env),
        })
    outcome_rows = sum(
        p.outcome_inventory.total_rows
        for p in ctx.monitor_report.model_performance)
    sources.append({
        "name": "trading.outcomes.trade_outcomes",
        "module": "trading.outcomes",
        "description": ("Phase 4 Task 1 TradeOutcome rows (finalized CLOSED "
                        "rows preferred by the normalizers; others "
                        "disclosed)"),
        "status": "used" if outcome_rows else "unavailable",
        "read_only": True, "record_count": outcome_rows,
        "note": ("Outcome rows are read only; capture stays disabled "
                 "unless configured by the operator."),
    })
    sources.append({
        "name": "trading.monitor.build_monitor_report",
        "module": "trading.monitor",
        "description": ("Phase 4 Task 2 performance & health monitor "
                        "(metrics, evidence gate, completeness, health, "
                        "data quality)"),
        "status": "used", "read_only": True,
        "record_count": sum(
            p.metrics.n_trades
            for p in ctx.monitor_report.model_performance),
        "note": "Reused unchanged for accounting, gates and health.",
    })
    status = ("partial" if ctx.regime_state.get("status") == "analysed"
              else "unavailable")
    sources.append({
        "name": "market_intelligence.regime.service.build_regime_report",
        "module": "market_intelligence.regime.service",
        "description": ("Phase 4 Task 3 deterministic, no-lookahead market "
                        "regime history from local hash-pinned exports"),
        "status": status, "read_only": True,
        "record_count": len(ctx.regime_state.get("assets_analysed", ())),
        "note": ("Timestamps in the local exports are provisional; matching "
                 "is causal at bar close and stale bars are refused."),
    })
    sources.append({
        "name": "market_intelligence.research.engine (causal regime matcher)",
        "module": "market_intelligence.research.engine",
        "description": ("Phase 4 Task 5 causal bar-close regime matcher "
                        "reused for regime evaluation"),
        "status": status, "read_only": True,
        "record_count": None,
        "note": "Lookahead is prevented: only bars closed at or before "
                "entry are consulted.",
    })
    if ctx.execution_report is not None:
        dq = ctx.execution_report.data_quality
        sources.append({
            "name": ("trading.execution_intelligence."
                     "build_execution_intelligence_report"),
            "module": "trading.execution_intelligence",
            "description": ("Phase 4 Task 4 broker execution diagnostics "
                            "from the live execution journal and broker "
                            "observations"),
            "status": "used" if dq.attempts_total else "not_used",
            "read_only": True, "record_count": dq.attempts_total,
            "note": ("Broker execution evidence only; paper and backtest "
                     "carry no execution facts and stay excluded."),
        })
    else:
        sources.append({
            "name": ("trading.execution_intelligence."
                     "build_execution_intelligence_report"),
            "module": "trading.execution_intelligence",
            "description": "Phase 4 Task 4 broker execution diagnostics",
            "status": "unavailable", "read_only": True, "record_count": None,
            "note": ("Execution evidence not requested or broker "
                     "environment outside the view."),
        })
    return sources


def _sample_sizes(ctx: _Context) -> dict:
    out: dict = {}
    for env in ctx.environments:
        out[env] = {}
        quality = ctx.quality_lookup.get(env)
        for model in ctx.models:
            perf = ctx.perf_lookup.get((env, model))
            metrics = _metrics_for(ctx, env, model)
            matched = ctx.regime_matched.get((env, model), [])
            unmatched = ctx.regime_unmatched.get((env, model), Counter())
            if ctx.regime:
                allowed = _regime_filter_keys(ctx.regime)
                matched_count = sum(1 for _, k in matched if k in allowed)
            else:
                matched_count = len(matched)
            exec_row = None
            if (ctx.execution_report is not None
                    and env == EXECUTION_ENVIRONMENT):
                exec_row = next(
                    (r for r in ctx.execution_report.models_report
                     if r.model == model), None)
            out[env][model] = {
                "closed_verified_trades": metrics.n_trades,
                "sample_label": classify_sample(metrics.n_trades),
                "wins": metrics.wins, "losses": metrics.losses,
                "breakevens": metrics.breakevens,
                "environment_considered":
                    quality.considered if quality else None,
                "environment_excluded_total":
                    quality.excluded_total if quality else None,
                "environment_completeness_ratio":
                    quality.completeness_ratio if quality else None,
                "outcome_source_ratio":
                    perf.outcome_source_ratio if perf is not None else None,
                "record_sources":
                    dict(perf.record_sources) if perf is not None else None,
                "regime_matched_trades":
                    matched_count if ctx.regime_state.get("status") == "analysed"
                    else None,
                "regime_unmatched_trades": int(sum(unmatched.values())),
                "broker_execution_submitted_attempts":
                    (exec_row.metrics.submitted_attempts
                     if exec_row is not None else None),
            }
    return out


# --------------------------------------------------------------------------- #
# Public builder
# --------------------------------------------------------------------------- #
def _validate_common(*, date_from, date_to, models, environments, instrument,
                     session, direction, regime, timeframe, as_of_utc):
    for label, value in (("date_from", date_from), ("date_to", date_to)):
        if value is not None and (not isinstance(value, datetime)
                                  or value.tzinfo is not None):
            raise ValueError(f"{label} must be a naive UTC datetime or None")
    if date_from is not None and date_to is not None and date_to <= date_from:
        raise ValueError("date_to must be after date_from (half-open range)")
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
    if instrument is not None:
        if not isinstance(instrument, str) or not _ASSET_RE.match(instrument.strip()):
            raise ValueError(f"invalid instrument: {instrument!r}")
        instrument = instrument.strip().upper()
    if session is not None:
        _validate(session, VALID_SESSION_KEYS, "session")
    if direction is not None:
        _validate(direction, DIRECTIONS, "direction")
    if regime is not None:
        _validate(regime, REGIME_FILTER_VALUES, "regime")
    tf_text = str(timeframe or "").strip().upper()
    if tf_text not in REGIME_TIMEFRAMES:
        raise ValueError(f"invalid timeframe: {timeframe!r}")
    timeframe = tf_text
    if as_of_utc is not None:
        if not isinstance(as_of_utc, datetime) or as_of_utc.tzinfo is not None:
            raise ValueError("as_of_utc must be a naive UTC datetime or None")
    return mods, envs, instrument, session, direction, regime, timeframe


def _build_report_dict(ctx: _Context, collector: _Collector, *,
                       use_cache_note: bool) -> dict:
    # Environment-wide data-quality findings first (deterministic order).
    _environment_findings(collector, ctx.environments, ctx.quality_lookup,
                          ctx.monitor_report)

    evaluations: dict = {}
    for env in ctx.environments:
        evaluations[env] = {}
        for model in ctx.models:
            records = _records_for(ctx, env, model)
            strategy_metrics = _metrics_for(ctx, env, model)
            gate_passed, _ = mon._evidence_gate(
                strategy_metrics.n_trades, _completeness(ctx, env))
            dims = {
                C.DIM_MODEL: _evaluate_model(ctx, collector, env, model),
                C.DIM_INSTRUMENT: _evaluate_instrument(
                    ctx, collector, env, model, records),
                C.DIM_SESSION: _evaluate_session(
                    ctx, collector, env, model, records),
                C.DIM_DIRECTION: _evaluate_direction(
                    ctx, collector, env, model, records),
                C.DIM_REGIME: _evaluate_regime(ctx, collector, env, model),
                C.DIM_EXECUTION: _evaluate_execution(
                    ctx, collector, env, model, strategy_metrics,
                    gate_passed),
            }
            evaluations[env][model] = dims

    model_comparisons = _model_comparisons(ctx, collector)

    findings = [f.as_dict() for f in collector.findings]
    by_class = {cls: [f["finding_id"] for f in findings
                      if f["classification"] == cls]
                for cls in C.FINDING_CLASSES}

    data_quality = {env: _jsonify(ctx.quality_lookup[env])
                    for env in ctx.environments
                    if env in ctx.quality_lookup}

    # Overall confidence: moderate only when at least one gated model has a
    # statistically significant or CI-excluding-zero finding; never high.
    any_gated = False
    any_statistical_signal = False
    any_closed = False
    for env in ctx.environments:
        for model in ctx.models:
            m = _metrics_for(ctx, env, model)
            if m.n_trades:
                any_closed = True
            gate, _ = mon._evidence_gate(m.n_trades, _completeness(ctx, env))
            if gate:
                any_gated = True
    for finding in collector.findings:
        if finding.classification == C.STATISTICAL_OBSERVATION:
            metrics = finding.supporting_metrics
            if metrics.get("significant_realised_r") is True \
                    or metrics.get("ci_excludes_zero") is True:
                any_statistical_signal = True
    if any_gated and any_statistical_signal:
        overall_level = C.CONFIDENCE_MODERATE
        basis = ("At least one model meets the evidence gate and has a "
                 "statistically significant difference or a bootstrap "
                 "confidence interval excluding zero.")
    elif any_closed:
        overall_level = C.CONFIDENCE_LOW
        basis = ("Closed verified trades exist but no model-level "
                 "statistical signal passed the evidence gate and "
                 "significance checks.")
    else:
        overall_level = C.CONFIDENCE_NOT_ASSESSABLE
        basis = "No closed verified trades in scope."
    global_limitations = [
        "All findings are observational descriptions of stored evidence; no "
        "causation is claimed and no strategy, risk, lot, session, asset or "
        "execution setting is changed.",
        "Models 1, 2 and 3 are evaluated independently and are never merged "
        "into one performance conclusion; paper, broker and backtest "
        "environments are never merged.",
        "Performance conclusions require the Task 2 evidence gate (>= 30 "
        "closed verified trades and >= 80% environment completeness); small "
        "samples are reported as insufficient evidence.",
        "Confidence is descriptive only (not_assessable / low / moderate), "
        "never a numeric score; moderate is the ceiling for observational "
        "evidence.",
        "Statistical tests assume exchangeable trades within a slice and are "
        "Holm-Bonferroni adjusted within each dimension family; they do not "
        "adjust across dimensions and are not a substitute for "
        "pre-registered hypotheses. Trades are treated as independent "
        "observations: trades taken in the same market period or correlated "
        "instruments are not assumed independent, so p-values are approximate "
        "and the effective sample size may be smaller than the trade count.",
        "Market-regime evidence comes from local exports with provisional "
        "timestamps, matched causally at bar close; stale, missing and "
        "insufficient regime data are never used as valid evidence. Regime "
        "conclusions are limited to the short local export history "
        "(history_coverage) and are not a statement about all conditions.",
        "Execution diagnostics are broker-only, aggregate, and not linked "
        "per trade to outcomes; trading losses are never attributed to "
        "execution without sufficient supporting evidence.",
        "Thresholds are engineering defaults, not optimised parameters; no "
        "parameter is optimised against the evaluation data.",
        "Model 2's Q03/Q11 execution holds remain in force and are untouched "
        "by this evaluation.",
    ]

    report = {
        "title": ("3rader Strategy Evaluation Lab — Models 1, 2 and 3: "
                  "independent model, instrument, session, direction, "
                  "regime, execution and period evaluation"),
        "generated_at_utc": ctx.now,
        "date_range": {
            "date_from_utc": ctx.date_from,
            "date_to_utc": ctx.date_to,
            "filter_active": (ctx.date_from is not None
                              or ctx.date_to is not None),
            "note": ("Date filter is a half-open entry-time range "
                     "[date_from, date_to) in naive UTC, identical to the "
                     "Task 2 monitor; the API parses NY-clock dates into "
                     "this range."),
        },
        "models_examined": list(ctx.models),
        "environments_examined": list(ctx.environments),
        "timeframe": ctx.timeframe,
        "filters": {
            "date_from_utc": ctx.date_from, "date_to_utc": ctx.date_to,
            "models": list(ctx.models),
            "environments": list(ctx.environments),
            "instrument": ctx.instrument, "session": ctx.session,
            "direction": ctx.direction, "regime": ctx.regime,
            "timeframe": ctx.timeframe, "as_of_utc": ctx.now,
            "include_execution": bool(ctx.include_execution),
            "cached": False,
        },
        "evidence_sources": _evidence_sources(ctx, ctx.records_by_env),
        "sample_sizes": _sample_sizes(ctx),
        "evaluations": evaluations,
        "model_comparisons": model_comparisons,
        "findings": findings,
        "findings_by_classification": by_class,
        "data_quality": data_quality,
        "confidence_and_limitations": {
            "level": overall_level, "basis": basis,
            "limitations": global_limitations,
        },
        "methodology": dict(EVALUATION_METHODOLOGY),
    }
    return report


def build_evaluation_report(
    repo, *, date_from: datetime | None = None,
    date_to: datetime | None = None, models=None, environments=None,
    instrument: str | None = None, session: str | None = None,
    direction: str | None = None, regime: str | None = None,
    timeframe: str = DEFAULT_REGIME_TIMEFRAME,
    as_of_utc: datetime | None = None, data_root=None,
    include_execution: bool = True, use_cache: bool = True,
    refresh: bool = False,
) -> dict:
    """Build the read-only Strategy Evaluation Lab report.

    ``date_from``/``date_to`` form the same half-open naive-UTC entry-time
    range the Task 2 monitor uses. ``models``/``environments`` and the slice
    filters (``instrument``, ``session``, ``direction``, ``regime``) restrict
    the view; invalid values raise ``ValueError``. ``timeframe`` selects the
    Task 3 regime timeframe matched causally to trade entries. Nothing is
    written and MT5 is never touched.
    """
    mods, envs, instrument, session, direction, regime, timeframe = \
        _validate_common(
            date_from=date_from, date_to=date_to, models=models,
            environments=environments, instrument=instrument,
            session=session, direction=direction, regime=regime,
            timeframe=timeframe, as_of_utc=as_of_utc)
    if data_root is None:
        data_root = DEFAULT_DATA_ROOT
    now = as_of_utc or tu.now_utc()
    cache_as_of = (as_of_utc if as_of_utc is not None
                   else now.replace(second=0, microsecond=0))
    key = _cache_key(
        repo, date_from=date_from, date_to=date_to, models=mods,
        environments=envs, instrument=instrument, session=session,
        direction=direction, regime=regime, timeframe=timeframe,
        include_execution=include_execution, as_of_utc=cache_as_of,
        data_root=data_root)
    if use_cache and not refresh:
        cached = _cache_get(key)
        if cached is not None:
            hit = dict(cached)
            hit["filters"] = {**cached["filters"], "cached": True}
            return hit

    ctx = _prepare(
        repo, date_from=date_from, date_to=date_to, mods=mods, envs=envs,
        instrument=instrument, session=session, direction=direction,
        regime=regime, timeframe=timeframe, now=now, data_root=data_root,
        include_execution=include_execution)
    collector = _Collector(prefix="EVAL")
    report = _build_report_dict(ctx, collector, use_cache_note=True)
    if use_cache or refresh:
        _cache_put(key, report)
    return report


# --------------------------------------------------------------------------- #
# G. Historical period comparisons
# --------------------------------------------------------------------------- #
def _comparison_metrics(ctx: _Context, env: str, model: str) -> dict:
    records = _records_for(ctx, env, model)
    metrics = compute_metrics(records)
    values = _metrics_dict(metrics)
    values["expectancy_ci"] = _ci_for(records, env, model, "period")
    return values, records


def _delta(a: dict, b: dict) -> dict:
    def diff(key):
        va, vb = a.get(key), b.get(key)
        if va is None or vb is None:
            return None
        return round(float(va) - float(vb), 4)
    return {
        "expectancy_r_a_minus_b": diff("expectancy_r"),
        "win_rate_a_minus_b": diff("win_rate"),
        "total_r_a_minus_b": diff("total_r"),
        "n_trades_a_minus_b": diff("n_trades"),
    }


def _period_finding_text(prefix: str, metrics_a, metrics_b, tests, sig: bool):
    if sig:
        return (
            f"{prefix}: a statistically significant difference between "
            f"period A (n={metrics_a['n_trades']}) and period B "
            f"(n={metrics_b['n_trades']}) is observed: mean realised R "
            f"difference {_num(tests['mean_diff_r'], ' R')} (permutation "
            f"p={tests['permutation']['p_value']}, Holm-adjusted "
            f"p={tests['permutation']['p_value_holm']}); win-rate Fisher "
            f"p={tests['fisher_win_rate']} (Holm-adjusted "
            f"{tests['fisher_win_rate_holm']}).")
    return (
        f"{prefix}: no statistically detectable difference between period A "
        f"(n={metrics_a['n_trades']}) and period B (n={metrics_b['n_trades']}): "
        f"observed mean realised R difference "
        f"{_num(tests['mean_diff_r'], ' R')} (permutation "
        f"p={tests['permutation']['p_value']}, Holm-adjusted "
        f"p={tests['permutation']['p_value_holm']}); the observed difference "
        "is consistent with chance at the 5% level.")


def compare_periods(
    repo, *, period_a, period_b, models=None, environments=None,
    instrument: str | None = None, session: str | None = None,
    direction: str | None = None, regime: str | None = None,
    timeframe: str = DEFAULT_REGIME_TIMEFRAME,
    as_of_utc: datetime | None = None, data_root=None,
    include_execution: bool = False,
) -> dict:
    """Compare two historical periods (A versus B), independently evaluated.

    Each period is filtered and normalised independently with the same
    filters and inclusion rules; period A's evidence never enters period B's
    calculations. Supports overall per-model comparisons and instrument,
    session, direction and regime slice comparisons where both periods have
    sufficient verified evidence. Read-only; no backtest is run.
    """
    if not isinstance(period_a, (tuple, list)) or len(period_a) != 2 \
            or not isinstance(period_b, (tuple, list)) or len(period_b) != 2:
        raise ValueError("period_a and period_b must each be (date_from, date_to)")
    a_from, a_to = period_a
    b_from, b_to = period_b
    for label, (start, end) in (("period A", (a_from, a_to)),
                                ("period B", (b_from, b_to))):
        if start is None or end is None:
            raise ValueError(f"{label}: both date_from and date_to are required")
        if not isinstance(start, datetime) or not isinstance(end, datetime):
            raise ValueError(f"{label}: bounds must be datetimes")
        if start.tzinfo is not None or end.tzinfo is not None:
            raise ValueError(f"{label}: bounds must be naive UTC datetimes")
        if end <= start:
            raise ValueError(f"{label}: date_to must be after date_from")
    if a_from < b_to and b_from < a_to:
        # Overlapping periods share trades, so the two groups would not be
        # independent and the permutation/Fisher tests would be invalid.
        raise ValueError(
            "period A and period B must not overlap (half-open ranges)")
    mods, envs, instrument, session, direction, regime, timeframe = \
        _validate_common(
            date_from=None, date_to=None, models=models,
            environments=environments, instrument=instrument,
            session=session, direction=direction, regime=regime,
            timeframe=timeframe, as_of_utc=as_of_utc)
    if data_root is None:
        data_root = DEFAULT_DATA_ROOT
    now = as_of_utc or tu.now_utc()

    ctx_a = _prepare(
        repo, date_from=a_from, date_to=a_to, mods=mods, envs=envs,
        instrument=instrument, session=session, direction=direction,
        regime=regime, timeframe=timeframe, now=now, data_root=data_root,
        include_execution=include_execution)
    ctx_b = _prepare(
        repo, date_from=b_from, date_to=b_to, mods=mods, envs=envs,
        instrument=instrument, session=session, direction=direction,
        regime=regime, timeframe=timeframe, now=now, data_root=data_root,
        include_execution=include_execution)

    collector = _Collector(prefix="EVAL-CMP")
    period_label_a = f"{a_from.date().isoformat()}..{a_to.date().isoformat()}"
    period_label_b = f"{b_from.date().isoformat()}..{b_to.date().isoformat()}"

    models_compared: dict = {}
    by_dimension: dict = {d: {} for d in (
        C.DIM_INSTRUMENT, C.DIM_SESSION, C.DIM_DIRECTION, C.DIM_REGIME)}

    for env in envs:
        models_compared[env] = {}
        comp_a = _completeness(ctx_a, env)
        comp_b = _completeness(ctx_b, env)
        gate_rows = []
        for model in mods:
            metrics_a, recs_a = _comparison_metrics(ctx_a, env, model)
            metrics_b, recs_b = _comparison_metrics(ctx_b, env, model)
            ma = compute_metrics(recs_a)
            mb = compute_metrics(recs_b)
            gate_a, reasons_a = mon._evidence_gate(ma.n_trades, comp_a)
            gate_b, reasons_b = mon._evidence_gate(mb.n_trades, comp_b)
            gate_rows.append((model, metrics_a, metrics_b, recs_a, recs_b,
                              ma, mb, gate_a, gate_b, reasons_a, reasons_b,
                              comp_a, comp_b))

        # Family-level Holm adjustment across the models compared in this env.
        eligible_rows = [row for row in gate_rows if row[7] and row[8]]
        pair_tests: dict = {}
        if eligible_rows:
            raw = []
            for row in eligible_rows:
                model, _ma_d, _mb_d, recs_a, recs_b, ma, mb, *_ = row
                perm = stats.permutation_test_mean_diff(
                    [r.pnl_r for r in recs_a], [r.pnl_r for r in recs_b],
                    iterations=PERMUTATION_ITERATIONS,
                    seed=stats.seed_for(env, model, "period"))
                fisher = stats.fisher_exact_two_sided(
                    _wins(recs_a), len(recs_a), _wins(recs_b), len(recs_b))
                raw.append((model, perm, fisher))
            perm_adj = stats.holm_bonferroni(
                [p["p_value"] for _, p, _ in raw])
            fisher_adj = stats.holm_bonferroni(
                [f for _, _, f in raw])
            for (model, perm, fisher), p_adj, f_adj in zip(
                    raw, perm_adj, fisher_adj):
                perm["p_value_holm"] = p_adj
                pair_tests[model] = {
                    "mean_diff_r": perm["observed_diff"],
                    "permutation": perm, "fisher_win_rate": fisher,
                    "fisher_win_rate_holm": f_adj,
                    "significant_realised_r": bool(p_adj < ALPHA),
                    "significant_win_rate": bool(f_adj < ALPHA),
                    "alpha": ALPHA,
                }

        for (model, metrics_a, metrics_b, recs_a, recs_b, ma, mb,
             gate_a, gate_b, reasons_a, reasons_b, comp_a, comp_b) in gate_rows:
            label = f"{model} ({_env_label(env)})"
            delta = _delta(metrics_a, metrics_b)
            base_support = {
                "period_a": {"metrics": metrics_a, "n_trades": ma.n_trades,
                             "completeness_ratio": comp_a,
                             "evidence_gate_passed": gate_a},
                "period_b": {"metrics": metrics_b, "n_trades": mb.n_trades,
                             "completeness_ratio": comp_b,
                             "evidence_gate_passed": gate_b},
                "delta": delta,
                "period_labels": {"a": period_label_a, "b": period_label_b},
            }
            refs = (f"comparison:{env}:{model}", f"sample_sizes:{env}:{model}")
            findings = []
            if ma.n_trades > 0:
                findings.append(collector.add(
                    C.VERIFIED_OBSERVATION, C.DIM_PERIOD, environment=env,
                    model=model,
                    observation=(
                        f"{label} period A ({period_label_a}): "
                        f"{ma.n_trades} closed verified trade(s), expectancy "
                        f"{_num(ma.expectancy_r, ' R')}, win rate "
                        f"{_pct(ma.win_rate)}, net {_num(ma.total_r, ' R')}."),
                    supporting_metrics={"period_a": base_support["period_a"]},
                    sample_size=ma.n_trades, evidence_refs=(refs[0],),
                    limitations=("Period A is filtered and normalised "
                                 "independently of period B.",),
                    confidence=C.CONFIDENCE_LOW,
                    confidence_basis="Exact distribution for period A."))
            if mb.n_trades > 0:
                findings.append(collector.add(
                    C.VERIFIED_OBSERVATION, C.DIM_PERIOD, environment=env,
                    model=model,
                    observation=(
                        f"{label} period B ({period_label_b}): "
                        f"{mb.n_trades} closed verified trade(s), expectancy "
                        f"{_num(mb.expectancy_r, ' R')}, win rate "
                        f"{_pct(mb.win_rate)}, net {_num(mb.total_r, ' R')}."),
                    supporting_metrics={"period_b": base_support["period_b"]},
                    sample_size=mb.n_trades, evidence_refs=(refs[0],),
                    limitations=("Period B is filtered and normalised "
                                 "independently of period A.",),
                    confidence=C.CONFIDENCE_LOW,
                    confidence_basis="Exact distribution for period B."))
            if not (gate_a and gate_b):
                reason_bits = []
                if not gate_a:
                    reason_bits.append("period A: " + " ".join(reasons_a))
                if not gate_b:
                    reason_bits.append("period B: " + " ".join(reasons_b))
                findings.append(collector.add(
                    C.INSUFFICIENT_EVIDENCE, C.DIM_PERIOD, environment=env,
                    model=model,
                    observation=(
                        f"{label}: period comparison is not concluded — both "
                        "periods must meet the evidence gate (>= "
                        f"{MIN_CLOSED_TRADES} closed verified trades and >= "
                        f"{MIN_COMPLETENESS:.0%} environment completeness); "
                        + " | ".join(reason_bits) + "."),
                    supporting_metrics=base_support,
                    sample_size=ma.n_trades + mb.n_trades,
                    evidence_refs=refs,
                    limitations=("A period below the evidence gate cannot "
                                 "support a comparison conclusion.",),
                    confidence=C.CONFIDENCE_NOT_ASSESSABLE,
                    confidence_basis="At least one period below the "
                                     "evidence gate."))
                models_compared[env][model] = {
                    **base_support, "tests": None,
                    "classification": C.INSUFFICIENT_EVIDENCE,
                    "finding_ids": [f.finding_id for f in findings],
                }
            else:
                tests = pair_tests[model]
                sig = tests["significant_realised_r"]
                findings.append(collector.add(
                    C.STATISTICAL_OBSERVATION, C.DIM_PERIOD, environment=env,
                    model=model,
                    observation=_period_finding_text(
                        label, metrics_a, metrics_b, tests, sig),
                    supporting_metrics={**base_support, "tests": tests},
                    sample_size=ma.n_trades + mb.n_trades,
                    evidence_refs=refs,
                    limitations=(
                        "Association only; a significant difference does not "
                        "establish why the periods differ.",
                        "Periods are independently filtered and normalised; "
                        "no look-ahead is used.",
                        "Periods are non-overlapping; each period's own "
                        "evidence is evaluated independently, and the "
                        "comparison does not adjust for differing sample "
                        "sizes or market conditions between periods."),
                    confidence=(C.CONFIDENCE_MODERATE if sig
                                else C.CONFIDENCE_LOW),
                    confidence_basis=(
                        "Two-sided permutation test on realised R and "
                        "Fisher exact test on win rate, Holm-Bonferroni "
                        "adjusted across the models compared in this "
                        "environment.")))
                models_compared[env][model] = {
                    **base_support, "tests": tests,
                    "classification": C.STATISTICAL_OBSERVATION,
                    "finding_ids": [f.finding_id for f in findings],
                }

            # Dimension slices: independent A and B evidence per key.
            for dimension in (C.DIM_INSTRUMENT, C.DIM_SESSION,
                              C.DIM_DIRECTION, C.DIM_REGIME):
                by_dimension[dimension].setdefault(env, {})[model] = \
                    _compare_dimension(
                        ctx_a, ctx_b, collector, env, model, dimension,
                        period_label_a, period_label_b)

    report = {
        "period_a": {"date_from_utc": a_from, "date_to_utc": a_to,
                     "label": period_label_a},
        "period_b": {"date_from_utc": b_from, "date_to_utc": b_to,
                     "label": period_label_b},
        "filters": {
            "models": list(mods), "environments": list(envs),
            "instrument": instrument, "session": session,
            "direction": direction, "regime": regime,
            "timeframe": timeframe, "as_of_utc": now,
        },
        "models_compared": models_compared,
        "by_instrument": by_dimension[C.DIM_INSTRUMENT],
        "by_session": by_dimension[C.DIM_SESSION],
        "by_direction": by_dimension[C.DIM_DIRECTION],
        "by_regime": by_dimension[C.DIM_REGIME],
        "findings": [f.as_dict() for f in collector.findings],
        "findings_by_classification": {
            cls: [f.finding_id for f in collector.findings
                  if f.classification == cls]
            for cls in C.FINDING_CLASSES},
        "confidence_and_limitations": {
            "level": (C.CONFIDENCE_MODERATE
                      if any(row["tests"] and
                             row["tests"]["significant_realised_r"]
                             for env_rows in models_compared.values()
                             for row in env_rows.values())
                      else (C.CONFIDENCE_LOW
                            if any(row["period_a"]["n_trades"]
                                   or row["period_b"]["n_trades"]
                                   for env_rows in models_compared.values()
                                   for row in env_rows.values())
                            else C.CONFIDENCE_NOT_ASSESSABLE)),
            "basis": ("Periods are independently filtered and normalised; "
                      "comparisons require both periods to meet the "
                      "evidence gate and use Holm-adjusted permutation and "
                      "Fisher exact tests; periods must not overlap."),
            "limitations": [
                "Historical comparisons are observational; a difference "
                "between periods does not establish its cause.",
                "Each period's evidence is independently calculated with the "
                "same filters and inclusion rules; no synthetic trades are "
                "generated and no backtest is run.",
                "Period A and period B must not overlap, so the two samples "
                "share no trades; the tests still assume trades are "
                "exchangeable within a period.",
                "No parameter is optimised against the evaluation data.",
            ],
        },
        "methodology": dict(EVALUATION_METHODOLOGY),
    }
    return report


def _slice_groups_for(ctx: _Context, env: str, model: str,
                      dimension: str) -> dict:
    """Groups ``key -> (label, records)`` for one dimension in one context."""
    if dimension == C.DIM_REGIME:
        matched = ctx.regime_matched.get((env, model), [])
        if ctx.regime:
            allowed = _regime_filter_keys(ctx.regime)
            matched = [(r, k) for r, k in matched if k in allowed]
        groups: dict = {}
        for record, key in matched:
            groups.setdefault(key, []).append(record)
        return {key: (_REGIME_SLICE_LABELS.get(key, key), groups[key])
                for key in sorted(groups)}
    records = _records_for(ctx, env, model)
    groups = {}
    if dimension == C.DIM_INSTRUMENT:
        for record in records:
            if record.asset:
                groups.setdefault(record.asset, []).append(record)
        return {key: (key, groups[key]) for key in sorted(groups)}
    if dimension == C.DIM_SESSION:
        for record in records:
            if record.session_key:
                groups.setdefault(record.session_key, []).append(record)
        order = [k for k in _SESSION_ORDER if k in groups]
        order.extend(sorted(k for k in groups if k not in order))
        return {key: (_session_label(key), groups[key]) for key in order}
    if dimension == C.DIM_DIRECTION:
        for record in records:
            if record.direction in DIRECTIONS:
                groups.setdefault(record.direction, []).append(record)
        return {key: (("Long (buy)" if key == "buy" else "Short (sell)"),
                      groups[key]) for key in DIRECTIONS if key in groups}
    raise ValueError(f"unknown dimension: {dimension!r}")


def _compare_dimension(ctx_a: _Context, ctx_b: _Context,
                       collector: _Collector, env: str, model: str,
                       dimension: str, period_label_a: str,
                       period_label_b: str) -> list[dict]:
    groups_a = _slice_groups_for(ctx_a, env, model, dimension)
    groups_b = _slice_groups_for(ctx_b, env, model, dimension)
    keys = list(groups_a.keys())
    keys.extend(k for k in groups_b.keys() if k not in keys)
    comp_a = _completeness(ctx_a, env)
    comp_b = _completeness(ctx_b, env)

    # First pass: compute metrics and raw tests for eligible keys.
    rows = []
    for key in keys:
        label, recs_a = groups_a.get(key, (None, []))
        label_b, recs_b = groups_b.get(key, (None, []))
        label = label or label_b or key
        ma = compute_metrics(recs_a)
        mb = compute_metrics(recs_b)
        metrics_a = _metrics_dict(ma)
        metrics_b = _metrics_dict(mb)
        metrics_a["expectancy_ci"] = _ci_for(recs_a, env, model, dimension,
                                             key, "a")
        metrics_b["expectancy_ci"] = _ci_for(recs_b, env, model, dimension,
                                             key, "b")
        gate_a, reasons_a = mon._evidence_gate(ma.n_trades, comp_a)
        gate_b, reasons_b = mon._evidence_gate(mb.n_trades, comp_b)
        eligible = (len(recs_a) >= MIN_INFERENCE_TRADES
                    and len(recs_b) >= MIN_INFERENCE_TRADES
                    and gate_a and gate_b)
        test = None
        if eligible:
            perm = stats.permutation_test_mean_diff(
                [r.pnl_r for r in recs_a], [r.pnl_r for r in recs_b],
                iterations=PERMUTATION_ITERATIONS,
                seed=stats.seed_for(env, model, dimension, key, "period"))
            fisher = stats.fisher_exact_two_sided(
                _wins(recs_a), len(recs_a), _wins(recs_b), len(recs_b))
            test = {"mean_diff_r": perm["observed_diff"],
                    "permutation": perm, "fisher_win_rate": fisher}
        rows.append({
            "key": key, "label": label,
            "recs_a": recs_a, "recs_b": recs_b,
            "ma": ma, "mb": mb,
            "metrics_a": metrics_a, "metrics_b": metrics_b,
            "gate_a": gate_a, "gate_b": gate_b,
            "reasons_a": reasons_a, "reasons_b": reasons_b,
            "eligible": eligible, "tests": test,
        })
    eligible_rows = [row for row in rows if row["eligible"]]
    if eligible_rows:
        perm_adj = stats.holm_bonferroni(
            [row["tests"]["permutation"]["p_value"] for row in eligible_rows])
        fisher_adj = stats.holm_bonferroni(
            [row["tests"]["fisher_win_rate"] for row in eligible_rows])
        for row, p_adj, f_adj in zip(eligible_rows, perm_adj, fisher_adj):
            row["tests"]["permutation"]["p_value_holm"] = p_adj
            row["tests"]["fisher_win_rate_holm"] = f_adj
            row["tests"]["significant_realised_r"] = bool(p_adj < ALPHA)
            row["tests"]["significant_win_rate"] = bool(f_adj < ALPHA)
            row["tests"]["alpha"] = ALPHA

    out = []
    for row in rows:
        key = row["key"]
        label = row["label"]
        prefix = (f"{model} ({_env_label(env)}) {dimension} {label}")
        delta = _delta(row["metrics_a"], row["metrics_b"])
        base_support = {
            "key": key, "label": label,
            "period_a": {"metrics": row["metrics_a"],
                         "n_trades": row["ma"].n_trades,
                         "evidence_gate_passed": row["gate_a"]},
            "period_b": {"metrics": row["metrics_b"],
                         "n_trades": row["mb"].n_trades,
                         "evidence_gate_passed": row["gate_b"]},
            "delta": delta,
            "period_labels": {"a": period_label_a, "b": period_label_b},
        }
        refs = (f"comparison:{env}:{model}:{dimension}:{key}",
                f"sample_sizes:{env}:{model}")
        if not row["eligible"]:
            reason_bits = []
            if len(row["recs_a"]) < MIN_INFERENCE_TRADES:
                reason_bits.append(
                    f"period A has {len(row['recs_a'])} "
                    f"(< {MIN_INFERENCE_TRADES})")
            if len(row["recs_b"]) < MIN_INFERENCE_TRADES:
                reason_bits.append(
                    f"period B has {len(row['recs_b'])} "
                    f"(< {MIN_INFERENCE_TRADES})")
            if not row["gate_a"]:
                reason_bits.append("period A: " + " ".join(row["reasons_a"]))
            if not row["gate_b"]:
                reason_bits.append("period B: " + " ".join(row["reasons_b"]))
            finding = collector.add(
                C.INSUFFICIENT_EVIDENCE, dimension, environment=env,
                model=model,
                observation=(
                    f"{prefix}: period comparison is not concluded — "
                    + "; ".join(reason_bits) + ". Both periods need at least "
                    f"{MIN_INFERENCE_TRADES} closed verified trades in the "
                    "slice and the evidence gate must be met."),
                supporting_metrics=base_support,
                sample_size=(row["ma"].n_trades + row["mb"].n_trades),
                evidence_refs=refs,
                limitations=(
                    "A slice comparison requires sufficient verified "
                    "evidence in both periods; no conclusion is drawn "
                    "otherwise.",),
                confidence=C.CONFIDENCE_NOT_ASSESSABLE,
                confidence_basis="Insufficient slice sample or gate not "
                                 "met in one period.")
            out.append({
                **base_support, "tests": None,
                "classification": C.INSUFFICIENT_EVIDENCE,
                "finding_id": finding.finding_id,
            })
            continue
        tests = row["tests"]
        sig = tests["significant_realised_r"]
        finding = collector.add(
            C.STATISTICAL_OBSERVATION, dimension, environment=env,
            model=model,
            observation=_period_finding_text(prefix, row["metrics_a"],
                                             row["metrics_b"], tests, sig),
            supporting_metrics={**base_support, "tests": tests},
            sample_size=row["ma"].n_trades + row["mb"].n_trades,
            evidence_refs=refs,
            limitations=(
                "Association only; a significant difference does not "
                "establish why the periods differ.",
                "Holm-Bonferroni adjusted within this dimension family.",),
            confidence=(C.CONFIDENCE_MODERATE if sig else C.CONFIDENCE_LOW),
            confidence_basis=(
                "Two-sided permutation test on realised R and Fisher exact "
                "test on win rate, Holm-Bonferroni adjusted."))
        out.append({
            **base_support, "tests": tests,
            "classification": C.STATISTICAL_OBSERVATION,
            "finding_id": finding.finding_id,
        })
    return out
