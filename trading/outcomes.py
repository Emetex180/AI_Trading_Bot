"""Phase 4 A2/A3: passive forward trade-outcome capture and MFE/MAE tracking.

What this module records
----------------------------
One :class:`database.models.TradeOutcome` row per execution attempt, moving
through two states:

* ``OPEN`` — the attempt is confirmed open: a paper position created by the
  Model 2/3 paper executors, or a broker position the Phase 1 reconciler
  currently reports as OPEN, uniquely linked to exactly one trade, with
  complete persisted deal evidence. A submission state of ``FILLED`` or
  ``ACCEPTED`` is *not* confirmation and never creates a row on its own.
* ``CLOSED`` — finalized from fully evidenced closure: paper settlement on a
  closed M1 candle, or a verified broker position closure through the same
  validator the Phase 2 read layer uses.

Nothing here generates signals, orders, risk decisions or reconciliation
entries. Capture is advisory evidence: every entry point in
:class:`OutcomeCapture` swallows its own failures (in a session of its own) so
a tracking fault can never block a signal, an order or a settlement.

MFE/MAE methodology
-------------------
Tracking consumes only **closed M1 candles**. A bar is eligible when its open
time is strictly after the signal's entry time, which is the same eligibility
rule paper settlement and the backtest engine use. For a BUY:

* MFE price = the highest high seen; ``mfe_r`` = (MFE − entry) / risk.
* MAE price = the lowest low seen; ``mae_r`` = (entry − MAE) / risk.

For a SELL the two are mirrored: MFE = lowest low, MAE = highest high, with
``mfe_r`` = (entry − MFE) / risk and ``mae_r`` = (MAE − entry) / risk. Both R
values are non-negative magnitudes; neither direction is derived from the
other. When the risk distance (``|entry − sl|``) is not positive the prices
are still recorded, but the R values stay NULL — a division by zero risk is
not replaced with a made-up number.

A3 broker fill boundaries
-------------------------
A *paper* trade's entry is the signal's entry time and its exit is the candle
the executor settled on, so signal time is fill time and no conversion exists
to get wrong. A *broker* trade has three distinct clocks, kept distinct on the
row: the signal's ``entry_time_utc``, the application's ``order_time_utc``,
and the broker's own opening/closing deal stamps (``entry_fill_msc`` /
``exit_fill_msc``, retained raw). A broker path is anchored on the **actual
confirmed entry fill**, converted to UTC only when
:func:`trading.time_utils.broker_offset_verified` holds (the operator pinned
``MT5_SERVER_UTC_OFFSET`` or the live terminal was measured); the verified
offset and its source are stored alongside. A bar is eligible only when it
*closed* after the entry fill and at or before the exit fill. With minute-
aligned bar labels that means the first eligible bar is ``floor(entry_fill)``
(a fill at 10:30:20 starts with the 10:30 bar, which closed at 10:31; the
10:29 bar, closing exactly at the fill minute, is excluded) and the last is
``floor(exit_fill − 1 min)``. A broker path can be ``COMPLETE`` only when both
boundaries were verified, every expected minute between them was observed,
and the per-bar history was retained; otherwise it is explicitly
``INCOMPLETE`` with a ``path_reason``. Signal time is never substituted for a
missing fill time and then called complete. The converted closing-deal instant
also bounds observation, and an OPEN outcome whose anchor is corrected is only
rewritten when it has observed no bars yet.

Duplicate and out-of-order bars are ignored (a bar at or before the last
applied bar changes nothing). A missing minute makes ``path_gap_bars``
increase, and an outcome can only be ``COMPLETE`` when no bar was missing from
the expected first bar through the known exit bar.

Checkpoints live on the row itself (``path_last_bar_utc``, ``path_bars``,
``path_gap_bars``, ``path_first_bar_utc``), so a restart resumes from the last
committed bar instead of replaying, and any minutes the process was offline are
counted as gaps. Broker rows retain their per-bar ``[utc, high, low]`` history
in ``path_json`` so finalization can drop bars that closed after the actual
closing deal.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import isfinite

from . import intelligence as intel
from . import time_utils as tu
from .bars import Candle

_LOG = logging.getLogger(__name__)

__all__ = [
    "STATE_OPEN", "STATE_CLOSED",
    "PATH_OPEN", "PATH_COMPLETE", "PATH_INCOMPLETE",
    "ExcursionState", "excursion_r", "measure_excursions",
    "broker_msc_to_utc", "verified_broker_offset", "broker_fill_times",
    "expected_first_bar", "expected_last_bar",
    "outcome_fields_for_trade",
    "sync_broker_outcomes", "sync_paper_outcomes", "finalize_paper_trade",
    "observe_candles", "OutcomeCapture",
]

STATE_OPEN = "OPEN"
STATE_CLOSED = "CLOSED"

PATH_OPEN = "OPEN"
PATH_COMPLETE = "COMPLETE"
PATH_INCOMPLETE = "INCOMPLETE"

#: Why a path has its status. Stored on the row (``TradeOutcome.path_reason``)
#: so an inspection can tell *which* evidence was missing, not just that the
#: measurement is incomplete.
PATH_REASON_COMPLETE = "complete"
PATH_REASON_MISSING_BARS = "missing_bars"
PATH_REASON_LATE_START = "late_start"
PATH_REASON_MISSING_LAST_BAR = "missing_last_bar"
PATH_REASON_UNVERIFIED_OFFSET = "unverified_broker_offset"
PATH_REASON_MISSING_ENTRY = "missing_entry_fill"
PATH_REASON_MISSING_EXIT = "missing_exit_fill"
PATH_REASON_ENTRY_BEFORE_ORDER = "entry_fill_before_order"
PATH_REASON_EXIT_BEFORE_ENTRY = "exit_fill_before_entry"
PATH_REASON_NO_ELIGIBLE_BARS = "no_eligible_bars"
PATH_REASON_HISTORICAL = "historical_backfill"
PATH_REASON_UNANCHORED = "unanchored_legacy_path"
PATH_REASON_RISK_UNAVAILABLE = "risk_unavailable"
#: Two independently evidenced broker positions claim the same trade. The
#: outcome is held OPEN with this reason and is not advanced until one claim is
#: disproved; no claimant's price is allowed to overwrite another's.
PATH_REASON_AMBIGUOUS_CLAIMS = "ambiguous_broker_claims"

#: The paper executors' reason constants, mirrored from
#: :data:`trading.intelligence.PAPER_REASONS` rather than imported (they are
#: the same tuple; the read layer's copy stays the canonical one).
_PAPER_REASONS = intel.PAPER_REASONS

#: How far a converted entry-fill instant may precede the application's own
#: order-request clock before the conversion is refused. Broker and host clocks
#: are not synchronised, but a fill *before* its order is a contradiction; a
#: stale offset is the realistic cause.
_ORDER_CLOCK_TOLERANCE = timedelta(seconds=5)

#: model_meta keys that have carried a producing-model version.
_VERSION_KEYS = ("implementation_spec_version", "strategy_version", "version")


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and isfinite(float(value))


# --------------------------------------------------------------------------- #
# Excursions
# --------------------------------------------------------------------------- #
@dataclass
class ExcursionState:
    """Incremental MFE/MAE state for one trade, advanced one closed bar.

    ``observe`` is idempotent in the ways that matter to a restart: a bar at
    or before ``last_bar_utc`` is ignored, a missing minute is counted as a
    gap, and invalid price evidence (non-finite or inverted high/low) never
    advances the checkpoint. ``bars_to_*`` are minutes from the anchor time, so
    they survive restarts and gaps without renumbering.

    ``from_bar_utc`` is the first bar the measurement is *supposed* to cover
    (the signal's next minute for paper, ``floor(entry fill)`` for broker). A
    resumed row with no checkpoint counts every minute between that expected
    first bar and the first observed bar as a gap, so a late start is never
    mistaken for complete coverage.
    """

    direction: str
    entry: float
    entry_time: datetime
    last_bar_utc: datetime | None = None
    bars: int = 0
    gap_bars: int = 0
    mfe_price: float | None = None
    mae_price: float | None = None
    bars_to_mfe: int | None = None
    bars_to_mae: int | None = None
    #: First bar actually applied, retained for completeness checks.
    first_seen_utc: datetime | None = None
    #: The bar coverage is expected to begin at; defaults to ``entry_time``.
    from_bar_utc: datetime | None = None
    #: Opt-in per-bar distance path, used only by the backtester.
    record_path: bool = False
    path: list[list[float]] = field(default_factory=list)
    #: Opt-in raw ``[utc, high, low]`` history, used only for broker live
    #: tracking so finalization can discard bars that closed after the exit.
    record_raw: bool = False
    raw: list[list] = field(default_factory=list)

    @classmethod
    def from_outcome(cls, row, *, from_bar_utc: datetime | None = None,
                     record_raw: bool = False) -> "ExcursionState":
        raw: list[list] = []
        if record_raw and row.path_json:
            try:
                decoded = json.loads(row.path_json)
            except (TypeError, ValueError):
                decoded = []
            if isinstance(decoded, list):
                raw = [item for item in decoded
                       if isinstance(item, list) and len(item) == 3]
        anchor = row.entry_time_utc
        if row.environment == intel.ENV_BROKER \
                and row.entry_fill_time_utc is not None:
            # Minutes are counted from the fill's minute, not the fill instant:
            # the first eligible bar is the bar that opens at floor(fill), and
            # measuring from the instant would label it -1.
            anchor = row.entry_fill_time_utc.replace(second=0, microsecond=0)
        return cls(direction=row.direction, entry=float(row.entry),
                   entry_time=anchor, last_bar_utc=row.path_last_bar_utc,
                   bars=int(row.path_bars or 0), gap_bars=int(row.path_gap_bars or 0),
                   mfe_price=row.mfe_price, mae_price=row.mae_price,
                   bars_to_mfe=row.bars_to_mfe, bars_to_mae=row.bars_to_mae,
                   first_seen_utc=row.path_first_bar_utc,
                   from_bar_utc=from_bar_utc, record_raw=record_raw, raw=raw)

    def _minute(self, candle) -> int:
        return int((candle.t_utc - self.entry_time).total_seconds() // 60)

    def observe(self, candle: Candle) -> bool:
        """Apply one closed M1 candle; True when the state advanced."""
        if self.from_bar_utc is not None:
            if candle.t_utc < self.from_bar_utc:
                return False  # before the measurement window opens
        elif candle.t_utc <= self.entry_time:
            return False
        if self.last_bar_utc is not None:
            if candle.t_utc <= self.last_bar_utc:
                return False  # duplicate or out-of-order: idempotent no-op
            missing = int((candle.t_utc - self.last_bar_utc).total_seconds() // 60) - 1
        else:
            start = self.from_bar_utc or (self.entry_time + timedelta(minutes=1))
            missing = int((candle.t_utc - start).total_seconds() // 60)
        high, low = float(candle.high), float(candle.low)
        if not (isfinite(high) and isfinite(low)) or high < low:
            return False  # invalid price evidence: leave the checkpoint alone
        minute = self._minute(candle)
        if self.direction == "buy":
            favourable, adverse = high, low
            if self.mfe_price is None or favourable > self.mfe_price:
                self.mfe_price, self.bars_to_mfe = favourable, minute
            if self.mae_price is None or adverse < self.mae_price:
                self.mae_price, self.bars_to_mae = adverse, minute
        elif self.direction == "sell":
            favourable, adverse = low, high
            if self.mfe_price is None or favourable < self.mfe_price:
                self.mfe_price, self.bars_to_mfe = favourable, minute
            if self.mae_price is None or adverse > self.mae_price:
                self.mae_price, self.bars_to_mae = adverse, minute
        else:
            return False
        if missing > 0:
            self.gap_bars += missing
        if self.first_seen_utc is None:
            self.first_seen_utc = candle.t_utc
        self.last_bar_utc = candle.t_utc
        self.bars += 1
        if self.record_path:
            fav, adv = self.distances()
            # Integers/rounded floats keep a 12-hour path compact in TEXT.
            self.path.append([minute, round(fav, 6), round(adv, 6)])
        if self.record_raw:
            self.raw.append([candle.t_utc.isoformat(), round(high, 8),
                             round(low, 8)])
        return True

    def distances(self) -> tuple[float, float]:
        """(favourable, adverse) price distance from entry, non-negative."""
        if self.mfe_price is None or self.mae_price is None:
            return 0.0, 0.0
        if self.direction == "buy":
            return (max(0.0, self.mfe_price - self.entry),
                    max(0.0, self.entry - self.mae_price))
        if self.direction == "sell":
            return (max(0.0, self.entry - self.mfe_price),
                    max(0.0, self.mae_price - self.entry))
        return 0.0, 0.0


def excursion_r(direction: str, entry: float, mfe_price, mae_price,
                risk) -> tuple[float | None, float | None]:
    """``(mfe_r, mae_r)`` as non-negative magnitudes, or ``(None, None)``.

    A non-positive or missing risk distance cannot express R; the price
    excursions remain recorded, the R values stay unset rather than invented.
    """
    if mfe_price is None or mae_price is None or not _finite(risk) or risk <= 0:
        return None, None
    if direction == "buy":
        fav = mfe_price - entry
        adv = entry - mae_price
    elif direction == "sell":
        fav = entry - mfe_price
        adv = mae_price - entry
    else:
        return None, None
    return max(0.0, float(fav)) / float(risk), max(0.0, float(adv)) / float(risk)


def measure_excursions(direction: str, entry: float, entry_time: datetime,
                       candles) -> ExcursionState:
    """Run a fresh :class:`ExcursionState` over closed bars, in given order.

    Used by the backtest engine so a simulated trade's excursions and a live
    outcome's are measured by the same code. Bars are applied in the supplied
    order; duplicates are ignored by :meth:`ExcursionState.observe`.
    """
    state = ExcursionState(direction=direction, entry=float(entry),
                           entry_time=entry_time, record_path=True)
    for candle in candles:
        state.observe(candle)
    return state


# --------------------------------------------------------------------------- #
# Outcome row construction
# --------------------------------------------------------------------------- #
def _decoded_meta(signal) -> dict:
    raw = getattr(signal, "model_meta", "") or ""
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _meta_float(meta: dict, *keys) -> float | None:
    for key in keys:
        value = meta.get(key)
        if _finite(value):
            return float(value)
    return None


def _meta_time(meta: dict, *keys) -> datetime | None:
    for key in keys:
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            try:
                return datetime.fromisoformat(value)
            except ValueError:
                continue
    return None


def _strategy_version(meta: dict) -> str:
    for key in _VERSION_KEYS:
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _risk_points(entry, sl) -> float | None:
    if not (_finite(entry) and _finite(sl)):
        return None
    risk = abs(float(entry) - float(sl))
    return risk if risk > 0 else None


def outcome_fields_for_trade(trade, signal, *, environment: str) -> dict:
    """The metadata an outcome preserves, copied from stored rows only.

    Core signal columns win; a purge-candle field the signal leaves empty is
    filled from the model's own ``model_meta`` payload when that payload
    recorded it. Absent in both places stays None — nothing is reconstructed
    from prices or guessed from the model name.
    """
    meta = _decoded_meta(signal)
    purge_open = _meta_float(meta, "purge_candle_open", "purge_open")
    purge_high = _meta_float(meta, "purge_candle_high", "purge_high")
    purge_low = _meta_float(meta, "purge_candle_low", "purge_low")
    purge_time = signal.purge_time_ny or _meta_time(
        meta, "purge_candle_time_ny")
    return {
        "environment": environment,
        "state": STATE_OPEN,
        "fingerprint": trade.fingerprint or signal.fingerprint(),
        "setup_id": signal.setup_id or "",
        "signal_id": signal.id,
        "trade_id": trade.id,
        "asset": trade.asset or signal.asset,
        "direction": trade.direction,
        "model": signal.model or "",
        "strategy_version": _strategy_version(meta),
        "session_key": signal.session_primary or "",
        "session_keys": list(signal.session_keys or []),
        "liquidity_type": signal.liquidity_type or "",
        "liquidity_price": signal.liquidity_price
        if _finite(signal.liquidity_price) else None,
        "purge_grade": signal.purge_grade or "",
        "purge_candle_time_ny": purge_time,
        "purge_candle_open": purge_open,
        "purge_candle_high": purge_high,
        "purge_candle_low": purge_low,
        "cisd_tf": signal.cisd_tf or str(meta.get("cisd_timeframe") or ""),
        "cisd_confirm_time_ny": signal.cisd_confirm_time_ny,
        "fvg_direction": signal.fvg_direction or "",
        "fvg_lower": float(signal.fvg_lower) if _finite(signal.fvg_lower) else None,
        "fvg_upper": float(signal.fvg_upper) if _finite(signal.fvg_upper) else None,
        "fvg_formation_time_ny": signal.fvg_formation_time_ny,
        "model_meta": getattr(signal, "model_meta", "") or "{}",
        "entry_time_utc": signal.entry_time_utc,
        "order_time_utc": trade.requested_at_utc,
        "entry": float(trade.entry),
        "sl": float(trade.sl),
        "tp": float(trade.tp),
        "rr": float(signal.rr),
        "risk_points": _risk_points(trade.entry, trade.sl),
        "outcome": "OPEN",
        "pnl_r": 0.0,
        "bars_held": 0,
        "path_status": PATH_OPEN,
        "path_bars": 0,
        "path_gap_bars": 0,
    }


def _fill_msc(fills, *, last: bool = False) -> int | None:
    values = [int(fill["broker_time_msc"]) for fill in fills
              if isinstance(fill, dict) and isinstance(fill.get("broker_time_msc"), int)]
    if not values:
        return None
    return max(values) if last else min(values)


# --------------------------------------------------------------------------- #
# Broker clock -> UTC (A3)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class FillTimes:
    """Verified broker deal instants, plus why one could not be established."""

    entry_utc: datetime | None = None
    exit_utc: datetime | None = None
    offset_hours: float | None = None
    offset_source: str = ""
    entry_reason: str = ""
    exit_reason: str = ""


def verified_broker_offset() -> tuple[float | None, str]:
    """``(offset_hours, source)`` only when the broker clock was established.

    ``configured`` is the operator's ``MT5_SERVER_UTC_OFFSET`` pin, ``measured``
    is the live terminal's discovery. The unverified fallback is never returned:
    a guessed offset is exactly what must not be turned into a fill timestamp.
    """
    try:
        configured = tu.configured_server_utc_offset()
        if configured is not None:
            return float(configured), "configured"
        if tu.broker_offset_verified():
            return float(tu.server_utc_offset_hours()), "measured"
    except Exception:
        pass
    return None, ""


def broker_msc_to_utc(msc, offset_hours) -> datetime | None:
    """A broker ``time_msc`` value -> real naive UTC, or ``None`` if invalid.

    The epoch's *calendar* value is the server wall clock, so it is read back
    as UTC by :func:`trading.time_utils.utc_epoch_to_naive` and then shifted by
    the verified server offset. ``None`` for a missing/non-integer stamp or an
    unverified offset — never a fabricated timestamp.
    """
    if not isinstance(msc, int) or isinstance(msc, bool) or not _finite(offset_hours):
        return None
    try:
        broker_dt = tu.utc_epoch_to_naive(float(msc) / 1000.0)
        return tu.broker_to_utc(broker_dt, float(offset_hours))
    except (OverflowError, OSError, ValueError):
        return None


def broker_fill_times(entry_fills, exit_fills=None, *,
                      order_time: datetime | None = None) -> FillTimes:
    """Resolve the actual entry/exit fill instants from persisted deals.

    ``entry_fills`` is the exact set :func:`trading.intelligence.opening_fill_evidence`
    validated; ``exit_fills`` are the closing deals when finalizing. An entry
    instant that converts *before* the application's own order request (beyond
    a small clock-synchronisation tolerance) is refused as contradictory — the
    offset then cannot be the one that applied to this deal.
    """
    offset, source = verified_broker_offset()
    if offset is None:
        return FillTimes(entry_reason=PATH_REASON_UNVERIFIED_OFFSET,
                         exit_reason=PATH_REASON_UNVERIFIED_OFFSET)
    entry_msc = _fill_msc(entry_fills or ())
    if entry_msc is None:
        return FillTimes(offset_hours=offset, offset_source=source,
                         entry_reason=PATH_REASON_MISSING_ENTRY,
                         exit_reason=PATH_REASON_MISSING_ENTRY)
    entry_utc = broker_msc_to_utc(entry_msc, offset)
    if entry_utc is None:
        return FillTimes(offset_hours=offset, offset_source=source,
                         entry_reason=PATH_REASON_MISSING_ENTRY,
                         exit_reason=PATH_REASON_MISSING_ENTRY)
    if order_time is not None and entry_utc < order_time - _ORDER_CLOCK_TOLERANCE:
        return FillTimes(offset_hours=offset, offset_source=source,
                         entry_reason=PATH_REASON_ENTRY_BEFORE_ORDER,
                         exit_reason=PATH_REASON_ENTRY_BEFORE_ORDER)
    if exit_fills is None:
        return FillTimes(entry_utc=entry_utc, offset_hours=offset,
                         offset_source=source)
    exit_msc = _fill_msc(exit_fills, last=True)
    if exit_msc is None:
        return FillTimes(entry_utc=entry_utc, offset_hours=offset,
                         offset_source=source, exit_reason=PATH_REASON_MISSING_EXIT)
    exit_utc = broker_msc_to_utc(exit_msc, offset)
    if exit_utc is None:
        return FillTimes(entry_utc=entry_utc, offset_hours=offset,
                         offset_source=source, exit_reason=PATH_REASON_MISSING_EXIT)
    if exit_utc < entry_utc:
        return FillTimes(entry_utc=entry_utc, offset_hours=offset,
                         offset_source=source,
                         exit_reason=PATH_REASON_EXIT_BEFORE_ENTRY)
    return FillTimes(entry_utc=entry_utc, exit_utc=exit_utc, offset_hours=offset,
                     offset_source=source)


def _minute_floor(value: datetime) -> datetime:
    return value.replace(second=0, microsecond=0)


def expected_first_bar(row) -> datetime | None:
    """The first M1 bar a path must cover to be complete.

    Broker: ``floor(entry fill)`` — the bar that closes one minute later, i.e.
    the first bar closing strictly after the fill. Paper: one minute after the
    signal entry time, matching settlement eligibility. A broker row with no
    verified entry fill has no expected first bar (never the signal time).
    """
    if getattr(row, "environment", "") == intel.ENV_BROKER:
        fill = getattr(row, "entry_fill_time_utc", None)
        return _minute_floor(fill) if fill is not None else None
    if row.entry_time_utc is None:
        return None
    return row.entry_time_utc + timedelta(minutes=1)


def expected_last_bar(row) -> datetime | None:
    """The last M1 bar a path must cover to be complete, if known.

    Broker: ``floor(exit fill − 1 min)`` — the last bar closing at or before
    the actual close. Paper: the settlement bar itself. ``None`` when the exit
    boundary was not established.
    """
    if getattr(row, "environment", "") == intel.ENV_BROKER:
        fill = getattr(row, "exit_fill_time_utc", None)
        return _minute_floor(fill - timedelta(minutes=1)) if fill is not None else None
    return row.exit_time_utc


def _bar_eligible(row, candle) -> bool:
    """Does this closed bar fall inside the row's verified measurement window?"""
    if getattr(row, "environment", "") == intel.ENV_BROKER:
        entry = getattr(row, "entry_fill_time_utc", None)
        if entry is None:
            return False  # unanchored: signal time is not a substitute
        close = candle.t_utc + timedelta(minutes=1)
        if close <= entry:
            return False
        exit_fill = getattr(row, "exit_fill_time_utc", None)
        if exit_fill is not None and close > exit_fill:
            return False
        return True
    return row.entry_time_utc is not None and candle.t_utc > row.entry_time_utc


def _load_trade_signal(repo, trade_id: int):
    trade = repo.trades_by_ids([trade_id]).get(trade_id)
    if trade is None or trade.signal_id is None:
        return trade, None
    return trade, repo.signals_by_ids([trade.signal_id]).get(trade.signal_id)


def _set_excursion_columns(row, state: ExcursionState) -> None:
    row.mfe_price = state.mfe_price
    row.mae_price = state.mae_price
    row.bars_to_mfe = state.bars_to_mfe
    row.bars_to_mae = state.bars_to_mae
    row.mfe_r, row.mae_r = excursion_r(row.direction, float(row.entry),
                                       state.mfe_price, state.mae_price,
                                       row.risk_points)
    row.path_last_bar_utc = state.last_bar_utc
    row.path_first_bar_utc = state.first_seen_utc
    row.path_bars = state.bars
    row.path_gap_bars = state.gap_bars
    if state.record_raw:
        row.path_json = json.dumps(state.raw, separators=(",", ":")) \
            if state.raw else None


def _path_gap_reason(first_seen, expected_first, last_seen, expected_last,
                     bars: int, gap_bars: int) -> str:
    """The most specific reason a path is not complete (``""`` when it is)."""
    if bars == 0:
        return PATH_REASON_NO_ELIGIBLE_BARS
    if gap_bars > 0 or (expected_first is not None and first_seen != expected_first):
        return PATH_REASON_MISSING_BARS
    if expected_last is None:
        return PATH_REASON_MISSING_EXIT
    if last_seen != expected_last:
        return PATH_REASON_MISSING_LAST_BAR
    return ""


def _recalculated_state(row, bars) -> ExcursionState | None:
    """Replay retained raw bars under the row's current verified boundaries."""
    entry = row.entry_fill_time_utc
    if entry is None:
        return None
    start = _minute_floor(entry)
    state = ExcursionState(direction=row.direction, entry=float(row.entry),
                           entry_time=start, from_bar_utc=start,
                           record_raw=True)
    for item in bars:
        if not (isinstance(item, list) and len(item) == 3):
            continue
        try:
            when = datetime.fromisoformat(item[0])
            high, low = float(item[1]), float(item[2])
        except (TypeError, ValueError):
            continue
        candle = Candle(t_utc=when, t_ny=tu.utc_to_ny(when), open=high,
                        high=high, low=low, close=low)
        if not _bar_eligible(row, candle) or not state.observe(candle):
            continue
    return state


# --------------------------------------------------------------------------- #
# Paper
# --------------------------------------------------------------------------- #
def sync_paper_outcomes(repo, *, asset: str | None = None,
                        model: str | None = None) -> int:
    """Create missing outcomes for paper attempts; finalize settled ones.

    Restart recovery: a paper trade persisted before capture existed (or while
    the process was down) gets its outcome here. A trade that settled without
    an outcome is finalized with ``path_status=INCOMPLETE`` — its history was
    not observed, so no excursion claim is made. Idempotent: existing rows are
    left alone, and every write is keyed by the unique ``trade_id``.
    """
    created = 0
    for trade, signal in repo.execution_attempts_by_reason(_PAPER_REASONS,
                                                           asset=asset):
        if signal is None:
            continue
        if model is not None and (signal.model or "") != model:
            continue
        if trade.outcome not in (STATE_OPEN, "WIN", "LOSS"):
            continue
        if repo.trade_outcome_for_trade(trade.id) is not None:
            continue
        if trade.direction not in ("buy", "sell") \
                or not (_finite(trade.entry) and _finite(trade.sl)):
            continue
        fields = outcome_fields_for_trade(trade, signal,
                                          environment=intel.ENV_PAPER)
        row = repo.save_trade_outcome(fields)
        if row is None or row.id is None or row.trade_id != trade.id:
            continue
        if trade.outcome in ("WIN", "LOSS"):
            _finalize_paper_row(row, trade, observed_exit_bar=False)
        created += 1
    if created:
        repo.session.commit()
    return created


def finalize_paper_trade(repo, trade) -> bool:
    """Finalize the outcome for a paper trade settled on a closed bar.

    Called by the paper scanners immediately after ``close_paper_trade``.
    Creates the row when it is missing (a trade opened before capture was
    enabled), and is a no-op when the row is already ``CLOSED``.
    """
    row = repo.trade_outcome_for_trade(trade.id)
    if row is not None and row.state == STATE_CLOSED:
        return False
    if row is None:
        signal = None
        if trade.signal_id is not None:
            signal = repo.signals_by_ids([trade.signal_id]).get(trade.signal_id)
        if signal is None:
            return False
        row = repo.save_trade_outcome(outcome_fields_for_trade(
            trade, signal, environment=intel.ENV_PAPER))
    if row is None:
        return False
    if row.environment != intel.ENV_PAPER or row.trade_id != trade.id:
        return False
    _finalize_paper_row(row, trade, observed_exit_bar=True)
    repo.session.commit()
    return True


def _finalize_paper_row(row, trade, *, observed_exit_bar: bool) -> None:
    row.state = STATE_CLOSED
    row.outcome = trade.outcome
    row.exit_price = float(trade.exit_price) \
        if _finite(trade.exit_price) else None
    row.exit_time_utc = trade.exit_time_utc
    row.pnl_r = float(trade.pnl_r) if _finite(trade.pnl_r) else 0.0
    row.bars_held = int(trade.bars_held or 0)
    expected_first = expected_first_bar(row)
    expected_last = expected_last_bar(row)
    if not observed_exit_bar:
        reason = PATH_REASON_HISTORICAL
    else:
        reason = _path_gap_reason(row.path_first_bar_utc, expected_first,
                                  row.path_last_bar_utc, expected_last,
                                  int(row.path_bars or 0),
                                  int(row.path_gap_bars or 0))
    complete = (observed_exit_bar and expected_last is not None
                and reason == "")
    row.path_status = PATH_COMPLETE if complete else PATH_INCOMPLETE
    row.path_reason = PATH_REASON_COMPLETE if complete else reason
    row.finalized_at_utc = tu.now_utc()


# --------------------------------------------------------------------------- #
# Broker
# --------------------------------------------------------------------------- #
def _confirmed_claims(repo, items) -> dict[int, list]:
    """Trades claimed by one or more independently evidenced positions.

    A claim is a verified closure or a clean OPEN position whose persisted
    opening deals prove an exact VWAP for an attempted (non-paper) execution.
    More than one claim for a trade is ambiguity, not a winner to be picked.
    """
    claims: dict[int, list] = {}
    for item in items:
        trade_id = item.trade_id
        if trade_id is None:
            continue
        trade, _signal = _load_trade_signal(repo, trade_id)
        if trade is None or trade.reason in _PAPER_REASONS:
            continue
        if item.fills is not None:
            claims.setdefault(trade_id, []).append(item)
            continue
        if item.state != STATE_OPEN or item.details.get("issues"):
            continue
        if trade.status not in ("SENT", "FAILED"):
            continue
        if intel.opening_fill_evidence(item.details, trade,
                                       item.position_identifier) is None:
            continue
        claims.setdefault(trade_id, []).append(item)
    return claims


def _mark_ambiguous(row) -> bool:
    """Hold an OPEN row for investigation; True when anything changed."""
    if row.state != STATE_OPEN:
        return False
    if row.path_status == PATH_INCOMPLETE \
            and row.path_reason == PATH_REASON_AMBIGUOUS_CLAIMS:
        return False
    row.path_status = PATH_INCOMPLETE
    row.path_reason = PATH_REASON_AMBIGUOUS_CLAIMS
    return True


def sync_broker_outcomes(repo) -> int:
    """Create/finalize broker outcomes from reconciliation evidence.

    Only position observations are read. A submission the broker merely
    accepted (``ACCEPTED``/``FILLED`` order state) is not a position and
    creates nothing. An OPEN row becomes an outcome only when it is clean
    (no issues), linked to exactly one trade, and its persisted opening deals
    prove an exact volume-weighted entry. A CLOSED row finalizes only through
    the Phase 2 validator; incomplete or contradictory evidence leaves an
    existing OPEN outcome open — never a fabricated close.

    The entry fill is converted to UTC only with a verified broker offset; an
    outcome created before the offset was verified is anchored later, but only
    while it has observed no bars. Rows whose path was already measured from
    an unverified clock are marked ``INCOMPLETE`` and never rewritten.

    Two independently evidenced positions claiming one trade are ambiguous:
    nothing is created from either claim, and an existing OPEN row is held with
    ``path_reason=ambiguous_broker_claims`` without letting one claimant's
    prices replace another's. A paper-reason attempt never owns a broker
    outcome, whether its position looks open or closed.

    Returns the number of rows created, finalized or re-anchored. Idempotent
    across repeated reconciliation passes and restarts.
    """
    items = intel.broker_position_evidence(repo)
    claims = _confirmed_claims(repo, items)
    changed = 0
    for item in items:
        trade_id = item.trade_id
        if trade_id is None:
            continue
        row = repo.trade_outcome_for_trade(trade_id)
        ambiguous = len(claims.get(trade_id, ())) > 1
        if item.fills is not None:
            trade, signal = _load_trade_signal(repo, trade_id)
            if trade is None or signal is None:
                continue
            if trade.reason in _PAPER_REASONS:
                continue  # a paper attempt is never a broker outcome
            if ambiguous:
                if row is not None and row.environment == intel.ENV_BROKER \
                        and _mark_ambiguous(row):
                    changed += 1
                continue
            if row is None:
                row = repo.save_trade_outcome(outcome_fields_for_trade(
                    trade, signal, environment=intel.ENV_BROKER))
                if row is None or row.trade_id != trade_id:
                    continue
            if row.environment != intel.ENV_BROKER or row.state == STATE_CLOSED:
                continue
            _finalize_broker_row(row, item, trade)
            changed += 1
            continue
        if item.state != STATE_OPEN or item.details.get("issues"):
            continue
        trade, signal = _load_trade_signal(repo, trade_id)
        if trade is None or signal is None:
            continue
        # Only an attempted broker execution can own a position. FAILED is
        # admitted because a rejected-looking send can still have filled
        # (Phase 2 counts such positions when the evidence proves them);
        # SKIPPED paper/alert-only attempts never can.
        if trade.status not in ("SENT", "FAILED") \
                or trade.reason in _PAPER_REASONS:
            continue
        opening = intel.opening_fill_evidence(item.details, trade,
                                              item.position_identifier)
        if opening is None:
            continue
        if ambiguous:
            if row is not None and row.environment == intel.ENV_BROKER \
                    and _mark_ambiguous(row):
                changed += 1
            continue
        entry_vwap, entry_fills = opening
        if row is None:
            times = broker_fill_times(entry_fills,
                                      order_time=trade.requested_at_utc)
            fields = outcome_fields_for_trade(trade, signal,
                                              environment=intel.ENV_BROKER)
            fields.update(
                state=STATE_OPEN,
                account_key=item.account_key or "",
                position_identity=str(item.position_identifier),
                entry=entry_vwap,
                risk_points=_risk_points(trade.entry, trade.sl),
                entry_fill_msc=_fill_msc(entry_fills),
                entry_fill_time_utc=times.entry_utc,
                broker_offset_hours=times.offset_hours,
                broker_offset_source=times.offset_source or None,
                path_status=PATH_OPEN,
                path_reason="" if times.entry_utc is not None
                else times.entry_reason,
            )
            row = repo.save_trade_outcome(fields)
            if row is not None and row.trade_id == trade_id:
                changed += 1
            continue
        # Existing OPEN row: correct the anchor only when no bar was tracked
        # under a possibly wrong clock; never rewrite observed evidence.
        if row.environment != intel.ENV_BROKER or row.state != STATE_OPEN:
            continue
        if row.path_reason == PATH_REASON_AMBIGUOUS_CLAIMS \
                and int(row.path_bars or 0) == 0 \
                and str(row.position_identity or "") == str(item.position_identifier):
            # The competing claim is gone and the sole survivor is the position
            # this row names, so the investigation is resolved. A row with bars
            # already measured keeps the marker: their provenance spans the
            # period when conflicting claims existed.
            row.path_reason = ""
            row.path_status = PATH_OPEN
            changed += 1
        if row.position_identity \
                and str(row.position_identity) != str(item.position_identifier):
            # The sole remaining claimant is a different position from the one
            # this row was created for: never mix their evidence silently.
            if _mark_ambiguous(row):
                changed += 1
            continue
        if int(row.path_bars or 0) > 0:
            if row.entry_fill_time_utc is None \
                    and (row.path_status != PATH_INCOMPLETE
                         or row.path_reason != PATH_REASON_UNANCHORED):
                row.path_status = PATH_INCOMPLETE
                row.path_reason = PATH_REASON_UNANCHORED
                changed += 1
            continue
        if _anchor_open_row(row, trade, entry_vwap, entry_fills,
                            item.position_identifier):
            changed += 1
    if changed:
        repo.session.commit()
    return changed


def _anchor_open_row(row, trade, entry_vwap, entry_fills, identifier) -> bool:
    """Anchor an unobserved OPEN broker row on its actual fill; True if changed.

    A row may only be anchored by the position it already names. A different
    sole claimant is not silently substituted: the row is held ambiguous until
    an operator resolves which position the trade belongs to.
    """
    if row.entry_fill_time_utc is not None:
        return False
    if row.position_identity and str(row.position_identity) != str(identifier):
        return _mark_ambiguous(row)
    times = broker_fill_times(entry_fills, order_time=trade.requested_at_utc)
    before = (row.entry_fill_msc, row.entry_fill_time_utc,
              row.broker_offset_hours, row.broker_offset_source, row.path_reason,
              row.path_status, float(row.entry) if _finite(row.entry) else None)
    row.entry = float(entry_vwap)
    row.entry_fill_msc = _fill_msc(entry_fills)
    row.entry_fill_time_utc = times.entry_utc
    row.broker_offset_hours = times.offset_hours
    row.broker_offset_source = times.offset_source or None
    if row.path_reason == PATH_REASON_AMBIGUOUS_CLAIMS:
        # The competing claim is gone and this is the position the row names:
        # the investigation is resolved. Never do this for a row with bars
        # already measured (the caller only reaches here when path_bars == 0).
        row.path_status = PATH_OPEN
    row.path_reason = "" if times.entry_utc is not None else times.entry_reason
    after = (row.entry_fill_msc, row.entry_fill_time_utc,
             row.broker_offset_hours, row.broker_offset_source, row.path_reason,
             row.path_status, float(row.entry))
    return before != after


def _finalize_broker_row(row, item, trade) -> None:
    fills = item.fills
    record = fills.record
    pnl_r = float(record.pnl_r)
    times = broker_fill_times(fills.entry_fills, fills.exit_fills,
                             order_time=trade.requested_at_utc)
    row.state = STATE_CLOSED
    row.outcome = "WIN" if pnl_r > 0 else "LOSS" if pnl_r < 0 else "FLAT"
    row.account_key = item.account_key or ""
    row.position_identity = str(item.position_identifier)
    row.entry = float(fills.entry_vwap)
    row.exit_price = float(fills.exit_vwap)
    row.pnl_r = pnl_r
    row.risk_points = float(fills.risk)
    row.entry_fill_msc = _fill_msc(fills.entry_fills)
    row.exit_fill_msc = _fill_msc(fills.exit_fills, last=True)
    row.entry_fill_time_utc = times.entry_utc
    row.exit_fill_time_utc = times.exit_utc
    row.broker_offset_hours = times.offset_hours
    row.broker_offset_source = times.offset_source or None
    # The distinct exit instant exists only under a verified offset; without
    # one it stays NULL rather than being replaced by the signal or order time.
    row.exit_time_utc = times.exit_utc
    row.money_profit = record.money_profit
    row.money_commission = record.money_commission
    row.money_swap = record.money_swap
    row.money_fee = record.money_fee
    row.path_status, row.path_reason = _finalize_broker_path(row, times)
    row.finalized_at_utc = tu.now_utc()


def _finalize_broker_path(row, times: FillTimes) -> tuple[str, str]:
    """Recompute the path under the verified close and grade its completeness.

    Bars retained in ``path_json`` are replayed with eligibility bounded by the
    actual fill instants, so any bar processed between the real exit and its
    detection is dropped instead of inflating MFE/MAE. Finalized rows are never
    revisited; a row with no retained history keeps what it observed and is
    explicitly ``INCOMPLETE``.
    """
    if times.entry_utc is None:
        return PATH_INCOMPLETE, times.entry_reason
    if times.exit_utc is None:
        # A refused/missing exit boundary is more specific than "no history":
        # it says why the window could not be closed at all.
        return PATH_INCOMPLETE, times.exit_reason or PATH_REASON_MISSING_EXIT
    raw: list = []
    if row.path_json:
        try:
            decoded = json.loads(row.path_json)
        except (TypeError, ValueError):
            decoded = []
        if isinstance(decoded, list):
            raw = decoded
    if not raw:
        if int(row.path_bars or 0) > 0:
            # A2-era row measured from an unverified clock: keep, never relabel.
            return PATH_INCOMPLETE, PATH_REASON_UNANCHORED
        return PATH_INCOMPLETE, PATH_REASON_HISTORICAL
    state = _recalculated_state(row, raw)
    if state is None:
        return PATH_INCOMPLETE, times.entry_reason
    _set_excursion_columns(row, state)
    expected_first = expected_first_bar(row)
    expected_last = expected_last_bar(row)
    if times.exit_utc is None:
        return PATH_INCOMPLETE, times.exit_reason or PATH_REASON_MISSING_EXIT
    reason = _path_gap_reason(state.first_seen_utc, expected_first,
                              state.last_bar_utc, expected_last,
                              state.bars, state.gap_bars)
    if reason:
        return PATH_INCOMPLETE, reason
    return PATH_COMPLETE, PATH_REASON_COMPLETE


# --------------------------------------------------------------------------- #
# Passive closed-M1-bar tracking
# --------------------------------------------------------------------------- #
def observe_candles(repo, asset: str, candles) -> int:
    """Apply closed M1 bars, in time order, to every OPEN outcome of ``asset``.

    Each outcome has its own :class:`ExcursionState`; overlap on one asset is
    therefore fully independent. Duplicate/out-of-order bars are no-ops and
    missing minutes become an explicit ``INCOMPLETE`` path. A broker row is
    measured only from its verified entry fill, and only on bars that closed
    after that fill and at or before its verified close; without an anchor it
    is left untouched rather than tracked from signal time. Returns the number
    of (outcome, bar) applications that changed state.
    """
    rows = list(repo.open_trade_outcomes(asset=asset))
    if not rows:
        return 0
    states = {}
    for row in rows:
        if row.path_reason == PATH_REASON_AMBIGUOUS_CLAIMS:
            continue  # competing position claims: do not advance either one
        broker = row.environment == intel.ENV_BROKER
        first = expected_first_bar(row)
        if broker and first is None:
            continue  # unanchored broker row: never substitute signal time
        states[row.id] = ExcursionState.from_outcome(
            row, from_bar_utc=first, record_raw=broker)
    if not states:
        return 0
    applied = 0
    for candle in sorted(candles, key=lambda c: c.t_utc):
        for row in rows:
            state = states.get(row.id)
            if state is None or not _bar_eligible(row, candle):
                continue
            if state.observe(candle):
                applied += 1
    for row in rows:
        state = states.get(row.id)
        if state is None:
            continue
        _set_excursion_columns(row, state)
        if row.path_status == PATH_OPEN and state.gap_bars > 0:
            row.path_status = PATH_INCOMPLETE
            row.path_reason = PATH_REASON_MISSING_BARS
    if applied:
        repo.session.commit()
    return applied


# --------------------------------------------------------------------------- #
# Failure-isolated facade
# --------------------------------------------------------------------------- #
class OutcomeCapture:
    """Passive capture entry points for the runner and the paper scanners.

    Every method is a no-op unless ``trade_outcome_capture_enabled`` is set,
    and every operation runs on a session of its own: a capture failure is
    contained, rolled back (by simply closing that session) and logged, and
    can never abort the caller's signal, order or settlement work.
    """

    def __init__(self, repo, settings):
        self.repo = repo
        self.settings = settings
        self.enabled = bool(getattr(settings, "trade_outcome_capture_enabled", False))

    def _own_repo(self):
        bind = self.repo.session.get_bind()
        from database.repository import Repository
        return Repository(settings=self.repo.settings, engine=bind)

    def _safe(self, label: str, operation) -> int:
        if not self.enabled:
            return 0
        try:
            repo = self._own_repo()
        except Exception as exc:  # a session cannot be built: capture is off
            self._report(label, exc)
            return 0
        try:
            return int(operation(repo) or 0)
        except Exception as exc:
            try:
                repo.session.rollback()
            except Exception:
                pass
            self._report(label, exc)
            return 0
        finally:
            try:
                repo.close()
            except Exception:
                pass

    def _report(self, label: str, exc: Exception) -> None:
        """Record a capture failure on its own session, never the caller's.

        ``Repository.log_event`` commits. Logging through ``self.repo`` would
        therefore commit whatever the caller had pending, turning a contained
        capture failure into a transaction the caller never asked for. The new
        session makes the event atomic on its own; if the database is the thing
        that failed (or the caller holds SQLite's write lock), the warning still
        reaches the process log.
        """
        message = (f"{label} failed ({type(exc).__name__}: {exc}); "
                   "capture skipped")
        try:
            repo = self._own_repo()
            try:
                repo.log_event("WARN", "trade_outcomes", message)
                return
            finally:
                repo.close()
        except Exception:
            pass
        try:  # diagnostics survive even when the evidence store is unreachable
            _LOG.warning("trade_outcomes: %s", message)
        except Exception:
            pass  # evidence capture must never take a session down

    # ---- entry points --------------------------------------------------- #
    def observe(self, asset: str, candles) -> int:
        candles = list(candles)
        return self._safe("path update",
                          lambda repo: observe_candles(repo, asset, candles))

    def observe_one(self, asset: str, candle) -> int:
        return self._safe("path update",
                          lambda repo: observe_candles(repo, asset, [candle]))

    def sync_broker(self) -> int:
        return self._safe("broker outcome sync", sync_broker_outcomes)

    def sync_paper(self, *, asset: str | None = None,
                   model: str | None = None) -> int:
        return self._safe("paper outcome sync",
                          lambda repo: sync_paper_outcomes(repo, asset=asset,
                                                           model=model))

    def finalize_paper(self, trade) -> int:
        return self._safe("paper outcome finalize",
                          lambda repo: finalize_paper_trade(repo, trade))
