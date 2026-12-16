"""Database engine, sessions and repository functions.

The repository is deliberately thin: it persists domain objects (Signal,
ExecutionResult, backtest output) to the schema in :mod:`database.models` and
queries them back for the dashboard. It contains **no strategy logic** and
**no MT5/AI/telegram code**, so it can be tested with an in-memory SQLite DB.

``get_engine`` / ``get_session`` build on the settings ``db_url`` (SQLite by
default; setting ``DATABASE_URL`` migrates to PostgreSQL with no code change).
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from time import monotonic_ns
from typing import Iterator
from uuid import uuid4

from sqlalchemy import (and_, cast, create_engine, delete, event, func, inspect,
                        or_, select, String, text, true, update)
from sqlalchemy.orm import Session, aliased, sessionmaker

from backtesting.attribution import attribution_to_store
from config import Settings, get_settings
from trading import time_utils as tu
from trading.execution_trace import ExecutionTrace, order_facts, position_fact

from . import models as m
from .models import Base


def _utcnow() -> datetime:
    """Naive UTC, the project-wide convention (see ``database.models``)."""
    return tu.now_utc()


# Re-export models for callers that prefer ``database.models``.
__all__ = ["Base", "models", "get_engine", "get_session", "init_db",
           "ensure_schema", "Repository"]

# How long SQLite waits for a competing writer before raising "database is
# locked". A live scanner thread writes signals while Flask request threads
# read, so contention is expected rather than exceptional.
_SQLITE_BUSY_TIMEOUT_MS = 10_000


def _make_engine(db_url: str):
    kwargs: dict = {"future": True}
    # SQLite needs check_same_thread=False for Flask's default threads.
    if db_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(db_url, **kwargs)

    if db_url.startswith("sqlite"):
        # WAL lets the scanner write while request threads read instead of
        # serialising on a global lock; the busy timeout turns the remaining
        # contention into a short wait rather than an immediate error.
        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            finally:
                cursor.close()

    return engine


def get_engine(settings: Settings | None = None):
    cfg = settings or get_settings()
    return _make_engine(cfg.db_url)


# Columns added to a table *after* a database was first created. ``create_all``
# only ever CREATEs a missing table — it never ALTERs one that already exists —
# so an added column must be back-filled explicitly or every query touching that
# table fails with "no such column".
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    # (table, column, DDL type)
    ("backtests", "batch_id", "VARCHAR(36)"),
    # ICT model: purge grade, the SL anchor's own time, the take-profit target
    # (a different level from the purged one), the geometry/score, and the
    # deterministic setup identity. Additive only — existing rows read as the
    # declared defaults.
    ("signals", "purge_grade", "VARCHAR(16)"),
    ("signals", "structure_time_ny", "DATETIME"),
    ("signals", "target_kind", "VARCHAR(32)"),
    ("signals", "target_price", "FLOAT"),
    ("signals", "target_grade", "VARCHAR(16)"),
    ("signals", "risk_points", "FLOAT"),
    ("signals", "reward_points", "FLOAT"),
    ("signals", "efficiency_score", "FLOAT"),
    ("signals", "setup_id", "VARCHAR(64)"),
    ("signals", "state", "VARCHAR(32)"),
    ("signals", "digits", "INTEGER"),
    # Which model produced a signal, and that model's own provenance payload.
    # Additive: every existing row is back-filled with the Model 1 default by the
    # DDL itself, so nothing that was already stored changes meaning.
    ("signals", "model", "VARCHAR(16) NOT NULL DEFAULT 'MODEL_1'"),
    ("signals", "model_meta", "TEXT NOT NULL DEFAULT '{}'"),
    # Paper-forward lifecycle on execution attempts. Existing real and skipped
    # attempts remain unclassified (empty outcome); only paper scanners opt in.
    ("trades", "outcome", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("trades", "exit_price", "FLOAT"),
    ("trades", "exit_time_utc", "DATETIME"),
    ("trades", "pnl_r", "FLOAT NOT NULL DEFAULT 0"),
    ("trades", "bars_held", "INTEGER NOT NULL DEFAULT 0"),
    # 3rader account fields. Added to an existing ``users`` table by ALTER, so
    # each carries a default an existing row can be given without a rewrite.
    # ``updated_at``/``deleted_at`` are nullable for the same reason — NULL is
    # the honest value for a row written before the column existed, and every
    # reader treats NULL there as "never updated" / "not deleted".
    ("users", "phone", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("users", "country", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("users", "avatar_path", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("users", "updated_at", "DATETIME"),
    ("users", "deleted_at", "DATETIME"),
    ("users", "password_changed_at", "DATETIME"),
    ("engine_state", "operator_snapshot", "JSON NOT NULL DEFAULT '{}'"),
    # Phase 4 A1: backtest model attribution and trade-path metadata. Additive
    # only. ``backtests.model`` is nullable with no SQL default: every row that
    # already exists keeps NULL, which is the honest value ("the run recorded
    # no model"), and a server default would silently claim Model 1.
    ("backtests", "model", "VARCHAR(16)"),
    ("backtest_trades", "mfe_price", "FLOAT"),
    ("backtest_trades", "mae_price", "FLOAT"),
    ("backtest_trades", "mfe_r", "FLOAT"),
    ("backtest_trades", "mae_r", "FLOAT"),
    ("backtest_trades", "bars_to_mfe", "INTEGER"),
    ("backtest_trades", "bars_to_mae", "INTEGER"),
    ("backtest_trades", "path_json", "TEXT"),
    # Phase 4 A2: trade outcome capture. Added to a database that already has
    # the A1 ``trade_outcomes`` table; a fresh database gets them from the
    # model. Empty/default values mean "not recorded", never a substituted fact.
    ("trade_outcomes", "state", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("trade_outcomes", "trade_id", "INTEGER"),
    ("trade_outcomes", "account_key", "VARCHAR(64)"),
    ("trade_outcomes", "position_identity", "VARCHAR(64)"),
    ("trade_outcomes", "order_time_utc", "DATETIME"),
    ("trade_outcomes", "entry_fill_msc", "INTEGER"),
    ("trade_outcomes", "exit_fill_msc", "INTEGER"),
    ("trade_outcomes", "risk_points", "FLOAT"),
    ("trade_outcomes", "money_profit", "FLOAT"),
    ("trade_outcomes", "money_commission", "FLOAT"),
    ("trade_outcomes", "money_swap", "FLOAT"),
    ("trade_outcomes", "money_fee", "FLOAT"),
    ("trade_outcomes", "mfe_price", "FLOAT"),
    ("trade_outcomes", "mae_price", "FLOAT"),
    ("trade_outcomes", "mfe_r", "FLOAT"),
    ("trade_outcomes", "mae_r", "FLOAT"),
    ("trade_outcomes", "bars_to_mfe", "INTEGER"),
    ("trade_outcomes", "bars_to_mae", "INTEGER"),
    ("trade_outcomes", "path_status", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("trade_outcomes", "path_last_bar_utc", "DATETIME"),
    ("trade_outcomes", "path_bars", "INTEGER NOT NULL DEFAULT 0"),
    ("trade_outcomes", "path_gap_bars", "INTEGER NOT NULL DEFAULT 0"),
    ("trade_outcomes", "finalized_at_utc", "DATETIME"),
    # Phase 4 A3: verified broker fill-time anchoring for the MFE/MAE path.
    ("trade_outcomes", "broker_offset_hours", "FLOAT"),
    ("trade_outcomes", "broker_offset_source", "VARCHAR(16)"),
    ("trade_outcomes", "entry_fill_time_utc", "DATETIME"),
    ("trade_outcomes", "exit_fill_time_utc", "DATETIME"),
    ("trade_outcomes", "path_first_bar_utc", "DATETIME"),
    ("trade_outcomes", "path_reason", "VARCHAR(48) NOT NULL DEFAULT ''"),
    ("trade_outcomes", "path_json", "TEXT"),
)

# Indexes to (re)assert on every startup. Safe because ``IF NOT EXISTS`` is
# understood by both SQLite and PostgreSQL.
_ENSURED_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("ix_backtests_batch_id", "backtests", "batch_id"),
    # Added with the ``model`` column: a database created before it existed gets
    # the column by ALTER, and this gives it the same index a fresh
    # ``create_all`` would have built, so filtering by model is fast either way.
    ("ix_signals_model", "signals", "model"),
    ("ix_execution_events_stage", "execution_events", "stage"),
    # Phase 4 A1. The names match what ``create_all`` builds from the models'
    # ``index=True`` declarations, so the upgraded and fresh schemas agree.
    ("ix_backtests_model", "backtests", "model"),
    ("ix_trade_outcomes_environment", "trade_outcomes", "environment"),
    ("ix_trade_outcomes_fingerprint", "trade_outcomes", "fingerprint"),
    ("ix_trade_outcomes_asset", "trade_outcomes", "asset"),
    ("ix_trade_outcomes_model", "trade_outcomes", "model"),
    ("ix_trade_outcomes_signal_id", "trade_outcomes", "signal_id"),
    ("ix_trade_outcomes_backtest_id", "trade_outcomes", "backtest_id"),
    ("ix_trade_outcomes_backtest_trade_id", "trade_outcomes", "backtest_trade_id"),
    ("ix_trade_outcomes_entry_time_utc", "trade_outcomes", "entry_time_utc"),
    ("ix_trade_outcomes_state", "trade_outcomes", "state"),
    ("ix_trade_outcomes_account_key", "trade_outcomes", "account_key"),
)

# Unique indexes the models declare with ``unique=True``. ``CREATE INDEX IF NOT
# EXISTS`` cannot express uniqueness, so these are asserted separately — an
# existing database gets the same constraint a fresh ``create_all`` builds.
_ENSURED_UNIQUE_INDEXES: tuple[tuple[str, str, str], ...] = (
    # Phase 4 A2: one outcome per execution attempt, enforced by the database
    # as well as by the capture logic, so a trade can never be counted twice.
    ("ix_trade_outcomes_trade_id", "trade_outcomes", "trade_id"),
)


def _ensure_schema(engine) -> None:
    """Apply additive migrations to an existing database (idempotent).

    Only ever adds: a missing column or a missing index. Never drops, renames or
    retypes anything, so running it against a populated database is safe.
    """
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())

    for table, column, ddl_type in _ADDED_COLUMNS:
        if table not in existing_tables:
            continue  # create_all just made it, so the column is already there
        if column in {c["name"] for c in inspector.get_columns(table)}:
            continue
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))

    for index, table, column in _ENSURED_INDEXES:
        if table not in existing_tables:
            continue
        with engine.begin() as conn:
            conn.execute(text(
                f"CREATE INDEX IF NOT EXISTS {index} ON {table} ({column})"))

    for index, table, column in _ENSURED_UNIQUE_INDEXES:
        if table not in existing_tables:
            continue
        with engine.begin() as conn:
            conn.execute(text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON {table} ({column})"))


def init_db(settings: Settings | None = None) -> None:
    """Create all tables and apply additive migrations (idempotent)."""
    ensure_schema(get_engine(settings))


def ensure_schema(engine) -> None:
    """Make a database match the models: create missing tables, add columns.

    The single entry point for schema setup, used by both :func:`init_db` (the
    CLI and the job runner) and the dashboard app. ``create_all`` alone is not
    enough for the dashboard: it only ever CREATEs a missing *table*, never
    ALTERs an existing one, so an app that started first against a database
    created by an older build would be missing every column added since — and
    the first signal insert would fail with "no such column".
    """
    Base.metadata.create_all(engine)
    _ensure_schema(engine)


def get_session(settings: Settings | None = None) -> Session:
    engine = get_engine(settings)
    maker = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    return maker()


# Columns the domain ``Signal`` fills, derived from the model itself so a new
# column needs no second edit here. ``_signal_values`` fails loudly if the
# dataclass cannot supply one, which is the whole point: a field added to
# ``Signal`` but never persisted used to be a silent data loss, not an error.
_SIGNAL_DB_ONLY = frozenset({"id", "created_at", "fingerprint"})
_SIGNAL_FIELDS: tuple[str, ...] = tuple(
    c.name for c in m.Signal.__table__.columns if c.name not in _SIGNAL_DB_ONLY
)

# The AI overlay is written twice (initial save, then after analysis), so its
# field list lives in one place too.
_AI_FIELDS: tuple[str, ...] = (
    "ai_status", "ai_score", "ai_decision", "ai_reasoning", "ai_confidence",
    "ai_strengths", "ai_risks",
)


def _signal_values(sig) -> dict:
    """Column values for a domain ``Signal``.

    ``fingerprint`` is a method on the dataclass and a column on the row, so it
    is computed rather than read. Every other field is copied straight across.
    """
    missing = [name for name in _SIGNAL_FIELDS if not hasattr(sig, name)]
    if missing:
        raise TypeError(
            f"{type(sig).__name__} has no field(s) {missing} required by the "
            "signals table — add them, or drop the column.")
    values = {name: getattr(sig, name) for name in _SIGNAL_FIELDS}
    values["fingerprint"] = sig.fingerprint()
    return values


def _batch_entry(batch_id: str, rows: list) -> dict:
    """Structural description of one backtest batch.

    Deliberately carries no scores: ranking lives in :mod:`backtesting.compare`
    so this module stays free of strategy/analysis logic.
    """
    ordered = sorted(rows, key=lambda r: r.id)
    starts = [r.start_utc for r in ordered if r.start_utc is not None]
    ends = [r.end_utc for r in ordered if r.end_utc is not None]
    created = [r.created_at for r in ordered if r.created_at is not None]
    return {
        "batch_id": batch_id,
        "rows": ordered,
        "n_assets": len(ordered),
        "assets": [r.asset for r in ordered],
        "created_at": max(created) if created else None,
        "start_utc": min(starts) if starts else None,
        "end_utc": max(ends) if ends else None,
    }


class Repository:
    """Persistence facade used by the scanner, backtester and Flask app."""

    def __init__(self, settings: Settings | None = None, session: Session | None = None,
                 engine=None):
        """``engine`` shares one pool while keeping the session *owned*.

        The distinction matters because :meth:`close` only closes a session this
        object created. A caller that passes ``session=`` is saying it manages
        that session's lifetime, so ``close`` deliberately leaves it alone —
        which is right for a request-scoped session dropped at teardown, and
        wrong for a short-lived read, where the connection would be held until
        the garbage collector happened to run. A bounded pool (SQLite's default
        is 15 connections) then runs dry and every later request waits out the
        full 30-second pool timeout.

        ``engine`` is for that second case: build me a session from this shared
        engine and I will close it, returning the connection to the pool the
        moment the read is done.
        """
        self.settings = settings or get_settings()
        self._own_session = session is None
        if session is not None:
            self.session = session
        elif engine is not None:
            self.session = sessionmaker(bind=engine, expire_on_commit=False,
                                        future=True)()
        else:
            self.session = get_session(settings)

    def close(self) -> None:
        if self._own_session:
            self.session.close()

    def __enter__(self) -> "Repository":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # Signals
    # ------------------------------------------------------------------ #
    def fingerprint_exists(self, fingerprint: str) -> bool:
        row = self.session.execute(
            select(m.Signal.id).where(m.Signal.fingerprint == fingerprint)
        ).first()
        return row is not None

    def _signal_row(self, sig) -> m.Signal:
        row = self.session.scalar(select(m.Signal).where(m.Signal.fingerprint == sig.fingerprint()))
        if row is None:
            row = m.Signal(**_signal_values(sig))
            self.session.add(row)
        return row

    def save_signal(self, sig) -> m.Signal:
        """Insert a domain Signal as a row; dedupe on fingerprint (idempotent)."""
        row = self._signal_row(sig)
        if row.id is None:
            self.session.commit()
        return row

    def start_execution_trace(
        self, sig, *, block_reason: str = "", reject_duplicate: bool = False,
    ) -> tuple[m.Signal | None, ExecutionTrace] | None:
        """Record a live signal; optionally admit an exact fingerprint only once."""
        started_ns, generated_at = monotonic_ns(), _utcnow()
        with self.risk_transaction():
            row = None if block_reason else self._signal_row(sig)
            # The indexed lookup and new signal commit share the same SQLite
            # writer reservation. A crash before the outcome is known must
            # not allow a second live send of this exact setup.
            if reject_duplicate and row is not None and row.id is not None:
                return None
            self.session.flush()
            trace = ExecutionTrace(uuid4().hex, row.id if row is not None else None,
                                   sig.fingerprint(), sig.model, sig.asset, sig.direction, started_ns)
            self.append_execution_event(trace, "SIGNAL_GENERATED", occurred_at_utc=generated_at,
                                        evidence={"signal_time_utc": sig.entry_time_utc.isoformat()})
            stage = {"APPROVED": "SIGNAL_APPROVED", "REJECTED": "SIGNAL_REJECTED"}.get(
                sig.status, "SIGNAL_NOT_APPROVED")
            self.append_execution_event(trace, stage, reason=sig.reason,
                evidence={"signal_status": sig.status, "strategy_risk_approved": sig.risk_approved})
            if block_reason:
                self.append_execution_event(trace, "INELIGIBLE", reason=block_reason)
        return row, trace

    def append_execution_event(self, trace, stage: str, *, occurred_at_utc: datetime | None = None,
                               reason: str = "", evidence: dict | None = None,
                               broker_reference: str | None = None, subject: str = "") -> None:
        """Stage a fact in the caller's transaction; do not commit inside the send gate."""
        self.session.add(m.ExecutionEvent(attempt_id=trace.attempt_id, signal_id=trace.signal_id,
            fingerprint=trace.fingerprint, model=trace.model, asset=trace.asset, direction=trace.direction,
            stage=stage, occurred_at_utc=occurred_at_utc or _utcnow(), reason=reason,
            evidence=evidence or {}, broker_reference=broker_reference, subject=subject))

    def execution_events(self, *, signal_id: int | None = None, attempt_id: str | None = None,
                         fingerprint: str | None = None) -> list[m.ExecutionEvent]:
        """Journal in insertion order; native broker times are in each event's evidence."""
        filters = {"signal_id": signal_id, "attempt_id": attempt_id, "fingerprint": fingerprint}
        stmt = select(m.ExecutionEvent).filter_by(**{k: v for k, v in filters.items() if v is not None})
        return list(self.session.scalars(stmt.order_by(m.ExecutionEvent.id)))

    def execution_monitoring_events(self, start: datetime, through: datetime) -> Iterator[m.ExecutionEvent]:
        """One statement for the day's signal cohort and its order evidence as of the read."""
        row = m.ExecutionEvent
        cohort = select(row.attempt_id).where(
            row.stage == "SIGNAL_GENERATED", row.occurred_at_utc.between(start, through))
        stmt = (select(row).where(row.attempt_id.in_(cohort), row.occurred_at_utc <= through,
                    or_(row.subject == "order", row.stage.in_(("SIGNAL_GENERATED", "SUBMISSION_PREPARED",
                        "ORDER_SUBMITTED", "BROKER_RESPONSE", "EXECUTION_FAILED", "INELIGIBLE"))))
                .order_by(row.attempt_id, row.id).execution_options(yield_per=256))
        yield from self.session.scalars(stmt)

    def pending_execution_events(self, limit: int) -> list[m.ExecutionEvent]:
        """Latest unresolved **order** state per attempt, not the latest journal row.

        A local Trade save or an open position doesn't resolve an order's
        pending remainder. Reconciliation can add ACCEPTED after learning a
        terminal order state; that derived fact must not reopen the attempt.
        """
        pending = ("SUBMISSION_PREPARED", "ORDER_SUBMITTED", "EXECUTION_UNCERTAIN",
                   "ORDER_STARTED", "ORDER_PLACED", "ORDER_PARTIAL", "ORDER_UNVERIFIED",
                   "ORDER_REQUEST_ADD", "ORDER_REQUEST_MODIFY", "ORDER_REQUEST_CANCEL")
        terminal = ("INELIGIBLE", "EXECUTION_FAILED", "ORDER_REJECTED", "ORDER_FILLED",
                    "ORDER_CANCELLED", "ORDER_EXPIRED")
        row, other = m.ExecutionEvent, aliased(m.ExecutionEvent)

        def relevant(event, stages):
            return and_(event.stage.in_((*stages, "ACCEPTED")),
                        or_(event.stage != "ACCEPTED", event.evidence["source"].as_string() == "order_send"))

        superseded = select(other.id).where(other.attempt_id == row.attempt_id,
            other.id > row.id, relevant(other, (*pending, *terminal))).exists()
        # A known request-build error is not in flight even if subsequent
        # reconciliation observes no broker evidence for the prepared anchor.
        never_sent = select(other.id).where(other.attempt_id == row.attempt_id,
            other.stage == "EXECUTION_FAILED", other.subject == "").exists()
        stmt = (select(row).where(relevant(row, pending), ~superseded, ~never_sent)
                .order_by(row.id.desc()).limit(limit))
        return list(self.session.scalars(stmt))

    def recent_execution_failures(self, limit: int) -> list[m.ExecutionEvent]:
        return list(self.session.scalars(select(m.ExecutionEvent)
            .where(m.ExecutionEvent.stage.in_(("EXECUTION_FAILED", "EXECUTOR_ERROR")))
            .order_by(m.ExecutionEvent.id.desc()).limit(limit)))

    def update_signal_ai(self, signal_id: int, sig) -> m.Signal | None:
        """Persist a signal's AI overlay after analysis (deduped save first)."""
        row = self.session.get(m.Signal, signal_id)
        if row is None:
            return None
        for name in _AI_FIELDS:
            value = getattr(sig, name)
            # The JSON columns must hold a plain list, never None or a tuple.
            if name in ("ai_strengths", "ai_risks"):
                value = list(value or [])
            setattr(row, name, value)
        self.session.commit()
        return row

    def recent_signals(self, limit: int = 100) -> list[m.Signal]:
        rows = self.session.execute(
            select(m.Signal).order_by(m.Signal.id.desc()).limit(limit)
        ).scalars().all()
        return list(rows)

    def get_signal(self, signal_id: int) -> m.Signal | None:
        return self.session.get(m.Signal, signal_id)

    def find_signals(self, *, status: str | None = None, asset: str | None = None,
                     direction: str | None = None, session: str | None = None,
                     model: str | None = None,
                     date_from: datetime | None = None,
                     date_to: datetime | None = None,
                     limit: int = 500) -> list[m.Signal]:
        """Filtered listing (newest first) for the dashboard signals page.

        Every filter past ``status``/``asset`` is optional and defaulted, so the
        original two-argument call sites (the admin signals page, the tests)
        behave exactly as before.

        ``session`` matches ``session_primary`` — the single session the setup is
        *filed under*, which is what the UI displays and lets a reader filter by.
        ``session_keys`` is the full overlap list and would match several rows
        per setup, so it is deliberately not what this filters on.

        ``date_from``/``date_to`` are naive-UTC instants compared against
        ``entry_time_utc`` (inclusive at both ends). Conversion from a NY date
        picker happens in the caller, through ``trading.time_utils``.
        """
        stmt = select(m.Signal)
        if status:
            stmt = stmt.where(m.Signal.status == status)
        if asset:
            stmt = stmt.where(m.Signal.asset == asset)
        if direction:
            stmt = stmt.where(m.Signal.direction == direction)
        if session:
            stmt = stmt.where(m.Signal.session_primary == session)
        if model:
            stmt = stmt.where(m.Signal.model == model)
        if date_from is not None:
            stmt = stmt.where(m.Signal.entry_time_utc >= date_from)
        if date_to is not None:
            stmt = stmt.where(m.Signal.entry_time_utc <= date_to)
        stmt = stmt.order_by(m.Signal.id.desc()).limit(limit)
        return list(self.session.execute(stmt).scalars().all())

    def distinct_sessions(self) -> list[str]:
        """Session keys actually present in the signal history, for a filter list.

        Read from the data rather than from ``trading.sessions`` so the filter
        offers only values that can return rows — a dropdown listing sessions
        that produce nothing reads as a broken filter.
        """
        rows = self.session.execute(
            select(m.Signal.session_primary).where(m.Signal.session_primary != "")
            .distinct().order_by(m.Signal.session_primary)
        ).scalars().all()
        return [r for r in rows if r]

    def active_setups(self, limit: int = 50, *,
                      date_from: datetime | None = None,
                      date_to: datetime | None = None) -> list[m.Signal]:
        """Setups the engine has confirmed and that are still actionable.

        "Active" means APPROVED — the deterministic rules and the risk manager
        both passed, so it is a setup the platform is standing behind. Pending
        and rejected rows are history, not active setups.

        ``date_from``/``date_to`` are optional naive-UTC bounds on
        ``entry_time_utc``. The client surfaces pass today's New York day so the
        active feed shows only setups that are eligible *today*; the stored rows
        and the history page are never filtered by this method's callers.
        """
        return self.find_signals(status="APPROVED", date_from=date_from,
                                 date_to=date_to, limit=limit)

    def count_signals(self, status: str | None = None) -> int:
        stmt = select(func.count()).select_from(m.Signal)
        if status is not None:
            stmt = stmt.where(m.Signal.status == status)
        return int(self.session.execute(stmt).scalar_one())

    def signals_since(self, after_utc: datetime, limit: int = 500) -> list[m.Signal]:
        rows = self.session.execute(
            select(m.Signal).where(m.Signal.entry_time_utc >= after_utc)
            .order_by(m.Signal.entry_time_utc.asc()).limit(limit)
        ).scalars().all()
        return list(rows)

    def signals_after_id(self, after_id: int, limit: int = 50) -> list[m.Signal]:
        """Signals with a higher id than ``after_id`` (dashboard live feed)."""
        rows = self.session.execute(
            select(m.Signal).where(m.Signal.id > after_id)
            .order_by(m.Signal.id.asc()).limit(limit)
        ).scalars().all()
        return list(rows)

    def max_signal_id(self) -> int:
        """Highest signal id, or 0 when the table is empty."""
        return int(self.session.execute(
            select(func.max(m.Signal.id))).scalar() or 0)

    # ------------------------------------------------------------------ #
    # Trades (execution attempts)
    # ------------------------------------------------------------------ #
    def save_trade(self, result, signal_id: int | None = None, *,
                   trace: ExecutionTrace | None = None) -> m.Trade:
        row = m.Trade(
            signal_id=signal_id,
            fingerprint=result.signal_fingerprint,
            asset=result.asset,
            symbol=result.symbol,
            direction=result.direction,
            entry=result.entry,
            sl=result.sl,
            tp=result.tp,
            lots=result.lots,
            status=result.status,
            reason=result.reason,
            requested_at_utc=result.requested_at_utc,
            outcome=getattr(result, "outcome", ""),
            exit_price=getattr(result, "exit_price", None),
            exit_time_utc=getattr(result, "exit_time_utc", None),
            pnl_r=getattr(result, "pnl_r", 0.0),
            bars_held=getattr(result, "bars_held", 0),
        )
        reference = getattr(result, "broker_reference", None)
        if not reference and trace is None:
            self.session.add(row)
            self.session.commit()
            return row
        # Save the local result and any correlation link together. Re-saving
        # the same prepared broker request remains idempotent.
        with self.risk_transaction():
            submission = None
            if reference:
                submission = self.session.get(m.BrokerSubmission, reference, populate_existing=True)
                if (submission is None or submission.voided
                        or (submission.fingerprint, submission.symbol, submission.direction,
                            submission.requested_volume) != (row.fingerprint, row.symbol,
                                                             row.direction, row.lots)):
                    raise ValueError("Trade does not match its broker submission anchor")
                if submission.trade_id is not None:
                    existing = self.session.get(m.Trade, submission.trade_id)
                    if existing is None:
                        raise ValueError("Broker submission references a missing trade")
                    return existing
            self.session.add(row)
            self.session.flush()
            if submission is not None:
                submission.trade_id = row.id
            if trace is not None:
                if (trace.signal_id, trace.fingerprint, trace.asset, trace.direction) != (
                        row.signal_id, row.fingerprint, row.asset, row.direction):
                    raise ValueError("Trade does not match its execution trace")
                if row.status == "SKIPPED" or row.reason == "no_broker_symbol":
                    self.append_execution_event(trace, "INELIGIBLE", reason=row.reason)
                if row.reason == "no_broker_symbol":
                    self.append_execution_event(trace, "EXECUTION_FAILED", reason=row.reason)
                self.append_execution_event(trace, "TRADE_RECORDED", reason=row.reason,
                    broker_reference=reference, evidence={"trade_id": row.id, "local_status": row.status})
        return row

    # ------------------------------------------------------------------ #
    # Broker reconciliation. These facts never rewrite Trade or Signal.
    # ------------------------------------------------------------------ #
    def prepare_broker_submission(self, **fields) -> None:
        self.session.add(m.BrokerSubmission(**fields))

    def update_broker_submission(self, reference: str, **fields) -> None:
        row = self.session.get(m.BrokerSubmission, reference, populate_existing=True)
        if row is None:
            raise ValueError("Missing broker submission anchor")
        for name, value in fields.items():
            setattr(row, name, value)

    def broker_submissions(self, account: str) -> list[m.BrokerSubmission]:
        return list(self.session.scalars(select(m.BrokerSubmission)
            .where(m.BrokerSubmission.account_key == account, m.BrokerSubmission.voided.is_(False))
            .order_by(m.BrokerSubmission.reference).execution_options(populate_existing=True)))

    def broker_submission_trades(self, account: str) -> dict[int, m.Trade]:
        rows = self.session.scalars(select(m.Trade).join(m.BrokerSubmission,
            m.BrokerSubmission.trade_id == m.Trade.id).where(m.BrokerSubmission.account_key == account)
            .execution_options(populate_existing=True))
        return {row.id: row for row in rows}

    def unlinked_broker_trades(self, since: datetime, until: datetime) -> list[m.Trade]:
        """Legacy live attempts have no provable account or broker identity."""
        linked = select(m.BrokerSubmission.reference).where(m.BrokerSubmission.trade_id == m.Trade.id)
        return list(self.session.scalars(select(m.Trade).where(
            m.Trade.outcome == "", m.Trade.requested_at_utc >= since,
            m.Trade.requested_at_utc <= until, ~linked.exists(),
            or_(m.Trade.status == "SENT", (m.Trade.status == "FAILED") & or_(
                m.Trade.reason.startswith("broker_rejected:"),
                m.Trade.reason.startswith("order_send_error:"))))))

    def broker_observations(self, account: str) -> dict[tuple[str, str], dict]:
        rows = self.session.scalars(select(m.BrokerObservation)
            .where(m.BrokerObservation.account_key == account)
            .execution_options(populate_existing=True))
        return {(row.kind, row.record_key): row.details for row in rows}

    def all_broker_observations(self, kind: str | None = None) -> list[m.BrokerObservation]:
        """Every broker observation row (optionally one kind), deterministic order.

        Read-only Phase 2 support: the intelligence layer reconstructs
        verified broker outcomes from this evidence without ever writing it.
        """
        stmt = select(m.BrokerObservation)
        if kind is not None:
            stmt = stmt.where(m.BrokerObservation.kind == kind)
        stmt = stmt.order_by(m.BrokerObservation.account_key,
                             m.BrokerObservation.kind,
                             m.BrokerObservation.record_key)
        return list(self.session.scalars(
            stmt.execution_options(populate_existing=True)))

    def broker_dashboard_rows(self, account: str | None, limit: int) -> dict:
        """Read bounded account evidence and its watermark, without polling MT5."""
        table = m.BrokerObservation
        poll_key = ("", "poll", "terminal")

        def watermark():
            poll = self.session.get(table, poll_key, populate_existing=True)
            return (poll.checked_at_utc, poll.details) if poll is not None else (None, {})

        checked_at, poll = watermark()
        matched = bool(account and poll.get("account_key") == account)
        positions = []
        if matched and poll.get("state") == "OBSERVED":
            positions = list(self.session.scalars(select(table).where(
                table.account_key == account, table.kind == "position",
                table.details["state"].as_string() == "OPEN")
                .order_by(table.record_key).limit(limit).execution_options(populate_existing=True)))
        scope = (table.account_key == "") & (table.kind == "legacy_trade")
        if account:
            scope = scope | (table.account_key == account)
        issues = list(self.session.scalars(select(table).where(
            scope, func.json_array_length(table.details["issues"]) > 0)
            .order_by(table.checked_at_utc.desc(), table.kind, table.record_key)
            .limit(limit).execution_options(populate_existing=True)))
        # A reconciliation pass atomically advances its watermark. Never mix
        # that new book with a previous pass's time or account identity.
        if watermark() != (checked_at, poll):
            return {"state": "CHANGED", "checked_at": None, "matched": False,
                    "positions": [], "issues": []}
        return {"state": poll.get("state"), "checked_at": checked_at, "matched": matched,
                "positions": positions, "issues": issues}

    def save_broker_observations(self, checked_at: datetime, *, account: str | None,
                                 entries: dict, error: str = "",
                                 trade_mode: int | None = None) -> None:
        """Publish one pass atomically. An outage or stale pass cannot erase facts.

        ``trade_mode`` (Phase 2 Task 3) is the broker-reported raw
        ACCOUNT_TRADE_MODE_* int for the polled account, or None when the
        terminal did not report one - null in the poll evidence means
        *unknown*, never a guessed classification. It is stored only in the
        poll row's details; no existing field changes meaning.
        """
        poll_key = ("", "poll", "terminal")
        with self.risk_transaction():
            poll = self.session.get(m.BrokerObservation, poll_key, populate_existing=True)
            if poll is not None and poll.checked_at_utc >= checked_at:
                return
            updates = {} if error else dict(entries)
            updates[poll_key] = {"state": "UNAVAILABLE" if error else "OBSERVED",
                                 "account_key": account, "error": error,
                                 "trade_mode": trade_mode}
            changed_references = set()
            for key, details in updates.items():
                row = self.session.get(m.BrokerObservation, key, populate_existing=True)
                if row is not None and row.details == details:
                    if key == poll_key:
                        row.checked_at_utc = checked_at
                    continue
                previous = row.details if row is not None else None
                if row is None:
                    row = m.BrokerObservation(account_key=key[0], kind=key[1], record_key=key[2])
                    self.session.add(row)
                row.details = details
                row.checked_at_utc = checked_at
                self.session.add(m.SystemEvent(level="WARN" if error or details.get("issues") else "INFO",
                    source="reconciliation", event_time_utc=checked_at,
                    message=json.dumps({"account_key": key[0] or None, "kind": key[1], "key": key[2],
                                        "previous_state": previous.get("state") if previous else None,
                                        "evidence": details}, sort_keys=True, allow_nan=False)))
                if key[0] == account and key[1] == "submission":
                    changed_references.add(key[2])
                elif key[0] == account and key[1] == "position":
                    changed_references.update(details.get("links", {}))
            if changed_references:
                self._trace_broker_observations(checked_at, account, updates, changed_references)

    def _trace_broker_observations(self, checked_at, account, updates, references) -> None:
        # Only new trace anchors, on the exact polled account. Never backfill
        # an earlier Trade based on its fingerprint, symbol or volume.
        prepared = self.session.scalars(select(m.ExecutionEvent)
            .join(m.BrokerSubmission, m.BrokerSubmission.reference == m.ExecutionEvent.broker_reference)
            .where(m.ExecutionEvent.stage == "SUBMISSION_PREPARED",
                   m.ExecutionEvent.broker_reference.in_(references),
                   m.BrokerSubmission.account_key == account, m.BrokerSubmission.voided.is_(False))
            .order_by(m.ExecutionEvent.id)).all()
        for trace in prepared:
            reference = trace.broker_reference
            submission = updates.get((account, "submission", reference))
            if submission is None:
                continue
            symbol = trace.evidence["symbol"]
            state, reason, deals = order_facts(submission, symbol, trace.direction)
            evidence = {key: submission.get(key) for key in (
                "order_ticket", "response_deal_ticket", "retcode", "broker_order", "deals", "issues")}
            evidence.update(source="reconciliation", reported_state=submission["state"])
            self._append_observed_stage(trace, f"ORDER_{state}", "order", checked_at, evidence, reason)
            if state in {"PLACED", "PARTIAL", "FILLED"} or deals:
                self._append_observed_stage(trace, "ACCEPTED", "acceptance", checked_at, evidence)
            if state == "REJECTED":
                self._append_observed_stage(trace, "EXECUTION_FAILED", "broker_rejection", checked_at,
                                            evidence, "broker_order_rejected")

            openings = {}
            for deal in deals:
                # OUT/OUT_BY can reduce another trade's exposure on netting
                # accounts. They are executions, not newly opened positions.
                if deal["entry"] in (0, 2) and deal["broker_time_msc"]:
                    openings.setdefault(deal["position"], []).append(deal)
            for ident, fills in openings.items():
                position = updates.get((account, "position", ident))
                if not position or reference not in position.get("links", {}):
                    continue
                fact = position_fact(position, fills, symbol, trace.direction)
                if fact is None:
                    continue
                stage, broker, reason = fact
                self._append_observed_stage(trace, stage, f"position:{ident}", checked_at,
                    {"source": "reconciliation", "position_identifier": ident,
                     "opening_deal_tickets": [fill["ticket"] for fill in fills], "broker": broker}, reason)

    def _append_observed_stage(self, trace, stage, subject, checked_at, evidence, reason="") -> None:
        previous = self.session.scalar(select(m.ExecutionEvent)
            .where(m.ExecutionEvent.attempt_id == trace.attempt_id, m.ExecutionEvent.subject == subject)
            .order_by(m.ExecutionEvent.id.desc()).limit(1))
        if previous is not None and previous.stage == stage:
            if subject != "order" or (previous.evidence == evidence and previous.reason == reason):
                return
        self.append_execution_event(trace, stage, subject=subject, reason=reason, evidence=evidence,
                                    occurred_at_utc=checked_at, broker_reference=trace.broker_reference)

    def trades_by_ids(self, ids) -> dict[int, m.Trade]:
        """Bulk trade lookup by primary key (Phase 2 read layer)."""
        wanted = [int(i) for i in ids]
        if not wanted:
            return {}
        rows = self.session.scalars(
            select(m.Trade).where(m.Trade.id.in_(wanted))).all()
        return {row.id: row for row in rows}

    def signals_by_ids(self, ids) -> dict[int, m.Signal]:
        """Bulk signal lookup by primary key (Phase 2 read layer)."""
        wanted = [int(i) for i in ids]
        if not wanted:
            return {}
        rows = self.session.scalars(
            select(m.Signal).where(m.Signal.id.in_(wanted))).all()
        return {row.id: row for row in rows}

    def recent_trades(self, limit: int = 100) -> list[m.Trade]:
        rows = self.session.execute(
            select(m.Trade).order_by(m.Trade.id.desc()).limit(limit)
        ).scalars().all()
        return list(rows)

    def trades_for_fingerprint(self, fingerprint: str, limit: int = 50) -> list[m.Trade]:
        """Execution attempts recorded against a given signal fingerprint."""
        rows = self.session.execute(
            select(m.Trade).where(m.Trade.fingerprint == fingerprint)
            .order_by(m.Trade.id.desc()).limit(limit)
        ).scalars().all()
        return list(rows)

    def count_trades(self, status: str | None = None) -> int:
        stmt = select(func.count()).select_from(m.Trade)
        if status is not None:
            stmt = stmt.where(m.Trade.status == status)
        return int(self.session.execute(stmt).scalar_one())

    def open_paper_trades(self, *, model: str, asset: str | None = None
                          ) -> list[tuple[m.Trade, m.Signal]]:
        """Persisted OPEN paper positions and their producing signals."""
        stmt = (select(m.Trade, m.Signal)
                .join(m.Signal, m.Trade.signal_id == m.Signal.id)
                .where(m.Signal.model == model, m.Trade.outcome == "OPEN")
                .order_by(m.Trade.id))
        if asset is not None:
            stmt = stmt.where(m.Trade.asset == asset)
        return list(self.session.execute(stmt).all())

    def close_paper_trade(self, trade_id: int, *, outcome: str,
                          exit_price: float, exit_time_utc: datetime,
                          pnl_r: float, bars_held: int) -> m.Trade | None:
        """Settle one OPEN paper position exactly once."""
        if outcome not in {"WIN", "LOSS"}:
            raise ValueError(f"invalid paper outcome: {outcome}")
        row = self.session.get(m.Trade, trade_id)
        if row is None or row.outcome != "OPEN":
            return None
        row.outcome = outcome
        row.exit_price = float(exit_price)
        row.exit_time_utc = exit_time_utc
        row.pnl_r = float(pnl_r)
        row.bars_held = max(1, int(bars_held))
        self.session.commit()
        return row

    def execution_attempts_by_reason(self, reasons, *, asset: str | None = None
                                     ) -> list[tuple[m.Trade, m.Signal | None]]:
        """All execution attempts carrying any of `reasons`, with their signal.

        Read-only Phase 2 support, ordered by trade id so normalization -
        including duplicate detection - is deterministic. The signal side is
        a LEFT JOIN: attempts whose signal row is gone surface with ``None``
        instead of disappearing, so the caller can account for them. ``asset``
        narrows the scan for the Phase 4 capture sweeps; the normalizers pass
        nothing and keep their previous scope.
        """
        stmt = (select(m.Trade, m.Signal)
                .outerjoin(m.Signal, m.Trade.signal_id == m.Signal.id)
                .where(m.Trade.reason.in_(list(reasons)))
                .order_by(m.Trade.id))
        if asset is not None:
            stmt = stmt.where(m.Trade.asset == asset)
        return list(self.session.execute(stmt).all())

    def model_performance(self, model: str) -> dict[str, int | float]:
        """Independent persisted signal and paper-performance statistics."""
        def signal_count(status: str | None = None) -> int:
            stmt = (select(func.count()).select_from(m.Signal)
                    .where(m.Signal.model == model))
            if status is not None:
                stmt = stmt.where(m.Signal.status == status)
            return int(self.session.execute(stmt).scalar_one())

        def trade_count(*, status: str | None = None,
                        outcome: str | None = None) -> int:
            stmt = (select(func.count()).select_from(m.Trade)
                    .join(m.Signal, m.Trade.signal_id == m.Signal.id)
                    .where(m.Signal.model == model))
            if status is not None:
                stmt = stmt.where(m.Trade.status == status)
            if outcome is not None:
                stmt = stmt.where(m.Trade.outcome == outcome)
            return int(self.session.execute(stmt).scalar_one())

        wins = trade_count(outcome="WIN")
        losses = trade_count(outcome="LOSS")
        closed = wins + losses
        total_r_stmt = (select(func.coalesce(func.sum(m.Trade.pnl_r), 0.0))
                        .select_from(m.Trade)
                        .join(m.Signal, m.Trade.signal_id == m.Signal.id)
                        .where(m.Signal.model == model,
                               m.Trade.outcome.in_(("WIN", "LOSS"))))
        total_r = float(self.session.execute(total_r_stmt).scalar_one())

        return {
            "signals_total": signal_count(),
            "signals_approved": signal_count("APPROVED"),
            "signals_rejected": signal_count("REJECTED"),
            "paper_trades": trade_count(),
            "paper_open": trade_count(outcome="OPEN"),
            "paper_wins": wins,
            "paper_losses": losses,
            "paper_closed": closed,
            "paper_win_rate": wins / closed if closed else 0.0,
            "paper_total_r": total_r,
            "paper_skipped": trade_count(status="SKIPPED"),
            "orders_sent": trade_count(status="SENT"),
            "orders_failed": trade_count(status="FAILED"),
        }

    def count_backtests(self) -> int:
        return int(self.session.execute(
            select(func.count()).select_from(m.Backtest)).scalar_one())

    # ------------------------------------------------------------------ #
    # Backtests
    # ------------------------------------------------------------------ #
    def save_backtest(self, *, name: str, asset: str, symbol: str | None,
                      start_utc: datetime | None, end_utc: datetime | None,
                      params: dict, summary: dict,
                      trades: list[dict],
                      batch_id: str | None = None,
                      model: str | None = None) -> m.Backtest:
        """Persist one backtest run and its simulated trades.

        ``model`` records the run's own declaration and is validated against
        :data:`backtesting.attribution.BACKTEST_MODELS`; when it is omitted the
        tag the engine already writes into ``params["model"]`` is used. A run
        that declares neither is stored NULL — attribution is never inferred,
        so a legacy-shaped run does not become Model 1 by default.
        """
        attributed = attribution_to_store(model, params)
        bt = m.Backtest(
            name=name, asset=asset, symbol=symbol, batch_id=batch_id,
            start_utc=start_utc, end_utc=end_utc, model=attributed,
            params_json=params, summary_json=summary,
        )
        self.session.add(bt)
        self.session.flush()  # obtain bt.id
        for t in trades:
            self.session.add(m.BacktestTrade(backtest_id=bt.id, **t))
        self.session.commit()
        return bt

    def recent_backtests(self, limit: int = 50) -> list[m.Backtest]:
        rows = self.session.execute(
            select(m.Backtest).order_by(m.Backtest.id.desc()).limit(limit)
        ).scalars().all()
        return list(rows)

    def backtest_batch(self, batch_id: str) -> list[m.Backtest]:
        """Every per-asset row produced by one batch request, in run order."""
        rows = self.session.execute(
            select(m.Backtest).where(m.Backtest.batch_id == batch_id)
            .order_by(m.Backtest.id.asc())
        ).scalars().all()
        return list(rows)

    def recent_batches(self, limit: int = 20, scan: int = 500) -> list[dict]:
        """Backtest campaigns, newest first.

        Returns structural rows only — ``batch_id``, the rows, the window — and
        leaves ranking to :mod:`backtesting.compare`, so this module stays a
        persistence facade with no scoring logic.

        A row with ``batch_id IS NULL`` predates batching (or came from a
        single-asset run on an older build). Each one is surfaced as its own
        one-asset batch rather than dropped, so no history disappears.
        """
        rows = self.session.execute(
            select(m.Backtest).order_by(m.Backtest.id.desc()).limit(scan)
        ).scalars().all()

        batches: list[dict] = []
        grouped: dict[str, dict] = {}
        for row in rows:
            if row.batch_id is None:
                batches.append(_batch_entry(f"single:{row.id}", [row]))
                continue
            entry = grouped.get(row.batch_id)
            if entry is None:
                entry = {"batch_id": row.batch_id, "rows": []}
                grouped[row.batch_id] = entry
                batches.append(entry)
            entry["rows"].append(row)

        out = [_batch_entry(b["batch_id"], b["rows"]) for b in batches]
        return out[:limit]

    def get_backtest(self, backtest_id: int) -> m.Backtest | None:
        return self.session.get(m.Backtest, backtest_id)

    def backtest_trades(self, backtest_id: int) -> list[m.BacktestTrade]:
        rows = self.session.execute(
            select(m.BacktestTrade).where(m.BacktestTrade.backtest_id == backtest_id)
            .order_by(m.BacktestTrade.entry_time_utc.asc())
        ).scalars().all()
        return list(rows)

    def all_backtest_trade_rows(self) -> list[tuple[m.Backtest, m.BacktestTrade]]:
        """Every backtest trade with its parent run, deterministic order.

        Read-only Phase 2 support. Model attribution is *not* resolved here:
        Phase 4 A1 added an explicit ``Backtest.model`` column, but the
        intelligence read layer still uses each run's ``params_json`` (where it
        resolves to the same value for runs that declared one) and labels legacy
        runs unattributed rather than guessing. See
        :mod:`backtesting.attribution` for the write-time rules.
        """
        stmt = (select(m.Backtest, m.BacktestTrade)
                .join(m.BacktestTrade, m.BacktestTrade.backtest_id == m.Backtest.id)
                .order_by(m.Backtest.id, m.BacktestTrade.id))
        return list(self.session.execute(stmt).all())

    # ------------------------------------------------------------------ #
    # Trade outcomes (Phase 4 A2)
    # ------------------------------------------------------------------ #
    def trade_outcome_for_trade(self, trade_id: int) -> m.TradeOutcome | None:
        """The one outcome recorded for an execution attempt, if any."""
        return self.session.scalar(
            select(m.TradeOutcome).where(m.TradeOutcome.trade_id == trade_id))

    def trade_outcomes(self, *, environment: str | None = None,
                       state: str | None = None, asset: str | None = None
                       ) -> list[m.TradeOutcome]:
        """Outcome rows filtered by environment/state/asset, oldest first."""
        stmt = select(m.TradeOutcome)
        if environment is not None:
            stmt = stmt.where(m.TradeOutcome.environment == environment)
        if state is not None:
            stmt = stmt.where(m.TradeOutcome.state == state)
        if asset is not None:
            stmt = stmt.where(m.TradeOutcome.asset == asset)
        return list(self.session.scalars(stmt.order_by(m.TradeOutcome.id)))

    def open_trade_outcomes(self, asset: str | None = None) -> list[m.TradeOutcome]:
        """``OPEN`` outcomes — the trackers a closed M1 bar can advance."""
        return self.trade_outcomes(state="OPEN", asset=asset)

    def closed_trade_outcomes(self, environment: str | None = None
                              ) -> list[m.TradeOutcome]:
        """Finalized outcomes, read by the Phase 2 normalizers."""
        return self.trade_outcomes(environment=environment, state="CLOSED")

    def save_trade_outcome(self, fields: dict) -> m.TradeOutcome | None:
        """Stage one outcome row; idempotent on ``trade_id``.

        Returns the existing row unchanged when that attempt already has an
        outcome (the unique ``trade_id`` index enforces the same rule), or the
        newly staged row. The caller owns the commit, so a capture failure can
        roll back without touching any other pending work.
        """
        trade_id = fields.get("trade_id")
        if trade_id is not None:
            existing = self.trade_outcome_for_trade(int(trade_id))
            if existing is not None:
                return existing
        row = m.TradeOutcome(**fields)
        self.session.add(row)
        self.session.flush()
        return row

    # ------------------------------------------------------------------ #
    # System events
    # ------------------------------------------------------------------ #
    def log_event(self, level: str, source: str, message: str) -> None:
        self.session.add(m.SystemEvent(level=level, source=source, message=message))
        self.session.commit()

    # ------------------------------------------------------------------ #
    # Phase 3 news intelligence (Task 2). Advisory evidence only.
    # ------------------------------------------------------------------ #
    def upsert_news_item(self, fields: dict) -> tuple[m.NewsItem, bool]:
        """Insert one news item, or return the existing row for its URL.

        Deduplication key is (provider, url_hash): an existing row is returned
        unchanged (first-seen wins — `fetched_at_utc` is the first sighting)
        with ``created=False``. ``fields`` carries naive-UTC datetimes.
        """
        existing = self.session.execute(
            select(m.NewsItem).where(
                m.NewsItem.provider == fields["provider"],
                m.NewsItem.url_hash == fields["url_hash"])).scalar_one_or_none()
        if existing is not None:
            return existing, False
        row = m.NewsItem(**fields)
        self.session.add(row)
        self.session.commit()
        return row, True

    def news_content_hash_seen(self, content_hash: str, *, since_utc) -> bool:
        """True when this headline content was already stored since ``since_utc``.

        Catches syndicated duplicates (same headline, different URL/source)
        inside the caller's window; the window is what keeps a legitimately
        repeated headline on a later day from counting as a duplicate.
        """
        row = self.session.execute(
            select(m.NewsItem.id).where(
                m.NewsItem.content_hash == content_hash,
                m.NewsItem.published_at_utc >= since_utc).limit(1)).first()
        return row is not None

    def recent_news(self, *, since_utc=None, limit: int = 50) -> list[m.NewsItem]:
        """Newest-published news items at/after ``since_utc`` (all stored)."""
        stmt = select(m.NewsItem).order_by(m.NewsItem.published_at_utc.desc())
        if since_utc is not None:
            stmt = stmt.where(m.NewsItem.published_at_utc >= since_utc)
        return list(self.session.execute(stmt.limit(limit)).scalars().all())

    def purge_news_before(self, cutoff_utc) -> int:
        """Delete stored news published before ``cutoff_utc``; return the count."""
        stmt = delete(m.NewsItem).where(m.NewsItem.published_at_utc < cutoff_utc)
        result = self.session.execute(stmt)
        self.session.commit()
        return int(result.rowcount or 0)

    def record_provider_run(self, **fields) -> m.ProviderRun:
        """Persist one provider-attempt diagnostic row (already redacted)."""
        row = m.ProviderRun(**fields)
        self.session.add(row)
        self.session.commit()
        return row

    def recent_provider_runs(self, *, provider: str | None = None,
                             limit: int = 20) -> list[m.ProviderRun]:
        stmt = select(m.ProviderRun).order_by(m.ProviderRun.id.desc())
        if provider is not None:
            stmt = stmt.where(m.ProviderRun.provider == provider)
        return list(self.session.execute(stmt.limit(limit)).scalars().all())

    # ------------------------------------------------------------------ #
    # Phase 3 economic calendar (Task 3). Advisory evidence only.
    # ------------------------------------------------------------------ #
    #: Fields a later revision may fill — a NULL never overwrites a stored
    #: value, so a published Actual can never be erased by an empty re-fetch.
    _EVENT_MERGE_FIELDS = ("provider_event_id", "country", "importance",
                           "provider_importance", "previous_value",
                           "forecast_value", "actual_value", "revised_value",
                           "unit", "source_url")

    def upsert_economic_event(self, fields: dict) -> tuple[m.EconomicEvent, bool]:
        """Insert an event, or merge a revision into the existing row.

        Identity is (provider, name, currency, scheduled_at_utc); rows with
        NULL currency fall back to (provider, name, scheduled_at_utc) since
        SQL UNIQUE treats NULLs as distinct. Merge rule: a non-NULL incoming
        value replaces the stored one, NULL never erases — the latest valid
        revision wins without losing previously published values.
        ``updated_at_utc`` bumps only when a field actually changes.
        """
        stmt = select(m.EconomicEvent).where(
            m.EconomicEvent.provider == fields["provider"],
            m.EconomicEvent.name == fields["name"],
            m.EconomicEvent.scheduled_at_utc == fields["scheduled_at_utc"])
        if fields.get("currency") is not None:
            stmt = stmt.where(m.EconomicEvent.currency == fields["currency"])
        else:
            stmt = stmt.where(m.EconomicEvent.currency.is_(None))
        row = self.session.execute(stmt).scalar_one_or_none()
        if row is None:
            row = m.EconomicEvent(**fields)
            self.session.add(row)
            self.session.commit()
            return row, True
        changed = False
        for name in self._EVENT_MERGE_FIELDS:
            value = fields.get(name)
            if value is not None and getattr(row, name) != value:
                setattr(row, name, value)
                changed = True
        if changed:
            row.updated_at_utc = fields["fetched_at_utc"]
            self.session.commit()
        return row, False

    def economic_events_in_window(self, *, start_utc, end_utc,
                                  limit: int = 500) -> list[m.EconomicEvent]:
        """Events scheduled in [start_utc, end_utc], earliest first."""
        stmt = select(m.EconomicEvent).where(
            m.EconomicEvent.scheduled_at_utc >= start_utc,
            m.EconomicEvent.scheduled_at_utc <= end_utc).order_by(
                m.EconomicEvent.scheduled_at_utc.asc())
        return list(self.session.execute(stmt.limit(limit)).scalars().all())

    def all_economic_events(self, limit: int = 500) -> list[m.EconomicEvent]:
        stmt = select(m.EconomicEvent).order_by(
            m.EconomicEvent.scheduled_at_utc.asc())
        return list(self.session.execute(stmt.limit(limit)).scalars().all())

    # ------------------------------------------------------------------ #
    # Phase 3 market conditions (Task 4). Advisory evidence only.
    # ------------------------------------------------------------------ #
    def save_market_condition_snapshot(self, fields: dict) -> m.MarketConditionSnapshot:
        row = m.MarketConditionSnapshot(**fields)
        self.session.add(row)
        self.session.commit()
        return row

    def latest_market_condition(self, asset: str) -> m.MarketConditionSnapshot | None:
        stmt = select(m.MarketConditionSnapshot).where(
            m.MarketConditionSnapshot.asset == asset).order_by(
                m.MarketConditionSnapshot.id.desc())
        return self.session.execute(stmt.limit(1)).scalar_one_or_none()

    def market_condition_snapshots(self, asset: str, *, limit: int = 50):
        stmt = select(m.MarketConditionSnapshot).where(
            m.MarketConditionSnapshot.asset == asset).order_by(
                m.MarketConditionSnapshot.id.desc())
        return list(self.session.execute(stmt.limit(limit)).scalars().all())

    # ------------------------------------------------------------------ #
    # Phase 3 signal analyses (Task 5). Advisory only; one row per signal.
    # ------------------------------------------------------------------ #
    def get_or_create_analysis(self, fields: dict) -> tuple[m.IntelligenceAnalysis, bool]:
        """Return the analysis row for a fingerprint, creating a queued row.

        Idempotent by the UNIQUE fingerprint: an existing row (any status) is
        returned unchanged with ``created=False`` — a duplicate enqueue can
        never produce a second analysis or overwrite a finished one.
        """
        row = self.session.execute(
            select(m.IntelligenceAnalysis).where(
                m.IntelligenceAnalysis.fingerprint == fields["fingerprint"])
        ).scalar_one_or_none()
        if row is not None:
            return row, False
        row = m.IntelligenceAnalysis(**fields)
        self.session.add(row)
        self.session.commit()
        return row, True

    def get_analysis_by_fingerprint(self, fingerprint: str) -> m.IntelligenceAnalysis | None:
        return self.session.execute(
            select(m.IntelligenceAnalysis).where(
                m.IntelligenceAnalysis.fingerprint == fingerprint)
        ).scalar_one_or_none()

    def get_analysis_by_signal_id(self, signal_id: int) -> m.IntelligenceAnalysis | None:
        return self.session.execute(
            select(m.IntelligenceAnalysis).where(
                m.IntelligenceAnalysis.signal_id == signal_id)
        ).scalar_one_or_none()

    def claim_analysis(self, fingerprint: str, *, now_utc) -> bool:
        """Atomically claim an analysis for processing.

        Guarded transition ``queued|timeout|unavailable → running`` (sets
        `claimed_at_utc`): only the winner returns True, so duplicate
        jobs/sweeps cannot double-run. The two transient-failure statuses
        are re-claimable (audit M-3: bounded sweep retry after a provider
        outage); deterministic outcomes (`completed`, `provider_disabled`,
        `malformed`) and a live `running` claim are never re-claimed.
        """
        stmt = (update(m.IntelligenceAnalysis)
                .where(m.IntelligenceAnalysis.fingerprint == fingerprint,
                       m.IntelligenceAnalysis.status.in_(
                           ("queued", "timeout", "unavailable")))
                .values(status="running", claimed_at_utc=now_utc))
        result = self.session.execute(stmt)
        self.session.commit()
        return int(result.rowcount or 0) == 1

    def reset_expired_analysis_claims(self, *, before_utc) -> int:
        """Return stale `running` rows (crashed worker) to the queue."""
        stmt = (update(m.IntelligenceAnalysis)
                .where(m.IntelligenceAnalysis.status == "running",
                       m.IntelligenceAnalysis.claimed_at_utc < before_utc)
                .values(status="queued", claimed_at_utc=None))
        result = self.session.execute(stmt)
        self.session.commit()
        return int(result.rowcount or 0)

    def finish_analysis(self, fingerprint: str, fields: dict) -> m.IntelligenceAnalysis | None:
        """Write the terminal analysis fields onto its row (single commit)."""
        row = self.get_analysis_by_fingerprint(fingerprint)
        if row is None:
            return None
        for name, value in fields.items():
            if hasattr(row, name):
                setattr(row, name, value)
        self.session.commit()
        return row

    def attach_telegram_refs(self, fingerprint: str, refs: dict, *,
                             signal_id=None, asset: str = "",
                             model: str = "") -> m.IntelligenceAnalysis | None:
        """Persist Telegram message ids onto the analysis row (Task 8).

        Creates the queued row when the queue job was lost (journal path),
        enriching asset/model from the signal row when available. First
        writer wins: a row that already carries ids is never overwritten,
        so duplicate payload/journal deliveries converge harmlessly.
        """
        clean = {}
        for key, value in (refs or {}).items():
            try:
                clean[str(key)] = int(value)
            except (TypeError, ValueError):
                continue
        if not fingerprint or not clean:
            return None
        if signal_id is not None and (not asset or not model):
            signal = self.session.get(m.Signal, signal_id)
            if signal is not None:
                asset = asset or signal.asset
                model = model or signal.model
                if signal_id is None:
                    signal_id = signal.id
        row, created = self.get_or_create_analysis({
            "signal_id": signal_id, "fingerprint": fingerprint,
            "asset": asset, "model": model, "scope": "signal",
            "status": "queued", "provider": "none",
            "telegram_message_ids": clean,
        })
        if not created and not row.telegram_message_ids:
            row.telegram_message_ids = clean
            self.session.commit()
        return row

    # ------------------------------------------------------------------ #
    # Phase 3 Task 6: intelligence API queries + retention. Read paths are
    # paginated/bounded; retention deletes are batched off the request
    # thread (retention worker) and never touch signals/trades.
    # ------------------------------------------------------------------ #
    def _page(self, stmt, count_stmt, *, limit: int, offset: int):
        total = int(self.session.execute(count_stmt).scalar_one() or 0)
        rows = list(self.session.execute(
            stmt.limit(limit).offset(offset)).scalars().all())
        return rows, total

    def intelligence_news(self, *, asset=None, since_utc=None, until_utc=None,
                          limit: int = 50, offset: int = 0):
        """Stored news, newest-published first. Asset match uses the stored
        JSON association list (quoted-exact text match, portable)."""
        stmt = select(m.NewsItem)
        count_stmt = select(func.count()).select_from(m.NewsItem)
        if asset:
            like = f'%"{asset}"%'
            stmt = stmt.where(cast(m.NewsItem.assets, String).like(like))
            count_stmt = count_stmt.where(cast(m.NewsItem.assets, String).like(like))
        if since_utc is not None:
            stmt = stmt.where(m.NewsItem.published_at_utc >= since_utc)
            count_stmt = count_stmt.where(m.NewsItem.published_at_utc >= since_utc)
        if until_utc is not None:
            stmt = stmt.where(m.NewsItem.published_at_utc <= until_utc)
            count_stmt = count_stmt.where(m.NewsItem.published_at_utc <= until_utc)
        stmt = stmt.order_by(m.NewsItem.published_at_utc.desc(), m.NewsItem.id.desc())
        return self._page(stmt, count_stmt, limit=limit, offset=offset)

    def intelligence_events(self, *, currencies=None, from_utc=None, to_utc=None,
                            importance=None, limit: int = 50, offset: int = 0):
        """Calendar events by scheduled time (earliest first)."""
        stmt = select(m.EconomicEvent)
        count_stmt = select(func.count()).select_from(m.EconomicEvent)
        conds = []
        if currencies:
            conds.append(m.EconomicEvent.currency.in_(
                [str(c).upper() for c in currencies]))
        if from_utc is not None:
            conds.append(m.EconomicEvent.scheduled_at_utc >= from_utc)
        if to_utc is not None:
            conds.append(m.EconomicEvent.scheduled_at_utc <= to_utc)
        if importance:
            conds.append(m.EconomicEvent.importance == importance)
        for cond in conds:
            stmt = stmt.where(cond)
            count_stmt = count_stmt.where(cond)
        stmt = stmt.order_by(m.EconomicEvent.scheduled_at_utc.asc(),
                             m.EconomicEvent.id.asc())
        return self._page(stmt, count_stmt, limit=limit, offset=offset)

    def intelligence_conditions(self, *, asset=None, limit: int = 50, offset: int = 0):
        """Volatility snapshot history, newest-computed first."""
        stmt = select(m.MarketConditionSnapshot)
        count_stmt = select(func.count()).select_from(m.MarketConditionSnapshot)
        if asset:
            stmt = stmt.where(m.MarketConditionSnapshot.asset == asset)
            count_stmt = count_stmt.where(m.MarketConditionSnapshot.asset == asset)
        stmt = stmt.order_by(m.MarketConditionSnapshot.computed_at_utc.desc(),
                             m.MarketConditionSnapshot.id.desc())
        return self._page(stmt, count_stmt, limit=limit, offset=offset)

    def latest_conditions_by_asset(self, asset=None):
        """The newest snapshot per asset (one row each, bounded by asset count)."""
        latest_id = (select(func.max(m.MarketConditionSnapshot.id))
                     .group_by(m.MarketConditionSnapshot.asset))
        stmt = select(m.MarketConditionSnapshot).where(
            m.MarketConditionSnapshot.id.in_(latest_id))
        if asset:
            stmt = stmt.where(m.MarketConditionSnapshot.asset == asset)
        stmt = stmt.order_by(m.MarketConditionSnapshot.asset.asc())
        return list(self.session.execute(stmt).scalars().all())

    def intelligence_analyses(self, *, asset=None, model=None, verdict=None,
                              status=None, from_utc=None, to_utc=None,
                              limit: int = 50, offset: int = 0):
        """Signal analyses, newest-analysed first (id desc breaks ties;
        never-analysed queued rows sort by creation via the id fallback)."""
        stmt = select(m.IntelligenceAnalysis)
        count_stmt = select(func.count()).select_from(m.IntelligenceAnalysis)
        applied = []
        if asset:
            applied.append(m.IntelligenceAnalysis.asset == asset)
        if model:
            applied.append(m.IntelligenceAnalysis.model == model)
        if verdict:
            applied.append(m.IntelligenceAnalysis.verdict == verdict)
        if status:
            applied.append(m.IntelligenceAnalysis.status == status)
        if from_utc is not None:
            applied.append(m.IntelligenceAnalysis.analyzed_at_utc >= from_utc)
        if to_utc is not None:
            applied.append(m.IntelligenceAnalysis.analyzed_at_utc <= to_utc)
        for cond in applied:
            stmt = stmt.where(cond)
            count_stmt = count_stmt.where(cond)
        stmt = stmt.order_by(m.IntelligenceAnalysis.analyzed_at_utc.desc(),
                             m.IntelligenceAnalysis.id.desc())
        return self._page(stmt, count_stmt, limit=limit, offset=offset)

    def intelligence_provider_runs(self, *, provider=None, kind=None,
                                   limit: int = 50, offset: int = 0):
        """Provider diagnostics, newest first."""
        stmt = select(m.ProviderRun)
        count_stmt = select(func.count()).select_from(m.ProviderRun)
        if provider:
            stmt = stmt.where(m.ProviderRun.provider == provider)
            count_stmt = count_stmt.where(m.ProviderRun.provider == provider)
        if kind:
            stmt = stmt.where(m.ProviderRun.kind == kind)
            count_stmt = count_stmt.where(m.ProviderRun.kind == kind)
        stmt = stmt.order_by(m.ProviderRun.started_at_utc.desc(),
                             m.ProviderRun.id.desc())
        return self._page(stmt, count_stmt, limit=limit, offset=offset)

    def count_intelligence_rows(self) -> dict:
        """Row counts per intelligence table (retention stats)."""
        tables = {
            "news": m.NewsItem, "events": m.EconomicEvent,
            "snapshots": m.MarketConditionSnapshot,
            "analyses": m.IntelligenceAnalysis, "provider_runs": m.ProviderRun,
        }
        return {name: int(self.session.execute(
            select(func.count()).select_from(model)).scalar_one() or 0)
            for name, model in tables.items()}

    def referenced_evidence_ids(self, *, since_utc=None):
        """Evidence protected from retention by retained analyses.

        Returns ``(news_ids, event_ids, volatility_keys)`` where volatility
        keys are ``(asset, as_of_iso)`` tuples matching stored snapshots.
        With ``since_utc`` only analyses created at/after it protect their
        evidence (used when analyses themselves have a finite retention).
        """
        stmt = select(m.IntelligenceAnalysis.evidence_refs)
        if since_utc is not None:
            stmt = stmt.where(m.IntelligenceAnalysis.created_at_utc >= since_utc)
        news_ids: set[int] = set()
        event_ids: set[int] = set()
        vol_keys: set[tuple[str, str]] = set()
        for refs in self.session.execute(stmt).scalars():
            for ref in refs or []:
                if not isinstance(ref, dict):
                    continue
                ref_id = str(ref.get("id") or "")
                kind = ref.get("kind")
                try:
                    if kind == "news" and ref_id.startswith("news:"):
                        news_ids.add(int(ref_id.split(":", 1)[1]))
                    elif kind == "event" and ref_id.startswith("event:"):
                        event_ids.add(int(ref_id.split(":", 1)[1]))
                    elif kind == "volatility" and "@" in ref_id:
                        asset_part, iso = ref_id.split(":", 1)[1].split("@", 1)
                        if iso:
                            vol_keys.add((asset_part, iso))
                except (TypeError, ValueError):
                    continue
        return news_ids, event_ids, vol_keys

    def _delete_older_than(self, model, time_col, cutoff, *, limit: int,
                           protect_ids=None, protect_keys=None, key_fn=None):
        """Delete up to ``limit`` rows older than ``cutoff``, scanning by id
        cursor so protected rows never stall progress. One commit per call.
        Returns ``(deleted, skipped_protected)`` encountered while scanning."""
        deleted = done_skip = 0
        cursor = 0
        while deleted < limit:
            rows = list(self.session.execute(
                select(model).where(time_col < cutoff, model.id > cursor)
                .order_by(model.id.asc()).limit(1000)).scalars().all())
            if not rows:
                break
            batch: list[int] = []
            for row in rows:
                cursor = row.id
                if protect_ids is not None and row.id in protect_ids:
                    done_skip += 1
                    continue
                if protect_keys is not None and key_fn(row) in protect_keys:
                    done_skip += 1
                    continue
                batch.append(row.id)
                if len(batch) >= limit - deleted:
                    break
            if batch:
                self.session.execute(delete(model).where(model.id.in_(batch)))
                self.session.commit()
                deleted += len(batch)
        return deleted, done_skip

    def delete_news_older_than(self, cutoff, *, protect_ids=(), limit: int = 500):
        return self._delete_older_than(
            m.NewsItem, m.NewsItem.fetched_at_utc, cutoff, limit=limit,
            protect_ids=set(protect_ids))

    def delete_events_older_than(self, cutoff, *, protect_ids=(), limit: int = 500):
        return self._delete_older_than(
            m.EconomicEvent, m.EconomicEvent.scheduled_at_utc, cutoff,
            limit=limit, protect_ids=set(protect_ids))

    def delete_snapshots_older_than(self, cutoff, *, protect_keys=(), limit: int = 500):
        def key_fn(row):
            return (row.asset,
                    row.as_of_candle_utc.isoformat() if row.as_of_candle_utc else None)
        return self._delete_older_than(
            m.MarketConditionSnapshot, m.MarketConditionSnapshot.computed_at_utc,
            cutoff, limit=limit, protect_keys=set(protect_keys), key_fn=key_fn)

    def delete_analyses_older_than(self, cutoff, *, limit: int = 500):
        return self._delete_older_than(
            m.IntelligenceAnalysis, m.IntelligenceAnalysis.created_at_utc,
            cutoff, limit=limit)

    def delete_provider_runs_older_than(self, cutoff, *, limit: int = 500):
        return self._delete_older_than(
            m.ProviderRun, m.ProviderRun.started_at_utc, cutoff, limit=limit)

    def recent_events(self, limit: int = 100) -> list[m.SystemEvent]:
        rows = self.session.execute(
            select(m.SystemEvent).order_by(m.SystemEvent.id.desc()).limit(limit)
        ).scalars().all()
        return list(rows)

    def recent_events_by_source(self, source: str, limit: int = 100,
                                sources: tuple[str, ...] | None = None
                                ) -> list[m.SystemEvent]:
        """Newest events from one source, or any of several.

        Filtering in SQL rather than in the caller because the event log is the
        busiest table in the schema — every poll writes session lines, so a
        client asking for just the strategy's decision lines would otherwise
        pull hundreds of unrelated rows across the wire to discard them.

        ``sources`` wins when supplied; ``source`` is the single-source shorthand.
        """
        wanted = list(sources) if sources else ([source] if source else [])
        stmt = select(m.SystemEvent)
        if wanted:
            stmt = stmt.where(m.SystemEvent.source.in_(wanted))
        rows = self.session.execute(
            stmt.order_by(m.SystemEvent.id.desc()).limit(limit)
        ).scalars().all()
        return list(rows)

    # ------------------------------------------------------------------ #
    # Assets
    # ------------------------------------------------------------------ #
    def upsert_asset(self, name: str, broker_symbol: str, enabled: bool,
                     digits: int | None = None, overrides: dict | None = None) -> m.Asset:
        row = self.session.get(m.Asset, name)
        if row is None:
            row = m.Asset(name=name, broker_symbol=broker_symbol, enabled=enabled,
                          digits=digits, overrides=overrides or {})
            self.session.add(row)
        else:
            row.broker_symbol = broker_symbol
            row.enabled = enabled
            row.digits = digits
            row.overrides = overrides or {}
        self.session.commit()
        return row

    def list_assets(self) -> list[m.Asset]:
        rows = self.session.execute(select(m.Asset).order_by(m.Asset.name)).scalars().all()
        return list(rows)

    # ------------------------------------------------------------------ #
    # Platform accounts (admin / client)
    #
    # The repository stays the only thing that touches the ORM; the auth layer
    # never builds a query of its own. Password hashing happens in
    # ``app.auth`` — these methods receive an already-hashed value, so no
    # plaintext password is ever passed into this module.
    # ------------------------------------------------------------------ #
    def create_user(self, *, username: str, password_hash_or_plain: str,
                    role: str = m.ROLE_CLIENT, email: str = "",
                    display_name: str = "", created_by: str = "",
                    notes: str = "", subscribe: bool = False) -> m.User:
        """Insert a user. ``password_hash_or_plain`` is hashed here if it is not.

        Accepting either is a convenience for the CLI and tests, and it is
        unambiguous because a Werkzeug hash always carries a recognisable
        method prefix — a raw password with that prefix would have to be
        deliberately crafted, and would simply be hashed again anyway.
        """
        pw = password_hash_or_plain
        if not pw.startswith(("pbkdf2:", "scrypt:", "argon2")):
            from app.auth import hash_password

            pw = hash_password(pw)

        row = m.User(username=username.strip(), email=(email or "").strip(),
                     password_hash=pw, role=role, status=m.STATUS_ACTIVE,
                     display_name=(display_name or "").strip(),
                     notes=(notes or "").strip(), created_by=created_by)
        self.session.add(row)
        if role == m.ROLE_CLIENT and subscribe:
            self.session.flush()   # assign row.id before the profile references it
            self.session.add(m.ClientProfile(user_id=row.id))
        self.session.commit()
        return row

    def get_user(self, user_id: int, *, include_deleted: bool = False) -> m.User | None:
        """One user by primary key, or ``None``.

        A soft-deleted account is reported as absent by default. That is what
        makes deletion take effect: the session loader calls this on every
        request, so a deleted user's open session stops resolving immediately
        rather than lasting until its cookie expires. Admin screens that need to
        show a removed account pass ``include_deleted=True``.
        """
        row = self.session.get(m.User, user_id)
        if row is None:
            return None
        if row.deleted_at is not None and not include_deleted:
            return None
        return row

    def get_user_by_username(self, username: str, *,
                             include_deleted: bool = False) -> m.User | None:
        """Case-insensitive lookup, so ``Admin`` and ``admin`` are one account."""
        if not username:
            return None
        return self.session.execute(
            select(m.User)
            .where(func.lower(m.User.username) == username.strip().lower())
            .where(m.User.deleted_at.is_(None) if not include_deleted
                   else true())
        ).scalars().first()

    def get_user_by_email(self, email: str, *,
                          include_deleted: bool = False) -> m.User | None:
        """Case-insensitive lookup by email address.

        Email is *not* uniquely constrained in the schema — the column predates
        account self-registration and older rows may share an empty string — so
        this returns the first match and registration checks for an existing one
        before inserting. Making the column unique would need a table rebuild on
        SQLite, which is a migration this feature does not justify.
        """
        if not email:
            return None
        stmt = select(m.User).where(
            func.lower(m.User.email) == email.strip().lower())
        if not include_deleted:
            stmt = stmt.where(m.User.deleted_at.is_(None))
        return self.session.execute(stmt.order_by(m.User.id)).scalars().first()

    def login_identifier_exists(self, identifier: str) -> bool:
        """Is this username or email already taken?

        Both are checked because the sign-in form accepts either, so treating
        them as separate namespaces would let one account's email shadow
        another's username and make sign-in ambiguous.
        """
        if not identifier:
            return False
        return (self.get_user_by_username(identifier) is not None
                or self.get_user_by_email(identifier) is not None)

    def list_users(self, *, role: str | None = None,
                   include_deleted: bool = False) -> list[m.User]:
        stmt = select(m.User)
        if role:
            stmt = stmt.where(m.User.role == role)
        if not include_deleted:
            stmt = stmt.where(m.User.deleted_at.is_(None))
        stmt = stmt.order_by(m.User.role.desc(), m.User.username)
        return list(self.session.execute(stmt).scalars().all())

    def list_clients(self) -> list[m.User]:
        return self.list_users(role=m.ROLE_CLIENT)

    def search_users(self, *, query: str = "", role: str | None = None,
                     plan: str | None = None, status: str | None = None,
                     include_deleted: bool = False, only_deleted: bool = False,
                     limit: int = 500) -> list[m.User]:
        """Admin user list: free-text search plus the three facet filters.

        ``query`` matches name, username or email, case-insensitively. ``plan``
        filters on the subscription, which lives on ``client_profiles``
        (admin-granted) or ``subscriptions`` (bought) — both are consulted so the
        list agrees with what the access layer will decide for that account,
        rather than showing a plan the account cannot use.

        ``status`` filters the *account*, not the subscription: it is the same
        value the table's Status column renders and the same values the filter
        dropdown offers (``active`` / ``suspended``). Filtering the subscription
        status here instead would make ``suspended`` match nothing at all, since
        it is not a subscription state, and ``active`` match only accounts with a
        bought subscription — a filter that silently answers a different
        question than the one on its label.

        ``include_deleted`` keeps removed accounts in the result;
        ``only_deleted`` returns *just* the removed ones, which is what the
        "Removed only" control asks for.

        The whole thing is one query with an outer join per subscription source,
        so filtering does not become a query per user.
        """
        # Newest active subscription per user, as a correlated scalar subquery.
        active_sub = (
            select(m.Subscription.plan_key)
            .where(m.Subscription.user_id == m.User.id)
            .where(m.Subscription.status == m.SUB_ACTIVE)
            .where(or_(m.Subscription.expires_at.is_(None),
                       m.Subscription.expires_at > _utcnow()))
            .order_by(m.Subscription.id.desc())
            .limit(1)
            .correlate(m.User)
            .scalar_subquery()
        )
        effective_plan = func.coalesce(
            active_sub, func.nullif(m.ClientProfile.subscription_plan, ""))

        stmt = (select(m.User)
                .outerjoin(m.ClientProfile, m.ClientProfile.user_id == m.User.id)
                .order_by(m.User.created_at.desc(), m.User.id.desc())
                .limit(max(1, min(limit, 1000))))

        if only_deleted:
            stmt = stmt.where(m.User.deleted_at.is_not(None))
        elif not include_deleted:
            stmt = stmt.where(m.User.deleted_at.is_(None))
        if role:
            stmt = stmt.where(m.User.role == role)
        if plan:
            stmt = stmt.where(effective_plan == plan)
        if status:
            stmt = stmt.where(m.User.status == status)
        if query and query.strip():
            needle = f"%{query.strip().lower()}%"
            stmt = stmt.where(or_(
                func.lower(m.User.username).like(needle),
                func.lower(m.User.email).like(needle),
                func.lower(m.User.display_name).like(needle),
            ))

        return list(self.session.execute(stmt).scalars().unique().all())

    def count_users(self, *, include_deleted: bool = True) -> int:
        """Total accounts.

        Counts *all* rows by default, including soft-deleted ones, because the
        one caller that matters — :func:`app.auth.bootstrap_admin` — uses this to
        answer "is this a fresh install?". Counting only live accounts would let
        a database whose every user was removed look brand new and have an admin
        re-created from the environment on top of live data.
        """
        stmt = select(func.count()).select_from(m.User)
        if not include_deleted:
            stmt = stmt.where(m.User.deleted_at.is_(None))
        return int(self.session.execute(stmt).scalar_one())

    def set_user_password(self, user_id: int, password: str,
                          *, end_sessions: bool = True) -> bool:
        """Replace a user's password hash. Returns False if the user is gone.

        ``end_sessions`` stamps ``password_changed_at``, which the session loader
        compares against — so by default this also signs the account out
        everywhere. That is the point: a password is usually changed *because*
        the old one is no longer trusted, and leaving other sessions alive would
        make the change cosmetic. The one caller that legitimately wants the
        sessions kept (an admin setting a password for someone who has never
        signed in) can pass ``False``.
        """
        from app.auth import hash_password

        row = self.session.get(m.User, user_id)
        if row is None:
            return False
        row.password_hash = hash_password(password)
        row.updated_at = _utcnow()
        if end_sessions:
            row.password_changed_at = row.updated_at
        self.session.commit()
        return True

    def set_user_status(self, user_id: int, status: str) -> m.User | None:
        """Activate or suspend an account (takes effect on the next request)."""
        row = self.session.get(m.User, user_id)
        if row is None:
            return None
        row.status = status
        self.session.commit()
        return row

    def touch_user_login(self, user_id: int, when: datetime | None = None) -> None:
        from trading import time_utils as tu

        row = self.session.get(m.User, user_id)
        if row is None:
            return
        # The project-wide naive-UTC convention, not ``datetime.utcnow()`` — the
        # dashboard renders every stored instant through ``time_utils.utc_to_ny``.
        row.last_login_at = when or tu.now_utc()
        self.session.commit()

    def update_client_profile(self, user_id: int, **fields) -> m.ClientProfile | None:
        """Set subscription fields on a client's profile, creating it if needed.

        Only the known subscription columns are writable; an unexpected key is
        ignored rather than raising, so a form field added in the template can
        never break the save.
        """
        allowed = {"subscription_status", "subscription_plan",
                   "subscription_expires_at"}
        row = self.session.execute(
            select(m.ClientProfile).where(m.ClientProfile.user_id == user_id)
        ).scalars().first()
        if row is None:
            row = m.ClientProfile(user_id=user_id)
            self.session.add(row)
        for key, value in fields.items():
            if key in allowed:
                setattr(row, key, value)
        self.session.commit()
        return row

    def client_profile(self, user_id: int) -> m.ClientProfile | None:
        return self.session.execute(
            select(m.ClientProfile).where(m.ClientProfile.user_id == user_id)
        ).scalars().first()

    # ------------------------------------------------------------------ #
    # Client broker-account links
    # ------------------------------------------------------------------ #
    def add_broker_account(self, *, user_id: int, login: str, server: str = "",
                           provider: str = "mt5", label: str = "") -> m.BrokerAccount:
        row = m.BrokerAccount(user_id=user_id, provider=provider,
                              login=(login or "").strip(),
                              server=(server or "").strip(),
                              label=(label or "").strip())
        self.session.add(row)
        self.session.commit()
        return row

    def list_broker_accounts(self, user_id: int | None = None) -> list[m.BrokerAccount]:
        stmt = select(m.BrokerAccount)
        if user_id is not None:
            stmt = stmt.where(m.BrokerAccount.user_id == user_id)
        return list(self.session.execute(
            stmt.order_by(m.BrokerAccount.id)).scalars().all())

    def remove_broker_account(self, account_id: int) -> bool:
        row = self.session.get(m.BrokerAccount, account_id)
        if row is None:
            return False
        self.session.delete(row)
        self.session.commit()
        return True

    def latest_snapshot(self, broker_account_id: int) -> m.BrokerAccountSnapshot | None:
        """The most recent reading for a link, or ``None`` if it was never read.

        ``None`` is the honest answer for a link with no provider behind it, and
        is why the admin UI renders "not connected" rather than a zero.
        """
        return self.session.execute(
            select(m.BrokerAccountSnapshot)
            .where(m.BrokerAccountSnapshot.broker_account_id == broker_account_id)
            .order_by(m.BrokerAccountSnapshot.fetched_at_utc.desc(),
                      m.BrokerAccountSnapshot.id.desc())
        ).scalars().first()

    def save_broker_snapshot(self, broker_account_id: int, *, balance=None,
                             equity=None, margin_free=None, currency=None,
                             source: str = "") -> m.BrokerAccountSnapshot:
        row = m.BrokerAccountSnapshot(
            broker_account_id=broker_account_id, balance=balance, equity=equity,
            margin_free=margin_free, currency=currency, source=source)
        self.session.add(row)
        self.session.commit()
        return row

    # ------------------------------------------------------------------ #
    # Live engine state (the scanner process -> dashboard bridge)
    # ------------------------------------------------------------------ #
    def save_engine_state(self, **fields) -> m.EngineState:
        """Publish the running engine's state to the singleton row.

        Written by the scanner process on every poll, read by the web process
        through :meth:`load_engine_state`. A singleton rather than a row per
        session because this answers "what is the engine doing *now*" — the
        history of what it did lives in ``signals`` and ``system_events``, which
        are already append-only and already cross the process boundary.

        Committing per poll is deliberate: the row is what makes the dashboard
        live, so a value sitting uncommitted in a session is a value the
        dashboard cannot see.
        """
        row = self.session.get(m.EngineState, 1)
        if row is None:
            row = m.EngineState(id=1)
            self.session.add(row)
        for key, value in fields.items():
            setattr(row, key, value)
        self.session.commit()
        return row

    def load_engine_state(self) -> m.EngineState | None:
        """The last published engine state, or ``None`` if none was ever written.

        ``None`` is the honest answer for a database the scanner has never run
        against, and is why the dashboard distinguishes "no engine" from "an
        engine with nothing to report" instead of rendering both as one thing.
        """
        return self.session.get(m.EngineState, 1, populate_existing=True)

    # ------------------------------------------------------------------ #
    # Plans
    #
    # Seeded from ``app.plans`` (the canonical definition) and then owned by
    # the database, so an operator's edit is never reverted by a restart.
    # ------------------------------------------------------------------ #
    def sync_plans(self, rows: list[dict]) -> int:
        """Insert any plan key that has never been stored. Returns how many.

        **Never updates an existing row.** That is the whole contract: a plan
        whose price an operator changed must survive the next deployment, and a
        seed that overwrote would silently undo it. Adding a *new* tier to
        ``app.plans`` does land here, which is how a fourth plan would ship.
        """
        existing = {key for (key,) in self.session.execute(
            select(m.Plan.key)).all()}
        added = 0
        for row in rows:
            if row["key"] in existing:
                continue
            self.session.add(m.Plan(**row))
            added += 1
        if added:
            self.session.commit()
        return added

    def list_plans(self, *, active_only: bool = False) -> list[m.Plan]:
        stmt = select(m.Plan)
        if active_only:
            stmt = stmt.where(m.Plan.is_active.is_(True))
        return list(self.session.execute(
            stmt.order_by(m.Plan.sort_order, m.Plan.level)).scalars().all())

    def get_plan_by_key(self, key: str) -> m.Plan | None:
        if not key:
            return None
        return self.session.execute(
            select(m.Plan).where(m.Plan.key == str(key).strip().lower())
        ).scalars().first()

    def set_plan_fields(self, plan_key: str, **fields) -> m.Plan | None:
        """Edit a stored plan. Only the operator-editable columns are writable.

        ``key`` and ``level`` are deliberately excluded: the key is referenced by
        subscriptions and payment metadata, and the level orders every access
        decision. Changing either from a free-text form would silently re-rank
        what customers can reach.

        The identifier is named ``plan_key`` rather than ``key`` so a caller can
        safely spread a form dict into ``**fields`` — with a parameter called
        ``key``, a form field of that name would raise ``TypeError`` instead of
        being ignored by the allow-list below.
        """
        allowed = {"name", "price_minor", "currency", "description", "features",
                   "is_active", "highlight", "sort_order"}
        row = self.get_plan_by_key(plan_key)
        if row is None:
            return None
        for field, value in fields.items():
            if field in allowed:
                setattr(row, field, value)
        row.updated_at = _utcnow()
        self.session.commit()
        return row

    # ------------------------------------------------------------------ #
    # Subscriptions
    # ------------------------------------------------------------------ #
    def active_subscription(self, user_id: int) -> m.Subscription | None:
        """The user's live subscription, or ``None``.

        The single implementation of "what is this account entitled to buy". A
        row counts as live only while its status is ``active`` **and** its end
        date has not passed, so an elapsed subscription stops granting access
        the moment it lapses rather than at the next cleanup job.
        """
        return self.session.execute(
            select(m.Subscription)
            .where(m.Subscription.user_id == user_id)
            .where(m.Subscription.status == m.SUB_ACTIVE)
            .where(or_(m.Subscription.expires_at.is_(None),
                       m.Subscription.expires_at > _utcnow()))
            .order_by(m.Subscription.id.desc())
        ).scalars().first()

    def subscription_history(self, user_id: int) -> list[m.Subscription]:
        return list(self.session.execute(
            select(m.Subscription)
            .where(m.Subscription.user_id == user_id)
            .order_by(m.Subscription.id.desc())
        ).scalars().all())

    def list_subscriptions(self, *, status: str | None = None,
                           limit: int = 500) -> list[m.Subscription]:
        stmt = select(m.Subscription)
        if status:
            stmt = stmt.where(m.Subscription.status == status)
        return list(self.session.execute(
            stmt.order_by(m.Subscription.id.desc())
            .limit(max(1, min(limit, 2000)))).scalars().all())

    def activate_subscription(self, *, user_id: int, plan, payment: m.Payment,
                              period_days: int) -> m.Subscription | None:
        """Grant ``plan`` to ``user_id`` for one period, exactly once per payment.

        Idempotent on ``payment_id``: the column carries a UNIQUE constraint, so
        a second call for the same payment — a replayed webhook, or the browser
        return leg racing the webhook — collides instead of granting a second
        period. The existing row is returned rather than an error, because from
        the caller's point of view "already granted" and "just granted" are the
        same successful outcome.

        Any subscription the user already holds is expired first, so an upgrade
        never leaves two live entitlements and the access layer has one
        unambiguous answer.
        """
        existing = self.session.execute(
            select(m.Subscription)
            .where(m.Subscription.payment_id == payment.id)
        ).scalars().first()
        if existing is not None:
            return existing

        now = _utcnow()
        for old in self.session.execute(
                select(m.Subscription)
                .where(m.Subscription.user_id == user_id)
                .where(m.Subscription.status == m.SUB_ACTIVE)).scalars().all():
            old.status = m.SUB_EXPIRED
            old.updated_at = now

        row = m.Subscription(
            user_id=user_id, plan_id=plan.id, plan_key=plan.key,
            status=m.SUB_ACTIVE, started_at=now,
            expires_at=now + timedelta(days=max(1, int(period_days))),
            payment_id=payment.id)
        self.session.add(row)
        self.session.commit()
        return row

    def cancel_subscription(self, subscription_id: int) -> m.Subscription | None:
        """Stop a subscription renewing/continuing. History is untouched."""
        row = self.session.get(m.Subscription, subscription_id)
        if row is None:
            return None
        row.status = m.SUB_CANCELLED
        row.cancelled_at = _utcnow()
        row.updated_at = row.cancelled_at
        self.session.commit()
        return row

    # ------------------------------------------------------------------ #
    # Payments
    # ------------------------------------------------------------------ #
    def create_payment(self, *, user_id: int, plan, reference: str,
                       amount_minor: int, currency: str,
                       provider: str = "flutterwave",
                       checkout_url: str = "") -> m.Payment:
        """Record an attempt *before* the customer leaves for the provider.

        Written up front so the return leg and the webhook both have a row to
        reconcile against, and so an abandoned checkout is visible to the admin
        as a pending payment rather than vanishing.
        """
        row = m.Payment(user_id=user_id, plan_id=plan.id, plan_key=plan.key,
                        reference=reference, provider=provider,
                        amount_minor=int(amount_minor), currency=currency,
                        status=m.PAY_PENDING, checkout_url=checkout_url or "")
        self.session.add(row)
        self.session.commit()
        return row

    def get_payment(self, payment_id: int) -> m.Payment | None:
        return self.session.get(m.Payment, payment_id)

    def get_payment_by_reference(self, reference: str) -> m.Payment | None:
        if not reference:
            return None
        return self.session.execute(
            select(m.Payment).where(m.Payment.reference == reference)
        ).scalars().first()

    def get_payment_by_provider_tx(self, provider_tx_id) -> m.Payment | None:
        if not provider_tx_id:
            return None
        return self.session.execute(
            select(m.Payment)
            .where(m.Payment.provider_tx_id == str(provider_tx_id))
        ).scalars().first()

    def settle_payment(self, reference: str, *, provider_tx_id, amount_minor: int,
                       currency: str, payload: dict) -> tuple[m.Payment | None, bool]:
        """Move a pending payment to successful, **once**.

        Returns ``(payment, first_time)``. ``first_time`` is False when the
        payment was already settled, which is the replay signal: the caller must
        not re-grant the subscription or re-send the receipt.

        The guard is a conditional UPDATE — ``WHERE status = 'pending'`` — rather
        than a read-then-write. Two webhook deliveries arriving on two threads
        can both pass a read, but only one can win the update; the other sees
        ``rowcount == 0``. The amount and currency are re-checked inside the same
        statement's caller (see :mod:`app.payments`) against the plan price, so a
        tampered charge cannot settle at a lower figure.
        """
        now = _utcnow()
        result = self.session.execute(
            update(m.Payment)
            .where(m.Payment.reference == reference)
            .where(m.Payment.status == m.PAY_PENDING)
            .values(status=m.PAY_SUCCESSFUL, verified=True,
                    provider_tx_id=str(provider_tx_id) if provider_tx_id else None,
                    amount_minor=int(amount_minor), currency=currency,
                    verification_json=payload or {}, paid_at=now, updated_at=now)
        )
        self.session.commit()
        row = self.get_payment_by_reference(reference)
        return row, result.rowcount == 1

    def fail_payment(self, reference: str, reason: str = "") -> m.Payment | None:
        """Mark a payment failed. Never touches an already-successful row.

        A late failure notice for a payment that succeeded must not revoke a
        subscription the customer paid for, so this refuses to move a settled
        row and says so by returning it unchanged.
        """
        row = self.get_payment_by_reference(reference)
        if row is None:
            return None
        if row.status == m.PAY_SUCCESSFUL:
            return row
        row.status = m.PAY_FAILED
        row.failure_reason = (reason or "")[:500]
        row.updated_at = _utcnow()
        self.session.commit()
        return row

    def list_payments(self, *, user_id: int | None = None,
                      status: str | None = None, limit: int = 200,
                      ) -> list[m.Payment]:
        stmt = select(m.Payment)
        if user_id is not None:
            stmt = stmt.where(m.Payment.user_id == user_id)
        if status:
            stmt = stmt.where(m.Payment.status == status)
        return list(self.session.execute(
            stmt.order_by(m.Payment.id.desc())
            .limit(max(1, min(limit, 2000)))).scalars().all())

    # ------------------------------------------------------------------ #
    # In-app notifications
    # ------------------------------------------------------------------ #
    def notify(self, user_id: int, *, kind: str, title: str, body: str = "",
               link: str = "") -> m.Notification:
        row = m.Notification(user_id=user_id, kind=kind, title=title[:160],
                             body=body, link=link)
        self.session.add(row)
        self.session.commit()
        return row

    def list_notifications(self, user_id: int, *, limit: int = 50,
                           ) -> list[m.Notification]:
        return list(self.session.execute(
            select(m.Notification)
            .where(m.Notification.user_id == user_id)
            .order_by(m.Notification.id.desc())
            .limit(max(1, min(limit, 200)))).scalars().all())

    def unread_notification_count(self, user_id: int) -> int:
        return int(self.session.execute(
            select(func.count()).select_from(m.Notification)
            .where(m.Notification.user_id == user_id)
            .where(m.Notification.read_at.is_(None))).scalar_one())

    def mark_notifications_read(self, user_id: int) -> int:
        """Mark every notification read for one user. Scoped by user id.

        The ``user_id`` predicate is not optional: without it this would mark
        the whole table read, which is exactly the kind of ownership bug that
        turns a "mark all read" button into a cross-account write.
        """
        result = self.session.execute(
            update(m.Notification)
            .where(m.Notification.user_id == user_id)
            .where(m.Notification.read_at.is_(None))
            .values(read_at=_utcnow()))
        self.session.commit()
        return int(result.rowcount or 0)

    # ------------------------------------------------------------------ #
    # Password resets
    # ------------------------------------------------------------------ #
    def create_password_reset(self, *, user_id: int, token_hash: str,
                              expires_at: datetime) -> m.PasswordReset:
        """Store a reset grant. Any earlier unused grant is invalidated first.

        Superseding rather than accumulating means a user who clicks "forgot
        password" three times has exactly one working link — the newest — which
        is what they expect and shrinks the window an old email stays useful.
        """
        now = _utcnow()
        for old in self.session.execute(
                select(m.PasswordReset)
                .where(m.PasswordReset.user_id == user_id)
                .where(m.PasswordReset.used_at.is_(None))).scalars().all():
            old.used_at = now
        row = m.PasswordReset(user_id=user_id, token_hash=token_hash,
                              expires_at=expires_at)
        self.session.add(row)
        self.session.commit()
        return row

    def consume_password_reset(self, token_hash: str) -> m.User | None:
        """Redeem a reset grant, once. Returns the user it belonged to.

        The claim is a conditional UPDATE on ``used_at IS NULL``, so two
        submissions of the same link cannot both succeed — the second sees
        ``rowcount == 0`` and is refused. An expired or already-used token, or
        one for a deleted account, returns ``None``.
        """
        row = self.session.execute(
            select(m.PasswordReset)
            .where(m.PasswordReset.token_hash == token_hash)
        ).scalars().first()
        if row is None or row.expires_at <= _utcnow():
            return None

        result = self.session.execute(
            update(m.PasswordReset)
            .where(m.PasswordReset.id == row.id)
            .where(m.PasswordReset.used_at.is_(None))
            .values(used_at=_utcnow()))
        self.session.commit()
        if result.rowcount != 1:
            return None
        return self.get_user(row.user_id)

    def purge_expired_password_resets(self, *, older_than_days: int = 7) -> int:
        """Housekeeping: drop grants that are long dead."""
        cutoff = _utcnow() - timedelta(days=max(1, older_than_days))
        result = self.session.execute(
            delete(m.PasswordReset).where(m.PasswordReset.expires_at < cutoff))
        self.session.commit()
        return int(result.rowcount or 0)

    # ------------------------------------------------------------------ #
    # Account maintenance (self-service profile + admin edits)
    # ------------------------------------------------------------------ #
    #: Columns a user may change about themselves. Role, status, password and
    #: subscription are absent on purpose: those are exactly the fields the brief
    #: says a user must not be able to set for themselves.
    SELF_EDITABLE = ("display_name", "email", "phone", "country", "avatar_path")

    #: What an *administrator* may edit on any account: everything the account
    #: holder may edit about themselves, plus the fields that are the operator's
    #: and not the user's. ``notes`` is the only one so far — an internal
    #: remark about a client that the client must never see, which is exactly
    #: why it is not in ``SELF_EDITABLE``.
    #:
    #: Note what is absent from both lists and must stay absent: ``role``,
    #: ``status`` and ``password_hash``. Each has its own method
    #: (:meth:`set_user_role`, :meth:`set_user_status`,
    #: :meth:`set_user_password`) with its own validation, so there is no way to
    #: write one of them by putting an extra field in a profile form.
    ADMIN_EDITABLE = SELF_EDITABLE + ("notes",)

    def update_user(self, user_id: int, **fields) -> m.User | None:
        """Update a user's own profile fields. Unknown keys are ignored.

        Ignoring rather than raising matches :meth:`update_client_profile`: a
        form field added in a template must never be able to break the save, and
        — more importantly — must never be able to write a column it was not
        meant to.
        """
        return self._update_user_fields(user_id, fields, self.SELF_EDITABLE)

    def update_user_as_admin(self, user_id: int, **fields) -> m.User | None:
        """Update a user's profile as an administrator.

        Same contract as :meth:`update_user` against the wider
        :data:`ADMIN_EDITABLE` set. Kept as a separate method rather than a flag
        on the first one so that the two permission levels cannot be confused at
        a call site: which one was called is the whole decision.
        """
        return self._update_user_fields(user_id, fields, self.ADMIN_EDITABLE)

    def _update_user_fields(self, user_id: int, fields: dict,
                            allowed: tuple[str, ...]) -> m.User | None:
        row = self.get_user(user_id)
        if row is None:
            return None
        for field, value in fields.items():
            if field in allowed:
                setattr(row, field, value)
        row.updated_at = _utcnow()
        self.session.commit()
        return row

    def set_user_role(self, user_id: int, role: str) -> m.User | None:
        """Change a role. Only the two declared roles are accepted."""
        if role not in m.ROLES:
            return None
        row = self.get_user(user_id)
        if row is None:
            return None
        row.role = role
        row.updated_at = _utcnow()
        self.session.commit()
        return row

    def soft_delete_user(self, user_id: int) -> m.User | None:
        """Remove an account without destroying its financial history.

        A hard DELETE would either orphan the user's payments and subscriptions
        or cascade them away — and those are the records an operator needs if a
        charge is ever disputed. Marking the row instead keeps the audit trail
        intact while making the account unreachable: :meth:`get_user` reports it
        absent, so any open session stops resolving on its very next request.

        Also expires any live subscription, so a deleted account is not still
        holding a plan that counts toward the platform's active figures.
        """
        row = self.session.get(m.User, user_id)
        if row is None:
            return None
        now = _utcnow()
        row.deleted_at = now
        row.updated_at = now
        row.status = m.STATUS_SUSPENDED
        for sub in self.session.execute(
                select(m.Subscription)
                .where(m.Subscription.user_id == user_id)
                .where(m.Subscription.status == m.SUB_ACTIVE)).scalars().all():
            sub.status = m.SUB_EXPIRED
            sub.updated_at = now
        self.session.commit()
        return row

    def restore_user(self, user_id: int) -> m.User | None:
        row = self.session.get(m.User, user_id)
        if row is None:
            return None
        row.deleted_at = None
        row.status = m.STATUS_ACTIVE
        row.updated_at = _utcnow()
        self.session.commit()
        return row

    # ------------------------------------------------------------------ #
    # Platform statistics (admin dashboard)
    #
    # Every figure is a COUNT over stored rows. Nothing here is estimated,
    # extrapolated or invented — a number the operator cannot reconcile against
    # a table is worse than no number.
    # ------------------------------------------------------------------ #
    def platform_stats(self) -> dict:
        now = _utcnow()
        users = select(func.count()).select_from(m.User)
        live_users = users.where(m.User.deleted_at.is_(None))
        stats: dict[str, int] = {
            "users_total": int(self.session.execute(live_users).scalar_one()),
            "users_active": int(self.session.execute(
                live_users.where(m.User.status == m.STATUS_ACTIVE)).scalar_one()),
            "users_suspended": int(self.session.execute(
                live_users.where(m.User.status == m.STATUS_SUSPENDED)).scalar_one()),
            "admins": int(self.session.execute(
                live_users.where(m.User.role == m.ROLE_ADMIN)).scalar_one()),
            "users_deleted": int(self.session.execute(
                users.where(m.User.deleted_at.is_not(None))).scalar_one()),
        }

        # Live subscriptions per plan, from the subscriptions table.
        live_sub = (select(func.count()).select_from(m.Subscription)
                    .where(m.Subscription.status == m.SUB_ACTIVE)
                    .where(or_(m.Subscription.expires_at.is_(None),
                               m.Subscription.expires_at > now)))
        for key in ("basic", "premium", "vip"):
            stats[f"subscribers_{key}"] = int(self.session.execute(
                live_sub.where(m.Subscription.plan_key == key)).scalar_one())
        stats["subscriptions_active"] = int(self.session.execute(
            live_sub).scalar_one())
        stats["subscriptions_total"] = int(self.session.execute(
            select(func.count()).select_from(m.Subscription)).scalar_one())

        # Payments by state, plus realised revenue in minor units.
        for state in m.PAYMENT_STATES:
            stats[f"payments_{state}"] = int(self.session.execute(
                select(func.count()).select_from(m.Payment)
                .where(m.Payment.status == state)).scalar_one())
        stats["revenue_minor"] = int(self.session.execute(
            select(func.coalesce(func.sum(m.Payment.amount_minor), 0))
            .where(m.Payment.status == m.PAY_SUCCESSFUL)).scalar_one() or 0)
        stats["payments_total"] = int(self.session.execute(
            select(func.count()).select_from(m.Payment)).scalar_one())
        return stats

    # ------------------------------------------------------------------ #
    # Trading risk controls
    # ------------------------------------------------------------------ #
    @contextmanager
    def risk_transaction(self):
        """Serialize risk decisions, order dispatch and control changes in SQLite.

        Acquire the writer reservation *before* reading the stop. Otherwise
        a separate web process could commit a stop between the check and send.
        Callers use a session with no uncommitted writes on entry.
        """
        try:
            self.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield
            self.session.commit()
        except BaseException:
            self.session.rollback()
            raise

    def get_emergency_stop(self) -> m.EmergencyStop | None:
        """Force a read rather than trusting a session's cached stop row."""
        return self.session.get(m.EmergencyStop, 1, populate_existing=True)

    @staticmethod
    def validate_risk_reason(reason: str) -> str:
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
            raise ValueError("A reason of 1–500 characters is required.")
        return reason.strip()

    def activate_emergency_stop(self, reason: str, *, actor_id: int) -> m.EmergencyStop:
        reason = self.validate_risk_reason(reason)
        with self.risk_transaction():
            now = _utcnow()
            row = self.get_emergency_stop()
            if row is None:
                row = m.EmergencyStop(id=1)
                self.session.add(row)
            row.active = True
            row.activation_id = uuid4().hex
            row.reason = reason
            row.activated_at_utc = now
            row.reset_at_utc = None
            row.reset_reason = ""
            self.session.add(m.SystemEvent(level="WARN", source="emergency_stop",
                message=f"Activated {row.activation_id} by admin #{actor_id}: {reason}",
                event_time_utc=now))
        return row

    def reset_emergency_stop(self, reason: str, *, actor_id: int,
                             activation_id: str) -> m.EmergencyStop | None:
        """Reset only the activation the operator explicitly reviewed."""
        reason = self.validate_risk_reason(reason)
        with self.risk_transaction():
            row = self.get_emergency_stop()
            if row is None or not row.active or row.activation_id != activation_id:
                return None
            now = _utcnow()
            row.active = False
            row.reset_at_utc = now
            row.reset_reason = reason
            self.session.add(m.SystemEvent(level="WARN", source="emergency_stop",
                message=f"Reset {activation_id} by admin #{actor_id}: {reason}",
                event_time_utc=now))
        return row

    def get_risk_state(self, account_key: str, *, create: bool = False) -> m.RiskState | None:
        row = self.session.get(m.RiskState, account_key, populate_existing=True)
        if row is None and create:
            row = m.RiskState(account_key=account_key)
            self.session.add(row)
        return row

    def risk_claims(self) -> list[m.RiskState]:
        return list(self.session.scalars(select(m.RiskState)
            .where(m.RiskState.capacity_claim.is_not(None))
            .execution_options(populate_existing=True)))

    def acknowledge_risk_claim(self, claim: str, reason: str, *, actor_id: int) -> bool:
        """Clear only a reviewed claim, while keeping the emergency stop active."""
        reason = self.validate_risk_reason(reason)
        with self.risk_transaction():
            stop = self.get_emergency_stop()
            if stop is None or not stop.active:
                return False
            row = self.session.scalars(select(m.RiskState)
                .where(m.RiskState.capacity_claim == claim)
                .execution_options(populate_existing=True)).one_or_none()
            if row is None:
                return False
            self.session.add(m.SystemEvent(level="WARN", source="risk",
                message=f"Submission {claim} ({row.claim_fingerprint}) reviewed "
                        f"by admin #{actor_id}: {reason}"))
            self.clear_risk_claim(row)
        return True

    @staticmethod
    def clear_risk_claim(row: m.RiskState) -> None:
        row.capacity_claim = None
        row.claim_at_utc = None
        row.claim_fingerprint = None

    def model_submissions_since(self, model: str, start_utc: datetime) -> int:
        """Count reserved sends plus pre-rollout live sends that have no journal."""
        journal = select(m.SystemEvent.id).where(
            m.SystemEvent.source == f"risk_submission:{model}",
            m.SystemEvent.event_time_utc >= start_utc)
        reserved = self.session.scalar(select(func.count()).select_from(journal.subquery()))
        legacy = self.session.scalar(select(func.count()).select_from(m.Trade)
            .join(m.Signal, m.Signal.id == m.Trade.signal_id)
            .where(m.Signal.model == model, m.Trade.requested_at_utc >= start_utc,
                   m.Trade.status == "SENT", m.Trade.outcome == "",
                   ~journal.where(m.SystemEvent.message == m.Trade.fingerprint).exists()))
        return int(reserved) + int(legacy)

    def reserve_model_submission(self, model: str, fingerprint: str, when: datetime) -> None:
        self.session.add(m.SystemEvent(level="INFO", source=f"risk_submission:{model}",
                                       message=fingerprint, event_time_utc=when))

    def record_risk_block(self, message: str, *, alert_key: str | None = None) -> bool:
        """Persist every block; reserve at most one Telegram alert per key/hour."""
        with self.risk_transaction():
            self.session.add(m.SystemEvent(level="WARN", source="risk", message=message))
            if not alert_key:
                return False
            recent = self.session.scalar(select(m.SystemEvent.id).where(
                m.SystemEvent.source == "risk_alert", m.SystemEvent.message == alert_key,
                m.SystemEvent.event_time_utc >= _utcnow() - timedelta(hours=1)).limit(1))
            if recent is not None:
                return False
            self.session.add(m.SystemEvent(level="INFO", source="risk_alert", message=alert_key))
            return True


def iter_session(settings: Settings | None = None) -> Iterator[Session]:
    """Context-managed session for scripts/CLI."""
    s = get_session(settings)
    try:
        yield s
    finally:
        s.close()
