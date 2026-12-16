"""Phase 4 A1 — additive outcome schema and backtest attribution.

These tests drill the schema upgrade against *temporary database copies*: a
deterministic pre-A1 database is built in ``tmp_path``, copied, and only the
copy is migrated. The production database is never opened. Nothing here runs
strategy code, captures an outcome, or measures MFE/MAE — A1 declares the
structures and proves the upgrade is additive and idempotent.

The fixture below starts from the current models and then strips the Phase 4
additions, which is the same technique ``test_database.py`` uses for its older
builds: it reproduces exactly the two database shapes the upgrade has to
reconcile — one created by a build that predates A1, and one created fresh.
"""
from __future__ import annotations

import shutil
from datetime import datetime

import pytest
from sqlalchemy import create_engine, inspect, text

from backtesting import attribution
from database import models as m
from database.models import Base
from database.repository import Repository, ensure_schema

#: The columns A1 adds. Kept as literals so a model field renamed in a later
#: phase shows up here as a failing upgrade rather than silently drifting.
A1_BACKTEST_COLUMNS = ("model",)
A1_TRADE_COLUMNS = ("mfe_price", "mae_price", "mfe_r", "mae_r",
                    "bars_to_mfe", "bars_to_mae", "path_json")

#: Deterministic legacy rows, inserted with the pre-A1 column lists only.
LEGACY_BACKTESTS = (
    # id, name, asset, symbol, batch_id, params_json, created_at
    (1, "legacy-model2", "EURUSD", "EURUSDm", "batch-1",
     '{"max_hold_m1": 720, "model": "MODEL_2"}', "2026-01-05 14:00:00"),
    (2, "legacy-unattributed", "XAUUSD", "XAUUSDm", None,
     '{"max_hold_m1": 720}', "2026-01-06 14:00:00"),
    (3, "legacy-model1", "USTEC", "USTECm", "batch-1",
     '{"model": "MODEL_1", "extra": {}}', "2026-01-07 14:00:00"),
)
LEGACY_TRADES = (
    # id, backtest_id, asset, direction, entry, sl, tp, exit_price,
    # entry_time_utc, exit_time_utc, outcome, pnl, rr, bars_held, reason
    (1, 1, "EURUSD", "buy", 1.1000, 1.0950, 1.1150, 1.1150,
     "2026-01-05 14:00:00", "2026-01-05 16:00:00", "WIN", 3.0, 3.0, 120, "tp"),
    (2, 1, "EURUSD", "sell", 1.1050, 1.1100, 1.0950, 1.1100,
     "2026-01-05 18:00:00", "2026-01-05 19:00:00", "LOSS", -1.0, 2.0, 60, "sl"),
    (3, 2, "XAUUSD", "buy", 2650.0, 2640.0, 2680.0, 0.0,
     "2026-01-06 15:00:00", None, "OPEN", 0.0, 3.0, 0, "window_end"),
)


def _build_pre_a1_database(path):
    """A database exactly as the build before A1 left it, with known rows."""
    engine = create_engine(f"sqlite:///{path}", future=True)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE trade_outcomes"))
        conn.execute(text("DROP INDEX ix_backtests_model"))
        for column in A1_BACKTEST_COLUMNS:
            conn.execute(text(f"ALTER TABLE backtests DROP COLUMN {column}"))
        for column in A1_TRADE_COLUMNS:
            conn.execute(text(f"ALTER TABLE backtest_trades DROP COLUMN {column}"))

        for row in LEGACY_BACKTESTS:
            conn.execute(text(
                "INSERT INTO backtests (id, name, asset, symbol, batch_id,"
                " start_utc, end_utc, params_json, summary_json, created_at)"
                " VALUES (:id, :name, :asset, :symbol, :batch_id,"
                " '2026-01-01 00:00:00', '2026-01-31 23:59:00', :params_json,"
                " '{\"n_trades\": 1}', :created_at)"),
                dict(zip(("id", "name", "asset", "symbol", "batch_id",
                          "params_json", "created_at"), row)))
        for row in LEGACY_TRADES:
            conn.execute(text(
                "INSERT INTO backtest_trades (id, backtest_id, asset, direction,"
                " entry, sl, tp, exit_price, entry_time_utc, exit_time_utc,"
                " outcome, pnl, rr, bars_held, reason)"
                " VALUES (:id, :backtest_id, :asset, :direction, :entry, :sl,"
                " :tp, :exit_price, :entry_time_utc, :exit_time_utc, :outcome,"
                " :pnl, :rr, :bars_held, :reason)"),
                dict(zip(("id", "backtest_id", "asset", "direction", "entry",
                          "sl", "tp", "exit_price", "entry_time_utc",
                          "exit_time_utc", "outcome", "pnl", "rr", "bars_held",
                          "reason"), row)))
    return engine


def _copy_database(source_path, destination_path):
    """A byte-for-byte working copy; the fixture file itself stays untouched."""
    shutil.copyfile(source_path, destination_path)
    return create_engine(f"sqlite:///{destination_path}", future=True)


def _rows(engine, table):
    with engine.connect() as conn:
        return [dict(row._mapping) for row in conn.execute(
            text(f"SELECT * FROM {table} ORDER BY rowid"))]


def _schema(engine, table):
    """Column and index shape, in a form two databases can be compared by.

    Columns are keyed by name rather than position: SQLite's ``ALTER TABLE ADD
    COLUMN`` appends, while ``create_all`` follows the model's declaration
    order, so a new column's physical position legitimately differs between the
    two paths. Type, nullability, default and primary-key membership do not.
    """
    inspector = inspect(engine)
    columns = {
        c["name"]: (str(c["type"]), bool(c["nullable"]), c["default"],
                    bool(c["primary_key"]))
        for c in inspector.get_columns(table)}
    indexes = tuple(sorted(
        (i["name"], tuple(i["column_names"]), bool(i["unique"]))
        for i in inspector.get_indexes(table)))
    return columns, indexes


def _column_names(engine, table):
    return {c["name"] for c in inspect(engine).get_columns(table)}


@pytest.fixture
def upgraded(tmp_path):
    """(pre-A1 source path, migrated copy path, engine on the copy)."""
    source = tmp_path / "pre-a1.db"
    _build_pre_a1_database(source).dispose()
    copy_path = tmp_path / "upgraded.db"
    engine = _copy_database(source, copy_path)
    try:
        ensure_schema(engine)          # first run: the upgrade itself
        yield source, copy_path, engine
    finally:
        engine.dispose()


def _fresh_schema(tmp_path, table):
    fresh = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}", future=True)
    try:
        ensure_schema(fresh)
        return _schema(fresh, table)
    finally:
        fresh.dispose()


# --------------------------------------------------------------------------- #
# The upgrade itself
# --------------------------------------------------------------------------- #
def test_the_fixture_really_is_the_pre_a1_shape(tmp_path):
    source = tmp_path / "pre-a1.db"
    _build_pre_a1_database(source).dispose()
    engine = create_engine(f"sqlite:///{source}", future=True)
    try:
        assert "trade_outcomes" not in inspect(engine).get_table_names()
        assert "model" not in _column_names(engine, "backtests")
        assert not (set(A1_TRADE_COLUMNS) & _column_names(engine, "backtest_trades"))
    finally:
        engine.dispose()


def test_upgrade_adds_the_outcome_table_and_every_new_column(upgraded):
    _source, _copy, engine = upgraded

    assert "trade_outcomes" in inspect(engine).get_table_names()
    assert "model" in _column_names(engine, "backtests")
    assert set(A1_TRADE_COLUMNS) <= _column_names(engine, "backtest_trades")


def test_upgrade_preserves_existing_rows_values_and_identifiers(upgraded):
    source, _copy, engine = upgraded
    # The source file was never opened by the migration; read it separately for
    # the "before" picture rather than caching a snapshot the test could fudge.
    before = create_engine(f"sqlite:///{source}", future=True)
    try:
        for table in ("signals", "trades", "backtests", "backtest_trades"):
            pre_a1 = _rows(before, table)
            migrated = _rows(engine, table)
            assert len(migrated) == len(pre_a1), table
            for old, new in zip(pre_a1, migrated):
                # Every column the old build had is byte-identical; only the
                # columns A1 added are new.
                assert {k: new[k] for k in old} == old, table
    finally:
        before.dispose()

    rows = _rows(engine, "backtests")
    assert [r["id"] for r in rows] == [1, 2, 3]
    assert [r["name"] for r in rows] == [
        "legacy-model2", "legacy-unattributed", "legacy-model1"]
    assert rows[0]["params_json"] == '{"max_hold_m1": 720, "model": "MODEL_2"}'
    assert rows[1]["params_json"] == '{"max_hold_m1": 720}'
    assert [r["id"] for r in _rows(engine, "backtest_trades")] == [1, 2, 3]


def test_legacy_backtest_attribution_stays_null(upgraded):
    """The migration records nothing it cannot know — including the model."""
    _source, _copy, engine = upgraded

    rows = _rows(engine, "backtests")
    assert [r["model"] for r in rows] == [None, None, None]

    # Spelled out with the read helper as well: every legacy row resolves to the
    # tag its params recorded, and never back-fills the column.
    repo = Repository(engine=engine)
    try:
        for row in repo.recent_backtests():
            tag, source_kind = attribution.resolve_backtest_model(row)
            declared = (row.params_json or {}).get("model", "")
            assert tag == declared, row.name
            assert source_kind == (attribution.ATTRIBUTED_FROM_PARAMS
                                   if declared else attribution.ATTRIBUTION_MISSING)
            assert row.model is None
    finally:
        repo.close()


def test_trade_path_metadata_is_declared_but_empty_for_legacy_rows(upgraded):
    _source, _copy, engine = upgraded
    for row in _rows(engine, "backtest_trades"):
        for column in ("mfe_price", "mae_price", "mfe_r", "mae_r",
                       "bars_to_mfe", "bars_to_mae", "path_json"):
            assert row[column] is None, (row["id"], column)


def test_ensure_schema_twice_changes_nothing(tmp_path):
    """Idempotency, proven on schema and data rather than "it did not raise"."""
    source = tmp_path / "pre-a1.db"
    _build_pre_a1_database(source).dispose()
    engine = _copy_database(source, tmp_path / "twice.db")
    try:
        ensure_schema(engine)
        first = {t: (_schema(engine, t), _rows(engine, t))
                 for t in ("backtests", "backtest_trades", "trade_outcomes")}
        ensure_schema(engine)
        second = {t: (_schema(engine, t), _rows(engine, t))
                  for t in ("backtests", "backtest_trades", "trade_outcomes")}
        assert first == second
    finally:
        engine.dispose()


def test_upgraded_schema_matches_a_fresh_database(upgraded, tmp_path):
    """ALTER path and CREATE path must agree, or two databases diverge."""
    _source, _copy, engine = upgraded
    for table in ("backtests", "backtest_trades", "trade_outcomes"):
        assert _schema(engine, table) == _fresh_schema(tmp_path, table), table


def test_the_fresh_database_carries_the_same_indexes(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}", future=True)
    try:
        ensure_schema(engine)
        names = {i["name"] for i in inspect(engine).get_indexes("backtests")}
        assert "ix_backtests_model" in names
        outcome_indexes = {i["name"] for i in
                           inspect(engine).get_indexes("trade_outcomes")}
        assert {"ix_trade_outcomes_fingerprint", "ix_trade_outcomes_model",
                "ix_trade_outcomes_asset", "ix_trade_outcomes_environment",
                "ix_trade_outcomes_entry_time_utc"} <= outcome_indexes
    finally:
        engine.dispose()


# --------------------------------------------------------------------------- #
# The outcome structure
# --------------------------------------------------------------------------- #
REQUIRED_OUTCOME_COLUMNS = {
    # strategy metadata that must travel with an outcome
    "liquidity_type", "liquidity_price", "purge_grade", "purge_candle_time_ny",
    "purge_candle_open", "purge_candle_high", "purge_candle_low",
    "cisd_tf", "cisd_confirm_time_ny",
    "fvg_direction", "fvg_lower", "fvg_upper", "fvg_formation_time_ny",
    "fingerprint", "setup_id", "model", "strategy_version", "model_meta",
    "session_key", "session_keys", "asset", "direction",
    # recorded result
    "environment", "entry", "sl", "tp", "rr", "entry_time_utc",
    "exit_price", "exit_time_utc", "outcome", "pnl_r", "bars_held",
    # links
    "signal_id", "backtest_id", "backtest_trade_id",
}


def test_the_outcome_table_carries_the_required_provenance():
    assert REQUIRED_OUTCOME_COLUMNS <= set(m.TradeOutcome.__table__.columns.keys())


def test_an_outcome_row_round_trips_every_preserved_field(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'outcome.db'}", future=True)
    try:
        ensure_schema(engine)
        repo = Repository(engine=engine)
        try:
            row = m.TradeOutcome(
                environment=m.OUTCOME_ENV_BACKTEST,
                fingerprint="setup-abc", setup_id="setup-abc",
                asset="EURUSD", direction="buy",
                model="MODEL_2", strategy_version="0.5",
                session_key="ny_am", session_keys=["ny_am", "macro"],
                liquidity_type="SELLSIDE", liquidity_price=1.0950,
                purge_grade="A", purge_candle_time_ny=datetime(2026, 1, 5, 8, 0),
                purge_candle_open=1.0960, purge_candle_high=1.0970,
                purge_candle_low=1.0940,
                cisd_tf="M5",
                cisd_confirm_time_ny=datetime(2026, 1, 5, 8, 30),
                fvg_direction="bullish", fvg_lower=1.0955, fvg_upper=1.0975,
                fvg_formation_time_ny=datetime(2026, 1, 5, 8, 15),
                model_meta='{"spec_sha256": "abc"}',
                entry=1.0960, sl=1.0930, tp=1.1010, rr=1.67,
                entry_time_utc=datetime(2026, 1, 5, 8, 35),
                exit_price=1.1010, exit_time_utc=datetime(2026, 1, 5, 10, 35),
                outcome="WIN", pnl_r=1.67, bars_held=120,
            )
            repo.session.add(row)
            repo.session.commit()
        finally:
            repo.close()

        with engine.connect() as conn:
            stored = dict(conn.execute(text(
                "SELECT * FROM trade_outcomes WHERE fingerprint = 'setup-abc'"
            )).one()._mapping)
        assert stored["purge_candle_time_ny"] == "2026-01-05 08:00:00.000000"
        assert stored["cisd_confirm_time_ny"] == "2026-01-05 08:30:00.000000"
        assert stored["fvg_lower"] == 1.0955
        assert stored["model_meta"] == '{"spec_sha256": "abc"}'
        assert stored["pnl_r"] == 1.67
    finally:
        engine.dispose()


def test_nothing_writes_outcomes_yet(tmp_path):
    """A1 is structure only: saving a run must not capture an outcome."""
    engine = create_engine(f"sqlite:///{tmp_path / 'no-capture.db'}", future=True)
    try:
        ensure_schema(engine)
        repo = Repository(engine=engine)
        try:
            repo.save_backtest(
                name="run", asset="EURUSD", symbol="EURUSDm", start_utc=None,
                end_utc=None, params={"model": "MODEL_2"},
                summary={"n_trades": 1},
                trades=[dict(asset="EURUSD", direction="buy", entry=1.1,
                             sl=1.09, tp=1.13, exit_price=1.13,
                             entry_time_utc=datetime(2026, 1, 5, 14),
                             exit_time_utc=datetime(2026, 1, 5, 16),
                             outcome="WIN", pnl=2.0, rr=2.0, bars_held=120,
                             reason="tp")])
            assert repo.session.execute(
                text("SELECT COUNT(*) FROM trade_outcomes")).scalar_one() == 0
        finally:
            repo.close()
    finally:
        engine.dispose()


# --------------------------------------------------------------------------- #
# Attribution validation and safeguards
# --------------------------------------------------------------------------- #
def test_the_model_vocabulary_mirrors_the_read_layer():
    from trading import intelligence

    assert attribution.LIVE_MODELS == intelligence.KNOWN_MODELS
    assert m.OUTCOME_ENVIRONMENTS == (
        intelligence.ENV_BACKTEST, intelligence.ENV_PAPER, intelligence.ENV_BROKER)


@pytest.mark.parametrize("tag", ["MODEL_1", "MODEL_2", "MODEL_3",
                                "MODEL_2_SIMPLE", " MODEL_2 "])
def test_known_tags_are_accepted_and_normalised(tag):
    assert attribution.attribution_to_store(tag) == tag.strip()


@pytest.mark.parametrize("tag", ["MODEL_4", "model_1", "MODEL_2_SIMPLE_2.1", ""])
def test_unknown_or_malformed_tags_are_refused(tag):
    if tag == "":
        assert attribution.attribution_to_store(tag) is None
        return
    with pytest.raises(attribution.AttributionError):
        attribution.attribution_to_store(tag)


def test_a_non_string_tag_is_refused():
    with pytest.raises(attribution.AttributionError, match="must be a string"):
        attribution.attribution_to_store(2)


def test_no_declaration_stores_null_instead_of_a_default():
    assert attribution.attribution_to_store(None, {}) is None
    assert attribution.attribution_to_store(None, {"min_rr": 1.5}) is None


def test_a_contradictory_declaration_is_refused():
    with pytest.raises(attribution.AttributionError, match="contradicts"):
        attribution.attribution_to_store("MODEL_3", {"model": "MODEL_2"})


def test_save_backtest_records_the_declared_model(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'attrib.db'}", future=True)
    try:
        ensure_schema(engine)
        repo = Repository(engine=engine)
        try:
            from_params = repo.save_backtest(
                name="from-params", asset="EURUSD", symbol="EURUSDm",
                start_utc=None, end_utc=None, params={"model": "MODEL_2"},
                summary={}, trades=[])
            explicit = repo.save_backtest(
                name="explicit", asset="EURUSD", symbol="EURUSDm",
                start_utc=None, end_utc=None, params={}, summary={},
                trades=[], model="MODEL_3")
            unattributed = repo.save_backtest(
                name="undeclared", asset="EURUSD", symbol="EURUSDm",
                start_utc=None, end_utc=None, params={"min_rr": 1.5},
                summary={}, trades=[])
            assert (from_params.model, explicit.model, unattributed.model) == (
                "MODEL_2", "MODEL_3", None)
            with pytest.raises(attribution.AttributionError):
                repo.save_backtest(
                    name="unknown", asset="EURUSD", symbol="EURUSDm",
                    start_utc=None, end_utc=None, params={"model": "MODEL_9"},
                    summary={}, trades=[])
        finally:
            repo.close()
    finally:
        engine.dispose()


def test_a_saved_run_keeps_its_trade_path_columns_null(tmp_path):
    """Saving a run must not fabricate excursion measurements."""
    engine = create_engine(f"sqlite:///{tmp_path / 'path.db'}", future=True)
    try:
        ensure_schema(engine)
        repo = Repository(engine=engine)
        try:
            bt = repo.save_backtest(
                name="run", asset="EURUSD", symbol="EURUSDm", start_utc=None,
                end_utc=None, params={"model": "MODEL_1"}, summary={},
                trades=[dict(asset="EURUSD", direction="buy", entry=1.1,
                             sl=1.09, tp=1.13, exit_price=1.13,
                             entry_time_utc=datetime(2026, 1, 5, 14),
                             exit_time_utc=datetime(2026, 1, 5, 16),
                             outcome="WIN", pnl=2.0, rr=2.0, bars_held=120,
                             reason="tp")])
            trade = repo.backtest_trades(bt.id)[0]
            assert trade.mfe_price is None and trade.mae_price is None
            assert trade.mfe_r is None and trade.mae_r is None
            assert trade.bars_to_mfe is None and trade.bars_to_mae is None
            assert trade.path_json is None
        finally:
            repo.close()
    finally:
        engine.dispose()


def test_resolution_prefers_the_column_then_params_never_guesses():
    def row(model=None, params=None):
        return m.Backtest(name="x", asset="EURUSD", model=model,
                          params_json=params or {})

    assert attribution.resolve_backtest_model(
        row(model="MODEL_3", params={"model": "MODEL_2"})) == (
            "MODEL_3", attribution.ATTRIBUTED_FROM_COLUMN)
    assert attribution.resolve_backtest_model(
        row(params={"model": "MODEL_2"})) == (
            "MODEL_2", attribution.ATTRIBUTED_FROM_PARAMS)
    assert attribution.resolve_backtest_model(row()) == (
        "", attribution.ATTRIBUTION_MISSING)
    assert attribution.resolve_backtest_model(row(model="legacy-garbage")) == (
        "", attribution.ATTRIBUTION_INVALID)
    assert attribution.resolve_backtest_model(row(params={"model": "nope"})) == (
        "", attribution.ATTRIBUTION_INVALID)


def test_a_default_constructed_backtest_is_unattributed():
    """The ORM must not fill the column with anything of its own."""
    assert m.Backtest(name="x", asset="EURUSD").model is None
