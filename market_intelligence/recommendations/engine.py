"""Phase 4 Task 7 — Evidence-Based Recommendations engine (read-only).

Converts the evidence produced by Phase 4 Tasks 1-6 into explainable,
prioritised, read-only recommendations for human investigation:

* **Model performance** — gated negative expectancy, risk flags, zero edge,
  or an explicit INSUFFICIENT_EVIDENCE note when the evidence gate is not met.
* **Instrument / session / direction** — weaker (and stronger) slices from
  the Task 6 Strategy Evaluation Lab, with significant pairwise differences
  used to strengthen priority.
* **Market regime** — only when Task 6 has fresh, causally matched regime
  slices with sufficient matched trades and disclosed history coverage.
* **Execution quality** — broker-only Task 4/Task 6 execution classification,
  kept strictly separate from strategy performance; losses are never
  attributed to execution.
* **Data quality** — Task 6 DATA_QUALITY_WARNING findings (exclusions,
  completeness, missing attribution, open outcomes, stale/missing regime
  data).
* **Historical change** — Task 5's recent-versus-earlier window when both
  windows are sufficiently sampled and the evidence gate is met.

Evidence is never re-derived here: the engine builds the Task 6 evaluation
report and the Task 5 research report through their public builders and
reads their already-computed metrics, gates, classifications, confidence
and findings. No database write, MT5 interaction, network call, backtest,
synthetic trade, external AI provider or strategy/risk/execution change is
performed. Every recommendation is GENERATED_UNREVIEWED and requires human
review and approval; nothing is acknowledged, resolved or implemented.
"""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, is_dataclass, fields
from datetime import datetime

from market_intelligence.evaluation import engine as eval_engine
from market_intelligence.research import engine as research_engine
from trading import monitor as mon
from trading import time_utils as tu
from trading.execution_intelligence import EXECUTION_ENVIRONMENT

from . import contracts as C

__all__ = [
    "CATEGORIES", "PRIORITIES", "LIFECYCLE_STATUSES",
    "STATUS_GENERATED_UNREVIEWED", "CACHE_TTL_SECONDS", "CACHE_MAX_ENTRIES",
    "build_recommendations_report", "report_to_dict", "clear_cache",
    "cache_info", "RECOMMENDATION_METHODOLOGY", "DEFAULT_DATA_ROOT",
]

CATEGORIES = C.CATEGORIES
PRIORITIES = C.PRIORITIES
LIFECYCLE_STATUSES = C.LIFECYCLE_STATUSES
STATUS_GENERATED_UNREVIEWED = C.STATUS_GENERATED_UNREVIEWED

MODELS = eval_engine.MODELS
ENVIRONMENTS = eval_engine.ENVIRONMENTS
ENVIRONMENT_LABELS = dict(mon.SOURCE_LABELS)
DIRECTIONS = eval_engine.DIRECTIONS
REGIME_TIMEFRAMES = eval_engine.REGIME_TIMEFRAMES
DEFAULT_REGIME_TIMEFRAME = eval_engine.DEFAULT_REGIME_TIMEFRAME

STRENGTH_MIN_TRADES = mon.STRENGTH_MIN_TRADES          # 10
MIN_CLOSED_TRADES = mon.MIN_CLOSED_TRADES              # 30
MIN_COMPLETENESS = mon.MIN_COMPLETENESS                # 0.8
MIN_INFERENCE_DIRECTION_TRADES = STRENGTH_MIN_TRADES   # 10 per direction
MIN_EXECUTION_SAMPLES = eval_engine.MIN_EXECUTION_SAMPLES  # 10
QUALITY_DEGRADED = eval_engine.QUALITY_DEGRADED
QUALITY_POOR = eval_engine.QUALITY_POOR

LIVE_ENVIRONMENTS = ("paper", "broker")
SIMULATION_ENVIRONMENT = "backtest"

_EXTENDED_LOSS_STREAK = getattr(mon, "EXTENDED_LOSS_STREAK", 5)
_ASSET_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

#: Default local market-data root for Task 3 regime evidence (None = Task 3
#: default ``data/history``); tests patch it to a temporary tree.
DEFAULT_DATA_ROOT = None

CACHE_TTL_SECONDS = 60
CACHE_MAX_ENTRIES = 8
_CACHE: "OrderedDict[tuple, tuple[float, dict]]" = OrderedDict()
_CACHE_LOCK = threading.Lock()

#: Deterministic priority scoring weights (documented in the methodology).
_PRIORITY_WEIGHTS = {
    "classification_max": 20,
    "impact_max": 40,
    "sample_max": 15,
    "completeness_max": 10,
    "recurrence_max": 10,
    "actionability_max": 5,
}
_PRIORITY_HIGH_AT = 70
_PRIORITY_MEDIUM_AT = 55

_CLASSIFICATION_POINTS = {
    C.VERIFIED_OBSERVATION: 20,
    C.STATISTICAL_OBSERVATION: 20,
    C.DATA_QUALITY_WARNING: 18,
    C.HYPOTHESIS: 12,
    C.INSUFFICIENT_EVIDENCE: 6,
}

_COMMON_CAVEATS = (
    "Association only; no causation is claimed.",
    "Trades are treated as independent observations; trades from the same "
    "market period or correlated instruments are not assumed independent, "
    "so p-values are approximate and effective sample size may be smaller "
    "than the trade count.",
    "Engineering-default thresholds (sample floors, evidence gate, "
    "execution thresholds, regime stale window) are not optimised "
    "parameters.",
    "Requires human review and approval; this recommendation changes no "
    "strategy, risk, lot, session, asset or execution setting and does not "
    "guarantee improved returns.",
    "Priority is a deterministic ranking of investigation value, not a "
    "probability of profitability or a profitability threshold.",
)

RECOMMENDATION_METHODOLOGY = {
    "analysis_kind": "deterministic_read_only_evidence_based_recommendations",
    "modifies_trading_behaviour": False,
    "writes_to_database": False,
    "persists_recommendation_state": False,
    "touches_mt5": False,
    "network_calls": False,
    "ai_or_llm_used": False,
    "optional_provider_used": False,
    "runs_backtests": False,
    "synthetic_trades_generated": False,
    "optimisation_or_auto_apply": False,
    "strategy_or_execution_changes": False,
    "model2_q03_q11_holds_preserved": True,
    "requires_human_review": True,
    "causation_claims": False,
    "thresholds_are_engineering_defaults": True,
    "recommendation_status": STATUS_GENERATED_UNREVIEWED,
    "lifecycle_statuses_declared": list(C.LIFECYCLE_STATUSES),
    "persisted_statuses_used": [STATUS_GENERATED_UNREVIEWED],
    "categories": list(C.CATEGORIES),
    "priorities": list(C.PRIORITIES),
    "finding_classifications": list(C.FINDING_CLASSES),
    "confidence_levels": list(C.CONFIDENCE_LEVELS),
    "evidence_gate": (
        f"Performance recommendations require the Task 2/6 evidence gate "
        f"(>= {MIN_CLOSED_TRADES} closed verified trades AND environment "
        f"completeness >= {MIN_COMPLETENESS:.0%}); slice recommendations "
        f"also require >= {STRENGTH_MIN_TRADES} closed verified trades in "
        "the slice."),
    "execution_floor": MIN_EXECUTION_SAMPLES,
    "priority_scoring": {
        "classification_points": dict(_CLASSIFICATION_POINTS),
        "weights": dict(_PRIORITY_WEIGHTS),
        "mapping": {
            C.PRIORITY_HIGH: f"score >= {_PRIORITY_HIGH_AT}",
            C.PRIORITY_MEDIUM: f"{_PRIORITY_MEDIUM_AT} <= score < "
                               f"{_PRIORITY_HIGH_AT}",
            C.PRIORITY_LOW: f"score < {_PRIORITY_MEDIUM_AT}",
        },
        "note": (
            "The score (0-100) is a transparent, deterministic ranking of "
            "investigation value derived from the evidence classification, "
            "observed impact, sample size, completeness, recurrence and "
            "actionability. It is not a profitability threshold and does "
            "not predict returns."),
    },
    "reused_evidence": [
        "market_intelligence.evaluation.engine.build_evaluation_report (Task 6)",
        "market_intelligence.research.engine.build_research_report (Task 5)",
        "Tasks 1-4 via the Task 5/6 builders (outcomes, monitor, regime, "
        "execution intelligence)",
    ],
    "note": (
        "All recommendations are deterministic local Python over stored "
        "evidence. No external AI provider or large language model is used, "
        "required or enabled; no network access is made; no backtest is run "
        "and no synthetic trade is generated. Recommendations are for human "
        "review only and never change strategy, risk, execution or settings."),
}


# --------------------------------------------------------------------------- #
# Small helpers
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


def report_to_dict(report: dict) -> dict:
    """The recommendations report as a JSON-safe dict (datetimes gain a Z)."""
    return _jsonify(report)


def _validate(value: str, allowed, kind: str) -> None:
    if value not in allowed:
        raise ValueError(f"invalid {kind}: {value!r}")


def _env_label(env: str) -> str:
    return ENVIRONMENT_LABELS.get(env, env)


def _pct(value) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _num(value, suffix: str = "") -> str:
    if value is None:
        return "n/a"
    if value == 0:
        return f"0{suffix}"
    return f"{value:+.4f}".rstrip("0").rstrip(".") + suffix


def _prefixed_refs(refs) -> tuple:
    return tuple(f"evaluation:{ref}" for ref in (refs or ()))


def _finding_by_class(findings, classification):
    for finding in findings or ():
        if finding.get("classification") == classification:
            return finding
    return None


def _outcome_impact(expectancy_r, win_rate, net_r, *, base: int,
                    scale: int = 15, bonus: int = 0) -> int:
    """Deterministic impact points for a negative-expectancy observation.

    Derived only from the observed outcomes: a base for a negative expectancy
    plus up to ``scale`` points in proportion to the magnitude of the
    negative expectancy (capped at 0.5 R) and the losing share, with an
    optional ``bonus`` (for example a statistically significant pairwise
    difference). Capped at 40. It is a ranking factor only: never a
    profitability threshold and never a return prediction.
    """
    if expectancy_r is None or expectancy_r >= 0:
        return 0
    magnitude = min(1.0, abs(float(expectancy_r)) / 0.5)
    losing_share = 1.0 if win_rate is None else max(0.0, 1.0 - float(win_rate))
    net_factor = 1.0 if (net_r is None or net_r < 0) else 0.5
    return int(min(40, base + bonus + round(
        scale * magnitude * losing_share * net_factor)))


def _slice_finding(dim_findings, key):
    for finding in dim_findings or ():
        if finding.get("classification") not in (
                C.STATISTICAL_OBSERVATION, C.INSUFFICIENT_EVIDENCE):
            continue
        sm = finding.get("supporting_metrics") or {}
        if sm.get("key") == key:
            return finding
    return None


def _pair_finding(dim_findings, a, b):
    for finding in dim_findings or ():
        if finding.get("classification") != C.STATISTICAL_OBSERVATION:
            continue
        sm = finding.get("supporting_metrics") or {}
        ka = (sm.get("a") or {}).get("key")
        kb = (sm.get("b") or {}).get("key")
        if {ka, kb} == {a, b}:
            return finding
    return None


def _significant_pairs_for(pairwise, key):
    out = []
    for pair in pairwise or ():
        if pair.get("significant_realised_r") and key in (pair.get("a"),
                                                          pair.get("b")):
            out.append(pair)
    return out


def _priority(classification: str, *, impact: int, sample_size,
              completeness, recurring: bool, actionable: bool = True):
    impact = max(0, min(40, int(impact)))
    cls_points = _CLASSIFICATION_POINTS.get(classification, 6)
    if sample_size is None or sample_size <= 0:
        sample_points = 0
    elif sample_size >= MIN_CLOSED_TRADES:
        sample_points = 15
    elif sample_size >= STRENGTH_MIN_TRADES:
        sample_points = 10
    else:
        sample_points = 4
    if completeness is None:
        comp_points = 0
    elif completeness >= MIN_COMPLETENESS:
        comp_points = 10
    elif completeness >= 0.5:
        comp_points = 4
    else:
        comp_points = 0
    rec_points = 10 if recurring else 0
    action_points = 5 if actionable else 2
    score = min(100, cls_points + impact + sample_points + comp_points
                + rec_points + action_points)
    if score >= _PRIORITY_HIGH_AT:
        priority = C.PRIORITY_HIGH
    elif score >= _PRIORITY_MEDIUM_AT:
        priority = C.PRIORITY_MEDIUM
    else:
        priority = C.PRIORITY_LOW
    factors = {
        "classification_points": cls_points,
        "impact_points": impact,
        "sample_points": sample_points,
        "completeness_points": comp_points,
        "recurrence_points": rec_points,
        "actionability_points": action_points,
        "total": score,
        "mapping": f"high>={_PRIORITY_HIGH_AT}, medium>={_PRIORITY_MEDIUM_AT}",
    }
    return score, priority, factors


# --------------------------------------------------------------------------- #
# Cache (bounded, TTL, thread-safe)
# --------------------------------------------------------------------------- #
def _cache_key(repo, *, date_from, date_to, models, environments, instrument,
               category, priority, timeframe, include_execution, as_of_utc,
               data_root):
    try:
        bind = repo.session.get_bind()
        engine_key = (str(getattr(bind, "url", "")), id(bind))
    except Exception:  # pragma: no cover - exotic session stubs
        engine_key = (id(repo), None)
    return (engine_key, date_from, date_to, tuple(models),
            tuple(environments), instrument, category, priority, timeframe,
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
    """Drop every cached recommendations report (used by tests/operators)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def cache_info() -> dict:
    with _CACHE_LOCK:
        return {"entries": len(_CACHE), "ttl_seconds": CACHE_TTL_SECONDS,
                "max_entries": CACHE_MAX_ENTRIES}


# --------------------------------------------------------------------------- #
# Collector
# --------------------------------------------------------------------------- #
@dataclass
class _Context:
    now: datetime
    date_from: datetime | None
    date_to: datetime | None
    models: tuple
    environments: tuple
    instrument: str | None
    category: str | None
    priority: str | None
    timeframe: str
    include_execution: bool
    data_root: object
    allowed_envs: tuple
    allowed_models: tuple
    eval_report: dict
    research_report: object


class _Collector:
    """Assigns deterministic recommendation IDs and priority scores."""

    def __init__(self, ctx: _Context) -> None:
        self.ctx = ctx
        self.recommendations: list[C.Recommendation] = []
        self.insufficient: list[dict] = []
        self._seq: dict[str, int] = {}

    def add(self, category: str, *, classification: str, title: str,
            observation: str, suggested_investigation: str, impact: int,
            sample_size, completeness=None, recurring: bool = False,
            actionable: bool = True, environment=None, model=None,
            instrument=None, session=None, direction=None, regime=None,
            supporting_metrics=None, evidence_refs=(), source_finding_ids=(),
            confidence=C.CONFIDENCE_LOW, confidence_basis="",
            limitations=(), statistical_caveats=()) -> C.Recommendation:
        _validate(category, C.CATEGORIES, "category")
        _validate(classification, C.FINDING_CLASSES, "classification")
        _validate(confidence, C.CONFIDENCE_LEVELS, "confidence")
        score, priority, factors = _priority(
            classification, impact=impact, sample_size=sample_size,
            completeness=completeness, recurring=recurring,
            actionable=actionable)
        key = f"{environment or 'ALL'}-{model or 'ALL'}-{category.upper()}"
        self._seq[key] = self._seq.get(key, 0) + 1
        caveats = tuple(statistical_caveats) + _COMMON_CAVEATS
        rec = C.Recommendation(
            recommendation_id=f"REC-{key}-{self._seq[key]:02d}",
            category=category, priority=priority, priority_score=score,
            priority_factors=factors, title=title, observation=observation,
            suggested_investigation=suggested_investigation,
            classification=classification, environment=environment,
            model=model, instrument=instrument, session=session,
            direction=direction, regime=regime,
            supporting_metrics=dict(supporting_metrics or {}),
            sample_size=sample_size, evidence_refs=tuple(evidence_refs),
            source_finding_ids=tuple(source_finding_ids),
            confidence=confidence, confidence_basis=confidence_basis,
            limitations=tuple(limitations), statistical_caveats=caveats,
            created_at_utc=self.ctx.now, status=STATUS_GENERATED_UNREVIEWED,
            requires_human_review=True)
        self.recommendations.append(rec)
        return rec

    def note_insufficient(self, *, environment, model, reason,
                          sample_size=None, evidence_refs=()) -> None:
        self.insufficient.append({
            "environment": environment, "model": model, "reason": reason,
            "sample_size": sample_size,
            "evidence_refs": list(evidence_refs),
        })


# --------------------------------------------------------------------------- #
# Generators
# --------------------------------------------------------------------------- #
def _model_metrics(dims):
    return dims["model"]["metrics"]


def _generate_model(collector: _Collector, env: str, model: str, dims) -> None:
    dim = dims["model"]
    m = dim["metrics"]
    findings = dim["findings"]
    n = m.get("verified_closed_trades") or 0
    completeness = m.get("completeness_ratio")
    gate = bool(m.get("evidence_gate_passed"))
    label = _env_label(env)
    refs = _prefixed_refs((f"evaluations:{env}:{model}:model",
                           f"sample_sizes:{env}:{model}"))
    stat_finding = _finding_by_class(findings, C.STATISTICAL_OBSERVATION)
    hyp_finding = _finding_by_class(findings, C.HYPOTHESIS)

    if env == SIMULATION_ENVIRONMENT:
        collector.note_insufficient(
            environment=env, model=model,
            reason=("backtest evidence is historical strategy simulation, "
                    "not live performance; no performance recommendation is "
                    "derived from it."),
            sample_size=n, evidence_refs=refs)
        return

    if n == 0:
        collector.note_insufficient(
            environment=env, model=model,
            reason="no closed verified trades in scope; no recommendation.",
            sample_size=0, evidence_refs=refs)
        return

    if not gate:
        reasons = " ".join(m.get("evidence_gate_reasons") or ())
        source_ids = tuple(f["finding_id"] for f in findings
                           if f.get("classification") == C.INSUFFICIENT_EVIDENCE)
        collector.add(
            C.CATEGORY_MODEL_PERFORMANCE,
            classification=C.INSUFFICIENT_EVIDENCE,
            title=(f"Insufficient evidence: {model} ({label}) below the "
                   "evidence gate"),
            observation=(
                f"{model} ({label}) has {n} closed verified trade(s) and "
                f"environment completeness {_pct(completeness)}; the Task 2/6 "
                f"evidence gate requires >= {MIN_CLOSED_TRADES} trades and "
                f">= {MIN_COMPLETENESS:.0%} completeness. {reasons} No "
                "performance conclusion or change is recommended."),
            suggested_investigation=(
                "Collect more closed verified outcomes and reduce excluded "
                "incomplete/ambiguous outcomes before drawing any performance "
                "conclusion; review the data-quality recommendations in this "
                "report."),
            impact=5, sample_size=n, completeness=completeness,
            recurring=False, actionable=True, environment=env, model=model,
            supporting_metrics={
                "n_trades": n, "completeness_ratio": completeness,
                "evidence_gate_passed": False,
                "evidence_gate_reasons": list(
                    m.get("evidence_gate_reasons") or ()),
                "sample_label": m.get("sample_label"),
                "min_closed_trades": MIN_CLOSED_TRADES,
                "min_completeness": MIN_COMPLETENESS,
            },
            evidence_refs=refs, source_finding_ids=source_ids,
            confidence=C.CONFIDENCE_NOT_ASSESSABLE,
            confidence_basis="Evidence gate not met; no performance verdict.",
            limitations=(
                "Sample below the evidence gate; no stronger/weaker or "
                "profitability label is assigned.",))
        collector.note_insufficient(
            environment=env, model=model,
            reason=("evidence gate not met: " + reasons),
            sample_size=n, evidence_refs=refs)
        return

    core = m.get("metrics") or {}
    filter_note = ""
    if collector.ctx.instrument:
        filter_note = (f" Instrument filter active: {collector.ctx.instrument}"
                       " (metrics recomputed over the filtered slice).")
    expectancy = core.get("expectancy_r")
    health_status = m.get("health_status")
    flags = list(m.get("health_flags") or ())
    if health_status is None:
        health_text = (
            "Task 2 health status and risk flags were not assessed for this "
            "filtered slice; no healthy/unhealthy label or risk-flag check "
            "applies to it.")
    else:
        health_text = (
            f"Task 2 health status: {health_status}; risk flags: "
            f"{', '.join(flags) if flags else 'none'}.")
    ci = m.get("expectancy_ci")
    ci_excludes_zero = bool(ci and (ci.get("low", 0) > 0
                                    or ci.get("high", 0) < 0))
    recurring = (core.get("longest_loss_streak") or 0) >= _EXTENDED_LOSS_STREAK

    if expectancy is not None and expectancy < 0:
        source_ids = tuple(f["finding_id"] for f in (stat_finding,
                                                     hyp_finding) if f)
        collector.add(
            C.CATEGORY_MODEL_PERFORMANCE,
            classification=C.STATISTICAL_OBSERVATION,
            title=(f"Negative expectancy: {model} ({label}) fails the "
                   "evidence gate's positive-edge check"),
            observation=(
                f"{model} ({label}) has {n} closed verified trade(s) "
                f"({core.get('sample_label')}) with expectancy "
                f"{_num(expectancy, ' R')} per trade, win rate "
                f"{_pct(core.get('win_rate'))}, net "
                f"{_num(core.get('total_r'), ' R')} and max drawdown "
                f"{_num(core.get('max_drawdown_r'), ' R')}. {health_text}"
                + filter_note +
                " The stored evidence shows negative expectancy; why it is "
                "negative is a hypothesis, not an established cause."),
            suggested_investigation=(
                f"Investigate the closed trades behind {model} ({label}) "
                "using the Task 5 research findings and Task 6 instrument, "
                "session, direction and regime slices to identify which "
                "contexts drive the negative expectancy; check the recent "
                "versus earlier window and data-quality items before any "
                "change is considered. No strategy, risk or execution change "
                "is implied by this recommendation."),
            impact=_outcome_impact(expectancy, core.get("win_rate"),
                                   core.get("total_r"), base=25),
            sample_size=n, completeness=completeness,
            recurring=recurring, actionable=True, environment=env,
            model=model,
            supporting_metrics={
                "metrics": dict(core),
                "health_status": health_status,
                "health_flags": flags,
                "expectancy_r": expectancy,
                "expectancy_ci": ci,
                "ci_excludes_zero": ci_excludes_zero,
                "n_trades": n,
                "completeness_ratio": completeness,
                "task6_hypothesis": (hyp_finding or {}).get("observation"),
            },
            evidence_refs=refs + _prefixed_refs(
                (hyp_finding or stat_finding or {}).get("evidence_refs") or ()),
            source_finding_ids=source_ids,
            confidence=((stat_finding or {}).get("confidence")
                        or C.CONFIDENCE_MODERATE),
            confidence_basis=((stat_finding or {}).get("confidence_basis")
                              or "Evidence gate met; descriptive statistics."),
            limitations=tuple(
                (stat_finding or {}).get("limitations") or ()
            ) + (
                "Negative expectancy is a statistical observation; any "
                "explanation is a hypothesis and no cause is established.",),
            statistical_caveats=(
                "The bootstrap confidence interval is descriptive and not "
                "adjusted for multiple comparisons.",))
    else:
        if "drawdown_full_giveback" in flags:
            collector.add(
                C.CATEGORY_MODEL_PERFORMANCE,
                classification=C.STATISTICAL_OBSERVATION,
                title=(f"Drawdown gave back gross profit: {model} ({label})"),
                observation=(
                    f"{model} ({label}) has max drawdown "
                    f"{_num(core.get('max_drawdown_r'), ' R')} against gross "
                    f"profit {_num(core.get('gross_profit_r'), ' R')} over "
                    f"{n} closed verified trade(s) (Task 2 risk flag "
                    "drawdown_full_giveback)."),
                suggested_investigation=(
                    "Review the sequence of closed outcomes and drawdown "
                    "behaviour for this model/environment; check whether "
                    "losses cluster in a particular instrument, session or "
                    "regime slice before considering any change."),
                impact=12, sample_size=n, completeness=completeness,
                recurring=recurring, actionable=True, environment=env,
                model=model,
                supporting_metrics={
                    "max_drawdown_r": core.get("max_drawdown_r"),
                    "gross_profit_r": core.get("gross_profit_r"),
                    "health_status": health_status, "health_flags": flags,
                    "n_trades": n, "completeness_ratio": completeness,
                },
                evidence_refs=refs, source_finding_ids=tuple(
                    f["finding_id"] for f in findings
                    if f.get("classification") == C.STATISTICAL_OBSERVATION),
                confidence=C.CONFIDENCE_MODERATE,
                confidence_basis="Evidence gate met; Task 2 risk flag.",
                limitations=("Descriptive risk flag; not a diagnosis of "
                             "cause.",))
        if "extended_loss_streak" in flags:
            collector.add(
                C.CATEGORY_MODEL_PERFORMANCE,
                classification=C.STATISTICAL_OBSERVATION,
                title=(f"Extended losing streak: {model} ({label})"),
                observation=(
                    f"{model} ({label}) longest losing streak is "
                    f"{core.get('longest_loss_streak')} closed trade(s), at "
                    f"or above the {_EXTENDED_LOSS_STREAK}-trade attention "
                    f"threshold over {n} closed verified trade(s)."),
                suggested_investigation=(
                    "Review the trades in the losing streak and whether they "
                    "share an instrument, session, direction or regime; "
                    "confirm no data-quality exclusions distort the sequence."),
                impact=12, sample_size=n, completeness=completeness,
                recurring=True, actionable=True, environment=env, model=model,
                supporting_metrics={
                    "longest_loss_streak": core.get("longest_loss_streak"),
                    "threshold": _EXTENDED_LOSS_STREAK,
                    "health_status": health_status, "health_flags": flags,
                    "n_trades": n, "completeness_ratio": completeness,
                },
                evidence_refs=refs, source_finding_ids=tuple(
                    f["finding_id"] for f in findings
                    if f.get("classification") == C.STATISTICAL_OBSERVATION),
                confidence=C.CONFIDENCE_MODERATE,
                confidence_basis="Evidence gate met; Task 2 risk flag.",
                limitations=("Descriptive risk flag; not a diagnosis of "
                             "cause.",))
        if expectancy is not None and expectancy == 0:
            collector.add(
                C.CATEGORY_MODEL_PERFORMANCE,
                classification=C.STATISTICAL_OBSERVATION,
                title=f"Zero expectancy: {model} ({label})",
                observation=(
                    f"{model} ({label}) expectancy is 0 R over {n} closed "
                    "verified trade(s); no positive or negative edge is "
                    "established."),
                suggested_investigation=(
                    "Continue collecting closed verified outcomes and review "
                    "the slice breakdowns; no change is recommended on zero "
                    "expectancy alone."),
                impact=0, sample_size=n, completeness=completeness,
                recurring=False, actionable=True, environment=env, model=model,
                supporting_metrics={"expectancy_r": expectancy, "n_trades": n,
                                    "completeness_ratio": completeness,
                                    "health_status": health_status},
                evidence_refs=refs, source_finding_ids=tuple(
                    f["finding_id"] for f in findings
                    if f.get("classification") == C.STATISTICAL_OBSERVATION),
                confidence=C.CONFIDENCE_LOW,
                confidence_basis="Evidence gate met; zero expectancy.")


def _generate_slices(collector: _Collector, env: str, model: str, dims,
                     *, dimension: str, category: str) -> None:
    """Instrument / session slice recommendations from the Task 6 report."""
    if env == SIMULATION_ENVIRONMENT:
        return
    model_metrics = _model_metrics(dims)
    if not model_metrics.get("evidence_gate_passed"):
        return
    dim = dims[dimension]
    metrics = dim["metrics"]
    slices = metrics.get("slices") or {}
    pairwise = metrics.get("pairwise_comparisons") or []
    findings = dim["findings"]
    n_total = model_metrics.get("verified_closed_trades") or 0
    completeness = model_metrics.get("completeness_ratio")
    label_env = _env_label(env)
    refs = _prefixed_refs((f"evaluations:{env}:{model}:{dimension}",
                           f"sample_sizes:{env}:{model}"))
    significant_pairs = [p for p in pairwise
                         if p.get("significant_realised_r")]
    covered_keys = set()

    for key, slice_row in slices.items():
        n = slice_row.get("n_trades") or 0
        strength = slice_row.get("strength")
        if n < STRENGTH_MIN_TRADES or strength not in (
                mon.STRENGTH_STRONGER, mon.STRENGTH_WEAKER):
            continue
        s_metrics = slice_row.get("metrics") or {}
        label = slice_row.get("label") or key
        slice_finding = _slice_finding(findings, key)
        pair_hits = _significant_pairs_for(pairwise, key)
        sig_pair = pair_hits[0] if pair_hits else None
        source_ids = tuple(f["finding_id"] for f in (slice_finding,) if f)
        if sig_pair:
            pf = _pair_finding(findings, sig_pair.get("a"), sig_pair.get("b"))
            if pf:
                source_ids = source_ids + (pf["finding_id"],)
        weaker = strength == mon.STRENGTH_WEAKER
        impact = 0
        if weaker:
            impact = _outcome_impact(s_metrics.get("expectancy_r"),
                                     s_metrics.get("win_rate"),
                                     s_metrics.get("total_r"),
                                     base=10, bonus=(10 if sig_pair else 0))
            covered_keys.add(key)
        title = (
            f"{'Weaker' if weaker else 'Stronger'} {dimension} slice: "
            f"{label} for {model} ({label_env})")
        observation = (
            f"{model} ({label_env}): {dimension} {label} is "
            f"{'weaker' if weaker else 'stronger'} across {n} closed verified "
            f"trade(s) ({slice_row.get('sample_label')}): expectancy "
            f"{_num(s_metrics.get('expectancy_r'), ' R')}, win rate "
            f"{_pct(s_metrics.get('win_rate'))}, net "
            f"{_num(s_metrics.get('total_r'), ' R')}. "
            + ("The difference from at least one other slice is statistically "
               "significant after Holm-Bonferroni adjustment. "
               if sig_pair and weaker else "")
            + ("This is an observation for review, not a profitability claim."
               if weaker else
               "This is an observation for review and does not establish a "
               "positive edge."))
        if weaker:
            suggestion = (
                f"Review the closed trades behind {dimension} {label} for "
                f"{model} ({label_env}); compare with other {dimension} "
                "slices and Task 5 research findings to understand the "
                "difference. Check data attribution and sample quality before "
                "any change is considered.")
        else:
            suggestion = (
                f"Review why {dimension} {label} shows stronger outcomes for "
                f"{model} ({label_env}); verify the sample is representative "
                "and not driven by a few trades or a single market period "
                "before drawing conclusions.")
        collector.add(
            category,
            classification=C.STATISTICAL_OBSERVATION,
            title=title, observation=observation,
            suggested_investigation=suggestion,
            impact=impact, sample_size=n, completeness=completeness,
            recurring=bool(sig_pair and weaker), actionable=True,
            environment=env, model=model,
            instrument=(label if dimension == "instrument" else None),
            session=(key if dimension == "session" else None),
            supporting_metrics={
                "key": key, "label": label, "n_trades": n,
                "metrics": dict(s_metrics),
                "strength": strength,
                "significant_pair": (dict(sig_pair) if sig_pair else None),
                "overall_model_expectancy_r":
                    (model_metrics.get("metrics") or {}).get("expectancy_r"),
                "overall_model_n_trades": n_total,
                "completeness_ratio": completeness,
                "evidence_gate_passed": True,
            },
            evidence_refs=refs + _prefixed_refs(
                (slice_finding or {}).get("evidence_refs") or ()),
            source_finding_ids=source_ids,
            confidence=((slice_finding or {}).get("confidence")
                        or C.CONFIDENCE_LOW),
            confidence_basis=((slice_finding or {}).get("confidence_basis")
                              or "Descriptive slice statistic."),
            limitations=tuple(
                (slice_finding or {}).get("limitations") or ()
            ) + (
                "Slice strength describes the sign of expectancy in this "
                "sample relative to zero; it is not a profitability verdict.",),
            statistical_caveats=(
                "Slice labels at n >= 10 are descriptive and not a "
                "significance test unless a significant pairwise comparison "
                "is reported.",))

    # Significant pairwise differences not covered by a weaker slice
    # (for example two positive slices that differ significantly).
    for pair in significant_pairs:
        a, b = pair.get("a"), pair.get("b")
        if a in covered_keys or b in covered_keys:
            continue
        la = (slices.get(a) or {}).get("label") or a
        lb = (slices.get(b) or {}).get("label") or b
        pf = _pair_finding(findings, a, b)
        n_pair = pair.get("n_a", 0) + pair.get("n_b", 0)
        collector.add(
            category,
            classification=C.STATISTICAL_OBSERVATION,
            title=(f"Significant {dimension} difference: {la} versus {lb} "
                   f"for {model} ({label_env})"),
            observation=(
                f"{model} ({label_env}): a statistically significant "
                f"difference in realised R between {dimension} {la} "
                f"(n={pair.get('n_a')}) and {lb} (n={pair.get('n_b')}) is "
                f"observed: mean difference {_num(pair.get('mean_diff_r'), ' R')} "
                f"(Holm-adjusted permutation p="
                f"{(pair.get('permutation') or {}).get('p_value_holm')}). "
                "Association only."),
            suggested_investigation=(
                f"Compare the closed trades on {dimension} {la} and {lb} for "
                f"{model} ({label_env}) and check whether the difference "
                "persists across periods and other slices."),
            impact=12, sample_size=n_pair, completeness=completeness,
            recurring=False, actionable=True, environment=env, model=model,
            instrument=(la if dimension == "instrument" else None),
            session=(a if dimension == "session" else None),
            supporting_metrics={"a": a, "b": b, "comparison": dict(pair),
                                "completeness_ratio": completeness},
            evidence_refs=refs + _prefixed_refs(
                (pf or {}).get("evidence_refs") or ()),
            source_finding_ids=tuple(f["finding_id"] for f in (pf,) if f),
            confidence=((pf or {}).get("confidence") or C.CONFIDENCE_LOW),
            confidence_basis=((pf or {}).get("confidence_basis")
                              or "Holm-adjusted permutation test."),
            limitations=("Association only; a significant difference does "
                         "not establish why the slices differ.",))


def _generate_direction(collector: _Collector, env: str, model: str,
                        dims) -> None:
    if env == SIMULATION_ENVIRONMENT:
        return
    model_metrics = _model_metrics(dims)
    if not model_metrics.get("evidence_gate_passed"):
        return
    dim = dims["direction"]
    metrics = dim["metrics"]
    slices = metrics.get("slices") or {}
    pairwise = metrics.get("pairwise_comparisons") or []
    findings = dim["findings"]
    completeness = model_metrics.get("completeness_ratio")
    label_env = _env_label(env)
    refs = _prefixed_refs((f"evaluations:{env}:{model}:direction",
                           f"sample_sizes:{env}:{model}"))
    sig_pairs = [p for p in pairwise if p.get("significant_realised_r")]
    covered = set()
    for pair in sig_pairs:
        a, b = pair.get("a"), pair.get("b")
        la = (slices.get(a) or {}).get("label") or a
        lb = (slices.get(b) or {}).get("label") or b
        pf = _pair_finding(findings, a, b)
        covered.update({a, b})
        collector.add(
            C.CATEGORY_DIRECTION,
            classification=C.STATISTICAL_OBSERVATION,
            title=(f"Significant long-versus-short difference: {model} "
                   f"({label_env})"),
            observation=(
                f"{model} ({label_env}): a statistically significant "
                f"difference in realised R between {la} (n={pair.get('n_a')}) "
                f"and {lb} (n={pair.get('n_b')}) is observed: mean difference "
                f"{_num(pair.get('mean_diff_r'), ' R')} (permutation p="
                f"{(pair.get('permutation') or {}).get('p_value')}, "
                "Holm-adjusted p="
                f"{(pair.get('permutation') or {}).get('p_value_holm')}). "
                "Association only; the reason for the difference is not "
                "established."),
            suggested_investigation=(
                f"Review the {la} and {lb} closed trades for {model} "
                f"({label_env}) and check whether the difference is "
                "consistent across instruments, sessions and regimes before "
                "any change is considered."),
            impact=15, sample_size=pair.get("n_a", 0) + pair.get("n_b", 0),
            completeness=completeness, recurring=False, actionable=True,
            environment=env, model=model,
            direction=(a if a in DIRECTIONS else None),
            supporting_metrics={"a": a, "b": b, "comparison": dict(pair),
                                "completeness_ratio": completeness},
            evidence_refs=refs + _prefixed_refs(
                (pf or {}).get("evidence_refs") or ()),
            source_finding_ids=tuple(f["finding_id"] for f in (pf,) if f),
            confidence=((pf or {}).get("confidence") or C.CONFIDENCE_LOW),
            confidence_basis=((pf or {}).get("confidence_basis")
                              or "Holm-adjusted permutation test."),
            limitations=("Association only; a significant difference does "
                         "not establish why the directions differ.",))

    for key, slice_row in slices.items():
        if key in covered:
            continue
        n = slice_row.get("n_trades") or 0
        strength = slice_row.get("strength")
        if n < STRENGTH_MIN_TRADES or strength not in (
                mon.STRENGTH_STRONGER, mon.STRENGTH_WEAKER):
            continue
        s_metrics = slice_row.get("metrics") or {}
        label = slice_row.get("label") or key
        slice_finding = _slice_finding(findings, key)
        weaker = strength == mon.STRENGTH_WEAKER
        comparison = next(
            (p for p in pairwise
             if {p.get("a"), p.get("b")} == set(DIRECTIONS)), None)
        if comparison is not None:
            comparison_text = (
                "No statistically significant long-versus-short difference "
                "was detected at the 5% level; a non-significant difference "
                "is not evidence of equality.")
        else:
            floor_met = metrics.get("direction_floor_met")
            missing = [d for d in DIRECTIONS
                       if (slices.get(d) or {}).get("n_trades", 0)
                       < MIN_INFERENCE_DIRECTION_TRADES]
            missing_text = ", ".join(
                f"{'Long (buy)' if d == 'buy' else 'Short (sell)'} "
                f"n={(slices.get(d) or {}).get('n_trades', 0)}"
                for d in missing)
            comparison_text = (
                "The long-versus-short comparison was not concluded: both "
                f"directions need at least {MIN_INFERENCE_DIRECTION_TRADES} "
                "closed verified trades and the model evidence gate must be "
                f"met (direction_floor_met={floor_met}; "
                + (f"below the floor: {missing_text}" if missing_text
                   else "the comparison gate was not met")
                + "). No significance test was performed, so no "
                "non-significance is claimed.")
        if comparison is not None:
            suggestion = (
                f"Review the {label} closed trades for {model} ({label_env}) "
                "and collect more outcomes before concluding a directional "
                "difference.")
        else:
            suggestion = (
                f"Review the {label} closed trades for {model} ({label_env}) "
                "and collect more closed verified outcomes"
                + (f" for the missing direction(s): {missing_text}."
                   if missing_text else "."))
        if weaker:
            suggestion = (
                f"Review the closed trades behind direction {label} for "
                f"{model} ({label_env}); compare with the other direction "
                "and Task 5 research findings to understand the difference. "
                "Check data attribution and sample quality before any change "
                "is considered." + (
                    "" if comparison is not None else
                    " The long-versus-short comparison was not concluded; "
                    "collect sufficient closed verified trades for both "
                    "directions before drawing a directional conclusion."))
        collector.add(
            C.CATEGORY_DIRECTION,
            classification=C.STATISTICAL_OBSERVATION,
            title=(f"{'Weaker' if weaker else 'Stronger'} direction slice: "
                   f"{label} for {model} ({label_env})"),
            observation=(
                f"{model} ({label_env}): {label} trades are "
                f"{'weaker' if weaker else 'stronger'} across {n} closed "
                f"verified trade(s) ({slice_row.get('sample_label')}): "
                f"expectancy {_num(s_metrics.get('expectancy_r'), ' R')}, "
                f"win rate {_pct(s_metrics.get('win_rate'))}, net "
                f"{_num(s_metrics.get('total_r'), ' R')}. "
                + comparison_text),
            suggested_investigation=suggestion,
            impact=(_outcome_impact(s_metrics.get("expectancy_r"),
                                    s_metrics.get("win_rate"),
                                    s_metrics.get("total_r"), base=10)
                    if weaker else 0),
            sample_size=n,
            completeness=completeness, recurring=False, actionable=True,
            environment=env, model=model,
            direction=(key if key in DIRECTIONS else None),
            supporting_metrics={
                "key": key, "label": label, "n_trades": n,
                "metrics": dict(s_metrics), "strength": strength,
                "completeness_ratio": completeness,
                "direction_floor_met": metrics.get("direction_floor_met"),
                "long_trades": metrics.get("long_trades"),
                "short_trades": metrics.get("short_trades"),
                "pairwise_comparison_performed": comparison is not None,
            },
            evidence_refs=refs + _prefixed_refs(
                (slice_finding or {}).get("evidence_refs") or ()),
            source_finding_ids=tuple(f["finding_id"] for f in (slice_finding,)
                                     if f),
            confidence=((slice_finding or {}).get("confidence")
                        or C.CONFIDENCE_LOW),
            confidence_basis=((slice_finding or {}).get("confidence_basis")
                              or "Descriptive slice statistic."),
            limitations=(("Descriptive direction slice only; the "
                          "long-versus-short comparison was not concluded "
                          "because the required evidence floor or model "
                          "evidence gate was not met.",)
                         if comparison is None else
                         ("Descriptive slice; the long-versus-short "
                          "difference was not statistically significant.",)))


def _generate_regime(collector: _Collector, env: str, model: str,
                     dims) -> None:
    if env == SIMULATION_ENVIRONMENT:
        return
    model_metrics = _model_metrics(dims)
    if not model_metrics.get("evidence_gate_passed"):
        return
    dim = dims["regime"]
    metrics = dim["metrics"]
    findings = dim["findings"]
    completeness = model_metrics.get("completeness_ratio")
    label_env = _env_label(env)
    refs = _prefixed_refs((f"evaluations:{env}:{model}:regime",
                           f"sample_sizes:{env}:{model}"))
    status = metrics.get("regime_status")
    coverage = metrics.get("history_coverage") or {}
    matched = metrics.get("matched_trades") or 0
    if status != "analysed" or not coverage or matched < STRENGTH_MIN_TRADES:
        # Regime evidence is missing, stale, out of coverage or insufficient:
        # no regime performance recommendation is made (Task 6 data-quality
        # findings still surface through the data-quality generator).
        collector.note_insufficient(
            environment=env, model=model,
            reason=("market-regime evidence is missing, stale, out of "
                    "coverage or below the "
                    f"{STRENGTH_MIN_TRADES}-matched-trade floor "
                    f"(status={status}, matched={matched}); no regime "
                    "recommendation is made."),
            sample_size=matched, evidence_refs=refs)
        return
    slices = metrics.get("slices") or {}
    pairwise = metrics.get("pairwise_comparisons") or []
    timeframe = metrics.get("timeframe") or collector.ctx.timeframe
    coverage_window = {
        asset: {
            "first_classified_bar_close_utc": info.get(
                "first_classified_bar_close_utc"),
            "last_classified_bar_close_utc": info.get(
                "last_classified_bar_close_utc"),
            "classified_bars": info.get("classified_bars"),
            "truncated": info.get("truncated"),
        } for asset, info in coverage.items()
    }
    sig_pairs = [p for p in pairwise if p.get("significant_realised_r")]
    covered = set()
    for key, slice_row in slices.items():
        n = slice_row.get("n_trades") or 0
        strength = slice_row.get("strength")
        if n < STRENGTH_MIN_TRADES or strength not in (
                mon.STRENGTH_STRONGER, mon.STRENGTH_WEAKER):
            continue
        s_metrics = slice_row.get("metrics") or {}
        label = slice_row.get("label") or key
        slice_finding = _slice_finding(findings, key)
        pair_hits = _significant_pairs_for(pairwise, key)
        sig_pair = pair_hits[0] if pair_hits else None
        weaker = strength == mon.STRENGTH_WEAKER
        if weaker:
            covered.add(key)
        source_ids = tuple(f["finding_id"] for f in (slice_finding,) if f)
        if sig_pair:
            pf = _pair_finding(findings, sig_pair.get("a"), sig_pair.get("b"))
            if pf:
                source_ids = source_ids + (pf["finding_id"],)
        collector.add(
            C.CATEGORY_MARKET_REGIME,
            classification=C.STATISTICAL_OBSERVATION,
            title=(f"{'Weaker' if weaker else 'Stronger'} market-regime slice: "
                   f"{label} for {model} ({label_env})"),
            observation=(
                f"{model} ({label_env}): trades matched to {label} "
                f"({timeframe}) are {'weaker' if weaker else 'stronger'} "
                f"across {n} matched closed trade(s) "
                f"({slice_row.get('sample_label')}): expectancy "
                f"{_num(s_metrics.get('expectancy_r'), ' R')}, win rate "
                f"{_pct(s_metrics.get('win_rate'))}, net "
                f"{_num(s_metrics.get('total_r'), ' R')}. Regime matching is "
                "causal at bar close (latest classified bar whose close is "
                "at or before entry); stale, missing and out-of-coverage "
                "regime data are refused. Regime conclusions are limited to "
                "the short local export history disclosed in "
                "history_coverage. Association only — the regime is not "
                "shown to have caused the outcome."),
            suggested_investigation=(
                f"Review the {n} {label}-matched closed trades for {model} "
                f"({label_env}) and verify the local regime exports cover the "
                "trade dates with fresh bars; extend the local history before "
                "drawing any regime conclusion. No strategy change is "
                "implied."),
            impact=(_outcome_impact(s_metrics.get("expectancy_r"),
                                    s_metrics.get("win_rate"),
                                    s_metrics.get("total_r"),
                                    base=10, bonus=(10 if sig_pair else 0))
                    if weaker else 0),
            sample_size=n,
            completeness=completeness,
            recurring=bool(sig_pair and weaker), actionable=True,
            environment=env, model=model, regime=key,
            supporting_metrics={
                "key": key, "label": label, "n_trades": n,
                "metrics": dict(s_metrics), "strength": strength,
                "timeframe": timeframe, "matched_trades": matched,
                "unmatched_trades": metrics.get("unmatched_trades"),
                "matched_share": metrics.get("matched_share"),
                "history_coverage": coverage_window,
                "significant_pair": (dict(sig_pair) if sig_pair else None),
                "completeness_ratio": completeness,
            },
            evidence_refs=refs + _prefixed_refs(
                (slice_finding or {}).get("evidence_refs") or ()),
            source_finding_ids=source_ids,
            confidence=((slice_finding or {}).get("confidence")
                        or C.CONFIDENCE_LOW),
            confidence_basis=((slice_finding or {}).get("confidence_basis")
                              or "Causal bar-close regime match."),
            limitations=tuple(
                (slice_finding or {}).get("limitations") or ()
            ) + (
                "Local regime exports carry provisional timestamps and cover "
                "only a short history; regime conclusions are limited to "
                "that history.",),
            statistical_caveats=(
                "Regime labels describe observable conditions; correlation is "
                "not causation and no causal claim is made.",))
    for pair in sig_pairs:
        a, b = pair.get("a"), pair.get("b")
        if a in covered or b in covered:
            continue
        la = (slices.get(a) or {}).get("label") or a
        lb = (slices.get(b) or {}).get("label") or b
        pf = _pair_finding(findings, a, b)
        n_pair = pair.get("n_a", 0) + pair.get("n_b", 0)
        collector.add(
            C.CATEGORY_MARKET_REGIME,
            classification=C.STATISTICAL_OBSERVATION,
            title=(f"Significant market-regime difference: {la} versus {lb} "
                   f"for {model} ({label_env})"),
            observation=(
                f"{model} ({label_env}): a statistically significant "
                f"difference in realised R between regime {la} "
                f"(n={pair.get('n_a')}) and {lb} (n={pair.get('n_b')}) is "
                f"observed: mean difference {_num(pair.get('mean_diff_r'), ' R')} "
                f"(Holm-adjusted permutation p="
                f"{(pair.get('permutation') or {}).get('p_value_holm')}). "
                "Association only; limited to the short local regime history."),
            suggested_investigation=(
                f"Compare the {la} and {lb} matched trades for {model} "
                f"({label_env}) and check whether the difference persists as "
                "more local regime history becomes available."),
            impact=12, sample_size=n_pair, completeness=completeness,
            recurring=False, actionable=True, environment=env, model=model,
            regime=a,
            supporting_metrics={
                "a": a, "b": b, "comparison": dict(pair),
                "timeframe": timeframe, "history_coverage": coverage_window,
                "completeness_ratio": completeness,
            },
            evidence_refs=refs + _prefixed_refs(
                (pf or {}).get("evidence_refs") or ()),
            source_finding_ids=tuple(f["finding_id"] for f in (pf,) if f),
            confidence=((pf or {}).get("confidence") or C.CONFIDENCE_LOW),
            confidence_basis=((pf or {}).get("confidence_basis")
                              or "Holm-adjusted permutation test."),
            limitations=("Association only; local regime history is short "
                         "and timestamps are provisional.",))


def _generate_execution(collector: _Collector, env: str, model: str,
                        dims) -> None:
    if env != EXECUTION_ENVIRONMENT:
        return
    dim = dims["execution"]
    metrics = dim["metrics"]
    findings = dim["findings"]
    if not metrics.get("applicable"):
        return
    strategy = metrics.get("strategy_performance") or {}
    n_strategy = strategy.get("n_trades") or 0
    label_env = _env_label(env)
    refs = _prefixed_refs((f"evaluations:{env}:{model}:execution",
                           f"sample_sizes:{env}:{model}"))
    quality = metrics.get("execution_quality")
    if quality is None:
        if n_strategy > 0:
            collector.add(
                C.CATEGORY_EXECUTION_QUALITY,
                classification=C.INSUFFICIENT_EVIDENCE,
                title=(f"Execution quality not evaluable: {model} "
                       f"({label_env})"),
                observation=(
                    f"{model} ({label_env}): no submitted broker execution "
                    "attempts exist in scope; execution quality cannot be "
                    "evaluated. Strategy performance is reported "
                    "independently."),
                suggested_investigation=(
                    "Check that broker execution journal rows are recorded "
                    "for this model and date range; do not draw execution "
                    "conclusions from missing evidence."),
                impact=5, sample_size=0,
                completeness=(_model_metrics(dims).get("completeness_ratio")),
                environment=env, model=model,
                supporting_metrics={"applicable": True,
                                    "execution_quality": None,
                                    "strategy_performance": strategy},
                evidence_refs=refs,
                source_finding_ids=tuple(
                    f["finding_id"] for f in findings
                    if f.get("classification") == C.INSUFFICIENT_EVIDENCE),
                confidence=C.CONFIDENCE_NOT_ASSESSABLE,
                confidence_basis="No submitted broker execution attempts.")
            collector.note_insufficient(
                environment=env, model=model,
                reason="no submitted broker execution attempts in scope.",
                sample_size=0, evidence_refs=refs)
        return
    q = quality.get("quality") or {}
    classification = q.get("classification")
    exec_metrics = quality.get("metrics") or {}
    submitted = exec_metrics.get("submitted_attempts") or 0
    if classification not in (QUALITY_DEGRADED, QUALITY_POOR):
        if classification == "insufficient_evidence" or \
                submitted < MIN_EXECUTION_SAMPLES:
            collector.note_insufficient(
                environment=env, model=model,
                reason=(f"broker execution sample {submitted} is below the "
                        f"{MIN_EXECUTION_SAMPLES}-attempt floor; no "
                        "execution-quality recommendation is made."),
                sample_size=submitted, evidence_refs=refs)
        return
    # Collect every matching execution finding in Task 6 report order. The
    # first statistical finding is the primary execution-quality
    # classification finding; later statistical findings (for example the
    # "no supporting strategy evidence" disclosure) are supplementary and
    # must not displace it.
    stat_findings = []
    hyp_finding = None
    for finding in findings:
        sm = finding.get("supporting_metrics") or {}
        if finding.get("classification") == C.STATISTICAL_OBSERVATION and \
                "execution_quality" in sm:
            stat_findings.append(finding)
        elif finding.get("classification") == C.HYPOTHESIS:
            hyp_finding = finding
    conf_rank = {level: index
                 for index, level in enumerate(C.CONFIDENCE_LEVELS)}
    decisive = None
    if stat_findings:
        decisive = min(
            stat_findings,
            key=lambda f: (conf_rank.get(f.get("confidence"), 1),
                           stat_findings.index(f)))
    confidence = ((decisive or {}).get("confidence")
                  or C.CONFIDENCE_MODERATE)
    confidence_basis = ((decisive or {}).get("confidence_basis")
                        or "Task 4 deterministic classification.")
    source_ids = tuple(dict.fromkeys(
        f["finding_id"] for f in (*stat_findings, hyp_finding) if f))
    ref_parts = list(refs)
    for finding in (*stat_findings, hyp_finding):
        if finding:
            ref_parts.extend(
                _prefixed_refs(finding.get("evidence_refs") or ()))
    evidence_refs = tuple(dict.fromkeys(ref_parts))
    stat_limitations = tuple(dict.fromkeys(
        limitation
        for finding in stat_findings
        for limitation in (finding.get("limitations") or ())))
    slippage = exec_metrics.get("slippage") or {}
    latency = exec_metrics.get("submission_to_fill_latency_ms") or {}
    strategy_expectancy = ((strategy.get("metrics") or {})
                           .get("expectancy_r"))
    impact = 25 if classification == QUALITY_POOR else 12
    completeness = _model_metrics(dims).get("completeness_ratio")
    collector.add(
        C.CATEGORY_EXECUTION_QUALITY,
        classification=C.STATISTICAL_OBSERVATION,
        title=(f"Broker execution quality is {classification}: {model} "
               f"({label_env})"),
        observation=(
            f"{model} ({label_env}): broker execution quality is classified "
            f"{classification} over {submitted} submitted attempt(s) "
            f"(success rate {_pct(exec_metrics.get('execution_success_rate'))}, "
            f"rejection frequency "
            f"{_pct(exec_metrics.get('rejection_frequency'))}, mean absolute "
            f"slippage {_num(slippage.get('mean_abs_bps'), ' bps')}, p95 fill "
            f"latency {latency.get('p95_ms')} ms). This describes broker "
            "execution separately from strategy performance; it does not "
            "establish that execution caused any strategy outcome and losses "
            "are not attributed to execution. Reasons: "
            + "; ".join(q.get("reasons") or ()) + "."),
        suggested_investigation=(
            f"Review the broker execution journal for {model} ({label_env}) "
            "— rejection reasons, unconfirmed attempts, slippage and fill "
            "latency — and verify the broker offset and deal evidence. Any "
            "per-trade execution-to-outcome linkage is a separate, explicit "
            "investigation; no strategy change is implied."),
        impact=impact, sample_size=submitted, completeness=completeness,
        recurring=(classification == QUALITY_POOR), actionable=True,
        environment=env, model=model,
        supporting_metrics={
            "execution_quality": quality,
            "strategy_performance": strategy,
            "strategy_expectancy_r": strategy_expectancy,
            "submitted_attempts": submitted,
            "task6_hypothesis": ((hyp_finding or {}).get("observation")),
            "separation_statement": metrics.get("separation_statement"),
            "completeness_ratio": completeness,
        },
        evidence_refs=evidence_refs,
        source_finding_ids=source_ids,
        confidence=confidence,
        confidence_basis=confidence_basis,
        limitations=stat_limitations + (
            "Execution evidence is broker-only, aggregate and not linked per "
            "trade to outcomes; trading losses are never attributed to "
            "execution without per-trade supporting evidence.",),
        statistical_caveats=(
            "Execution-quality thresholds are engineering defaults, not "
            "validated profitability boundaries.",))


def _dq_impact_and_title(env: str, sm: dict):
    label = _env_label(env)
    if sm.get("completeness_ratio") is not None and \
            sm.get("min_completeness") is not None and \
            sm.get("completeness_ratio") < sm.get("min_completeness"):
        return 38, f"Low outcome completeness: {label}"
    incomplete = sm.get("incomplete") or 0
    ambiguous = sm.get("ambiguous") or 0
    if incomplete + ambiguous > 0:
        return 18, f"Incomplete or ambiguous outcomes excluded: {label}"
    still_open = sm.get("still_open") or 0
    if still_open > 0:
        return 8, f"Still-open or unsettled candidate attempts excluded: {label}"
    if (sm.get("excluded_total") or 0) > 0:
        return 8, f"Excluded candidate attempts: {label}"
    if (sm.get("missing_model_attribution") or 0) > 0:
        return 8, f"Missing model attribution: {label}"
    if (sm.get("legacy_backtest_records") or 0) > 0:
        return 8, f"Legacy unattributed backtest records: {label}"
    if ((sm.get("missing_asset_attribution") or 0)
            + (sm.get("missing_session_attribution") or 0)) > 0:
        return 8, f"Missing asset or session attribution: {label}"
    if (sm.get("open_rows") or 0) > 0:
        return 10, f"Open outcome rows: {label}"
    if (sm.get("unmatched_trades") or 0) > 0 or "unmatched" in sm:
        return 12, f"Regime data stale or unmatched: {label}"
    if sm.get("assets_missing"):
        return 10, f"Regime data missing for instruments: {label}"
    return 8, f"Data quality warning: {label}"


def _generate_data_quality(collector: _Collector, env: str, model: str,
                           dims) -> None:
    """Data-quality recommendations from Task 6 DATA_QUALITY_WARNING findings."""
    # Model-level regime warnings (dimension=regime, model set).
    dim = dims["regime"]
    for finding in dim["findings"]:
        if finding.get("classification") != C.DATA_QUALITY_WARNING:
            continue
        sm = finding.get("supporting_metrics") or {}
        impact, title = _dq_impact_and_title(env, sm)
        collector.add(
            C.CATEGORY_DATA_QUALITY,
            classification=C.DATA_QUALITY_WARNING,
            title=title,
            observation=finding.get("observation") or "",
            suggested_investigation=(
                "Review the excluded, stale or missing evidence and restore "
                "complete, fresh data before drawing conclusions from this "
                "model/environment."),
            impact=impact, sample_size=finding.get("sample_size"),
            completeness=_model_metrics(dims).get("completeness_ratio"),
            recurring=False, actionable=True, environment=env, model=model,
            supporting_metrics=dict(sm),
            evidence_refs=_prefixed_refs(finding.get("evidence_refs") or ()),
            source_finding_ids=(finding["finding_id"],),
            confidence=finding.get("confidence") or C.CONFIDENCE_LOW,
            confidence_basis=finding.get("confidence_basis") or "",
            limitations=tuple(finding.get("limitations") or ()))


def _generate_environment_data_quality(collector: _Collector,
                                       env: str) -> None:
    report = collector.ctx.eval_report
    completeness = None
    dq = (report.get("data_quality") or {}).get(env)
    if dq:
        completeness = dq.get("completeness_ratio")
    for finding in report.get("findings") or ():
        if finding.get("classification") != C.DATA_QUALITY_WARNING:
            continue
        if finding.get("environment") != env:
            continue
        if finding.get("model") is not None:
            continue  # model-level warnings are handled per model
        sm = finding.get("supporting_metrics") or {}
        impact, title = _dq_impact_and_title(env, sm)
        collector.add(
            C.CATEGORY_DATA_QUALITY,
            classification=C.DATA_QUALITY_WARNING,
            title=title,
            observation=finding.get("observation") or "",
            suggested_investigation=(
                "Review the excluded, incomplete or unattributed evidence "
                "and improve outcome completeness and attribution before "
                "drawing performance conclusions from this environment."),
            impact=impact, sample_size=finding.get("sample_size"),
            completeness=completeness, recurring=False, actionable=True,
            environment=env,
            supporting_metrics=dict(sm),
            evidence_refs=_prefixed_refs(finding.get("evidence_refs") or ()),
            source_finding_ids=(finding["finding_id"],),
            confidence=finding.get("confidence") or C.CONFIDENCE_LOW,
            confidence_basis=finding.get("confidence_basis") or "",
            limitations=tuple(finding.get("limitations") or ()))


def _generate_historical(collector: _Collector, env: str, model: str,
                         dims, research_lookup) -> None:
    if env == SIMULATION_ENVIRONMENT:
        return
    if collector.ctx.instrument:
        # The Task 5 recent-versus-earlier window is model-level; an
        # instrument filter is not supported by that evidence source.
        return
    model_metrics = _model_metrics(dims)
    if not model_metrics.get("evidence_gate_passed"):
        return
    row = research_lookup.get((env, model))
    if row is None:
        return
    rve = row.recent_vs_earlier or {}
    window = rve.get("window") or mon.RECENT_WINDOW_TRADES
    total = rve.get("total_trades") or 0
    recent = rve.get("recent") or {}
    earlier = rve.get("earlier") or {}
    delta = rve.get("delta_expectancy_r")
    if total <= window or delta is None or delta >= 0:
        return
    recent_n = recent.get("n_trades") or 0
    earlier_n = earlier.get("n_trades") or 0
    if recent_n < STRENGTH_MIN_TRADES or earlier_n < STRENGTH_MIN_TRADES:
        return
    recent_exp = recent.get("expectancy_r")
    earlier_exp = earlier.get("expectancy_r")
    label_env = _env_label(env)
    completeness = model_metrics.get("completeness_ratio")
    refs = (f"research:models_research:{env}:{model}:recent_vs_earlier",
            f"evaluation:evaluations:{env}:{model}:model")
    recent_negative = recent_exp is not None and recent_exp < 0
    impact = 20 if recent_negative else 6
    collector.add(
        C.CATEGORY_HISTORICAL_CHANGE,
        classification=C.STATISTICAL_OBSERVATION,
        title=(f"Recent performance deterioration: {model} ({label_env})"),
        observation=(
            f"{model} ({label_env}): the most recent {window} closed verified "
            f"trades have expectancy {_num(recent_exp, ' R')} versus "
            f"{_num(earlier_exp, ' R')} for the earlier {earlier_n} closed "
            f"trade(s) — expectancy changed by {_num(delta, ' R')} "
            f"(total {total} closed trades). "
            + ("The recent window is negative. "
               if recent_negative else "")
            + "This is a descriptive window comparison, not a significance "
            "test."),
        suggested_investigation=(
            f"Investigate what changed in the most recent {window} closed "
            f"trades for {model} ({label_env}) using Task 6 slices and the "
            "Task 5 research findings; compare with the Task 6 period "
            "comparison endpoint for non-overlapping historical periods "
            "before any change is considered."),
        impact=impact, sample_size=total, completeness=completeness,
        recurring=recent_negative, actionable=True, environment=env,
        model=model,
        supporting_metrics={
            "window": window, "total_trades": total,
            "recent": dict(recent), "earlier": dict(earlier),
            "delta_expectancy_r": delta,
            "recent_negative": recent_negative,
            "completeness_ratio": completeness,
            "note": rve.get("note"),
        },
        evidence_refs=refs,
        source_finding_ids=tuple(
            f["finding_id"] for f in dims["model"]["findings"]
            if f.get("classification") == C.STATISTICAL_OBSERVATION),
        confidence=C.CONFIDENCE_LOW,
        confidence_basis=(
            "Descriptive recent-versus-earlier window over stored closed "
            "outcomes; not a significance test."),
        limitations=(
            "Recent and earlier windows are deterministic slices of the same "
            "closed outcomes; the difference is not a significance test and "
            "does not establish a cause.",))


# --------------------------------------------------------------------------- #
# Validation and builder
# --------------------------------------------------------------------------- #
def _validate_common(*, date_from, date_to, models, environments, instrument,
                     category, priority, timeframe, as_of_utc):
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
        if not isinstance(instrument, str) or \
                not _ASSET_RE.match(instrument.strip()):
            raise ValueError(f"invalid instrument: {instrument!r}")
        instrument = instrument.strip().upper()
    if category is not None:
        _validate(category, CATEGORIES, "category")
    if priority is not None:
        _validate(priority, PRIORITIES, "priority")
    tf_text = str(timeframe or "").strip().upper()
    if tf_text not in REGIME_TIMEFRAMES:
        raise ValueError(f"invalid timeframe: {timeframe!r}")
    if as_of_utc is not None:
        if not isinstance(as_of_utc, datetime) or as_of_utc.tzinfo is not None:
            raise ValueError("as_of_utc must be a naive UTC datetime or None")
    return mods, envs, instrument, category, priority, tf_text


def _build_report(ctx: _Context) -> dict:
    collector = _Collector(ctx)
    ev_report = ctx.eval_report
    research_lookup = {}
    if ctx.research_report is not None:
        for row in getattr(ctx.research_report, "models_research", ()) or ():
            research_lookup[(row.environment, row.model)] = row

    envs = [e for e in (ev_report.get("environments_examined")
                        or list(ctx.environments)) if e in ctx.allowed_envs]
    mods = [m for m in (ev_report.get("models_examined") or list(ctx.models))
            if m in ctx.allowed_models]

    # Environment-wide data-quality findings first (deterministic order).
    for env in envs:
        _generate_environment_data_quality(collector, env)

    for env in envs:
        for model in mods:
            dims = (ev_report.get("evaluations") or {}).get(env, {}).get(model)
            if not dims:
                continue
            _generate_model(collector, env, model, dims)
            _generate_slices(collector, env, model, dims,
                             dimension="instrument",
                             category=C.CATEGORY_INSTRUMENT)
            _generate_slices(collector, env, model, dims,
                             dimension="session",
                             category=C.CATEGORY_SESSION)
            _generate_direction(collector, env, model, dims)
            _generate_regime(collector, env, model, dims)
            _generate_execution(collector, env, model, dims)
            _generate_data_quality(collector, env, model, dims)
            _generate_historical(collector, env, model, dims, research_lookup)

    recommendations = list(collector.recommendations)
    if ctx.category:
        recommendations = [r for r in recommendations
                           if r.category == ctx.category]
    if ctx.priority:
        recommendations = [r for r in recommendations
                           if r.priority == ctx.priority]
    order = {C.PRIORITY_HIGH: 0, C.PRIORITY_MEDIUM: 1, C.PRIORITY_LOW: 2}
    recommendations.sort(key=lambda r: (order.get(r.priority, 9),
                                        -r.priority_score,
                                        r.recommendation_id))

    by_priority = {p: sum(1 for r in recommendations if r.priority == p)
                   for p in PRIORITIES}
    by_category = {c: sum(1 for r in recommendations if r.category == c)
                   for c in CATEGORIES}
    by_classification = {c: sum(1 for r in recommendations
                                if r.classification == c)
                         for c in C.FINDING_CLASSES}

    limitations = [
        "All recommendations are read-only, deterministic decision-support "
        "items derived from stored evidence; they require human review and "
        "approval and change no strategy, risk, execution or setting.",
        "Recommendations describe associations and hypotheses; none "
        "establishes causation and none guarantees improved returns.",
        "Recommendation status is GENERATED_UNREVIEWED for every item: no "
        "recommendation has been acknowledged, dismissed, resolved or "
        "implemented and no state is persisted.",
        "Models and environments are evaluated independently and never "
        "merged; paper, broker and backtest evidence are kept separate and "
        "backtest simulation is never presented as live performance.",
        "Trades are treated as independent observations; trades from the "
        "same market period or correlated instruments are not assumed "
        "independent, so statistical evidence is approximate and effective "
        "sample size may be smaller than the trade count.",
        "Regime recommendations are made only from fresh, causally matched "
        "regime slices with sufficient matched trades and disclosed history "
        "coverage; local regime history is short and provisional.",
        "Execution recommendations describe broker execution separately "
        "from strategy performance; losses are never attributed to "
        "execution without per-trade evidence.",
        "Priority is a transparent deterministic ranking of investigation "
        "value (see methodology.priority_scoring), not a profitability "
        "threshold.",
    ]
    report = {
        "title": ("3rader Evidence-Based Recommendations — Models 1, 2 and 3: "
                  "prioritised, explainable items for human investigation"),
        "generated_at_utc": ctx.now,
        "date_range": {
            "date_from_utc": ctx.date_from, "date_to_utc": ctx.date_to,
            "filter_active": (ctx.date_from is not None
                              or ctx.date_to is not None),
            "note": ("Date filter is a half-open entry-time range "
                     "[date_from, date_to) in naive UTC, identical to the "
                     "Task 2 monitor; the API parses NY-clock dates into "
                     "this range."),
        },
        "models_examined": list(mods),
        "environments_examined": list(envs),
        "timeframe": ctx.timeframe,
        "filters": {
            "date_from_utc": ctx.date_from, "date_to_utc": ctx.date_to,
            "models": list(mods), "environments": list(envs),
            "instrument": ctx.instrument, "category": ctx.category,
            "priority": ctx.priority, "timeframe": ctx.timeframe,
            "as_of_utc": ctx.now,
            "include_execution": bool(ctx.include_execution),
            "cached": False,
        },
        "recommendations": [r.as_dict() for r in recommendations],
        "summary": {
            "total": len(recommendations),
            "by_priority": by_priority,
            "by_category": by_category,
            "by_classification": by_classification,
            "by_status": {STATUS_GENERATED_UNREVIEWED: len(recommendations)},
            "lifecycle_statuses_declared": list(C.LIFECYCLE_STATUSES),
            "persisted": False,
            "requires_human_review": True,
        },
        "insufficient_evidence": collector.insufficient,
        "evidence_sources": [
            {
                "name": "market_intelligence.evaluation.engine."
                        "build_evaluation_report",
                "module": "market_intelligence.evaluation.engine",
                "description": ("Phase 4 Task 6 Strategy Evaluation Lab "
                                "report (Tasks 1-5 evidence, gates, slices, "
                                "regime matching, execution separation)"),
                "status": "used", "read_only": True,
                "note": "Reused unchanged; no metric is re-derived.",
            },
            {
                "name": "market_intelligence.research.engine."
                        "build_research_report",
                "module": "market_intelligence.research.engine",
                "description": ("Phase 4 Task 5 AI Research Agent report "
                                "(recent-versus-earlier window and research "
                                "findings)"),
                "status": ("used" if ctx.research_report is not None
                           else "unavailable"),
                "read_only": True,
                "note": "Reused unchanged; recent-versus-earlier is the only "
                        "Task 5 evidence consumed directly.",
            },
        ],
        "confidence_and_limitations": {
            "level": (C.CONFIDENCE_MODERATE
                      if any(r.confidence == C.CONFIDENCE_MODERATE
                             for r in recommendations)
                      else ((ev_report.get("confidence_and_limitations")
                             or {}).get("level")
                            or (C.CONFIDENCE_LOW if recommendations
                                else C.CONFIDENCE_NOT_ASSESSABLE))),
            "basis": ("Recommendations inherit the confidence of the Task 5/6 "
                      "finding they cite; moderate is the ceiling for "
                      "observational evidence."),
            "limitations": limitations,
        },
        "methodology": dict(RECOMMENDATION_METHODOLOGY),
    }
    return report


def build_recommendations_report(
    repo, *, date_from: datetime | None = None,
    date_to: datetime | None = None, models=None, environments=None,
    instrument: str | None = None, category: str | None = None,
    priority: str | None = None,
    timeframe: str = DEFAULT_REGIME_TIMEFRAME,
    as_of_utc: datetime | None = None, data_root=None,
    include_execution: bool = True, use_cache: bool = True,
    refresh: bool = False,
) -> dict:
    """Build the read-only Evidence-Based Recommendations report.

    ``date_from``/``date_to`` form the same half-open naive-UTC entry-time
    range the Task 2 monitor uses. ``models``/``environments`` restrict the
    view; ``instrument`` restricts the slice view; ``category`` and
    ``priority`` filter the generated recommendations. Invalid values raise
    ``ValueError``. Nothing is written and MT5 is never touched.
    """
    mods, envs, instrument, category, priority, timeframe = \
        _validate_common(
            date_from=date_from, date_to=date_to, models=models,
            environments=environments, instrument=instrument,
            category=category, priority=priority, timeframe=timeframe,
            as_of_utc=as_of_utc)
    if data_root is None:
        data_root = DEFAULT_DATA_ROOT
    now = as_of_utc or tu.now_utc()
    cache_as_of = (as_of_utc if as_of_utc is not None
                   else now.replace(second=0, microsecond=0))
    key = _cache_key(
        repo, date_from=date_from, date_to=date_to, models=mods,
        environments=envs, instrument=instrument, category=category,
        priority=priority, timeframe=timeframe,
        include_execution=include_execution, as_of_utc=cache_as_of,
        data_root=data_root)
    if use_cache and not refresh:
        cached = _cache_get(key)
        if cached is not None:
            hit = dict(cached)
            hit["filters"] = {**cached["filters"], "cached": True}
            return hit

    eval_report = eval_engine.build_evaluation_report(
        repo, date_from=date_from, date_to=date_to, models=mods,
        environments=envs, instrument=instrument, timeframe=timeframe,
        as_of_utc=now, data_root=data_root,
        include_execution=include_execution, use_cache=use_cache,
        refresh=refresh)
    research_report = research_engine.build_research_report(
        repo, date_from=date_from, date_to=date_to, models=mods,
        environments=envs, timeframe=timeframe, as_of_utc=now,
        data_root=data_root, include_execution=include_execution,
        use_cache=use_cache, refresh=refresh)
    ctx = _Context(
        now=now, date_from=date_from, date_to=date_to, models=mods,
        environments=envs, instrument=instrument, category=category,
        priority=priority, timeframe=timeframe,
        include_execution=include_execution, data_root=data_root,
        allowed_envs=tuple(envs), allowed_models=tuple(mods),
        eval_report=eval_report, research_report=research_report)
    report = _build_report(ctx)
    if use_cache or refresh:
        _cache_put(key, report)
    return report
