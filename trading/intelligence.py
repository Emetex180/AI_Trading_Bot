"""Phase 2 read layer: trustworthy closed trades per environment (Task 2).

Normalizes each existing data source - separately, never mixed - into the
:class:`trading.performance.ClosedTrade` contract, with an explicit accounting
of everything examined and excluded. Read-only throughout: this module issues
SELECTs only, never writes Trade rows or broker observations, and never feeds
back into approval or execution (the intelligence layer is advisory).

Environment identification (decision D6 - read-only derivation, no new column)
------------------------------------------------------------------------------
* ``paper``: execution attempts recorded by the paper-forward executors
  (their exact ``reason`` constants). A paper record is *completed* only when
  ``outcome`` is WIN/LOSS with an exit time and finite ``pnl_r`` - today only
  Model 3's settler writes those; Model 2 paper rows arrive unsettled and are
  excluded as such, never settled here. Alert-only SKIPPED rows from live
  scanners are out of scope for every source below: they were never executed.
* ``broker``: positions the Phase 1 reconciler *proved* CLOSED from broker
  deal evidence, cleanly linked to exactly one application trade, with no
  outstanding reconciliation issues. Broker account type (demo vs real) is
  not recorded anywhere and is therefore never guessed: every broker record
  is simply "broker-executed, account type unknown".
* ``backtest``: ``backtest_trades`` rows of completed simulated trades. The
  ``pnl`` column stores **R** (``backtesting.engine`` maps ``pnl_r`` into it),
  never money - records carry it as ``pnl_r`` and nothing here invents money
  P&L. Model attribution comes from each run's ``params_json``; legacy runs
  without it are labeled unattributed (``model == ""``) per decision D7.

Forward records (paper, broker) preserve the **stored** signal attribution -
model, asset and ``session_primary`` exactly as written at signal time.
Historical sessions are never re-derived under today's rules. The one
exception is backtests, which have no stored session: their key is derived
with the identical two calls the backtest engine used for its stored
``by_session`` summaries, keeping Task 2 records consistent with them.

Broker R reconstruction
-----------------------
For a verified-closed position the persisted evidence is: the opening fills
on the linked submission observation, the position's ``closing_deal``, the
trade row's planned geometry (entry/SL), and the reconciler's issue list.
Achieved R = direction sign x (closing price - volume-weighted opening
price) / |planned entry - SL|, aggregated over **all** opening fills of the
position (partial entry fills included). Anything the evidence cannot prove
is excluded, including: netting evidence (INOUT/OUT_BY deals or a position
linked to several trades), partial closes (only the final closing deal is
persisted, so an earlier partial close makes the volumes disagree), missing
or inconsistent deal evidence, and duplicate positions claiming one trade.
Broker deal timestamps are broker-server clock readings retained unconverted
by Phase 1; they are **not** turned into UTC here (that would invent a
conversion) - broker records carry the signal's stored entry time and
``exit_time=None``, so deterministic ordering uses entry time.

Every examined candidate ends as exactly one record or one counted exclusion
with a stable reason string: ``considered == len(records) + excluded_total``.
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from trading import sessions as sess
from trading import time_utils as tu
from trading.performance import ClosedTrade

__all__ = [
    "ENV_PAPER", "ENV_BROKER", "ENV_BACKTEST",
    "PAPER_REASONS", "KNOWN_MODELS",
    "ExclusionSummary", "NormalizedTrades",
    "paper_closed_trades", "broker_closed_trades", "backtest_closed_trades",
]

ENV_PAPER = "paper"
ENV_BROKER = "broker"
ENV_BACKTEST = "backtest"

#: Exact `reason` constants of the paper-forward executors
#: (trading.model2_paper.Model2PaperExecutor / trading.model3_paper.
#: Model3PaperExecutor). Mirrored here so this read layer stays import-light;
#: tests assert the mirror matches the executors.
PAPER_REASONS = (
    "model2_paper_forward_test_no_broker_order",
    "model3_paper_forward_test_no_broker_order",
)

KNOWN_MODELS = ("MODEL_1", "MODEL_2", "MODEL_3")

# MT5 deal entry codes (ENUM_DEAL_ENTRY): 0 IN, 1 OUT, 2 INOUT, 3 OUT_BY.
_ENTRY_IN = 0
_ENTRY_OUT = 1
_NETTING_ENTRIES = (2, 3)


@dataclass(frozen=True)
class ExclusionSummary:
    """How many examined candidates were excluded for one stated reason."""

    reason: str
    count: int


@dataclass(frozen=True)
class NormalizedTrades:
    """Closed-trade records from ONE environment, plus exclusion accounting.

    ``considered`` counts every candidate examined in scope, so
    ``considered == len(records) + excluded_total``. Exclusions are sorted by
    reason for deterministic display and comparison.
    """

    environment: str
    records: tuple[ClosedTrade, ...]
    exclusions: tuple[ExclusionSummary, ...]
    considered: int

    @property
    def excluded_total(self) -> int:
        return sum(e.count for e in self.exclusions)

    @property
    def reason_counts(self) -> dict[str, int]:
        return {e.reason: e.count for e in self.exclusions}


def _finish(environment: str, records: list[ClosedTrade], considered: int,
            reasons: Counter) -> NormalizedTrades:
    return NormalizedTrades(
        environment=environment,
        records=tuple(records),
        exclusions=tuple(ExclusionSummary(reason=r, count=c)
                         for r, c in sorted(reasons.items()) if c),
        considered=considered,
    )


def _validate_model(model: str | None) -> None:
    if model is not None and model not in KNOWN_MODELS:
        raise ValueError(f"unknown model {model!r}; expected one of {KNOWN_MODELS}")


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


# --------------------------------------------------------------------------- #
# Paper (simulated fills - never presented as broker performance)
# --------------------------------------------------------------------------- #
def paper_closed_trades(repo, model: str | None = None) -> NormalizedTrades:
    """Completed paper-forward trades, optionally restricted to one model.

    Completed means the paper settler recorded WIN/LOSS with an exit time and
    finite ``pnl_r``. Unsettled Model 2 paper rows, still-open rows and
    incomplete outcomes are excluded with reasons - settlement is never
    performed here. Duplicate settled rows for one fingerprint keep the
    earliest trade id; the rest are excluded as duplicates.
    """
    _validate_model(model)
    reasons: Counter = Counter()
    considered = 0
    settled: list[tuple[int, str, ClosedTrade]] = []  # (trade id, fingerprint, record)

    for trade, signal in repo.execution_attempts_by_reason(PAPER_REASONS):
        if signal is None:
            considered += 1
            reasons["paper_missing_signal"] += 1
            continue
        if model is not None and signal.model != model:
            continue  # out of scope for this call - not examined records
        considered += 1
        if trade.outcome == "OPEN":
            reasons["paper_still_open"] += 1
            continue
        if trade.outcome not in ("WIN", "LOSS"):
            reasons["paper_not_settled"] += 1
            continue
        if trade.exit_time_utc is None or not _finite(trade.pnl_r):
            reasons["paper_outcome_incomplete"] += 1
            continue
        settled.append((trade.id, trade.fingerprint or "", ClosedTrade(
            pnl_r=float(trade.pnl_r),
            entry_time=signal.entry_time_utc,
            exit_time=trade.exit_time_utc,
            asset=trade.asset or signal.asset,
            session_key=signal.session_primary,
            direction=trade.direction,
            model=signal.model,
            environment=ENV_PAPER,
        )))

    records: list[ClosedTrade] = []
    seen_fingerprints: set[str] = set()
    for trade_id, fingerprint, record in settled:  # repo order: trade id asc
        key = fingerprint or f"trade:{trade_id}"
        if key in seen_fingerprints:
            reasons["duplicate_paper_record"] += 1
            continue
        seen_fingerprints.add(key)
        records.append(record)
    return _finish(ENV_PAPER, records, considered, reasons)


# --------------------------------------------------------------------------- #
# Broker (verified CLOSED-position evidence; account type unknown)
# --------------------------------------------------------------------------- #
def _decimal(value) -> Decimal | None:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def broker_closed_trades(repo) -> NormalizedTrades:
    """Closed trades reconstructed from verified broker position evidence.

    One record per proven-closed, cleanly linked, single-trade position with
    complete deal evidence (see module docstring for the reconstruction and
    every exclusion gate). Records are ordered by (account scope, position
    id) - the repository's observation order - for determinism.
    """
    reasons: Counter = Counter()
    positions = repo.all_broker_observations(kind="position")
    submissions = {(row.account_key, row.record_key): (row.details or {})
                   for row in repo.all_broker_observations(kind="submission")}

    # Pass 1: evidence gates that need no joins.
    candidates = []  # (position row, trade_id, [references])
    for row in positions:
        details = row.details or {}
        if details.get("state") != "CLOSED":
            reasons["position_not_closed"] += 1
            continue
        if details.get("issues"):
            reasons["position_has_issues"] += 1
            continue
        links = details.get("links") or {}
        linked = {tid for tid in links.values() if tid is not None}
        if not linked:
            reasons["position_not_linked"] += 1
            continue
        if len(linked) > 1:
            reasons["position_multiple_links"] += 1
            continue
        trade_id = next(iter(linked))
        refs = [ref for ref, tid in links.items() if tid == trade_id]
        candidates.append((row, int(trade_id), refs))

    trades = repo.trades_by_ids([tid for _, tid, _ in candidates])
    signals = repo.signals_by_ids(
        [t.signal_id for t in trades.values() if t.signal_id is not None])

    # Pass 2: per-candidate reconstruction from actual deal evidence.
    produced: list[tuple[int, ClosedTrade]] = []  # (trade_id, record)
    for row, trade_id, refs in candidates:
        record, reason = _reconstruct_broker(row, refs, submissions,
                                             trades.get(trade_id), signals)
        if record is None:
            reasons[reason] += 1
        else:
            produced.append((trade_id, record))

    # One trade claimed by two proven positions is ambiguous evidence:
    # exclude every claimant rather than guess which position was real.
    by_trade: Counter = Counter(tid for tid, _ in produced)
    records = [rec for tid, rec in produced if by_trade[tid] == 1]
    reasons["duplicate_broker_record"] += sum(
        1 for tid, _ in produced if by_trade[tid] > 1)

    return _finish(ENV_BROKER, records, len(positions), reasons)


def _money_sums(deals):
    """Per-field money totals, or all-None unless every deal reported all four.

    Task 3 evidence is summed verbatim per deal (never derived from R).
    Any missing/non-finite field on any deal makes the whole position's
    money unavailable - partial sums are never presented as results.
    """
    totals = {"money_profit": 0.0, "money_commission": 0.0,
              "money_swap": 0.0, "money_fee": 0.0}
    for deal in deals:
        for source, target in (("profit", "money_profit"),
                               ("commission", "money_commission"),
                               ("swap", "money_swap"), ("fee", "money_fee")):
            value = deal.get(source)
            if not _finite(value):
                return (None, None, None, None)
            totals[target] += float(value)
    return (totals["money_profit"], totals["money_commission"],
            totals["money_swap"], totals["money_fee"])


def _finish_broker(trade, signal, details, in_deals, out_deals, risk):
    """Validate one assembled deal set and build the broker record.

    Shared by both evidence generations. Volume accounting is exact
    (``Decimal`` over the reported values): opening volume beyond closing
    volume means an unpersisted partial close existed
    (``partial_close_evidence_incomplete``); any other imbalance is
    inconsistent evidence. Money fields attach only when complete.
    """
    deals = in_deals + out_deals
    symbols = {deal.get("symbol") for deal in deals}
    if len(symbols) != 1 or not next(iter(symbols)):
        return None, "deal_evidence_inconsistent"
    symbol = next(iter(symbols))
    if trade.symbol and trade.symbol != symbol:
        return None, "deal_evidence_inconsistent"

    in_volume = Decimal(0)
    in_weighted = Decimal(0)
    for deal in in_deals:
        volume, price = _decimal(deal.get("volume")), _decimal(deal.get("price"))
        if volume is None or price is None or volume <= 0 or price <= 0 \
                or deal.get("direction") != trade.direction:
            return None, "deal_evidence_inconsistent"
        in_volume += volume
        in_weighted += price * volume
    out_volume = Decimal(0)
    out_weighted = Decimal(0)
    for deal in out_deals:
        volume, price = _decimal(deal.get("volume")), _decimal(deal.get("price"))
        if volume is None or price is None or volume <= 0 or price <= 0 \
                or deal.get("direction") == trade.direction:
            return None, "deal_evidence_inconsistent"
        out_volume += volume
        out_weighted += price * volume
    if in_volume > out_volume:
        return None, "partial_close_evidence_incomplete"
    if in_volume != out_volume:
        return None, "deal_evidence_inconsistent"
    last_open = details.get("last_open") or {}
    open_volume = _decimal(last_open.get("volume")) if last_open else None
    if last_open and open_volume is not None and open_volume != in_volume:
        return None, "deal_evidence_inconsistent"

    entry_vwap = float(in_weighted / in_volume)
    exit_vwap = float(out_weighted / out_volume)
    sign = 1.0 if trade.direction == "buy" else -1.0
    money_profit, money_commission, money_swap, money_fee = _money_sums(deals)
    return ClosedTrade(
        pnl_r=sign * (exit_vwap - entry_vwap) / risk,
        entry_time=signal.entry_time_utc,
        exit_time=None,  # broker clock retained unconverted by Phase 1; never invented
        asset=trade.asset or signal.asset,
        session_key=signal.session_primary,
        direction=trade.direction,
        model=signal.model,
        environment=ENV_BROKER,
        money_profit=money_profit,
        money_commission=money_commission,
        money_swap=money_swap,
        money_fee=money_fee,
    ), None


def _reconstruct_from_persisted(trade, signal, details, ident, deals, risk):
    """Reconstruct from a Task 3 position's complete persisted deal list.

    Because every deal of the position is retained, partial closes are
    provable here (volume accounting in :func:`_finish_broker` decides);
    netting entries still exclude the position outright.
    """
    if any(str(deal.get("position")) != ident for deal in deals):
        return None, "deal_evidence_inconsistent"
    in_deals: list[dict] = []
    out_deals: list[dict] = []
    for deal in deals:
        if deal.get("entry") in _NETTING_ENTRIES:
            return None, "netting_deal_evidence"
        if deal.get("entry") == _ENTRY_IN:
            in_deals.append(deal)
        elif deal.get("entry") == _ENTRY_OUT:
            out_deals.append(deal)
        else:
            return None, "deal_evidence_inconsistent"
    if not in_deals:
        return None, "opening_deals_missing"
    if not out_deals:
        return None, "deal_evidence_inconsistent"
    closing = details.get("closing_deal")
    if isinstance(closing, dict) and closing.get("ticket") is not None:
        if str(closing["ticket"]) not in {str(d.get("ticket")) for d in out_deals}:
            return None, "deal_evidence_inconsistent"
    return _finish_broker(trade, signal, details, in_deals, out_deals, risk)


def _reconstruct_broker(row, refs, submissions, trade, signals):
    """(ClosedTrade, None) or (None, exclusion reason) for one candidate.

    Two evidence generations, one validator: Task 3 rows persist the
    position's complete deal list (preferred, partial closes provable);
    older rows assemble opening fills from the submission observation plus
    the single persisted closing deal, under which partial closes remain
    unprovable and excluded, exactly as before Task 5.
    """
    details = row.details or {}
    if trade is None:
        return None, "linked_trade_missing"
    signal = signals.get(trade.signal_id) if trade.signal_id is not None else None
    if signal is None:
        return None, "linked_signal_missing"
    if trade.direction not in ("buy", "sell"):
        return None, "deal_evidence_inconsistent"
    if not (_finite(trade.entry) and _finite(trade.sl)):
        return None, "invalid_risk_geometry"
    risk = abs(float(trade.entry) - float(trade.sl))
    if risk <= 0:
        return None, "invalid_risk_geometry"

    ident = row.record_key
    persisted = details.get("deals")
    if isinstance(persisted, list) and persisted \
            and all(isinstance(deal, dict) for deal in persisted):
        return _reconstruct_from_persisted(trade, signal, details, ident,
                                           persisted, risk)

    in_deals: list[dict] = []
    out_by_ticket: dict[str, dict] = {}
    for ref in refs:
        submission = submissions.get((row.account_key, ref))
        if submission is None:
            return None, "opening_deals_missing"
        for deal in submission.get("deals") or []:
            if deal.get("position") != ident:
                continue
            if deal.get("entry") in _NETTING_ENTRIES:
                return None, "netting_deal_evidence"
            if deal.get("entry") == _ENTRY_IN:
                in_deals.append(deal)
            elif deal.get("entry") == _ENTRY_OUT:
                ticket = str(deal.get("ticket"))
                prior = out_by_ticket.get(ticket)
                if prior is not None and prior != deal:
                    return None, "deal_evidence_inconsistent"
                out_by_ticket[ticket] = deal
    if not in_deals:
        return None, "opening_deals_missing"

    closing = details.get("closing_deal")
    if not isinstance(closing, dict) or not _finite(closing.get("price")) \
            or not _finite(closing.get("volume")):
        return None, "deal_evidence_inconsistent"
    if str(closing.get("position")) != ident:
        return None, "deal_evidence_inconsistent"
    ticket = str(closing.get("ticket"))
    prior = out_by_ticket.get(ticket)
    if prior is not None and prior != closing:
        return None, "deal_evidence_inconsistent"
    out_by_ticket[ticket] = closing
    if len(out_by_ticket) > 1:
        # An earlier partial close would leave further OUT deals; only the
        # final one is persisted, so multiple OUT tickets mean the persisted
        # evidence cannot be the whole story.
        return None, "partial_close_evidence_incomplete"

    return _finish_broker(trade, signal, details, in_deals, [closing], risk)


# --------------------------------------------------------------------------- #
# Backtest (separate tables; R stored in the `pnl` column - never money)
# --------------------------------------------------------------------------- #
def _backtest_session_key(entry_time_utc) -> str:
    """Session key derived exactly as the backtest engine derived it."""
    if entry_time_utc is None:
        return "outside"
    window = sess.primary_session(tu.minute_of_day(tu.utc_to_ny(entry_time_utc)))
    return window.key if window else "outside"


def backtest_closed_trades(repo, model: str | None = None) -> NormalizedTrades:
    """Completed simulated trades, optionally restricted to one model.

    Legacy runs whose ``params_json`` records no (known) model are included
    unattributed (``model == ""``) when no filter is given, and excluded with
    a stated reason when a per-model filter is applied (decision D7).
    Attributed runs of other models are out of scope, not exclusions.
    """
    _validate_model(model)
    reasons: Counter = Counter()
    considered = 0
    records: list[ClosedTrade] = []

    for backtest, bt_trade in repo.all_backtest_trade_rows():
        params = backtest.params_json or {}
        attributed = params.get("model") if isinstance(params, dict) else None
        attributed = attributed if attributed in KNOWN_MODELS else ""
        if model is not None and attributed != model:
            if not attributed:
                considered += 1
                reasons["backtest_legacy_model_unattributed"] += 1
            continue
        considered += 1
        if bt_trade.outcome == "OPEN":
            reasons["backtest_still_open"] += 1
            continue
        if bt_trade.outcome not in ("WIN", "LOSS") \
                or bt_trade.exit_time_utc is None or not _finite(bt_trade.pnl):
            reasons["backtest_outcome_incomplete"] += 1
            continue
        pnl_r = float(bt_trade.pnl)
        if (bt_trade.outcome == "WIN" and pnl_r <= 0) \
                or (bt_trade.outcome == "LOSS" and pnl_r >= 0):
            reasons["backtest_outcome_inconsistent"] += 1
            continue
        records.append(ClosedTrade(
            pnl_r=pnl_r,
            entry_time=bt_trade.entry_time_utc,
            exit_time=bt_trade.exit_time_utc,
            asset=bt_trade.asset,
            session_key=_backtest_session_key(bt_trade.entry_time_utc),
            direction=bt_trade.direction,
            model=attributed,
            environment=ENV_BACKTEST,
        ))
    return _finish(ENV_BACKTEST, records, considered, reasons)
