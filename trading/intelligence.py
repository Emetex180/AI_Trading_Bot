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

Phase 4 A2 (preferred outcome source)
-------------------------------------
When a trade is linked to a finalized ``trade_outcomes`` row
(``state == "CLOSED"``) for the same environment, both the paper and the broker
normalizers build the record's fields from that row instead of re-deriving
them. The evidence gates in this module still decide *inclusion* — an outcome
never makes an unverifiable position countable — and trades without a finalized
outcome keep the legacy derivation unchanged. Because the outcome is keyed by
the unique trade id, one trade can never appear twice.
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
    # Phase 4 A2 capture shares the exact evidence the read layer validates:
    "BrokerFillEvidence", "BrokerPositionEvidence",
    "broker_position_evidence", "opening_fill_evidence",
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


def _closed_outcomes_by_trade(repo, environment: str) -> dict[int, object]:
    """Finalized Phase 4 outcomes for one environment, keyed by trade id.

    The preferred record source (Phase 4 A2). Rows without a trade link are
    not usable by either normalizer and are skipped; the unique ``trade_id``
    index guarantees at most one row per attempt.
    """
    return {row.trade_id: row for row in repo.closed_trade_outcomes(environment)
            if row.trade_id is not None}


def _duration_minutes(start, end) -> float | None:
    """Minutes between two reliable naive-UTC instants, or None.

    Only called with timestamps whose meaning supports a duration: paper
    signal-entry -> settlement bar, verified broker fill -> verified fill,
    or a backtest's own entry -> exit. A missing or negative span yields None
    rather than a guessed value.
    """
    if start is None or end is None:
        return None
    try:
        seconds = (end - start).total_seconds()
    except TypeError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds / 60.0


def _record_from_outcome(row) -> ClosedTrade | None:
    """ClosedTrade from a finalized outcome row, or None when unusable.

    A malformed stored record (non-finite R, or unsupported money) returns
    None so the caller falls back to the legacy derivation rather than raising
    inside a read path. Nothing is repaired or guessed here.
    """
    if row is None or not _finite(row.pnl_r):
        return None
    if row.environment == ENV_BROKER:
        # Actual broker duration uses the verified fill instants only; the
        # signal time is never substituted for a fill time.
        duration = _duration_minutes(
            getattr(row, "entry_fill_time_utc", None),
            getattr(row, "exit_fill_time_utc", None))
    else:
        duration = _duration_minutes(row.entry_time_utc, row.exit_time_utc)
    try:
        return ClosedTrade(
            pnl_r=float(row.pnl_r), entry_time=row.entry_time_utc,
            exit_time=row.exit_time_utc, asset=row.asset or "",
            session_key=row.session_key or "", direction=row.direction or "",
            model=row.model or "", environment=row.environment or "",
            money_profit=row.money_profit, money_commission=row.money_commission,
            money_swap=row.money_swap, money_fee=row.money_fee,
            duration_minutes=duration, record_source="outcome",
            path_status=getattr(row, "path_status", "") or "",
            path_reason=getattr(row, "path_reason", "") or "")
    except ValueError:
        return None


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
    preferred = _closed_outcomes_by_trade(repo, ENV_PAPER)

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
        # Phase 4 A2: a finalized outcome is the preferred record source. It is
        # only usable when it carries a real exit time; otherwise the legacy
        # derivation below (already validated by the gates above) stands.
        record = _record_from_outcome(preferred.get(trade.id))
        if record is None or record.exit_time is None:
            record = ClosedTrade(
                pnl_r=float(trade.pnl_r),
                entry_time=signal.entry_time_utc,
                exit_time=trade.exit_time_utc,
                asset=trade.asset or signal.asset,
                session_key=signal.session_primary,
                direction=trade.direction,
                model=signal.model,
                environment=ENV_PAPER,
                duration_minutes=_duration_minutes(
                    signal.entry_time_utc, trade.exit_time_utc),
                record_source="legacy",
            )
        settled.append((trade.id, trade.fingerprint or "", record))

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

    Phase 4 A2: when a finalized ``TradeOutcome`` exists for the linked trade
    it is the preferred source of the record's fields; the evidence gates
    above still decide inclusion, so accounting is unchanged and a verified
    outcome can never be duplicated by the legacy path.
    """
    evidence = broker_position_evidence(repo)
    preferred = _closed_outcomes_by_trade(repo, ENV_BROKER)
    reasons: Counter = Counter()
    records: list[ClosedTrade] = []
    for item in evidence:
        if item.fills is None:
            reasons[item.reason] += 1
            continue
        preferred_record = _record_from_outcome(preferred.get(item.trade_id))
        records.append(preferred_record if preferred_record is not None
                       else item.fills.record)
    return _finish(ENV_BROKER, records, len(evidence), reasons)


# --------------------------------------------------------------------------- #
# Broker evidence (shared by the read layer and Phase 4 A2 capture)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class BrokerFillEvidence:
    """One fully evidenced broker position result, with its fill facts.

    ``record`` is the Phase 2 normalized result; the remaining fields are the
    evidence capture needs to store an outcome (volume-weighted prices, the
    deals behind them, and the planned risk distance). All are derived by the
    same validator, so the two consumers can never disagree.
    """

    record: ClosedTrade
    entry_vwap: float
    exit_vwap: float
    entry_fills: tuple[dict, ...]
    exit_fills: tuple[dict, ...]
    risk: float


@dataclass(frozen=True)
class BrokerPositionEvidence:
    """One position observation's disposition.

    ``fills`` is set only for a fully evidenced closure. Every other row keeps
    the gate/reconstruction reason, so a reader can account for it exactly as
    before; Phase 4 capture additionally gets the observation details and the
    unique linked trade (when there is one) to decide whether an open position
    is confirmed.
    """

    account_key: str
    position_identifier: str
    state: str
    trade_id: int | None
    references: tuple[str, ...]
    details: dict
    fills: BrokerFillEvidence | None
    reason: str


def broker_position_evidence(repo) -> list[BrokerPositionEvidence]:
    """Every position observation, in deterministic order, with its verdict.

    Pass 1 applies the evidence gates in the exact order they have always been
    applied (state, issues, link count), so the reason counts a caller derives
    are unchanged. Pass 2 reconstructs each clean closure from its deals; a
    trade claimed by more than one proven position is ambiguous evidence and
    every claimant is refused rather than guessed between.
    """
    positions = repo.all_broker_observations(kind="position")
    submissions = {(row.account_key, row.record_key): (row.details or {})
                   for row in repo.all_broker_observations(kind="submission")}

    # Pass 1: evidence gates that need no joins.
    rows: list[tuple[object, int | None, tuple[str, ...], str, bool]] = []
    candidates = []  # (row, trade_id, references)
    for row in positions:
        details = row.details or {}
        links = details.get("links") or {}
        linked = {tid for tid in links.values() if tid is not None}
        trade_id = int(next(iter(linked))) if len(linked) == 1 else None
        refs = tuple(ref for ref, tid in links.items()
                     if trade_id is not None and tid == trade_id)
        if details.get("state") != "CLOSED":
            rows.append((row, trade_id, refs, "position_not_closed", False))
            continue
        if details.get("issues"):
            rows.append((row, trade_id, refs, "position_has_issues", False))
            continue
        if not linked:
            rows.append((row, trade_id, refs, "position_not_linked", False))
            continue
        if len(linked) > 1:
            rows.append((row, trade_id, refs, "position_multiple_links", False))
            continue
        rows.append((row, trade_id, refs, "", True))
        candidates.append((row, trade_id, refs))

    trades = repo.trades_by_ids([tid for _, tid, _ in candidates])
    signals = repo.signals_by_ids(
        [t.signal_id for t in trades.values() if t.signal_id is not None])

    # Pass 2: per-candidate reconstruction from actual deal evidence.
    verdicts: dict[int, tuple[BrokerFillEvidence | None, str]] = {}
    for row, trade_id, refs in candidates:
        verdicts[id(row)] = _reconstruct_broker(row, refs, submissions,
                                                trades.get(trade_id), signals)

    # One trade claimed by two proven positions is ambiguous evidence:
    # exclude every claimant rather than guess which position was real.
    claims: Counter = Counter(
        trade_id for row, trade_id, _refs in candidates
        if verdicts[id(row)][0] is not None)
    for row, trade_id, _refs in candidates:
        fills, reason = verdicts[id(row)]
        if fills is not None and claims[trade_id] > 1:
            verdicts[id(row)] = (None, "duplicate_broker_record")

    out: list[BrokerPositionEvidence] = []
    for row, trade_id, refs, gate, clean in rows:
        fills, reason = verdicts[id(row)] if clean else (None, gate)
        details = row.details or {}
        out.append(BrokerPositionEvidence(
            account_key=row.account_key,
            position_identifier=row.record_key,
            state=details.get("state") or "",
            trade_id=trade_id,
            references=refs,
            details=details,
            fills=fills,
            reason=reason))
    return out


def opening_fill_evidence(details: dict, trade, position_identifier: str
                          ) -> tuple[float, tuple[dict, ...]] | None:
    """Volume-weighted opening price for a still-open broker position.

    Used by Phase 4 A2 to confirm an OPEN position before an outcome is
    created. Returns ``None`` for any evidence that cannot prove the entry
    exactly: no persisted deals (the older evidence generation), a netting
    entry, a symbol/direction mismatch, an unusable volume or price, or an
    open volume that does not reconcile with the reported position volume.
    Never estimates a fill.
    """
    deals = details.get("deals")
    if not isinstance(deals, list) or not deals:
        return None
    ident = str(position_identifier)
    in_deals: list[dict] = []
    in_volume = Decimal(0)
    out_volume = Decimal(0)
    for deal in deals:
        if not isinstance(deal, dict) or str(deal.get("position")) != ident:
            return None
        entry = deal.get("entry")
        if entry in _NETTING_ENTRIES:
            return None
        volume = _decimal(deal.get("volume"))
        if volume is None or volume <= 0:
            return None
        if entry == _ENTRY_IN:
            price = _decimal(deal.get("price"))
            if price is None or price <= 0 or deal.get("direction") != trade.direction:
                return None
            in_deals.append(deal)
            in_volume += volume
        elif entry == _ENTRY_OUT:
            if deal.get("direction") == trade.direction:
                return None
            out_volume += volume
        else:
            return None
    if not in_deals:
        return None
    last_open = details.get("last_open") or {}
    open_volume = _decimal(last_open.get("volume")) if last_open else None
    if open_volume is not None and in_volume - out_volume != open_volume:
        return None
    weighted = sum((_decimal(deal["price"]) * _decimal(deal["volume"])
                    for deal in in_deals), Decimal(0))
    return float(weighted / in_volume), tuple(in_deals)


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

    Returns ``(BrokerFillEvidence, None)`` or ``(None, reason)``; the evidence
    carries the volume-weighted prices and the deals behind them for capture.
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
    record = ClosedTrade(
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
        record_source="legacy",
    )
    return BrokerFillEvidence(
        record=record, entry_vwap=entry_vwap, exit_vwap=exit_vwap,
        entry_fills=tuple(in_deals), exit_fills=tuple(out_deals),
        risk=risk), None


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
            duration_minutes=_duration_minutes(
                bt_trade.entry_time_utc, bt_trade.exit_time_utc),
            record_source="backtest",
        ))
    return _finish(ENV_BACKTEST, records, considered, reasons)
