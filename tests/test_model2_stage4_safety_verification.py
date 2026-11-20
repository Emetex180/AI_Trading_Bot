"""Focused Stage 4 preparation safety verification — no strategy execution."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile

import pytest

from backtesting.model2_stage4 import (
    BacktestManifest, DataSourceManifest, ExecutionCostModel, FileDigest,
    load_bar_csv, load_quote_csv, parse_utc,
)
from backtesting.model2_stage4.data import _csv_rows
from backtesting.model2_stage4.execution import estimate_fill
from backtesting.model2_stage4.simulation import (
    HistoricalRunBlocked, PreparedHistoricalRun,
)
from trading.model2_stage3.contracts import LinearContract, Quote, route_contract
from trading.model2_stage3 import LedgerEvent


def _manifest(**overrides):
    args = dict(dataset_id="verify-bars", asset="TEST", contract="TEST-CFD",
                source="synthetic-csv", provenance="explicit-test-fixture",
                timeframe="M1", timestamp_semantics="utc_iso", quote_basis="bid",
                calendar="synthetic-continuous", gap_policy="reject",
                timestamp_interpretation="SYNTHETIC_UTC",
                timestamp_verification_status="SYNTHETIC_VERIFIED",
                timestamp_authority="test fixture")
    args.update(overrides)
    return DataSourceManifest(**args)


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _bars_csv(tmp_path, rows):
    return _write(tmp_path / "bars.csv", "time,open,high,low,close,volume\n" + "\n".join(rows) + "\n")


def _contract():
    return LinearContract("TEST", "USD", Decimal("0.01"), Decimal("0.1"),
                          Decimal("0.1"), Decimal("10"), Decimal("10"), "synthetic-linear-contract")


def _digest(path: Path):
    return FileDigest.from_path(path, label="data/bars.csv")


# ── 1. ingestion validation ──────────────────────────────────────────────────

def test_csv_rejects_duplicate_column_names():
    raw = b"time,open,high,low,open,close\n2026-01-06T12:00:00Z,100,101,99,100.5,100\n"
    with pytest.raises(ValueError, match="duplicate column names"):
        list(_csv_rows(raw, {"time", "open", "high", "low", "close"}))


def test_csv_rejects_missing_value_in_row():
    raw = b"time,open,high,low,close\n2026-01-06T12:00:00Z,100,101,99,\n"
    with pytest.raises(ValueError, match="missing or extra values"):
        list(_csv_rows(raw, {"time", "open", "high", "low", "close"}))


def test_csv_rejects_extra_value_in_row():
    raw = b"time,open,high,low,close\n2026-01-06T12:00:00Z,100,101,99,100,10\n"
    with pytest.raises(ValueError, match="missing or extra values"):
        list(_csv_rows(raw, {"time", "open", "high", "low", "close"}))


def test_csv_rejects_short_header():
    raw = b"time,open,high,low\n2026-01-06T12:00:00Z,100,101,99\n"
    with pytest.raises(ValueError, match="missing required columns"):
        list(_csv_rows(raw, {"time", "open", "high", "low", "close"}))


def test_bar_dataset_rejects_ohlc_geometry(tmp_path):
    path = _bars_csv(tmp_path, ["2026-01-06T12:00:00Z,100,99,98,100,1"])
    with pytest.raises(ValueError, match="OHLC"):
        load_bar_csv(path, _manifest())


def test_timestamp_semantics_strict(tmp_path):
    # naive_utc must not carry an offset
    with pytest.raises(ValueError, match="must not include"):
        parse_utc("2026-01-06T12:00:00Z", "naive_utc")
    # utc_iso must carry a zero offset
    with pytest.raises(ValueError, match="zero UTC offset"):
        parse_utc("2026-01-06T12:00:00-05:00", "utc_iso")
    # date-only is rejected
    with pytest.raises(ValueError, match="explicit date and time"):
        parse_utc("2026-01-06", "naive_utc")


# ── 2. manifest fingerprinting and immutability ──────────────────────────────

def _full_manifest(tmp_path, **overrides):
    data = _bars_csv(tmp_path, ["2026-01-06T12:00:00Z,100,101,99,100.5,10"])
    code = _write(tmp_path / "code.py", "# pinned code\n")
    args = dict(run_id="verify-run", created_at_utc=datetime(2026, 1, 6, 12),
                route_ids=("ER01", "ER02"), specification="spec", policy="pol",
                authorization="not-authorized", mode="PREP_ONLY",
                datasets=(_digest(data),), code=(FileDigest.from_path(code, label="code/code.py"),),
                cost_model={"source": "fixture"}, protocol={"ambiguity": "retain"}, seed=7)
    args.update(overrides)
    return BacktestManifest(**args)


def test_manifest_requires_datasets_and_code(tmp_path):
    with pytest.raises(ValueError, match="datasets digests are required"):
        BacktestManifest(run_id="r", created_at_utc=datetime(2026, 1, 6, 12),
                         route_ids=("ER01",), specification="s", policy="p",
                         authorization="a", mode="PREP_ONLY", datasets=(), code=(),
                         cost_model={}, protocol={})


def test_manifest_fingerprint_changes_with_payload(tmp_path):
    a = _full_manifest(tmp_path)
    b = _full_manifest(tmp_path, run_id="verify-run-2")
    assert a.fingerprint != b.fingerprint


def test_manifest_fingerprint_reflects_route_order(tmp_path):
    """Route order is part of the payload, so reordering changes the fingerprint."""
    a = _full_manifest(tmp_path)
    b = _full_manifest(tmp_path, route_ids=("ER02", "ER01"))
    assert a.fingerprint != b.fingerprint


def test_manifest_rejects_unknown_route(tmp_path):
    with pytest.raises(ValueError, match="Manifest routes must be"):
        _full_manifest(tmp_path, route_ids=("ER01", "ER99"))


def test_manifest_rejects_unsupported_mode(tmp_path):
    with pytest.raises(ValueError, match="Unsupported manifest mode"):
        _full_manifest(tmp_path, mode="LIVE")


def test_manifest_rejects_tz_aware_created_at(tmp_path):
    with pytest.raises(ValueError):
        _full_manifest(tmp_path, created_at_utc=datetime(2026, 1, 6, 12, tzinfo=timezone.utc))


def test_manifest_json_roundtrip_preserves_fingerprint(tmp_path):
    import json
    manifest = _full_manifest(tmp_path)
    restored = manifest.to_json()
    assert json.loads(restored)["fingerprint"] == manifest.fingerprint


# ── 3. readiness gate blocks every route ─────────────────────────────────────

def test_prep_only_blocks_every_route(tmp_path):
    path = _bars_csv(tmp_path, ["2026-01-06T12:00:00Z,100,101,99,100.5,10"])
    dataset = load_bar_csv(path, _manifest())
    manifest = _full_manifest(tmp_path)
    prepared = PreparedHistoricalRun(manifest, [dataset])
    for route in ("ER01", "ER02", "ER03"):
        readiness = prepared.readiness(route)
        assert readiness.dataset_ready and not readiness.executable
        assert "run_not_authorized:manifest_mode_PREP_ONLY" in readiness.blockers
        assert f"route_contract_non_executable:{route}" in readiness.blockers


def test_dataset_not_pinned_is_rejected(tmp_path):
    """A dataset whose SHA-256 is not among the manifest's declared digests is rejected."""
    path = _bars_csv(tmp_path, ["2026-01-06T12:00:00Z,100,101,99,100.5,10"])
    dataset = load_bar_csv(path, _manifest())
    # manifest pins a different file (different content) -> dataset is not pinned
    other = _bars_csv(tmp_path, ["2026-01-06T12:01:00Z,100.5,102,100,101,11"])
    manifest = _full_manifest(tmp_path, datasets=(_digest(other),))
    with pytest.raises(ValueError, match="not pinned"):
        PreparedHistoricalRun(manifest, [dataset])


def test_assert_can_execute_raises(tmp_path):
    path = _bars_csv(tmp_path, ["2026-01-06T12:00:00Z,100,101,99,100.5,10"])
    dataset = load_bar_csv(path, _manifest())
    prepared = PreparedHistoricalRun(_full_manifest(tmp_path), [dataset])
    with pytest.raises(HistoricalRunBlocked):
        prepared.assert_can_execute("ER01")


# ── 4. route contracts stay non-executable ──────────────────────────────────

def test_all_route_contracts_non_executable():
    for route in ("ER01", "ER02", "ER03"):
        contract = route_contract(route)
        assert contract.executable is False
        assert len(contract.blockers) > 0


def test_policy_execution_blockers_present():
    from trading.model2_policy import execution_blockers
    blockers = execution_blockers()
    assert blockers  # must always be non-empty while holds are in force


# ── 5. no strategy simulation without authorization ─────────────────────────

def test_replay_is_accounting_only(tmp_path):
    contract = _contract()
    events = [
        LedgerEvent.create("budget", datetime(2026, 1, 6, 12), "budget",
                           source="fixture", narrative_id="n", total="25"),
        LedgerEvent.create("submit", datetime(2026, 1, 6, 12, 1), "submit",
                           source="fixture", narrative_id="n", order_id="o",
                           quantity="1", entry_reference="100", stop_price="98",
                           target_price="105", allocation="25", cost_allowance="2"),
    ]
    ledger, log = PreparedHistoricalRun.replay_explicit_events(
        "ER01", contract, starting_cash="1000", events=events)
    assert len(log.rows) == 2
    assert ledger.cash == Decimal("1000")  # no fills => cash unchanged


# ── 6. cost model has no double counting ────────────────────────────────────

def test_cost_model_separates_commission_from_spread_and_slippage():
    contract = _contract()
    quote = Quote("TEST", datetime(2026, 1, 6, 12), Decimal("100"), Decimal("100.02"),
                  "synthetic-bid-ask")
    costs = ExecutionCostModel(
        asset="TEST", account_currency="USD", source="test-schedule",
        recorded_at_utc=datetime(2026, 1, 7, 12),
        effective_from_utc=datetime(2026, 1, 6, 0),
        effective_to_utc=datetime(2026, 1, 7, 0),
        commission_per_quantity_per_side=Decimal("0.5"), fixed_fee_per_fill=Decimal("1"),
        adverse_slippage_price=Decimal("0.01"), funding_per_quantity_per_day=Decimal("0.2"),
        verification_status="SCENARIO")
    fill = estimate_fill(contract, quote, side="buy", quantity="1", costs=costs)
    assert fill.base_price == Decimal("100.02")
    assert fill.fill_price == Decimal("100.03")
    assert fill.commission_cash == Decimal("1.5")
    assert fill.spread_cash_from_mid == Decimal("0.10")
    assert fill.slippage_cash == Decimal("0.10")
    assert fill.reported_transaction_cost_cash == Decimal("1.70")


def test_cost_model_rejects_outside_effective_interval():
    contract = _contract()
    quote = Quote("TEST", datetime(2026, 1, 6, 12), Decimal("100"), Decimal("100.02"),
                  "synthetic-bid-ask")
    costs = ExecutionCostModel(
        asset="TEST", account_currency="USD", source="test-schedule",
        recorded_at_utc=datetime(2026, 1, 6, 10),
        effective_from_utc=datetime(2026, 1, 6, 13),
        effective_to_utc=datetime(2026, 1, 7, 0),
        commission_per_quantity_per_side=Decimal("0.5"), fixed_fee_per_fill=Decimal("1"),
        adverse_slippage_price=Decimal("0.01"), funding_per_quantity_per_day=Decimal("0.2"),
        verification_status="SCENARIO")
    with pytest.raises(ValueError, match="not effective"):
        estimate_fill(contract, quote, side="buy", quantity="1", costs=costs)


# ── 7. quality gap reporting ────────────────────────────────────────────────

def test_quality_gap_reject_vs_report(tmp_path):
    rows = ["2026-01-06T12:00:00Z,100,101,99,100,1",
            "2026-01-06T12:03:00Z,100,101,99,100,1"]
    path = _bars_csv(tmp_path, rows)
    blocked = load_bar_csv(path, _manifest(gap_policy="reject"))
    assert not blocked.ready and "timestamp_gaps" in blocked.quality.blockers
    reported = load_bar_csv(path, _manifest(gap_policy="report"))
    assert reported.ready and "timestamp_gaps" in reported.quality.warnings
    assert reported.quality.gaps[0][2] == 180


def test_invalid_bar_spacing_is_a_blocker(tmp_path):
    rows = ["2026-01-06T12:00:00Z,100,101,99,100,1",
            "2026-01-06T12:00:30Z,100,101,99,100,1"]
    dataset = load_bar_csv(_bars_csv(tmp_path, rows), _manifest())
    assert "invalid_bar_spacing" in dataset.quality.blockers


if __name__ == "__main__":
    print("Run with: python -m pytest tests/test_model2_stage4_safety_verification.py -q")