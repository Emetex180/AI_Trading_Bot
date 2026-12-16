"""Phase 2 Task 5: read-only performance aggregation service.

Combines Task 2's normalized closed-trade records with Task 1's pure metrics
engine into trustworthy per-model / per-asset / per-session performance
groups, strictly separated by environment (paper / broker / backtest are
never merged into one result). Advisory only: this layer reads, aggregates
and reports - it never influences approval, execution, or any setting.

Semantics
---------
* **Grouping.** Model groups are ``(environment, model)``; asset groups add
  the record's asset; session groups add its session key. Forward (paper,
  broker) records use their **stored** signal attribution verbatim -
  sessions are never re-derived from timestamps. Backtest session keys come
  from Task 2's engine-identical derivation. Records lacking an asset or a
  session form no group on that dimension (counted in diagnostics instead);
  they still count in model groups. Legacy backtests (no recorded model)
  appear as their own ``model == ""`` backtest group - visible, but never
  attributed to MODEL_1/2/3 (decision D7).
* **Date filter.** Optional half-open ``[date_from, date_to)`` range on each
  record's entry time (naive UTC). Records without an entry time cannot be
  placed by a date filter and are excluded while one is active (counted in
  diagnostics). Task 2 exclusion accounting in diagnostics always reflects
  the full normalization, independent of the view filter.
* **Money (broker only).** Per position, money sums exist only when the
  verified deal history reported **all four** fields (profit, commission,
  swap, fee) on **every** deal - partial sums are never presented, and
  missing values are never replaced by zero or derived from R. Group money
  aggregates the complete positions and discloses coverage
  (``n_positions`` of ``n_positions_total``) with an explicit reason when
  coverage is partial or absent. ``gross_profit`` sums the broker ``profit``
  fields; ``net`` sums profit + commission + swap + fee. Paper and backtest
  groups never carry money metrics - their R is not money.
* **Broker account type** remains unknown: records carry environment
  ``"broker"`` and this layer does not classify demo vs live from anything.

Determinism: groups are sorted by (environment in paper/broker/backtest
order, model, asset, session); identical inputs yield identical reports.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from trading import intelligence as intel
from trading.performance import ClosedTrade, PerformanceMetrics, compute_metrics

__all__ = [
    "MoneyMetrics",
    "PerformanceGroup",
    "DiagnosticsReport",
    "PerformanceReport",
    "build_report",
    "money_metrics",
]

_ENV_ORDER = (intel.ENV_PAPER, intel.ENV_BROKER, intel.ENV_BACKTEST)
_ROUND = 4


@dataclass(frozen=True)
class MoneyMetrics:
    """Broker monetary totals over the complete-evidence positions of a group.

    ``gross_profit`` is the sum of broker-reported deal ``profit`` fields;
    ``commission``/``swap``/``fee`` are the as-reported signed sums;
    ``net`` is their combined sum. All floats are ``None`` when no position
    in the group has complete monetary evidence - never zero-filled.
    ``unavailable_reason`` explains absent/partial coverage (None when every
    position in the group contributed complete evidence).
    """

    n_positions: int
    n_positions_total: int
    gross_profit: float | None
    commission: float | None
    swap: float | None
    fee: float | None
    net: float | None
    unavailable_reason: str | None


@dataclass(frozen=True)
class PerformanceGroup:
    """Task 1 metrics for one homogeneous record set, plus money (broker)."""

    environment: str
    model: str
    asset: str | None
    session_key: str | None
    metrics: PerformanceMetrics
    money: MoneyMetrics | None


@dataclass(frozen=True)
class DiagnosticsReport:
    """Data-quality accounting behind the groups (never silently dropped).

    ``considered``/``records``/``exclusions`` per environment come straight
    from Task 2 normalization (unfiltered). Attribution-gap and money
    counters describe the records the groups were built from (after the
    date filter, if any). ``legacy_backtest_records`` counts backtest
    records with no recorded model; ``missing_model_attribution`` counts
    non-backtest records lacking a model (legacy backtests excluded - they
    are reported separately, never double-counted here).
    """

    considered_by_environment: dict[str, int]
    records_by_environment: dict[str, int]
    exclusions_by_environment: dict[str, tuple[intel.ExclusionSummary, ...]]
    legacy_backtest_records: int
    missing_model_attribution: int
    missing_asset_attribution: int
    missing_session_attribution: int
    broker_money_complete: int
    broker_money_incomplete: int
    date_filtered_out: int


@dataclass(frozen=True)
class PerformanceReport:
    """All Task 5 groups plus diagnostics. Environments are never merged."""

    model_groups: tuple[PerformanceGroup, ...]
    asset_groups: tuple[PerformanceGroup, ...]
    session_groups: tuple[PerformanceGroup, ...]
    diagnostics: DiagnosticsReport
    date_from: datetime | None
    date_to: datetime | None


def _has_money(record: ClosedTrade) -> bool:
    return (record.money_profit is not None and record.money_commission is not None
            and record.money_swap is not None and record.money_fee is not None)


def _money_metrics(records: list[ClosedTrade]) -> MoneyMetrics:
    complete = [r for r in records if _has_money(r)]
    total = len(records)
    if not complete:
        return MoneyMetrics(
            n_positions=0, n_positions_total=total, gross_profit=None,
            commission=None, swap=None, fee=None, net=None,
            unavailable_reason=(
                "no position in this group has complete broker monetary "
                "evidence (every deal must report profit, commission, "
                "swap and fee)"))
    gross = sum(r.money_profit for r in complete)
    commission = sum(r.money_commission for r in complete)
    swap = sum(r.money_swap for r in complete)
    fee = sum(r.money_fee for r in complete)
    reason = None
    if len(complete) < total:
        reason = (f"monetary evidence complete for {len(complete)} of {total} "
                  "positions in this group; the remainder contribute no money")
    return MoneyMetrics(
        n_positions=len(complete), n_positions_total=total,
        gross_profit=round(gross, _ROUND), commission=round(commission, _ROUND),
        swap=round(swap, _ROUND), fee=round(fee, _ROUND),
        net=round(gross + commission + swap + fee, _ROUND),
        unavailable_reason=reason)


def money_metrics(records: list[ClosedTrade]) -> MoneyMetrics:
    """Public name for the broker monetary aggregate (Phase 4 Task 2 reuse)."""
    return _money_metrics(records)


def _make_group(environment: str, model: str, asset: str | None,
                session_key: str | None, records: list[ClosedTrade]) -> PerformanceGroup:
    return PerformanceGroup(
        environment=environment, model=model, asset=asset,
        session_key=session_key, metrics=compute_metrics(records),
        money=_money_metrics(records) if environment == intel.ENV_BROKER else None)


def _group_sort_key(group: PerformanceGroup):
    return (_ENV_ORDER.index(group.environment), group.model,
            group.asset or "", group.session_key or "")


def _group_by(records: list[ClosedTrade], keyfn) -> tuple[PerformanceGroup, ...]:
    buckets: dict[tuple, list[ClosedTrade]] = {}
    for record in records:
        key = keyfn(record)
        if key is None:
            continue
        buckets.setdefault(key, []).append(record)
    groups = [_make_group(env, model, asset, session, bucket)
              for (env, model, asset, session), bucket in buckets.items()]
    return tuple(sorted(groups, key=_group_sort_key))


def build_report(repo, *, date_from: datetime | None = None,
                 date_to: datetime | None = None) -> PerformanceReport:
    """Aggregate all environments' normalized records into performance groups.

    Read-only. ``date_from``/``date_to`` form a half-open entry-time range
    ``[date_from, date_to)`` in naive UTC; either bound may be omitted.
    """
    if date_from is not None and date_to is not None and date_to <= date_from:
        raise ValueError("date_to must be after date_from (half-open range)")

    sources = (intel.paper_closed_trades(repo),
               intel.broker_closed_trades(repo),
               intel.backtest_closed_trades(repo))
    all_records = [record for source in sources for record in source.records]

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

    records = [r for r in all_records if in_range(r)]

    model_groups = _group_by(records, lambda r: (r.environment, r.model, None, None))
    asset_groups = _group_by(
        records, lambda r: (r.environment, r.model, r.asset, None) if r.asset else None)
    session_groups = _group_by(
        records,
        lambda r: (r.environment, r.model, None, r.session_key) if r.session_key else None)

    broker_records = [r for r in records if r.environment == intel.ENV_BROKER]
    diagnostics = DiagnosticsReport(
        considered_by_environment={s.environment: s.considered for s in sources},
        records_by_environment={s.environment: len(s.records) for s in sources},
        exclusions_by_environment={s.environment: s.exclusions for s in sources},
        legacy_backtest_records=sum(
            1 for r in records
            if r.environment == intel.ENV_BACKTEST and not r.model),
        missing_model_attribution=sum(
            1 for r in records
            if r.environment != intel.ENV_BACKTEST and not r.model),
        missing_asset_attribution=sum(1 for r in records if not r.asset),
        missing_session_attribution=sum(1 for r in records if not r.session_key),
        broker_money_complete=sum(1 for r in broker_records if _has_money(r)),
        broker_money_incomplete=sum(1 for r in broker_records if not _has_money(r)),
        date_filtered_out=len(all_records) - len(records),
    )
    return PerformanceReport(
        model_groups=model_groups, asset_groups=asset_groups,
        session_groups=session_groups, diagnostics=diagnostics,
        date_from=date_from, date_to=date_to)
