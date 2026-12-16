"""Phase 4 Task 2: Model Performance & Health Monitor (read-only, advisory).

This module measures Model 1, Model 2 and Model 3 performance from the
trustworthy stored trading evidence the Phase 2 normalizers already validate
(finalized Phase 4 ``TradeOutcome`` rows where available, and the Phase 2
legacy fallback otherwise) and produces transparent health assessments. It is
strictly **measurement and diagnosis**: nothing here influences entries, exits,
risk, sessions, assets, model enablement or any setting.

Design rules
------------
* **Reuse, never re-derive.** Closed records come from
  :func:`trading.intelligence.paper_closed_trades`,
  :func:`~trading.intelligence.broker_closed_trades` and
  :func:`~trading.intelligence.backtest_closed_trades`; metrics come from
  :func:`trading.performance.compute_metrics`; broker money comes from
  :func:`trading.aggregation.money_metrics`. Every inclusion gate, duplicate
  rule, environment separation and legacy fallback is therefore identical to
  the existing Performance Intelligence layer.
* **Environments never merge.** Paper (simulated fills), broker (verified
  closed positions) and backtest (historical simulation) are reported as
  separate rows, separate sessions/assets, separate comparisons and separate
  histories. Backtest results are explicitly labelled and are never used for a
  live health classification.
* **Incomplete or ambiguous evidence is not counted as a result.** Excluded
  attempts stay in the exclusion accounting; outcomes held for ambiguous broker
  claims stay out of metrics; a result is only computed from closed verified
  records.
* **Unavailable is ``None``, never zero.** Zero-trade models report
  ``No data`` and "performance cannot yet be assessed".
* **No fabricated values.** Model attribution, P&L/R, timestamps, durations
  and money come from stored evidence only; an empty model stays empty.

Definitions added on top of the Phase 2 metrics
-----------------------------------------------
* ``loss_rate`` = losses / n (breakevens stay in the denominator, matching
  ``win_rate``).
* ``duration``: minutes between two reliable timestamps. Paper: signal entry
  to settlement bar. Broker: verified entry fill to verified exit fill only
  (never the signal time); unverified broker closures have no duration.
  Backtest: its own recorded entry to exit. ``samples`` counts how many
  records carried a duration; the statistics are over those records only.
* ``completeness_ratio`` (environment-level, from normalizer exclusions):
  ``eligible / (eligible + incomplete + ambiguous)`` where ``incomplete`` and
  ``ambiguous`` are the exclusion categories mapped below. Still-open
  positions, unsettled legacy rows, duplicates and attribution-only exclusions
  are disclosed but kept out of this denominator because they are not yet (or
  not) outcome evidence.
* ``outcome_source_ratio`` = closed records whose fields came from a finalized
  ``TradeOutcome`` / all closed records (``None`` when there are no records).

Health classification (documented thresholds)
---------------------------------------------
Constants are defined below with their justification:

* ``MIN_CLOSED_TRADES = 30`` — the approved Phase 2 "Developing evidence"
  floor (fewer than 30 closed trades is "No data", "Insufficient data" or
  "Limited sample" and is not classified).
* ``MIN_COMPLETENESS = 0.8`` — at least 4 of every 5 settled candidates in the
  source must be countable; below this, excluded incomplete/ambiguous attempts
  could materially change the result.
* ``RECENT_WINDOW_TRADES = 20`` — the recent window is the last 20 closed
  trades in the same deterministic order the metrics engine uses.
* ``EXTENDED_LOSS_STREAK = 5`` — an attention flag, not a verdict: five
  consecutive losses is a ~3% run under a coin-flip win rate.
* full giveback flag: ``max_drawdown_r >= gross_profit_r`` (the curve fell by
  at least everything it ever made).
* recent negative expectancy flag: the last 20 closed trades have
  expectancy < 0.

Status, in order:

1. ``backtest`` environment -> ``simulation_not_assessed``.
2. Gate not met -> ``insufficient_evidence`` (no healthy/unhealthy label).
3. ``expectancy_r < 0`` -> ``unhealthy``.
4. ``expectancy_r == 0`` or any risk flag -> ``caution``.
5. Otherwise -> ``healthy`` (positive expectancy, no risk flags).

Every assessment carries the numbers behind it and plain-language sentences
explaining the classification.

Breakdown strength labels
-------------------------
Sessions and assets are labelled ``stronger`` (n >= 10 closed trades and
positive expectancy), ``weaker`` (n >= 10 and negative expectancy),
``neutral`` (n >= 10, zero expectancy or no decisive edge), or
``insufficient_evidence`` / ``no_data``. Ten trades is the Phase 2 "Limited
sample" floor; nothing is labelled stronger/weaker below it.

Performance history
-------------------
Daily / weekly / monthly buckets and a rolling 20-trade series are built over
**realized closed verified trades only**, in the metrics engine's
deterministic realization order, bucketed on the New York calendar. Backtest
and forward histories are separate by environment. Pending/incomplete
outcomes are never included or estimated; records without a realization time
are counted as ``undated_records`` and left out of the buckets.
"""
from __future__ import annotations

import math
import statistics
from collections import Counter
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime

from trading import intelligence as intel
from trading import sessions as sess
from trading import time_utils as tu
from trading.aggregation import MoneyMetrics, money_metrics
from trading.performance import (ClosedTrade, PerformanceMetrics,
                                 classify_sample, compute_metrics)

__all__ = [
    "SOURCE_LABELS", "ENVIRONMENTS", "MODELS",
    "MIN_CLOSED_TRADES", "MIN_COMPLETENESS", "RECENT_WINDOW_TRADES",
    "EXTENDED_LOSS_STREAK", "STRENGTH_MIN_TRADES",
    "HEALTH_INSUFFICIENT", "HEALTH_HEALTHY", "HEALTH_CAUTION",
    "HEALTH_UNHEALTHY", "HEALTH_SIMULATION",
    "build_monitor_report", "report_to_dict", "MONITOR_METHODOLOGY",
]

#: Human-readable source identification, identical to the performance API.
SOURCE_LABELS = {
    intel.ENV_PAPER: "Paper trading — simulated fills",
    intel.ENV_BROKER: "Broker — broker-observed closed positions",
    intel.ENV_BACKTEST: "Backtest — historical strategy simulation",
}
ENVIRONMENTS = (intel.ENV_PAPER, intel.ENV_BROKER, intel.ENV_BACKTEST)
MODELS = intel.KNOWN_MODELS

#: Documented monitoring thresholds (see module docstring for justification).
MIN_CLOSED_TRADES = 30       # Phase 2 "Developing evidence" floor
MIN_COMPLETENESS = 0.8       # at least 4 of 5 settled candidates countable
RECENT_WINDOW_TRADES = 20    # recent window = last 20 closed trades
EXTENDED_LOSS_STREAK = 5     # attention flag (five consecutive losses)
STRENGTH_MIN_TRADES = 10     # Phase 2 "Limited sample" floor for breakdowns
ROLLING_WINDOW_TRADES = 20   # rolling history window

HEALTH_INSUFFICIENT = "insufficient_evidence"
HEALTH_HEALTHY = "healthy"
HEALTH_CAUTION = "caution"
HEALTH_UNHEALTHY = "unhealthy"
HEALTH_SIMULATION = "simulation_not_assessed"

STRENGTH_STRONGER = "stronger"
STRENGTH_WEAKER = "weaker"
STRENGTH_NEUTRAL = "neutral"
STRENGTH_INSUFFICIENT = "insufficient_evidence"
STRENGTH_NO_DATA = "no_data"

#: Documented methodology echoed in the API payload so the UI/report can show
#: the thresholds without duplicating them in JavaScript.
MONITOR_METHODOLOGY = {
    "min_closed_trades": MIN_CLOSED_TRADES,
    "min_closed_trades_basis": "Phase 2 'Developing evidence' sample floor",
    "min_completeness": MIN_COMPLETENESS,
    "min_completeness_basis": (
        "at least 4 of every 5 settled candidates in the source must be "
        "countable; incomplete/ambiguous exclusions are the denominator"),
    "recent_window_trades": RECENT_WINDOW_TRADES,
    "extended_loss_streak": EXTENDED_LOSS_STREAK,
    "extended_loss_streak_basis": (
        "attention flag: five consecutive losses is about a 3% run at a "
        "coin-flip win rate; not a verdict"),
    "full_giveback_basis": "max_drawdown_r >= gross_profit_r",
    "recent_negative_flag_basis": "last 20 closed trades expectancy_r < 0",
    "strength_min_trades": STRENGTH_MIN_TRADES,
    "strength_min_trades_basis": "Phase 2 'Limited sample' floor",
    "rolling_window_trades": ROLLING_WINDOW_TRADES,
    "statuses": {
        HEALTH_INSUFFICIENT: "gate not met; no healthy/unhealthy label assigned",
        HEALTH_HEALTHY: "positive expectancy and no risk flags",
        HEALTH_CAUTION: "positive expectancy with risk flags, or zero expectancy",
        HEALTH_UNHEALTHY: "negative expectancy",
        HEALTH_SIMULATION: "backtest simulation; never used for live health",
    },
    "health_applies_to": [intel.ENV_PAPER, intel.ENV_BROKER],
    "environments_never_merged": True,
    "history_includes": "realized closed verified trades only",
}

# --------------------------------------------------------------------------- #
# Exclusion-reason categories (for completeness and disclosure)
# --------------------------------------------------------------------------- #
_REASON_CATEGORY = {
    # still running / not yet an outcome
    "paper_still_open": "still_open",
    "position_not_closed": "still_open",
    "backtest_still_open": "still_open",
    # legacy rows that were never settled
    "paper_not_settled": "not_settled",
    # incomplete evidence
    "paper_outcome_incomplete": "incomplete",
    "backtest_outcome_incomplete": "incomplete",
    "opening_deals_missing": "incomplete",
    "partial_close_evidence_incomplete": "incomplete",
    "invalid_risk_geometry": "incomplete",
    # ambiguous / contradictory / unlinked evidence
    "position_has_issues": "ambiguous",
    "position_not_linked": "ambiguous",
    "position_multiple_links": "ambiguous",
    "linked_trade_missing": "ambiguous",
    "linked_signal_missing": "ambiguous",
    "netting_deal_evidence": "ambiguous",
    "deal_evidence_inconsistent": "ambiguous",
    "backtest_outcome_inconsistent": "ambiguous",
    # duplicates suppressed by the normalizer's duplicate protection
    "duplicate_broker_record": "duplicate",
    "duplicate_paper_record": "duplicate",
    # attribution-only exclusions
    "paper_missing_signal": "attribution",
    "backtest_legacy_model_unattributed": "attribution",
}

_MIN_DT = datetime.min


def _round(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 4)


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _ordered(records) -> list[ClosedTrade]:
    """Metrics-engine order: realization time, entry time, R, input index."""
    return [t for _, t in sorted(enumerate(records), key=lambda pair: (
        pair[1].sort_time, pair[1].entry_time or _MIN_DT, pair[1].pnl_r,
        pair[0]))]


# --------------------------------------------------------------------------- #
# Dataclasses
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class CoveragePeriod:
    first_entry_utc: datetime | None
    last_entry_utc: datetime | None
    first_exit_utc: datetime | None
    last_exit_utc: datetime | None


@dataclass(frozen=True)
class DurationStats:
    samples: int
    mean_minutes: float | None
    median_minutes: float | None
    min_minutes: float | None
    max_minutes: float | None


@dataclass(frozen=True)
class ExclusionCategories:
    still_open: int
    not_settled: int
    incomplete: int
    ambiguous: int
    duplicate: int
    attribution: int
    other: int
    total_excluded: int
    by_reason: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class OutcomeInventory:
    """Finalized/held ``TradeOutcome`` rows behind the normalizer's view.

    This is an inventory of stored outcome rows, not a second eligibility
    computation: whether a row may be counted as a result is still decided by
    the Phase 2 normalizers.
    """

    total_rows: int
    closed_rows: int
    open_rows: int
    other_rows: int
    closed_path_complete: int
    closed_path_incomplete: int
    closed_path_other: int
    open_ambiguous_claims: int
    open_unverified_offset: int
    open_other: int
    missing_model_attribution: int
    path_reason_counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class HistoryBucket:
    period: str
    n_trades: int
    wins: int
    losses: int
    breakevens: int
    win_rate: float | None
    total_r: float | None
    expectancy_r: float | None


@dataclass(frozen=True)
class RollingPoint:
    index: int
    at_utc: datetime | None
    window: int
    n_trades: int
    wins: int
    losses: int
    breakevens: int
    win_rate: float | None
    total_r: float | None
    expectancy_r: float | None
    max_drawdown_r: float | None


@dataclass(frozen=True)
class PerformanceHistory:
    daily: tuple[HistoryBucket, ...]
    weekly: tuple[HistoryBucket, ...]
    monthly: tuple[HistoryBucket, ...]
    rolling_window: int
    rolling: tuple[RollingPoint, ...]
    undated_records: int
    includes_incomplete: bool
    note: str


@dataclass(frozen=True)
class HealthAssessment:
    environment: str
    model: str
    status: str
    flags: tuple[str, ...]
    explanation: tuple[str, ...]
    evidence: dict


@dataclass(frozen=True)
class ModelPerformance:
    environment: str
    source_label: str
    model: str
    metrics: PerformanceMetrics
    loss_rate: float | None
    duration: DurationStats
    money: MoneyMetrics | None
    record_sources: tuple[tuple[str, int], ...]
    outcome_source_ratio: float | None
    outcome_inventory: OutcomeInventory
    missing_asset_attribution: int
    missing_session_attribution: int
    coverage: CoveragePeriod
    history: PerformanceHistory
    health: HealthAssessment


@dataclass(frozen=True)
class EnvironmentDataQuality:
    environment: str
    source_label: str
    considered: int
    eligible_closed: int
    excluded_total: int
    exclusion_categories: ExclusionCategories
    completeness_ratio: float | None
    completeness_denominator: int
    outcome_inventory: OutcomeInventory
    missing_model_attribution: int
    legacy_backtest_records: int
    missing_asset_attribution: int
    missing_session_attribution: int
    date_filtered_out: int
    coverage: CoveragePeriod
    sample_sufficient_for_performance_assessment: bool
    sufficiency_reason: str
    notes: tuple[str, ...]


@dataclass(frozen=True)
class BreakdownRow:
    environment: str
    source_label: str
    model: str
    key: str
    label: str
    metrics: PerformanceMetrics
    loss_rate: float | None
    strength: str


@dataclass(frozen=True)
class LossConcentration:
    environment: str
    model: str
    top_loss_asset: str | None
    top_loss_share: float | None
    total_gross_loss_r: float | None
    assets_with_losses: tuple[str, ...]
    insufficiently_sampled_assets: tuple[str, ...]
    note: str


@dataclass(frozen=True)
class ComparisonRow:
    model: str
    metrics: PerformanceMetrics
    loss_rate: float | None
    completeness_ratio: float | None
    outcome_source_ratio: float | None
    evidence_sufficient: bool
    evidence_note: str


@dataclass(frozen=True)
class ModelComparison:
    environment: str
    source_label: str
    rows: tuple[ComparisonRow, ...]
    ranking_basis: str
    ranking_available: bool
    ranked_models: tuple[str, ...]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class Model2Excursions:
    samples: int
    mean_mfe_r: float | None
    mean_mae_r: float | None
    share_mfe_ge_1r: float | None
    note: str


@dataclass(frozen=True)
class Model2EnvironmentDiagnostics:
    environment: str
    source_label: str
    n_trades: int
    sample_label: str
    completeness_ratio: float | None
    outcome_source_ratio: float | None
    evidence_sufficient: bool
    expectancy_r: float | None
    profit_factor: float | None
    max_drawdown_r: float | None
    win_rate: float | None
    loss_rate: float | None
    longest_loss_streak: int
    current_loss_streak: int
    duration: DurationStats
    sessions: tuple[BreakdownRow, ...]
    assets: tuple[BreakdownRow, ...]
    loss_concentration: LossConcentration | None
    outcome_inventory: OutcomeInventory
    record_sources: tuple[tuple[str, int], ...]
    money: MoneyMetrics | None
    excursions: Model2Excursions
    statements: tuple[str, ...]


@dataclass(frozen=True)
class Model2Diagnostics:
    model: str
    holds: tuple[str, ...]
    unresolved_entry_rules: tuple[str, ...]
    holds_note: str
    environments: tuple[Model2EnvironmentDiagnostics, ...]
    causal_note: str


@dataclass(frozen=True)
class MonitorReport:
    generated_at_utc: datetime
    date_from: datetime | None
    date_to: datetime | None
    environments: tuple[str, ...]
    models: tuple[str, ...]
    model_performance: tuple[ModelPerformance, ...]
    session_performance: tuple[BreakdownRow, ...]
    asset_performance: tuple[BreakdownRow, ...]
    loss_concentration: tuple[LossConcentration, ...]
    comparisons: tuple[ModelComparison, ...]
    model2_diagnostics: Model2Diagnostics
    data_quality: tuple[EnvironmentDataQuality, ...]
    methodology: dict


# --------------------------------------------------------------------------- #
# Small builders
# --------------------------------------------------------------------------- #
def _exclusion_categories(exclusions) -> ExclusionCategories:
    counts = Counter()
    by_reason: list[tuple[str, int]] = []
    total = 0
    for item in exclusions:
        if not item.count:
            continue
        by_reason.append((item.reason, int(item.count)))
        counts[_REASON_CATEGORY.get(item.reason, "other")] += int(item.count)
        total += int(item.count)
    by_reason.sort()
    return ExclusionCategories(
        still_open=counts["still_open"], not_settled=counts["not_settled"],
        incomplete=counts["incomplete"], ambiguous=counts["ambiguous"],
        duplicate=counts["duplicate"], attribution=counts["attribution"],
        other=counts["other"], total_excluded=total,
        by_reason=tuple(by_reason))


def _completeness(normalized) -> tuple[float | None, int]:
    eligible = len(normalized.records)
    categories = _exclusion_categories(normalized.exclusions)
    denominator = eligible + categories.incomplete + categories.ambiguous
    if denominator == 0:
        return None, 0
    return round(eligible / denominator, 4), denominator


def _inventory(rows) -> OutcomeInventory:
    rows = list(rows)
    closed = [r for r in rows if r.state == "CLOSED"]
    opened = [r for r in rows if r.state == "OPEN"]
    others = len(rows) - len(closed) - len(opened)
    complete = sum(1 for r in closed if r.path_status == "COMPLETE")
    incomplete = sum(1 for r in closed if r.path_status == "INCOMPLETE")
    other_path = len(closed) - complete - incomplete
    ambiguous = sum(1 for r in opened
                    if r.path_reason == "ambiguous_broker_claims")
    unverified = sum(1 for r in opened
                     if r.path_reason == "unverified_broker_offset")
    reasons = Counter((r.path_reason or "") for r in rows if r.path_reason)
    return OutcomeInventory(
        total_rows=len(rows), closed_rows=len(closed), open_rows=len(opened),
        other_rows=others, closed_path_complete=complete,
        closed_path_incomplete=incomplete, closed_path_other=other_path,
        open_ambiguous_claims=ambiguous, open_unverified_offset=unverified,
        open_other=len(opened) - ambiguous - unverified,
        missing_model_attribution=sum(1 for r in rows if not (r.model or "")),
        path_reason_counts=tuple(sorted(reasons.items())))


def _coverage(records) -> CoveragePeriod:
    entries = [r.entry_time for r in records if r.entry_time is not None]
    exits = [r.exit_time for r in records if r.exit_time is not None]
    return CoveragePeriod(
        first_entry_utc=min(entries) if entries else None,
        last_entry_utc=max(entries) if entries else None,
        first_exit_utc=min(exits) if exits else None,
        last_exit_utc=max(exits) if exits else None)


def _duration_stats(records) -> DurationStats:
    values = sorted(r.duration_minutes for r in records
                    if r.duration_minutes is not None)
    if not values:
        return DurationStats(0, None, None, None, None)
    return DurationStats(
        samples=len(values),
        mean_minutes=_round(sum(values) / len(values)),
        median_minutes=_round(statistics.median(values)),
        min_minutes=_round(values[0]), max_minutes=_round(values[-1]))


def _loss_rate(metrics: PerformanceMetrics) -> float | None:
    if metrics.n_trades == 0:
        return None
    return _round(metrics.losses / metrics.n_trades)


def _record_sources(records) -> tuple[tuple[str, int], ...]:
    counts = Counter((r.record_source or "legacy") for r in records)
    return tuple(sorted(counts.items()))


def _outcome_source_ratio(records) -> float | None:
    if not records:
        return None
    from_outcome = sum(1 for r in records if r.record_source == "outcome")
    return _round(from_outcome / len(records))


def _strength(metrics: PerformanceMetrics) -> str:
    if metrics.n_trades == 0:
        return STRENGTH_NO_DATA
    if metrics.n_trades < STRENGTH_MIN_TRADES:
        return STRENGTH_INSUFFICIENT
    expectancy = metrics.expectancy_r
    if expectancy is None:
        return STRENGTH_INSUFFICIENT
    if expectancy > 0:
        return STRENGTH_STRONGER
    if expectancy < 0:
        return STRENGTH_WEAKER
    return STRENGTH_NEUTRAL


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _r(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.4f}".rstrip("0").rstrip(".") + " R" if value != 0 \
        else "0 R"


# --------------------------------------------------------------------------- #
# Health assessment
# --------------------------------------------------------------------------- #
def _evidence_gate(n_trades: int, completeness: float | None) -> tuple[bool, tuple[str, ...]]:
    failures: list[str] = []
    if n_trades < MIN_CLOSED_TRADES:
        failures.append(
            f"{n_trades} closed verified trade(s) — below the "
            f"{MIN_CLOSED_TRADES}-trade minimum for a health assessment "
            f"(sample tier: {classify_sample(n_trades)}).")
    if completeness is None:
        failures.append(
            "Source outcome completeness is unavailable (no settled attempts "
            "in scope).")
    elif completeness < MIN_COMPLETENESS:
        failures.append(
            f"Source outcome completeness is {_pct(completeness)} "
            f"(environment-wide) — below the {MIN_COMPLETENESS * 100:.0f}% "
            "minimum, so excluded incomplete or ambiguous attempts could "
            "materially change the result.")
    return (not failures), tuple(failures)


def _assess_health(environment: str, model: str, metrics: PerformanceMetrics,
                   recent: PerformanceMetrics, completeness: float | None,
                   source_label: str) -> HealthAssessment:
    passed, failures = _evidence_gate(metrics.n_trades, completeness)
    evidence = {
        "n_trades": metrics.n_trades,
        "sample_label": metrics.sample_label,
        "min_closed_trades": MIN_CLOSED_TRADES,
        "environment_completeness_ratio": completeness,
        "min_completeness": MIN_COMPLETENESS,
        "recent_window_trades": RECENT_WINDOW_TRADES,
        "recent_n_trades": recent.n_trades,
        "recent_expectancy_r": recent.expectancy_r,
        "recent_total_r": recent.total_r,
        "expectancy_r": metrics.expectancy_r,
        "profit_factor": metrics.profit_factor,
        "max_drawdown_r": metrics.max_drawdown_r,
        "gross_profit_r": metrics.gross_profit_r,
        "longest_loss_streak": metrics.longest_loss_streak,
        "total_r": metrics.total_r,
    }
    if environment == intel.ENV_BACKTEST:
        lines = [
            f"Backtest simulation ({source_label}) — historical simulation "
            "results are not used for live health classification; paper or "
            "broker evidence is required for a live assessment.",
            f"Evidence gate: {metrics.n_trades} closed simulated trade(s), "
            f"sample tier {metrics.sample_label}; environment completeness "
            f"{_pct(completeness)}.",
        ]
        return HealthAssessment(environment, model, HEALTH_SIMULATION, (),
                                tuple(lines), evidence)
    if not passed:
        lines = list(failures)
        lines.append(
            "Performance cannot yet be assessed; no healthy or unhealthy "
            "label is assigned.")
        return HealthAssessment(environment, model, HEALTH_INSUFFICIENT, (),
                                tuple(lines), evidence)

    flags: list[str] = []
    if (metrics.max_drawdown_r is not None
            and metrics.gross_profit_r is not None
            and metrics.max_drawdown_r > 0
            and metrics.max_drawdown_r >= metrics.gross_profit_r):
        flags.append("drawdown_full_giveback")
    if metrics.longest_loss_streak >= EXTENDED_LOSS_STREAK:
        flags.append("extended_loss_streak")
    if (recent.n_trades >= STRENGTH_MIN_TRADES
            and recent.expectancy_r is not None
            and recent.expectancy_r < 0):
        flags.append("recent_negative_expectancy")

    expectancy = metrics.expectancy_r
    if expectancy is None:
        status = HEALTH_INSUFFICIENT
    elif expectancy < 0:
        status = HEALTH_UNHEALTHY
    elif expectancy == 0 or flags:
        status = HEALTH_CAUTION
    else:
        status = HEALTH_HEALTHY

    lines = [
        f"Evidence gate met: {metrics.n_trades} closed verified trade(s) "
        f"({metrics.sample_label}); environment-wide outcome completeness "
        f"{_pct(completeness)} (minimum {MIN_COMPLETENESS * 100:.0f}%).",
        f"Expectancy {_r(expectancy)} per closed trade; net {_r(metrics.total_r)} "
        f"over {metrics.n_trades} trades (gross profit {_r(metrics.gross_profit_r)}, "
        f"gross loss {_r(metrics.gross_loss_r)}); profit factor "
        f"{metrics.profit_factor if metrics.profit_factor is not None else 'n/a'}; "
        f"win rate {_pct(metrics.win_rate)}; loss rate {_pct(_loss_rate(metrics))}.",
        f"Max drawdown {metrics.max_drawdown_r} R against gross profit "
        f"{metrics.gross_profit_r} R; longest losing streak "
        f"{metrics.longest_loss_streak} (attention threshold "
        f"{EXTENDED_LOSS_STREAK}).",
        f"Recent window (last {recent.n_trades} closed trades): expectancy "
        f"{_r(recent.expectancy_r)}, net {_r(recent.total_r)}.",
    ]
    if flags:
        lines.append("Risk flags: " + ", ".join(flags) + ".")
    if status == HEALTH_HEALTHY:
        lines.append(
            "Status healthy: positive expectancy overall and in the recent "
            "window, with no risk flags raised.")
    elif status == HEALTH_UNHEALTHY:
        lines.append(
            "Status unhealthy: negative expectancy overall — the closed "
            "evidence shows no positive edge.")
    elif expectancy == 0:
        lines.append(
            "Status caution: expectancy is zero — no positive or negative "
            "edge is established.")
    else:
        lines.append(
            "Status caution: positive expectancy overall, but one or more "
            "risk flags are raised (see above).")
    return HealthAssessment(environment, model, status, tuple(flags),
                            tuple(lines), evidence)


# --------------------------------------------------------------------------- #
# History
# --------------------------------------------------------------------------- #
def _realization_time(record: ClosedTrade) -> datetime | None:
    return record.exit_time or record.entry_time


def _bucket(period: str, records) -> HistoryBucket:
    metrics = compute_metrics(records)
    return HistoryBucket(
        period=period, n_trades=metrics.n_trades, wins=metrics.wins,
        losses=metrics.losses, breakevens=metrics.breakevens,
        win_rate=metrics.win_rate, total_r=metrics.total_r,
        expectancy_r=metrics.expectancy_r)


def _history(records) -> PerformanceHistory:
    ordered = _ordered(records)
    daily: dict[str, list[ClosedTrade]] = {}
    weekly: dict[str, list[ClosedTrade]] = {}
    monthly: dict[str, list[ClosedTrade]] = {}
    undated = 0
    for record in ordered:
        when = _realization_time(record)
        if when is None:
            undated += 1
            continue
        ny = tu.utc_to_ny(when)
        daily.setdefault(ny.date().isoformat(), []).append(record)
        iso = ny.date().isocalendar()
        weekly.setdefault(f"{iso[0]}-W{iso[1]:02d}", []).append(record)
        monthly.setdefault(ny.strftime("%Y-%m"), []).append(record)

    rolling: list[RollingPoint] = []
    window = ROLLING_WINDOW_TRADES
    for end in range(window, len(ordered) + 1):
        chunk = ordered[end - window:end]
        window_metrics = compute_metrics(chunk)
        rolling.append(RollingPoint(
            index=end, at_utc=_realization_time(ordered[end - 1]),
            window=window, n_trades=window_metrics.n_trades,
            wins=window_metrics.wins, losses=window_metrics.losses,
            breakevens=window_metrics.breakevens,
            win_rate=window_metrics.win_rate,
            total_r=window_metrics.total_r,
            expectancy_r=window_metrics.expectancy_r,
            max_drawdown_r=window_metrics.max_drawdown_r))
    return PerformanceHistory(
        daily=tuple(_bucket(k, v) for k, v in sorted(daily.items())),
        weekly=tuple(_bucket(k, v) for k, v in sorted(weekly.items())),
        monthly=tuple(_bucket(k, v) for k, v in sorted(monthly.items())),
        rolling_window=window, rolling=tuple(rolling),
        undated_records=undated, includes_incomplete=False,
        note=("Realized closed verified trades only, ordered by realization "
              "time on the New York calendar. Pending, incomplete and "
              "ambiguous outcomes are excluded and never estimated."))


# --------------------------------------------------------------------------- #
# Breakdowns (sessions / assets)
# --------------------------------------------------------------------------- #
_SESSION_LABELS = {w.key: w.label for w in sess.CORE_SESSIONS}
_SESSION_ORDER = [w.key for w in sess.CORE_SESSIONS]


def _session_label(key: str) -> str:
    if key in _SESSION_LABELS:
        return _SESSION_LABELS[key]
    if key == "outside":
        return "Outside sessions"
    return key


def _breakdown_row(environment: str, model: str, key: str, label: str,
                   records) -> BreakdownRow:
    metrics = compute_metrics(records)
    return BreakdownRow(
        environment=environment, source_label=SOURCE_LABELS.get(environment, environment),
        model=model, key=key, label=label, metrics=metrics,
        loss_rate=_loss_rate(metrics), strength=_strength(metrics))


def _session_rows(environment: str, model: str, records) -> tuple[BreakdownRow, ...]:
    buckets: dict[str, list[ClosedTrade]] = {}
    for record in records:
        key = record.session_key or ""
        if key:
            buckets.setdefault(key, []).append(record)
    keys = [key for key in _SESSION_ORDER]
    for key in sorted(buckets):
        if key not in keys:
            keys.append(key)
    rows = [_breakdown_row(environment, model, key, _session_label(key),
                           buckets.get(key, [])) for key in keys]
    return tuple(rows)


def _asset_rows(environment: str, model: str, records) -> tuple[BreakdownRow, ...]:
    buckets: dict[str, list[ClosedTrade]] = {}
    for record in records:
        key = record.asset or ""
        if key:
            buckets.setdefault(key, []).append(record)
    return tuple(
        _breakdown_row(environment, model, asset, asset, buckets[asset])
        for asset in sorted(buckets))


def _loss_concentration(environment: str, model: str,
                        asset_rows: tuple[BreakdownRow, ...]) -> LossConcentration:
    losses = [(row.metrics.gross_loss_r or 0.0, row.key) for row in asset_rows
              if (row.metrics.gross_loss_r or 0.0) < 0]
    losses.sort(key=lambda item: (item[0], item[1]))
    total_gross_loss = _round(sum(value for value, _ in losses)) if losses else 0.0
    insufficient = tuple(sorted(
        row.key for row in asset_rows
        if 0 < row.metrics.n_trades < STRENGTH_MIN_TRADES))
    if losses and total_gross_loss is not None and total_gross_loss < 0:
        top_value, top_asset = losses[0]
        share = _round(abs(top_value) / abs(total_gross_loss))
        note = (f"{top_asset} accounts for {share * 100:.1f}% of gross loss R "
                f"across {len(losses)} losing asset(s).")
        return LossConcentration(
            environment=environment, model=model, top_loss_asset=top_asset,
            top_loss_share=share, total_gross_loss_r=total_gross_loss,
            assets_with_losses=tuple(asset for _, asset in losses),
            insufficiently_sampled_assets=insufficient, note=note)
    return LossConcentration(
        environment=environment, model=model, top_loss_asset=None,
        top_loss_share=None,
        total_gross_loss_r=0.0 if asset_rows else None,
        assets_with_losses=(), insufficiently_sampled_assets=insufficient,
        note=("No losing closed trade is recorded for this model/source."
              if asset_rows else "No asset-attributed closed trades."))


# --------------------------------------------------------------------------- #
# Comparison
# --------------------------------------------------------------------------- #
def _comparison(environment: str, models, env_rows: dict[str, ModelPerformance],
                completeness: float | None) -> ModelComparison:
    rows: list[ComparisonRow] = []
    for model in models:
        perf = env_rows.get(model)
        if perf is None:
            metrics = compute_metrics(())
            rows.append(ComparisonRow(
                model=model, metrics=metrics, loss_rate=None,
                completeness_ratio=completeness, outcome_source_ratio=None,
                evidence_sufficient=False,
                evidence_note="No closed verified trades in scope."))
            continue
        sufficient, failures = _evidence_gate(perf.metrics.n_trades, completeness)
        rows.append(ComparisonRow(
            model=model, metrics=perf.metrics, loss_rate=perf.loss_rate,
            completeness_ratio=completeness,
            outcome_source_ratio=perf.outcome_source_ratio,
            evidence_sufficient=sufficient,
            evidence_note=("Meets the evidence gate." if sufficient
                           else " ".join(failures))))

    eligible = [row for row in rows if row.evidence_sufficient
                and row.metrics.n_trades > 0]
    notes: list[str] = [
        "Comparisons are within one source only; paper, broker and backtest "
        "results are never merged or ranked against each other.",
        "All rows use the same date range, closed-verified outcome definition, "
        "R-based cost treatment and Phase 2 inclusion rules; broker money is "
        "reported separately with its coverage.",
    ]
    for row in rows:
        if not row.evidence_sufficient:
            notes.append(f"{row.model} is not ranked: {row.evidence_note}")
    if len(eligible) >= 2:
        ranked = sorted(eligible, key=lambda row: (
            -(row.metrics.expectancy_r or 0.0),
            -(row.metrics.total_r or 0.0), row.model))
        ranked_models = tuple(row.model for row in ranked)
        ranking_available = True
        notes.append(
            f"Ranked by expectancy R among the {len(eligible)} of "
            f"{len(rows)} model(s) meeting the evidence gate. Models with "
            "different sample sizes or sample tiers are not established as "
            "meaningfully different by this ranking alone.")
    else:
        ranked_models = ()
        ranking_available = False
        if len(eligible) == 1:
            notes.append(
                f"Only {eligible[0].model} meets the evidence gate; no model "
                "ranking is reported.")
        else:
            notes.append(
                "No model meets the evidence gate; no ranking is reported.")
    if environment == intel.ENV_BACKTEST:
        notes.append(
            "These are historical backtest simulations, not live or paper "
            "trading results.")
    return ModelComparison(
        environment=environment, source_label=SOURCE_LABELS.get(environment, environment),
        rows=tuple(rows),
        ranking_basis="expectancy_r over closed verified trades (same date range and inclusion rules)",
        ranking_available=ranking_available, ranked_models=ranked_models,
        notes=tuple(notes))


# --------------------------------------------------------------------------- #
# Model 2 diagnostics
# --------------------------------------------------------------------------- #
def _current_loss_streak(records) -> int:
    streak = 0
    for record in reversed(_ordered(records)):
        if record.pnl_r < 0:
            streak += 1
        else:
            break
    return streak


def _excursions(outcome_rows) -> Model2Excursions:
    usable = [r for r in outcome_rows
              if r.state == "CLOSED" and r.path_status == "COMPLETE"
              and _finite(r.mfe_r) and _finite(r.mae_r)]
    note = ("MFE/MAE over COMPLETE closed paths only (every eligible closed "
            "M1 bar observed). INCOMPLETE paths are lower bounds and are not "
            "summarised here.")
    if not usable:
        return Model2Excursions(0, None, None, None, note)
    mfe = [float(r.mfe_r) for r in usable]
    mae = [float(r.mae_r) for r in usable]
    return Model2Excursions(
        samples=len(usable), mean_mfe_r=_round(sum(mfe) / len(mfe)),
        mean_mae_r=_round(sum(mae) / len(mae)),
        share_mfe_ge_1r=_round(sum(1 for v in mfe if v >= 1.0) / len(mfe)),
        note=note)


def _holds() -> tuple[tuple[str, ...], tuple[str, ...]]:
    from trading import model2_policy
    return (tuple(model2_policy.execution_blockers()),
            tuple(model2_policy.UNRESOLVED_ENTRY_RULES))


def _model2_env(environment: str, perf: ModelPerformance | None,
                sessions: tuple[BreakdownRow, ...],
                assets: tuple[BreakdownRow, ...],
                concentration: LossConcentration,
                inventory: OutcomeInventory,
                excursion_rows, records) -> Model2EnvironmentDiagnostics:
    metrics = perf.metrics if perf is not None else compute_metrics(())
    completeness = (perf.health.evidence.get("environment_completeness_ratio")
                    if perf is not None else None)
    sufficient = bool(perf is not None
                      and perf.health.status != HEALTH_INSUFFICIENT
                      and environment != intel.ENV_BACKTEST)
    # For backtest, "sufficient" means the evidence gate only (used for the
    # simulation diagnostics statement, never for a live label).
    if environment == intel.ENV_BACKTEST and perf is not None:
        sufficient, _ = _evidence_gate(metrics.n_trades, completeness)
    return Model2EnvironmentDiagnostics(
        environment=environment,
        source_label=SOURCE_LABELS.get(environment, environment),
        n_trades=metrics.n_trades, sample_label=metrics.sample_label,
        completeness_ratio=completeness,
        outcome_source_ratio=perf.outcome_source_ratio if perf else None,
        evidence_sufficient=sufficient, expectancy_r=metrics.expectancy_r,
        profit_factor=metrics.profit_factor,
        max_drawdown_r=metrics.max_drawdown_r, win_rate=metrics.win_rate,
        loss_rate=_loss_rate(metrics),
        longest_loss_streak=metrics.longest_loss_streak,
        current_loss_streak=_current_loss_streak(records),
        duration=perf.duration if perf else DurationStats(0, None, None, None, None),
        sessions=sessions, assets=assets, loss_concentration=concentration,
        outcome_inventory=inventory,
        record_sources=perf.record_sources if perf else (),
        money=perf.money if perf else None,
        excursions=_excursions(excursion_rows),
        statements=())


def _model2_statements(diag: Model2EnvironmentDiagnostics) -> tuple[str, ...]:
    lines: list[str] = []
    if not diag.evidence_sufficient:
        lines.append(
            f"Insufficient verified evidence to assess Model 2 {diag.environment} "
            f"performance: {diag.n_trades} closed trade(s) "
            f"({diag.sample_label}), environment completeness "
            f"{_pct(diag.completeness_ratio)}. No conclusion about Model 2 "
            "underperformance is drawn from this source.")
    else:
        lines.append(
            f"{diag.n_trades} closed verified trade(s): expectancy "
            f"{_r(diag.expectancy_r)}, win rate {_pct(diag.win_rate)}, loss rate "
            f"{_pct(diag.loss_rate)}, profit factor "
            f"{diag.profit_factor if diag.profit_factor is not None else 'n/a'}, "
            f"max drawdown {diag.max_drawdown_r} R, longest losing streak "
            f"{diag.longest_loss_streak}, current losing streak "
            f"{diag.current_loss_streak}.")
    if diag.n_trades == 0:
        # Nothing to break down: say so without claiming per-session evidence.
        return (lines[0], "No closed verified trades in this source: session, "
                "asset, duration and execution-quality breakdowns are "
                "unavailable.", "Loss concentration: not applicable (no closed "
                "verified trades).", "Outcome completeness: outcome inventory "
                "and completeness are reported on the Data quality table.")
    stronger = [row.label for row in diag.sessions
                if row.strength == STRENGTH_STRONGER]
    weaker = [row.label for row in diag.sessions if row.strength == STRENGTH_WEAKER]
    insufficient_sessions = [row.label for row in diag.sessions
                             if row.metrics.n_trades > 0
                             and row.strength == STRENGTH_INSUFFICIENT]
    if stronger or weaker:
        parts = []
        if stronger:
            parts.append("stronger: " + ", ".join(stronger))
        if weaker:
            parts.append("weaker: " + ", ".join(weaker))
        lines.append("Sessions with 10+ closed trades — " + "; ".join(parts) + ".")
    else:
        lines.append(
            "No session has 10+ closed trades, so no stronger or weaker "
            "session is identified.")
    if insufficient_sessions:
        lines.append(
            "Sessions with trades but too few to classify: "
            + ", ".join(insufficient_sessions) + ".")
    stronger_assets = [row.label for row in diag.assets
                       if row.strength == STRENGTH_STRONGER]
    weaker_assets = [row.label for row in diag.assets
                     if row.strength == STRENGTH_WEAKER]
    if stronger_assets or weaker_assets:
        parts = []
        if stronger_assets:
            parts.append("stronger: " + ", ".join(stronger_assets))
        if weaker_assets:
            parts.append("weaker: " + ", ".join(weaker_assets))
        lines.append("Assets with 10+ closed trades — " + "; ".join(parts) + ".")
    elif diag.assets:
        lines.append(
            "No asset has 10+ closed trades, so no stronger or weaker asset "
            "is identified.")
    if diag.assets:
        lines.append("Loss concentration: " + diag.loss_concentration.note)
    if diag.duration.samples:
        lines.append(
            f"Trade duration: mean {diag.duration.mean_minutes} min, median "
            f"{diag.duration.median_minutes} min over {diag.duration.samples} "
            "trade(s) with reliable timestamps.")
    else:
        lines.append(
            "Trade duration unavailable: no record has two reliable timestamps.")
    inv = diag.outcome_inventory
    lines.append(
        f"Outcome completeness: {inv.closed_rows} closed outcome row(s), "
        f"{inv.open_rows} open row(s); closed paths COMPLETE "
        f"{inv.closed_path_complete}, INCOMPLETE {inv.closed_path_incomplete}; "
        f"ambiguous-claim holds {inv.open_ambiguous_claims}; unverified-offset "
        f"holds {inv.open_unverified_offset}; outcome-sourced ratio "
        f"{_pct(diag.outcome_source_ratio)}.")
    if diag.environment == intel.ENV_PAPER:
        lines.append(
            "Execution quality: paper fills are simulated by the Model 2 paper "
            "executor — no broker execution occurred, so broker slippage, "
            "rejection and fill quality do not apply to this source.")
    elif diag.environment == intel.ENV_BROKER and diag.money is not None:
        lines.append(
            f"Execution quality: broker money evidence complete for "
            f"{diag.money.n_positions} of {diag.money.n_positions_total} "
            "position(s); broker fills are reconstructed from verified deals.")
    return tuple(lines)


def _filtered_inventory(rows, environment: str, date_from, date_to):
    """Apply the monitor's entry-time range to trajectory-free inventory rows.

    Only used for the Model 2 section when MODEL_2 is filtered out of the view
    (and for the synthetic empty fallback); the rows carry entry_time_utc so
    the same half-open range applies.
    """
    if date_from is None and date_to is None:
        return list(rows)
    out = []
    for row in rows:
        when = getattr(row, "entry_time_utc", None)
        if when is None:
            continue
        if date_from is not None and when < date_from:
            continue
        if date_to is not None and when >= date_to:
            continue
        out.append(row)
    return out


def _model2_diagnostics(environments, perf_lookup, session_rows, asset_rows,
                        concentrations, inventories, inventory_rows,
                        env_model_records, all_outcome_rows, date_from=None,
                        date_to=None) -> Model2Diagnostics:
    holds, unresolved = _holds()
    env_diags: list[Model2EnvironmentDiagnostics] = []
    for environment in environments:
        perf = perf_lookup.get((environment, "MODEL_2"))
        sessions = tuple(row for row in session_rows
                         if row.environment == environment and row.model == "MODEL_2")
        assets = tuple(row for row in asset_rows
                       if row.environment == environment and row.model == "MODEL_2")
        concentration = concentrations.get((environment, "MODEL_2")) \
            or _loss_concentration(environment, "MODEL_2", assets)
        inventory = inventories.get((environment, "MODEL_2"))
        excursion_rows = _filtered_inventory(
            inventory_rows.get((environment, "MODEL_2"), ()),
            environment, date_from, date_to)
        if inventory is None:
            # MODEL_2 was filtered out of the view: derive the Model 2
            # inventory from the unfiltered rows with the same date range.
            inventory = _inventory(_filtered_inventory(
                [r for r in all_outcome_rows.get(environment, ())
                 if (r.model or "") == "MODEL_2"],
                environment, date_from, date_to))
        diag = _model2_env(environment, perf, sessions, assets, concentration,
                           inventory, excursion_rows,
                           env_model_records.get((environment, "MODEL_2"), ()))
        diag = Model2EnvironmentDiagnostics(**{
            **{f.name: getattr(diag, f.name) for f in fields(diag)},
            "statements": _model2_statements(diag)})
        env_diags.append(diag)
    return Model2Diagnostics(
        model="MODEL_2", holds=holds, unresolved_entry_rules=unresolved,
        holds_note=(
            "Model 2's Q03/Q11 holds remain in force and are untouched by this "
            "monitor: " + ", ".join(holds) + ". Nothing here changes Model 2 "
            "purge, CISD, FVG, entry, SL/TP, risk or session rules."),
        environments=tuple(env_diags),
        causal_note=(
            "All Model 2 figures are descriptive statistics over stored closed "
            "evidence. They do not establish the cause of any underperformance "
            "and no strategy change is implied or made."))


# --------------------------------------------------------------------------- #
# Report builder
# --------------------------------------------------------------------------- #
def _validate(value: str, allowed, kind: str) -> None:
    if value not in allowed:
        raise ValueError(f"invalid {kind}: {value!r}")


def build_monitor_report(repo, *, date_from: datetime | None = None,
                         date_to: datetime | None = None,
                         environments=None, models=None) -> MonitorReport:
    """Build the read-only performance & health report.

    ``date_from``/``date_to`` form the same half-open entry-time range
    ``[date_from, date_to)`` in naive UTC that Phase 2 aggregation uses.
    ``environments``/``models`` optionally restrict the view (defaults: all
    three sources and all three known models). Invalid values raise
    ``ValueError``.
    """
    if date_from is not None and date_to is not None and date_to <= date_from:
        raise ValueError("date_to must be after date_from (half-open range)")
    if environments is None:
        envs = tuple(ENVIRONMENTS)
    else:
        envs = tuple(environments)
        for env in envs:
            _validate(env, ENVIRONMENTS, "environment")
        # Stable, documented environment order.
        envs = tuple(e for e in ENVIRONMENTS if e in set(envs))
    if models is None:
        mods = tuple(MODELS)
    else:
        mods = tuple(models)
        for model in mods:
            _validate(model, MODELS, "model")
        mods = tuple(m for m in MODELS if m in set(mods))

    sources = {
        intel.ENV_PAPER: intel.paper_closed_trades(repo),
        intel.ENV_BROKER: intel.broker_closed_trades(repo),
        intel.ENV_BACKTEST: intel.backtest_closed_trades(repo),
    }
    outcome_rows_all = list(repo.trade_outcomes())
    outcome_by_env: dict[str, list] = {env: [] for env in ENVIRONMENTS}
    for row in outcome_rows_all:
        if row.environment in outcome_by_env:
            outcome_by_env[row.environment].append(row)

    def in_range(record: ClosedTrade) -> bool:
        if date_from is None and date_to is None:
            return True
        if record.entry_time is None:
            return False
        if date_from is not None and record.entry_time < date_from:
            return False
        if date_to is not None and record.entry_time >= date_to:
            return False
        return True

    date_filter_active = date_from is not None or date_to is not None
    generated = tu.now_utc()

    model_performance: list[ModelPerformance] = []
    env_quality: list[EnvironmentDataQuality] = []
    session_performance: list[BreakdownRow] = []
    asset_performance: list[BreakdownRow] = []
    concentrations: list[LossConcentration] = []
    comparison_list: list[ModelComparison] = []
    perf_lookup: dict[tuple[str, str], ModelPerformance] = {}
    concentrations_lookup: dict[tuple[str, str], LossConcentration] = {}
    inventories: dict[tuple[str, str], OutcomeInventory] = {}
    inventory_rows: dict[tuple[str, str], list] = {}
    env_model_records: dict[tuple[str, str], list[ClosedTrade]] = {}
    session_lookup: dict[tuple[str, str], tuple[BreakdownRow, ...]] = {}
    asset_lookup: dict[tuple[str, str], tuple[BreakdownRow, ...]] = {}

    for environment in envs:
        normalized = sources[environment]
        source_label = SOURCE_LABELS.get(environment, environment)
        categories = _exclusion_categories(normalized.exclusions)
        completeness, denominator = _completeness(normalized)
        filtered = [r for r in normalized.records if in_range(r)]
        date_filtered_out = len(normalized.records) - len(filtered)
        env_outcome_rows = outcome_by_env.get(environment, [])

        env_models = tuple(m for m in mods)
        for model in env_models:
            inventory_rows[(environment, model)] = [
                row for row in env_outcome_rows if (row.model or "") == model]
        # Unattributed records (model == "") are always surfaced when present.
        if any(not (r.model or "") for r in filtered):
            inventory_rows[(environment, "")] = [
                row for row in env_outcome_rows if not (row.model or "")]

        env_perf_rows: dict[str, ModelPerformance] = {}
        for model in env_models:
            records = [r for r in filtered if (r.model or "") == model]
            env_model_records[(environment, model)] = records
            metrics = compute_metrics(records)
            ordered = _ordered(records)
            recent = compute_metrics(ordered[-RECENT_WINDOW_TRADES:])
            health = _assess_health(environment, model, metrics, recent,
                                    completeness, source_label)
            inventory = _inventory(_filtered_inventory(
                inventory_rows.get((environment, model), ()),
                environment, date_from, date_to))
            perf = ModelPerformance(
                environment=environment, source_label=source_label, model=model,
                metrics=metrics, loss_rate=_loss_rate(metrics),
                duration=_duration_stats(records),
                money=(money_metrics(records)
                       if environment == intel.ENV_BROKER else None),
                record_sources=_record_sources(records),
                outcome_source_ratio=_outcome_source_ratio(records),
                outcome_inventory=inventory,
                missing_asset_attribution=sum(1 for r in records if not r.asset),
                missing_session_attribution=sum(
                    1 for r in records if not r.session_key),
                coverage=_coverage(records), history=_history(records),
                health=health)
            model_performance.append(perf)
            perf_lookup[(environment, model)] = perf
            env_perf_rows[model] = perf
            inventories[(environment, model)] = inventory

            sessions = _session_rows(environment, model, records)
            assets = _asset_rows(environment, model, records)
            session_lookup[(environment, model)] = sessions
            asset_lookup[(environment, model)] = assets
            session_performance.extend(sessions)
            asset_performance.extend(assets)
            concentration = _loss_concentration(environment, model, assets)
            concentrations.append(concentration)
            concentrations_lookup[(environment, model)] = concentration

        # Unattributed (empty-model) records: visible, never folded into a model.
        if any(not (r.model or "") for r in filtered):
            records = [r for r in filtered if not (r.model or "")]
            env_model_records[(environment, "")] = records
            metrics = compute_metrics(records)
            ordered = _ordered(records)
            recent = compute_metrics(ordered[-RECENT_WINDOW_TRADES:])
            health = _assess_health(environment, "", metrics, recent,
                                    completeness, source_label)
            inventory = _inventory(_filtered_inventory(
                inventory_rows.get((environment, ""), ()),
                environment, date_from, date_to))
            perf = ModelPerformance(
                environment=environment, source_label=source_label, model="",
                metrics=metrics, loss_rate=_loss_rate(metrics),
                duration=_duration_stats(records),
                money=(money_metrics(records)
                       if environment == intel.ENV_BROKER else None),
                record_sources=_record_sources(records),
                outcome_source_ratio=_outcome_source_ratio(records),
                outcome_inventory=inventory,
                missing_asset_attribution=sum(1 for r in records if not r.asset),
                missing_session_attribution=sum(
                    1 for r in records if not r.session_key),
                coverage=_coverage(records), history=_history(records),
                health=health)
            model_performance.append(perf)
            perf_lookup[(environment, "")] = perf
            inventories[(environment, "")] = inventory
            sessions = _session_rows(environment, "", records)
            assets = _asset_rows(environment, "", records)
            session_lookup[(environment, "")] = sessions
            asset_lookup[(environment, "")] = assets
            session_performance.extend(sessions)
            asset_performance.extend(assets)
            concentration = _loss_concentration(environment, "", assets)
            concentrations.append(concentration)
            concentrations_lookup[(environment, "")] = concentration

        comparison_list.append(_comparison(environment, env_models,
                                           env_perf_rows, completeness))

        eligible_view = len([r for r in filtered])
        env_sufficient, env_reasons = _evidence_gate(eligible_view, completeness)
        env_inventory = _inventory(env_outcome_rows)
        missing_model = sum(
            1 for r in filtered
            if environment != intel.ENV_BACKTEST and not (r.model or ""))
        legacy_backtests = sum(
            1 for r in filtered
            if environment == intel.ENV_BACKTEST and not (r.model or ""))
        notes: list[str] = []
        notes.append(
            "Eligible = closed verified records in scope after the normalizer's "
            "gates; completeness = eligible / (eligible + incomplete + "
            "ambiguous exclusions), environment-wide.")
        if date_filter_active:
            notes.append(
                f"{date_filtered_out} normalized record(s) fall outside the "
                "selected date range; exclusion accounting remains unfiltered "
                "as in Phase 2 diagnostics.")
        if environment == intel.ENV_BACKTEST:
            notes.append(
                "Backtest records are historical simulations and are never "
                "substituted for paper or broker results.")
        if environment == intel.ENV_PAPER:
            notes.append(
                "Paper records are simulated fills from the paper executors; "
                "they are not broker performance.")
        if completeness is not None and completeness < 1.0:
            notes.append(
                f"{categories.incomplete + categories.ambiguous} settled "
                "candidate(s) were excluded as incomplete or ambiguous and are "
                "not counted in any metric.")
        env_quality.append(EnvironmentDataQuality(
            environment=environment, source_label=source_label,
            considered=normalized.considered, eligible_closed=eligible_view,
            excluded_total=normalized.excluded_total,
            exclusion_categories=categories,
            completeness_ratio=completeness,
            completeness_denominator=denominator,
            outcome_inventory=env_inventory,
            missing_model_attribution=missing_model,
            legacy_backtest_records=legacy_backtests,
            missing_asset_attribution=sum(1 for r in filtered if not r.asset),
            missing_session_attribution=sum(
                1 for r in filtered if not r.session_key),
            date_filtered_out=date_filtered_out, coverage=_coverage(filtered),
            sample_sufficient_for_performance_assessment=env_sufficient,
            sufficiency_reason=(
                "Evidence gate met (>= 30 closed verified trades and >= 80% "
                "environment completeness)." if env_sufficient
                else " ".join(env_reasons)),
            notes=tuple(notes)))

    model2 = _model2_diagnostics(envs, perf_lookup, session_performance,
                                 asset_performance, concentrations_lookup,
                                 inventories, inventory_rows, env_model_records,
                                 outcome_by_env, date_from=date_from,
                                 date_to=date_to)
    return MonitorReport(
        generated_at_utc=generated, date_from=date_from, date_to=date_to,
        environments=envs, models=mods,
        model_performance=tuple(model_performance),
        session_performance=tuple(session_performance),
        asset_performance=tuple(asset_performance),
        loss_concentration=tuple(concentrations),
        comparisons=tuple(comparison_list), model2_diagnostics=model2,
        data_quality=tuple(env_quality), methodology=dict(MONITOR_METHODOLOGY))


# --------------------------------------------------------------------------- #
# JSON serialization (naive UTC datetimes become ISO-8601 with a trailing Z)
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


def report_to_dict(report: MonitorReport) -> dict:
    """The report as a JSON-safe dict (rounding/conversions are deliberate)."""
    return _jsonify(report)
