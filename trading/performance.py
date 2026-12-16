"""Pure Phase 2 performance metrics over normalized closed-trade records.

This module is the deterministic calculation core for Model & Asset
Intelligence (Phase 2, Task 1). It performs **no I/O**: no database, no MT5,
no network, no settings. Callers (Task 2's repository normalizer) supply
already-verified, already-closed trades as :class:`ClosedTrade` records, one
trading environment at a time; this module never mixes environments and never
decides what counts as completed - that exclusion responsibility lives at the
normalization boundary. Records handed in here must exclude open, incomplete,
unverified, non-executed and duplicate trades (signals and rejected execution
attempts are not trades and must never reach this module).

Definitions (all R-based; money P&L is never assumed to exist)
---------------------------------------------------------------
Let ``n`` be the number of closed records, ``wins`` the count with
``pnl_r > 0``, ``losses`` with ``pnl_r < 0`` and ``breakevens`` with
``pnl_r == 0.0`` exactly.

* ``win_rate`` = wins / n (breakevens stay in the denominator).
* ``gross_profit_r`` / ``gross_loss_r``: sums of positive / negative ``pnl_r``
  (gross loss is negative or zero). ``total_r`` is their sum (net R).
* ``profit_factor`` = gross_profit_r / |gross_loss_r|. **Zero gross losses**
  (no losing trades) makes the ratio undefined, so it is ``None`` - never
  infinity, never zero - while ``wins``/``n_trades`` in the same result keep
  the situation unambiguous. With gross profit 0 and gross losses present the
  factor is defined and equals ``0.0``.
* ``expectancy_r`` = total_r / n (mean R per closed trade, breakevens in the
  denominator - mirrors the backtest engine's ``expectancy``/``avg_r``).
* ``avg_win_r`` / ``avg_loss_r``: mean R over wins / losses (``avg_loss_r`` is
  negative); ``None`` when that side has no trades.
* ``avg_achieved_r`` = total_r / (wins + losses) - mean R per *decisive*
  (non-breakeven) trade; ``None`` when there are no decisive trades. This is
  deliberately distinct from ``expectancy_r`` only when breakevens exist.
* ``payoff_ratio`` = avg_win_r / |avg_loss_r|; ``None`` when either side is
  absent (mirrors the backtest engine's formula, with ``None`` instead of
  its infinity/zero fallbacks).

Breakeven treatment
-------------------
A trade with ``pnl_r == 0.0`` exactly is a breakeven: counted in ``n_trades``
(and therefore in ``win_rate`` and ``expectancy_r`` denominators), counted in
neither wins nor losses, excluded from both averages' denominators, and it
**resets both streak counters** (a streak is strictly consecutive same-sign
decisive trades). No epsilon is applied: a reconstructed broker R of 0.0000001
really is a tiny win.

Ordering, equity curve and drawdown
-----------------------------------
One deterministic order is used for the curve, streaks and drawdown: by exit
time, then entry time, then ``pnl_r``, then input position (missing times sort
first). ``max_drawdown_r`` is the standard peak-to-trough decline of the
cumulative-R curve measured from an initial 0.0: a monotonically losing
sequence therefore reports a drawdown equal to its total loss. This differs
deliberately from ``backtesting.engine.BacktestSummary.max_drawdown_r``,
which only measures declines below an already-positive peak (it reports 0.0
for an all-losses curve); the standard definition is used here because a
drawdown of zero on a losing sequence would misstate the evidence.

Unavailable vs zero
-------------------
``None`` means *undefined for this input* (no trades, or no trades on the
required side of the ledger). Measured zeroes are returned as ``0.0`` (e.g.
win rate with trades but no wins; profit factor with losses but no wins).
Counts are always concrete integers, and ``n_trades``/``sample_label`` are
always present so every figure can be read next to its evidence base. All
reported floats are rounded to 4 decimal places, matching the backtest
engine's reporting convention.

Sample-size classification (approved Phase 2 thresholds, by closed count):
0 = "No data", 1-9 = "Insufficient data", 10-29 = "Limited sample",
30-49 = "Developing evidence", >= 50 = "Stronger historical evidence".

Times are naive UTC by project convention (see :mod:`database.models`);
mixing aware and naive datetimes raises ``TypeError`` from the sort, which is
intentional - silent coercion would corrupt ordering.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from numbers import Number
from typing import Iterable

__all__ = [
    "ClosedTrade",
    "PerformanceMetrics",
    "compute_metrics",
    "classify_sample",
    "SAMPLE_NO_DATA",
    "SAMPLE_INSUFFICIENT",
    "SAMPLE_LIMITED",
    "SAMPLE_DEVELOPING",
    "SAMPLE_STRONGER",
]

#: Approved sample-size labels (Phase 2 decision D1), keyed by closed count.
SAMPLE_NO_DATA = "No data"
SAMPLE_INSUFFICIENT = "Insufficient data"
SAMPLE_LIMITED = "Limited sample"
SAMPLE_DEVELOPING = "Developing evidence"
SAMPLE_STRONGER = "Stronger historical evidence"

_ROUND = 4
_MIN_DT = datetime.min


def classify_sample(n_trades: int) -> str:
    """Sample-size label for a closed-trade count (approved thresholds)."""
    if isinstance(n_trades, bool) or not isinstance(n_trades, int):
        raise ValueError(f"n_trades must be an int, got {n_trades!r}")
    if n_trades < 0:
        raise ValueError(f"n_trades must be >= 0, got {n_trades}")
    if n_trades == 0:
        return SAMPLE_NO_DATA
    if n_trades < 10:
        return SAMPLE_INSUFFICIENT
    if n_trades < 30:
        return SAMPLE_LIMITED
    if n_trades < 50:
        return SAMPLE_DEVELOPING
    return SAMPLE_STRONGER


@dataclass(frozen=True)
class ClosedTrade:
    """One verified, completed trade, normalized to R.

    ``pnl_r`` is required and must be a finite number; open, unverified,
    non-executed or duplicate records must be filtered out by the caller
    (Task 2 normalization), never passed in here to be sorted out. The
    attribution fields (``asset``/``session_key``/``direction``/``model``/
    ``environment``) are carried for later rollups and ignored by the
    Task 1 metrics. ``model`` is the producing model ("" when unattributable,
    e.g. legacy backtests - never guessed) and ``environment`` is the
    homogeneous source bucket set by the normalizer ("paper" / "broker" /
    "backtest"); metric computation never mixes records across calls.
    """

    pnl_r: float
    entry_time: datetime | None = None
    exit_time: datetime | None = None
    asset: str = ""
    session_key: str = ""
    direction: str = ""
    model: str = ""
    environment: str = ""
    # Broker-reported money sums over the position's verified deals (Phase 2
    # Task 5, from Task 3 evidence): gross ``profit`` plus the as-reported
    # ``commission``/``swap``/``fee``. All four are set together only when
    # every deal in the verified history reported all four fields; otherwise
    # every one stays None - money is never partially summed or derived from
    # R. Paper/backtest records always carry None here.
    money_profit: float | None = None
    money_commission: float | None = None
    money_swap: float | None = None
    money_fee: float | None = None
    # Phase 4 Task 2 read-only metadata. These fields are ignored by the core
    # metrics engine (compute_metrics) and exist so the health monitor can
    # disclose duration and evidence provenance without re-querying the DB.
    # ``duration_minutes`` is set only when the normalizer had two reliable
    # timestamps for the trade; ``record_source`` is "outcome" (finalized
    # TradeOutcome), "legacy" (Phase 2 fallback derivation) or "backtest".
    duration_minutes: float | None = None
    record_source: str = ""
    path_status: str = ""
    path_reason: str = ""

    def __post_init__(self) -> None:
        value = self.pnl_r
        # bool is an int subclass - reject explicitly. Strings are rejected
        # too: silently coercing "1.0" would hide normalizer bugs upstream.
        if isinstance(value, bool) or not isinstance(value, Number):
            raise ValueError(f"pnl_r must be a finite number, got {value!r}")
        coerced = float(value)
        if not math.isfinite(coerced):
            raise ValueError(f"pnl_r must be finite, got {value!r}")
        object.__setattr__(self, "pnl_r", coerced)
        for field_name in ("money_profit", "money_commission",
                           "money_swap", "money_fee"):
            money = getattr(self, field_name)
            if money is None:
                continue
            if isinstance(money, bool) or not isinstance(money, Number) \
                    or not math.isfinite(float(money)):
                raise ValueError(
                    f"{field_name} must be None or a finite number, got {money!r}")
            object.__setattr__(self, field_name, float(money))
        duration = self.duration_minutes
        if duration is not None:
            if isinstance(duration, bool) or not isinstance(duration, Number) \
                    or not math.isfinite(float(duration)) or float(duration) < 0:
                raise ValueError(
                    f"duration_minutes must be None or a non-negative finite "
                    f"number, got {duration!r}")
            object.__setattr__(self, "duration_minutes", float(duration))

    @property
    def sort_time(self) -> datetime:
        """Realization instant: exit preferred, entry as fallback."""
        return self.exit_time or self.entry_time or _MIN_DT


@dataclass(frozen=True)
class PerformanceMetrics:
    """R-based performance over one homogeneous set of closed trades.

    ``n_trades`` counts every closed record handed in, breakevens included;
    ``wins + losses + breakevens == n_trades`` always. Float fields are
    ``None`` exactly when undefined for the input (see module docstring);
    streaks are plain counts (0 when no such run exists).
    """

    n_trades: int
    wins: int
    losses: int
    breakevens: int
    sample_label: str
    win_rate: float | None
    gross_profit_r: float | None
    gross_loss_r: float | None
    total_r: float | None
    profit_factor: float | None
    expectancy_r: float | None
    avg_win_r: float | None
    avg_loss_r: float | None
    avg_achieved_r: float | None
    payoff_ratio: float | None
    max_drawdown_r: float | None
    longest_win_streak: int
    longest_loss_streak: int
    #: (realization time, cumulative R after that trade), deterministic order.
    equity_curve: tuple[tuple[datetime | None, float], ...]


def _round(value: float) -> float:
    return round(value, _ROUND)


def compute_metrics(trades: Iterable[ClosedTrade]) -> PerformanceMetrics:
    """Compute the Task 1 metric set over normalized closed trades.

    Pure and deterministic: the same multiset of records always yields the
    same result regardless of input order. Raises ``ValueError`` (via
    :class:`ClosedTrade`) on malformed records - callers must pre-filter.
    """
    records = list(trades)
    for record in records:
        if not isinstance(record, ClosedTrade):
            raise ValueError(f"expected ClosedTrade records, got {record!r}")

    # One deterministic order for curve, streaks and drawdown: realization
    # time, then entry time, then pnl_r, then input position as final tiebreak.
    ordered = [t for _, t in sorted(enumerate(records), key=lambda pair: (
        pair[1].sort_time, pair[1].entry_time or _MIN_DT, pair[1].pnl_r, pair[0]))]

    n = len(ordered)
    wins = sum(1 for t in ordered if t.pnl_r > 0)
    losses = sum(1 for t in ordered if t.pnl_r < 0)
    breakevens = n - wins - losses
    label = classify_sample(n)

    if n == 0:
        return PerformanceMetrics(
            n_trades=0, wins=0, losses=0, breakevens=0, sample_label=label,
            win_rate=None, gross_profit_r=None, gross_loss_r=None, total_r=None,
            profit_factor=None, expectancy_r=None, avg_win_r=None,
            avg_loss_r=None, avg_achieved_r=None, payoff_ratio=None,
            max_drawdown_r=None, longest_win_streak=0, longest_loss_streak=0,
            equity_curve=(),
        )

    gross_profit = sum(t.pnl_r for t in ordered if t.pnl_r > 0)
    gross_loss = sum(t.pnl_r for t in ordered if t.pnl_r < 0)  # <= 0
    total = gross_profit + gross_loss

    profit_factor = (None if gross_loss == 0
                     else _round(gross_profit / abs(gross_loss)))
    avg_win_raw = gross_profit / wins if wins else None
    avg_loss_raw = gross_loss / losses if losses else None
    avg_win = _round(avg_win_raw) if avg_win_raw is not None else None
    avg_loss = _round(avg_loss_raw) if avg_loss_raw is not None else None
    payoff = (None if avg_win_raw is None or avg_loss_raw in (None, 0)
              else _round(avg_win_raw / abs(avg_loss_raw)))
    decisive = wins + losses
    avg_achieved = _round(total / decisive) if decisive else None

    curve: list[tuple[datetime | None, float]] = []
    cumulative = 0.0
    peak = 0.0
    max_drawdown = 0.0
    win_run = loss_run = 0
    longest_win = longest_loss = 0
    for trade in ordered:
        cumulative += trade.pnl_r
        curve.append(((trade.exit_time or trade.entry_time), _round(cumulative)))
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)
        if trade.pnl_r > 0:
            win_run += 1
            loss_run = 0
        elif trade.pnl_r < 0:
            loss_run += 1
            win_run = 0
        else:  # breakeven interrupts both streaks (documented treatment)
            win_run = loss_run = 0
        longest_win = max(longest_win, win_run)
        longest_loss = max(longest_loss, loss_run)

    return PerformanceMetrics(
        n_trades=n,
        wins=wins,
        losses=losses,
        breakevens=breakevens,
        sample_label=label,
        win_rate=_round(wins / n),
        gross_profit_r=_round(gross_profit),
        gross_loss_r=_round(gross_loss),
        total_r=_round(total),
        profit_factor=profit_factor,
        expectancy_r=_round(total / n),
        avg_win_r=avg_win,
        avg_loss_r=avg_loss,
        avg_achieved_r=avg_achieved,
        payoff_ratio=payoff,
        max_drawdown_r=_round(max_drawdown),
        longest_win_streak=longest_win,
        longest_loss_streak=longest_loss,
        equity_curve=tuple(curve),
    )
