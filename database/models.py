"""SQLAlchemy ORM models (SQLite now, PostgreSQL-ready).

Design notes
------------
* All datetimes are stored as *naive UTC* (matching the project convention).
  Column helpers default to UTC.
* ``JSON`` columns map to ``TEXT`` on SQLite and ``JSONB`` on PostgreSQL with
  the same code, so migrating only changes the connection URL.
* Signals use a unique ``fingerprint`` as their logical lookup key. Risk peaks
  use the broker account identity as their scope.
* Foreign keys are declared so later PostgreSQL DDL is clean.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (JSON, Boolean, DateTime, Float, ForeignKey, Integer,
                        String, Text, UniqueConstraint, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from trading import time_utils as tu


def _utcnow() -> datetime:
    return tu.now_utc()


class Base(DeclarativeBase):
    pass


class Asset(Base):
    __tablename__ = "assets"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    broker_symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    digits: Mapped[int | None] = mapped_column(Integer, nullable=True)
    overrides: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow, onupdate=_utcnow)


class Signal(Base):
    """One validated/analysed ICT setup (fingerprint is the dedupe key)."""

    __tablename__ = "signals"
    __table_args__ = (UniqueConstraint("fingerprint", name="uq_signals_fingerprint"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    asset: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    entry: Mapped[float] = mapped_column(Float, nullable=False)
    sl: Mapped[float] = mapped_column(Float, nullable=False)
    tp: Mapped[float] = mapped_column(Float, nullable=False)
    entry_time_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    entry_time_ny: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    session_keys: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    session_primary: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    silver_bullet: Mapped[str | None] = mapped_column(String(32), nullable=True)
    macro: Mapped[str | None] = mapped_column(String(32), nullable=True)
    liquidity_type: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    liquidity_price: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    purge_grade: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    purge_time_ny: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cisd_tf: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    cisd_confirm_time_ny: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fvg_direction: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    fvg_lower: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    fvg_upper: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    fvg_formation_time_ny: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Stop anchor: the producing model's liquidity-taking candle extreme.
    structure_extreme_price: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    structure_time_ny: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Take-profit target: the liquidity pull the trade is aimed at, which is a
    # different level from the one that was purged (``liquidity_type`` above).
    target_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    target_price: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    target_grade: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    # Geometry and the transparent efficiency score.
    risk_points: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    reward_points: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    efficiency_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # Deterministic setup identity and the state the engine settled in.
    setup_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    # Which model produced this signal — MODEL_1 (the original ICT sequence),
    # MODEL_2 (the session-liquidity purge model), or MODEL_3 (the hourly
    # liquidity purge model). Defaults to MODEL_1 so every row that
    # already exists keeps its meaning when the column is added.
    # ``server_default`` as well as ``default``: the Python-side default only
    # applies to ORM inserts, so a database built by ``create_all`` would carry
    # ``NOT NULL`` with no SQL default at all and reject any insert that does not
    # name the column — which is what a legacy row or a hand-written INSERT does.
    # Emitting it in the DDL also makes a fresh database identical to one the
    # additive migration upgraded, which is the property the migration promises.
    model: Mapped[str] = mapped_column(String(16), nullable=False,
                                       default="MODEL_1", server_default="MODEL_1",
                                       index=True)
    # The producing model's own provenance payload, as a JSON string. Model 2
    # records the purged session level, its source session and date, and the
    # purge candle's extremes there. Text rather than the JSON type so SQLite and
    # PostgreSQL store it identically and the additive ALTER TABLE needs no
    # dialect-specific type.
    model_meta: Mapped[str] = mapped_column(Text, nullable=False, default="{}",
                                            server_default="{}")
    # Price precision of the instrument, so the dashboard can format the levels
    # in an alert without re-reading the asset registry.
    digits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rr: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    alert_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    risk_approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # AI overlay (advisory only).
    ai_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    ai_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    ai_decision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ai_reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    ai_strengths: Mapped[list] = mapped_column(JSON, nullable=True, default=list)
    ai_risks: Mapped[list] = mapped_column(JSON, nullable=True, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)

    executions: Mapped[list["Trade"]] = relationship(
        back_populates="signal", cascade="all, delete-orphan")


class Trade(Base):
    """Execution attempt for a signal (safe executor output)."""

    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("signals.id"), nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    asset: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    entry: Mapped[float] = mapped_column(Float, nullable=False)
    sl: Mapped[float] = mapped_column(Float, nullable=False)
    tp: Mapped[float] = mapped_column(Float, nullable=False)
    lots: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    status: Mapped[str] = mapped_column(String(24), nullable=False)  # SKIPPED/SENT/FAILED
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    requested_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                       default=_utcnow)
    # Paper-forward lifecycle. Empty on legacy and real execution attempts;
    # Model 3 records OPEN, then WIN/LOSS as later closed M1 candles touch TP/SL.
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="",
                                         server_default="")
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_time_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    pnl_r: Mapped[float] = mapped_column(Float, nullable=False, default=0.0,
                                         server_default="0")
    bars_held: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                           server_default="0")

    signal: Mapped["Signal"] = relationship(back_populates="executions")


class Backtest(Base):
    __tablename__ = "backtests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    asset: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Groups the per-asset rows produced by ONE backtest request, so a campaign
    # over N assets can be ranked and compared instead of reading as N unrelated
    # runs. NULL on rows written before batching existed (and on any single-asset
    # run from an older build); those are surfaced as one-row batches.
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    # The model this run declared it replayed (Phase 4 A1). NULL means the run
    # never declared one: every row written before this column existed, and any
    # caller that supplies no model. Deliberately no default — a server default
    # would attribute every legacy row to Model 1, which would be a guess. The
    # Phase 2 read layer continues to fall back to ``params_json`` for NULL
    # (decision D7); the column is the explicit statement, not a replacement.
    model: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    start_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    end_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    params_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    summary_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)

    trades: Mapped[list["BacktestTrade"]] = relationship(
        back_populates="backtest", cascade="all, delete-orphan")


class BacktestTrade(Base):
    """A simulated fill / closed trade produced by the backtester."""

    __tablename__ = "backtest_trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    backtest_id: Mapped[int] = mapped_column(ForeignKey("backtests.id"), nullable=False)
    asset: Mapped[str] = mapped_column(String(64), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    entry: Mapped[float] = mapped_column(Float, nullable=False)
    sl: Mapped[float] = mapped_column(Float, nullable=False)
    tp: Mapped[float] = mapped_column(Float, nullable=False)
    exit_price: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    entry_time_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    exit_time_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)  # WIN/LOSS/OPEN
    pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    rr: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    bars_held: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Phase 4 A1: excursion and path metadata. Populated by Phase 4 A2's
    # ``backtesting.engine.simulate`` over the same closed bars the simulation
    # consumed; columns are nullable because a row written before A2 (or by a
    # caller that did not measure) means "not measured", not "price never
    # moved". Zero would be a different claim, which is why these are nullable
    # rather than defaulted.
    mfe_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    mae_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    mfe_r: Mapped[float | None] = mapped_column(Float, nullable=True)
    mae_r: Mapped[float | None] = mapped_column(Float, nullable=True)
    bars_to_mfe: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bars_to_mae: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The serialised per-bar excursion path, as JSON text. Text rather than the
    # JSON type for the same reason as ``Signal.model_meta``: identical storage
    # on SQLite and PostgreSQL, and the additive ALTER needs no dialect-specific
    # type. NULL until a capture path records a path.
    path_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    backtest: Mapped["Backtest"] = relationship(back_populates="trades")


#: Where an outcome was observed. Same vocabulary as the Phase 2 read layer
#: (``trading.intelligence.ENV_*``), so a future capture path and the rollups
#: agree without a translation table. ``broker`` covers live execution; the
#: broker account type (demo vs real) is not recorded anywhere and so is never
#: part of this value.
OUTCOME_ENV_BACKTEST = "backtest"
OUTCOME_ENV_PAPER = "paper"
OUTCOME_ENV_BROKER = "broker"
OUTCOME_ENVIRONMENTS = (OUTCOME_ENV_BACKTEST, OUTCOME_ENV_PAPER, OUTCOME_ENV_BROKER)


class TradeOutcome(Base):
    """One recorded trade outcome with the setup's strategy provenance.

    Phase 4 A1 introduced the structure; Phase 4 A2 adds the capture columns
    and the lifecycle it records, and A3 adds verified broker fill boundaries:

    * ``OPEN`` — confirmed open (a paper position, or a broker position the
      reconciler currently reports and links to exactly one trade). Entry
      evidence is complete; the result is not yet known.
    * ``CLOSED`` — finalized from fully evidenced closure (paper settlement on
      a closed M1 candle, or a verified broker position closure).

    Broker outcomes keep four distinct times: the signal's ``entry_time_utc``,
    the order's ``order_time_utc``, and the UTC instants derived from the raw
    opening/closing deal clocks (``entry_fill_time_utc``/``exit_fill_time_utc``)
    under a *verified* server offset. The offset and its source are stored so
    the conversion is auditable; without one, the fill instants stay NULL and
    the path is explicitly ``INCOMPLETE``. ``path_status``/``path_reason``
    record whether the MFE/MAE window covered every expected M1 bar between
    those boundaries; ``path_json`` retains the broker's per-bar history so
    finalization can drop bars that closed after the actual exit.

    Every provenance column mirrors a field the producing signal already
    stores, so an outcome preserves the liquidity-purge, CISD, FVG and
    fingerprint lineage rather than reconstructing it from prices afterwards. A
    value that was never recorded stays NULL (or the empty string) — nothing
    here substitutes a default.

    Distinct from :class:`backtesting.model2_stage4.metrics.TradeOutcome`, which
    is an in-memory research result, not a persisted row.

    The links are all optional: a paper or broker outcome points at its
    ``trades`` row (unique — one trade yields at most one outcome), while an
    outcome that never had a signal row may only carry ``fingerprint``. NULL
    means "not linked", never "linked to row 0".
    """

    __tablename__ = "trade_outcomes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    #: ``OPEN`` or ``CLOSED`` (see the class docstring). ``text()`` defaults
    #: render as bare SQL literals so a fresh ``create_all`` table and one the
    #: additive ALTER upgraded carry the same DDL text.
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="",
                                       server_default=text("''"), index=True)
    # --- identity ---------------------------------------------------------- #
    # The original signal fingerprint (``Signal.fingerprint()``), which is the
    # setup identity for models that stamp one and the entry-minute key for
    # signals built without setup lineage.
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    setup_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    signal_id: Mapped[int | None] = mapped_column(
        ForeignKey("signals.id"), nullable=True, index=True)
    #: The execution attempt this outcome belongs to. Unique when set: one
    #: trade can never be counted twice, and the constraint is enforced by the
    #: database as well as by the capture logic.
    trade_id: Mapped[int | None] = mapped_column(
        ForeignKey("trades.id"), nullable=True, unique=True, index=True)
    backtest_id: Mapped[int | None] = mapped_column(
        ForeignKey("backtests.id"), nullable=True, index=True)
    backtest_trade_id: Mapped[int | None] = mapped_column(
        ForeignKey("backtest_trades.id"), nullable=True, index=True)
    # --- attribution (exactly as the signal stored it) --------------------- #
    asset: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    #: Empty means the producing model was never recorded — never a default.
    model: Mapped[str] = mapped_column(String(16), nullable=False, default="",
                                       index=True)
    #: The producing model's own version string (e.g. Model 2's implementation
    #: spec version, ``MODEL2_SIMPLE_VERSION``), when one was recorded.
    strategy_version: Mapped[str] = mapped_column(String(32), nullable=False,
                                                  default="")
    session_key: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    session_keys: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # --- broker scope (NULL for paper outcomes) ---------------------------- #
    #: Reconciliation account scope and the broker position identifier. They
    #: are evidence keys, not attribution: an outcome is always found by its
    #: trade id, never by re-guessing the position.
    account_key: Mapped[str | None] = mapped_column(String(64), nullable=True,
                                                    index=True)
    position_identity: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # --- liquidity purge reference ----------------------------------------- #
    liquidity_type: Mapped[str] = mapped_column(String(32), nullable=False,
                                                default="")
    liquidity_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    purge_grade: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    purge_candle_time_ny: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    purge_candle_open: Mapped[float | None] = mapped_column(Float, nullable=True)
    purge_candle_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    purge_candle_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    # --- M5 CISD confirmation reference ------------------------------------ #
    cisd_tf: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    cisd_confirm_time_ny: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # --- M1 FVG entry reference -------------------------------------------- #
    fvg_direction: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    fvg_lower: Mapped[float | None] = mapped_column(Float, nullable=True)
    fvg_upper: Mapped[float | None] = mapped_column(Float, nullable=True)
    fvg_formation_time_ny: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: The signal's raw ``model_meta`` payload, preserved verbatim so fields
    #: without a column of their own (Model 2's purged session/date and spec
    #: hash, for instance) survive with the outcome.
    model_meta: Mapped[str] = mapped_column(Text, nullable=False, default="{}",
                                            server_default="{}")
    # --- timestamps, kept distinguishable ---------------------------------- #
    #: The signal's own entry time — never a fill time, never overwritten.
    entry_time_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                     index=True)
    #: When the order attempt was requested (``Trade.requested_at_utc``).
    order_time_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: Broker fill clocks, retained at the broker's millisecond precision and
    #: never converted (Phase 1 keeps broker time unconverted). NULL when no
    #: broker evidence exists.
    entry_fill_msc: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exit_fill_msc: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Phase 4 A3: the broker clock basis used to derive the UTC fill times,
    #: recorded with the outcome so the conversion stays auditable. NULL when
    #: no verified offset existed at capture time. ``broker_offset_source`` is
    #: ``configured`` (operator pin) or ``measured`` (live terminal discovery);
    #: the unverified fallback never anchors a measurement.
    broker_offset_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    broker_offset_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: UTC instants derived from the deal millisecond clocks above. These —
    #: never the signal time — bound the broker MFE/MAE path.
    entry_fill_time_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    exit_fill_time_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # --- trade geometry and result ----------------------------------------- #
    #: The executed/assumed entry: the volume-weighted opening fill for broker
    #: outcomes (partial fills included), the planned entry for paper.
    entry: Mapped[float] = mapped_column(Float, nullable=False)
    sl: Mapped[float] = mapped_column(Float, nullable=False)
    tp: Mapped[float] = mapped_column(Float, nullable=False)
    rr: Mapped[float] = mapped_column(Float, nullable=False, default=0.0,
                                      server_default="0")
    #: ``|entry - sl|`` as recorded at capture time, so the outcome's own
    #: R values stay checkable without the trade row.
    risk_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_time_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: WIN / LOSS / OPEN / any later terminal state. Empty until settled.
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    #: R multiples only — the backtest ``pnl`` column stores R, and no money
    #: P&L is recorded in this table. Broker money is carried verbatim below.
    pnl_r: Mapped[float] = mapped_column(Float, nullable=False, default=0.0,
                                         server_default="0")
    bars_held: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                           server_default="0")
    #: Broker-reported money over the position's verified deals, set together
    #: only when every deal reported all four fields (Phase 2 rule).
    money_profit: Mapped[float | None] = mapped_column(Float, nullable=True)
    money_commission: Mapped[float | None] = mapped_column(Float, nullable=True)
    money_swap: Mapped[float | None] = mapped_column(Float, nullable=True)
    money_fee: Mapped[float | None] = mapped_column(Float, nullable=True)
    # --- MFE/MAE path (passive, closed M1 bars only) ------------------------ #
    mfe_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    mae_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    mfe_r: Mapped[float | None] = mapped_column(Float, nullable=True)
    mae_r: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: Minutes from the signal entry (paper) or the entry fill's minute
    #: (broker; the first eligible bar is 0) to the bar that first set the
    #: extreme.
    bars_to_mfe: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bars_to_mae: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: ``OPEN`` (still tracking) / ``COMPLETE`` (every eligible closed bar from
    #: the confirmed entry-fill boundary through the known exit-fill boundary
    #: was seen) / ``INCOMPLETE`` (a gap, a late start, or no verified
    #: boundary). A broker path is only ever COMPLETE when both fill instants
    #: were converted from persisted deal evidence with a verified offset.
    path_status: Mapped[str] = mapped_column(String(16), nullable=False,
                                             default="", server_default=text("''"))
    #: Why the path has its status — e.g. ``missing_bars``,
    #: ``unverified_broker_offset``, ``missing_exit_fill``, ``complete``.
    #: Empty while an OPEN path is tracking without a known problem.
    path_reason: Mapped[str] = mapped_column(String(48), nullable=False,
                                             default="", server_default=text("''"))
    #: Tracker checkpoints: the first and last closed bars applied, how many
    #: bars have been applied, and how many minute bars were missing.
    path_first_bar_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    path_last_bar_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    path_bars: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                           server_default=text("0"))
    path_gap_bars: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                               server_default=text("0"))
    #: Broker-only per-bar history, ``[[utc_iso, high, low], ...]``. Retained
    #: so finalization can replay the path under the verified exit boundary and
    #: drop bars that closed after the actual closing deal. NULL for paper.
    path_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    finalized_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow)


class SystemEvent(Base):
    __tablename__ = "system_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="INFO")
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    event_time_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                     default=_utcnow)


class EmergencyStop(Base):
    """Singleton persistent row for the global emergency stop.

    There is exactly one row (id = 1). When ``active`` is true, every new order
    is blocked regardless of AUTO_TRADING, any runtime override, or any
    model-level enablement. The stop is persisted to SQLite so it survives
    application restarts.

    Reset requires an explicit call (``reset_emergency_stop``) and is audited
    with a timestamp and reason.
    """

    __tablename__ = "emergency_stop"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    activation_id: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    activated_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reset_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reset_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")


class RiskState(Base):
    """Durable risk facts scoped to one broker login, server and currency.

    No positions or P/L are inferred here. The claim holds capacity while a
    submission is in flight or its disposition cannot be verified.
    """

    __tablename__ = "risk_state"

    account_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    peak_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    capacity_claim: Mapped[str | None] = mapped_column(String(32), nullable=True)
    claim_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    claim_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ExecutionEvent(Base):
    """One append-only fact in a live signal's execution trace."""

    __tablename__ = "execution_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    attempt_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("signals.id"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    model: Mapped[str] = mapped_column(String(16), nullable=False)
    asset: Mapped[str] = mapped_column(String(64), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    stage: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    occurred_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    broker_reference: Mapped[str | None] = mapped_column(String(31), index=True)
    # Reconciliation dedupes each order/position fact independently; a single
    # submission can link to more than one broker position identifier.
    subject: Mapped[str] = mapped_column(String(32), nullable=False, default="")


class BrokerSubmission(Base):
    """Account-scoped correlation anchor, committed before the broker call."""

    __tablename__ = "broker_submissions"

    reference: Mapped[str] = mapped_column(String(31), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    requested_volume: Mapped[float] = mapped_column(Float, nullable=False)
    prepared_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    trade_id: Mapped[int | None] = mapped_column(ForeignKey("trades.id"), unique=True)
    # Decimal strings keep native unsigned ticket IDs lossless in SQLite/JSON.
    order_ticket: Mapped[str | None] = mapped_column(String(20), nullable=True)
    deal_ticket: Mapped[str | None] = mapped_column(String(20), nullable=True)
    retcode: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rejected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    voided: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class BrokerObservation(Base):
    """Latest reconciliation evidence; changes are audited in SystemEvent."""

    __tablename__ = "broker_observations"

    account_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), primary_key=True)
    record_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    checked_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    details: Mapped[dict] = mapped_column(JSON, nullable=False)


# --------------------------------------------------------------------------- #
# Web platform: accounts, access and broker links
#
# Added for the client-facing platform. Purely additive — no existing table is
# altered, and every table below is created by the same ``create_all`` in
# ``repository.ensure_schema`` that already builds the rest of the schema, so an
# existing production database simply gains four new (empty) tables.
# --------------------------------------------------------------------------- #
#: Roles. ``admin`` sees the whole platform; ``client`` sees only the analysis.
#:
#: ``ROLE_USER`` is an *alias*, not a fourth role: the 3rader sign-up flow talks
#: about "users", but the column has stored ``"client"`` since the platform
#: began and every existing row, query and test uses that spelling. Keeping one
#: stored value under two readable names avoids a data migration that would buy
#: nothing.
ROLE_ADMIN = "admin"
ROLE_CLIENT = "client"
ROLE_USER = ROLE_CLIENT
ROLES = (ROLE_ADMIN, ROLE_CLIENT)

#: Account lifecycle. A suspended account keeps its history but cannot log in.
STATUS_ACTIVE = "active"
STATUS_SUSPENDED = "suspended"

#: Subscription state shown on the admin's client list. ``expired`` and ``none``
#: are recorded states, not computed ones — nothing here is inferred.
SUB_NONE = "none"
SUB_TRIAL = "trial"
SUB_ACTIVE = "active"
SUB_EXPIRED = "expired"
SUBSCRIPTION_STATES = (SUB_NONE, SUB_TRIAL, SUB_ACTIVE, SUB_EXPIRED)


class User(Base):
    """A person who can log in: platform admin or client.

    Only the *hash* is stored — ``password_hash`` is produced by
    ``werkzeug.security.generate_password_hash`` and is never reversible. There
    is no column anywhere in this schema holding a plaintext password.
    """

    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("username", name="uq_users_username"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(254), nullable=False, default="")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default=ROLE_CLIENT)
    status: Mapped[str] = mapped_column(String(16), nullable=False,
                                        default=STATUS_ACTIVE)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: Profile fields a 3rader account holder maintains themselves. Empty string
    #: rather than NULL throughout, matching ``email``/``display_name`` above, so
    #: templates never have to distinguish "absent" from "blank".
    phone: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    country: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    #: Filename only — never a path, and never a client-supplied one. The file
    #: lives in the avatar directory (see ``app.profile``) and is served through
    #: an authenticated route, so a crafted value cannot escape that directory.
    avatar_path: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    #: Username of the admin who created the account ("" for the bootstrap admin).
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: When the password last changed. The signed-in session records this value,
    #: and the loader drops any session whose recorded copy no longer matches —
    #: so a password reset (or an admin resetting it) ends every other session
    #: instead of leaving an attacker's cookie working after the victim has
    #: changed their credentials. NULL for accounts that predate the column;
    #: NULL compares equal to a session that recorded nothing, so existing
    #: sessions are unaffected.
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime,
                                                                 nullable=True)
    #: Soft deletion. An admin "deleting" a user sets this instead of removing the
    #: row, so the payments and subscriptions the account accrued — which are
    #: financial records — are never orphaned or destroyed. Every user lookup that
    #: authenticates filters on it (see ``Repository.get_user``).
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    profile: Mapped["ClientProfile | None"] = relationship(
        back_populates="user", cascade="all, delete-orphan", uselist=False)
    broker_accounts: Mapped[list["BrokerAccount"]] = relationship(
        back_populates="user", cascade="all, delete-orphan")
    #: Payment history is *not* cascade-deleted with the account: these are
    #: financial records, and an admin removing a user soft-deletes the row
    #: (``deleted_at``) precisely so this history survives. The relationship is
    #: therefore read-only and carries no delete-orphan.
    payments: Mapped[list["Payment"]] = relationship(
        back_populates="user", viewonly=True)

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    @property
    def full_name(self) -> str:
        """The name to show a person, falling back to the login name.

        ``display_name`` is optional at creation (the admin form has always
        allowed it to be blank), so anything rendering a person must cope with
        it being empty rather than printing an empty cell.
        """
        return self.display_name or self.username

    @property
    def is_active(self) -> bool:
        """Whether the account may log in at all.

        Named ``is_active`` to match the flag Flask-Login expects, though this
        app does its own session handling — see :mod:`app.auth`.
        """
        return self.status == STATUS_ACTIVE


class ClientProfile(Base):
    """Client-facing metadata that has nothing to do with trading.

    Separate from :class:`User` because it is optional and client-specific: an
    admin account has no subscription, and a row is only written when a client
    is created.
    """

    __tablename__ = "client_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False,
                                         unique=True)
    subscription_status: Mapped[str] = mapped_column(String(16), nullable=False,
                                                     default=SUB_NONE)
    subscription_plan: Mapped[str] = mapped_column(String(64), nullable=False,
                                                   default="")
    subscription_expires_at: Mapped[datetime | None] = mapped_column(DateTime,
                                                                    nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow)

    user: Mapped["User"] = relationship(back_populates="profile")


class BrokerAccount(Base):
    """A client's broker account *link*.

    Deliberately holds no money. Balance, equity and margin live in
    :class:`BrokerAccountSnapshot` and are written **only** by a provider that
    actually read them from a broker (see :mod:`trading.broker_accounts`). Until
    such a provider is configured, a row here describes a link that is recorded
    but not connected, and the UI says exactly that rather than showing a zero.
    """

    __tablename__ = "broker_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False,
                                         index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="mt5")
    login: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    server: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    label: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow)

    user: Mapped["User"] = relationship(back_populates="broker_accounts")
    snapshots: Mapped[list["BrokerAccountSnapshot"]] = relationship(
        back_populates="account", cascade="all, delete-orphan")


class BrokerAccountSnapshot(Base):
    """One reading of a client's broker account, with the moment it was taken.

    A snapshot rather than a live value, for the same reason the operator's own
    account is snapshotted (see ``runner.AccountState``): a figure whose age is
    not displayed cannot be told apart from a current one.
    """

    __tablename__ = "broker_account_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    broker_account_id: Mapped[int] = mapped_column(
        ForeignKey("broker_accounts.id"), nullable=False, index=True)
    balance: Mapped[float | None] = mapped_column(Float, nullable=True)
    equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    margin_free: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: Which provider produced this reading, so a figure is always attributable.
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    fetched_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                     default=_utcnow)

    account: Mapped["BrokerAccount"] = relationship(back_populates="snapshots")


class EngineState(Base):
    """The live scanner's own state, published so another process can read it.

    A singleton row (``id == 1``) that the process running the engine overwrites
    on every poll. It exists because the dashboard and the engine are
    deliberately separate processes (see ``deploy/install-service.ps1``: MT5's
    Python API binds a whole process to one terminal), and ``runner.LiveState``
    is in-memory only. Without this row the web process could never see a price,
    a setup state or even whether an engine was running — every one of those
    lived inside the scanner's address space.

    ``heartbeat_utc`` and ``lease_seconds`` together answer "is the engine
    alive?". The live loop legitimately sleeps — a poll interval while awake,
    up to ``SESSION_SLEEP_CAP_SECONDS`` while correctly idle outside a session —
    so a fixed freshness threshold would report the bot dead every time it did
    the right thing. The writer therefore records the wait budget it is about to
    sleep for, and a reader treats the engine as alive while
    ``now - heartbeat_utc <= lease_seconds``.

    The rest mirrors the live worker's state and operator evidence. The lease
    and state must still be current before an observation can be shown as live.
    """

    __tablename__ = "engine_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    #: Random per-process token. Distinguishes "this engine" from "an engine
    #: in another process" when deciding whether a start would be a duplicate.
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="idle")
    #: Whether the loop is *awake* (inside a tradeable window). A running but
    #: asleep engine is still alive — see the class docstring.
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    activity: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    assets: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    #: asset -> {"buy": state, "sell": state}: the setup state machine.
    setups: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    #: asset -> last closed M1 close: the price the *strategy* last acted on.
    prices: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    #: asset -> ISO-8601 UTC close time of the candle ``prices`` came from, so a
    #: figure is never shown without its age.
    price_times: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    #: asset -> {"bid", "ask", "spread", "spread_points", "time_utc"}: the live
    #: quote read from the same terminal session the engine already holds.
    quotes: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Read-only operator evidence from the MT5 owner, not an execution gate.
    operator_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict,
                                                    server_default="{}")
    last_candle_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_open_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    signals_session: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    stopped_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    heartbeat_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                    default=_utcnow)
    #: Seconds the writer may legitimately sleep before its next heartbeat.
    lease_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)


# --------------------------------------------------------------------------- #
# 3rader: plans, subscriptions, payments and notifications
#
# Purely additive, like the block above: ``create_all`` builds these five tables
# on the next start and an existing production database simply gains them empty.
# The only change to an existing table is five new ``users`` columns, back-filled
# by ``_ADDED_COLUMNS`` in ``repository``.
#
# Money is stored in **integer minor units** (cents for USD) and never as a
# float. A payment amount is compared against the plan price to authorise a
# subscription, and binary floating point cannot represent 0.1 exactly — a
# comparison that is off by one ulp is the difference between honouring a
# payment and rejecting a real customer.
# --------------------------------------------------------------------------- #
#: Payment lifecycle. ``SUCCESSFUL`` is only ever written by the server after a
#: provider verification — never by a browser.
PAY_PENDING = "pending"
PAY_SUCCESSFUL = "successful"
PAY_FAILED = "failed"
PAY_CANCELLED = "cancelled"
PAYMENT_STATES = (PAY_PENDING, PAY_SUCCESSFUL, PAY_FAILED, PAY_CANCELLED)

#: Subscription lifecycle, distinct from the coarse ``SUB_*`` states the admin
#: list has always shown on ``ClientProfile``. ``pending`` means a payment was
#: started and not yet confirmed; the subscription is inactive until it clears.
SUB_PENDING = "pending"
SUB_CANCELLED = "cancelled"

#: Notification kinds. Stored, not inferred, so the bell can group and the
#: email layer can pick a template by name.
NOTIFY_REGISTRATION = "registration"
NOTIFY_PAYMENT_SUCCESS = "payment_successful"
NOTIFY_PAYMENT_FAILED = "payment_failed"
NOTIFY_SUBSCRIPTION_ACTIVATED = "subscription_activated"
NOTIFY_SUBSCRIPTION_CHANGED = "subscription_changed"
NOTIFICATION_KINDS = (
    NOTIFY_REGISTRATION, NOTIFY_PAYMENT_SUCCESS, NOTIFY_PAYMENT_FAILED,
    NOTIFY_SUBSCRIPTION_ACTIVATED, NOTIFY_SUBSCRIPTION_CHANGED,
)


class Plan(Base):
    """A purchasable subscription tier.

    Seeded from :mod:`app.plans`, which is the canonical definition, and then
    *owned by the database*: ``sync_plans`` fills in only keys it has never seen
    and never overwrites a row, so an operator who edits a price later is not
    reverted on the next restart. Nothing outside :mod:`app.plans` and the admin
    editor should read this table directly — routes ask the access layer.

    ``level`` is the only field access decisions use. It orders the tiers, so
    "at least Premium" is ``plan.level >= plans.get("premium").level`` rather
    than a chain of string comparisons that would need editing whenever a tier
    is inserted between two others.
    """

    __tablename__ = "plans"
    __table_args__ = (UniqueConstraint("key", name="uq_plans_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: Stable identifier used in URLs, access checks and payment metadata:
    #: ``basic`` / ``premium`` / ``vip``. Never shown to a customer.
    key: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Minor units (cents). See the module note above on why this is an integer.
    price_minor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    features: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    #: Ordering rank for "at least this tier" checks. Not a price comparison.
    level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Whether the plan may be bought right now. A retired plan keeps its
    #: subscriptions and its history; it just stops appearing on /pricing.
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    #: Marks the tier the pricing page presents as the default choice.
    highlight: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow, onupdate=_utcnow)


class Payment(Base):
    """One attempt to buy a subscription, and its outcome.

    The row is created *before* the customer leaves for the provider, in
    ``pending``, so the return leg and the webhook both have something to
    reconcile against. Only a server-side provider verification moves it to
    ``successful``.

    Idempotency rests on two unique constraints rather than on application
    logic: ``reference`` is ours and is presented to the provider, and
    ``provider_tx_id`` is theirs. A webhook delivered twice — which providers
    do, deliberately — collides on the second write and is recognised as a
    replay instead of activating a second subscription.
    """

    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint("reference", name="uq_payments_reference"),
        UniqueConstraint("provider_tx_id", name="uq_payments_provider_tx_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False,
                                         index=True)
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id"),
                                                nullable=True, index=True)
    #: Which plan was being bought, kept as the key as well as the FK so a
    #: payment's intent survives even if the plan row is later retired.
    plan_key: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    #: Merchant reference we generate and hand to the provider.
    reference: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False,
                                          default="flutterwave")
    #: The provider's own transaction id, written only after verification.
    provider_tx_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount_minor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    status: Mapped[str] = mapped_column(String(16), nullable=False,
                                        default=PAY_PENDING, index=True)
    #: True only when the server has confirmed the charge with the provider.
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: The provider's verification payload, kept for reconciliation and disputes.
    #: Deliberately the *response body* — no card data and no secret key reaches
    #: this column, and nothing here is rendered to a customer.
    verification_json: Mapped[dict] = mapped_column(JSON, nullable=False,
                                                    default=dict)
    failure_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    checkout_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow, onupdate=_utcnow)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped["User"] = relationship(back_populates="payments")
    plan: Mapped["Plan | None"] = relationship()


class Subscription(Base):
    """A user's entitlement to a plan over a period.

    Rows accumulate: an upgrade writes a new subscription and expires the old
    one rather than mutating it, so "what was this account entitled to in
    March?" stays answerable. The single *current* row is the one whose status
    is ``active`` and whose ``expires_at`` has not passed; :func:`Repository
    .active_subscription` is the only place that rule is implemented.
    """

    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False,
                                         index=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), nullable=False,
                                         index=True)
    plan_key: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False,
                                        default=SUB_PENDING, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: The payment that bought this period. Unique so one payment can never
    #: activate two subscriptions, however many times a webhook arrives.
    payment_id: Mapped[int | None] = mapped_column(ForeignKey("payments.id"),
                                                   nullable=True, unique=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow, onupdate=_utcnow)

    user: Mapped["User"] = relationship()
    plan: Mapped["Plan"] = relationship()


class Notification(Base):
    """An in-app notification for one user.

    Stored rather than derived so it can be marked read and so a delivery that
    happened by email is still visible in the app. Email is sent through
    :mod:`notifications.email`; this row is the in-app half of the same event.
    """

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False,
                                         index=True)
    kind: Mapped[str] = mapped_column(String(48), nullable=False, default="")
    title: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: Optional in-app destination, e.g. ``/subscription``. A path we wrote, not
    #: user input, so it cannot become an open redirect.
    link: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow, index=True)

    @property
    def is_read(self) -> bool:
        return self.read_at is not None


class PasswordReset(Base):
    """A single-use, expiring password-reset grant.

    Only the SHA-256 of the token is stored, so a leaked database snapshot does
    not hand over working reset links — the same reason only password *hashes*
    are kept. ``used_at`` makes it single-use: the row is claimed with a
    conditional UPDATE, so two simultaneous submissions of the same link cannot
    both succeed.
    """

    __tablename__ = "password_resets"
    __table_args__ = (UniqueConstraint("token_hash", name="uq_password_resets_token"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False,
                                         index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                 default=_utcnow)


# ---------------------------------------------------------------------------
# Phase 3 market intelligence (Task 2: news). Advisory evidence only — no
# execution, risk, or signal code reads these tables. Created by the same
# additive create_all in repository.ensure_schema; datetimes are naive UTC
# and missing values stay NULL, never invented zeros (architecture §8).
# ---------------------------------------------------------------------------
class NewsItem(Base):
    """One normalised news article collected by a news provider."""

    __tablename__ = "news_items"
    __table_args__ = (
        UniqueConstraint("provider", "url_hash", name="uq_news_provider_url_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    provider_item_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    url_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    headline: Mapped[str] = mapped_column(String(512), nullable=False)
    source: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                       index=True)
    event_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    assets: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    currencies: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    fetched_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                     default=_utcnow, index=True)


class ProviderRun(Base):
    """One provider collection attempt: latency, outcome, coverage diagnostics.

    Error text stored here is always secret-redacted by the caller
    (market_intelligence.redaction) before it reaches this table.
    """

    __tablename__ = "provider_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="news")
    started_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                     index=True)
    finished_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    items_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    detail: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class EconomicEvent(Base):
    """One normalised economic-calendar event (Phase 3 Task 3).

    Advisory evidence only. Values are stored exactly as supplied by the
    provider (text); a value not yet published is NULL — never "" or 0.
    ``importance`` is the normalised label; ``provider_importance`` keeps the
    provider's raw level verbatim so nothing is silently reinterpreted.
    ``currency`` is nullable: an event whose provider supplies no currency is
    stored explicitly unattributed rather than guessed.
    """

    __tablename__ = "economic_events"
    __table_args__ = (
        UniqueConstraint("provider", "name", "currency", "scheduled_at_utc",
                         name="uq_economic_events_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    provider_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True, index=True)
    country: Mapped[str | None] = mapped_column(String(64), nullable=True)
    scheduled_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                       index=True)
    importance: Mapped[str | None] = mapped_column(String(16), nullable=True)
    provider_importance: Mapped[str | None] = mapped_column(String(32), nullable=True)
    previous_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    forecast_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    actual_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    revised_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    unit: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    fetched_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                     default=_utcnow)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                     default=_utcnow, index=True)


class MarketConditionSnapshot(Base):
    """One volatility snapshot for an asset (Phase 3 Task 4).

    Advisory evidence only. ``atr`` maps timeframe -> ATR(14) or NULL per
    timeframe; ``relative_atr_m5``/``volatility_label`` are NULL unless
    ``status='ok'`` — missing evidence is never presented as a measurement.
    """

    __tablename__ = "market_condition_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    asset: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    computed_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                      default=_utcnow, index=True)
    as_of_candle_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    atr: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    relative_atr_m5: Mapped[float | None] = mapped_column(Float, nullable=True)
    range_expansion: Mapped[float | None] = mapped_column(Float, nullable=True)
    volatility_label: Mapped[str | None] = mapped_column(String(16), nullable=True)
    spread_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="unavailable")
    detail: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class IntelligenceAnalysis(Base):
    """One signal-specific AI market-intelligence analysis (Phase 3 Task 5).

    Advisory only — no trading code reads this table. ``verdict`` uses the
    approved D4 vocabulary (SUPPORTS/CONFLICTS/INCONCLUSIVE/UNAVAILABLE);
    summaries/facts carry no numeric score, and legacy ``signals.ai_score``
    is never populated from here (D-e). One row per signal fingerprint.
    """

    __tablename__ = "intelligence_analyses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    signal_id: Mapped[int | None] = mapped_column(
        ForeignKey("signals.id"), nullable=True, index=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False,
                                             unique=True, index=True)
    asset: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    model: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    scope: Mapped[str] = mapped_column(String(16), nullable=False, default="signal")
    verdict: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="queued",
                                        index=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    facts: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    interpretation: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    bullish_factors: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    bearish_factors: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    risks: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    unknowns: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    evidence_refs: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    context_as_of_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    market_data_as_of_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    provider_model: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    claimed_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    analyzed_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True,
                                                            index=True)
    telegram_message_ids: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    telegram_edit_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    telegram_edited_at_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False,
                                                     default=_utcnow, index=True)
