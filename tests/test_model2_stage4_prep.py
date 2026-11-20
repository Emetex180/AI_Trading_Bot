"""Stage 4 preparation tests: ingestion, costs, manifests and hard route gates."""
from datetime import datetime, timedelta
from decimal import Decimal
import json

import pytest

from backtesting.model2_stage4 import (
    BacktestManifest, DataSourceManifest, ExecutionCostModel, FileDigest,
    FunnelCounts, HistoricalRunBlocked, PreparedHistoricalRun, Stage4Report,
    TradeOutcome, compute_route_metrics, estimate_fill, load_bar_csv,
    load_quote_csv, parse_utc,
)
from trading.model2_stage3 import LedgerEvent, LinearContract, Quote

T = datetime(2026, 1, 6, 12)


def _manifest(**changes):
    args = dict(dataset_id="fixture-bars", asset="TEST", contract="TEST-CFD",
                source="synthetic-csv", provenance="explicit-test-fixture",
                timeframe="M1", timestamp_semantics="utc_iso", quote_basis="bid",
                calendar="synthetic-continuous", gap_policy="reject",
                timestamp_interpretation="SYNTHETIC_UTC",
                timestamp_verification_status="SYNTHETIC_VERIFIED",
                timestamp_authority="test fixture")
    args.update(changes)
    return DataSourceManifest(**args)


def _write_bars(tmp_path, rows=None):
    rows = rows or [
        "2026-01-06T12:00:00Z,100,101,99,100.5,10",
        "2026-01-06T12:01:00Z,100.5,102,100,101,11",
    ]
    path = tmp_path / "bars.csv"
    path.write_text("time,open,high,low,close,volume\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return path


def _contract():
    return LinearContract("TEST", "USD", "0.01", "0.1", "0.1", "10", "10",
                          "synthetic-linear-contract")


def test_timestamp_semantics_are_explicit():
    assert parse_utc("2026-01-06T12:00:00Z", "utc_iso") == T
    assert parse_utc("2026-01-06T12:00:00", "naive_utc") == T
    with pytest.raises(ValueError, match="zero UTC offset"):
        parse_utc("2026-01-06T12:00:00-05:00", "utc_iso")
    with pytest.raises(ValueError, match="must not include"):
        parse_utc("2026-01-06T12:00:00Z", "naive_utc")


def test_bar_csv_ingestion_hashes_validates_and_preserves_availability(tmp_path):
    path = _write_bars(tmp_path)
    digest = FileDigest.from_path(path)
    dataset = load_bar_csv(path, _manifest(expected_sha256=digest.sha256))
    assert dataset.ready and dataset.source_sha256 == digest.sha256
    assert len(dataset.bars) == 2
    assert dataset.bars[0].open_time_utc == T
    assert dataset.bars[0].available_at_utc == T + timedelta(minutes=1)
    assert dataset.quality.as_dict()["ready"] is True
    with pytest.raises(ValueError, match="SHA-256"):
        load_bar_csv(path, _manifest(expected_sha256="0" * 64))


def test_data_quality_rejects_or_reports_gaps_without_hiding_them(tmp_path):
    path = _write_bars(tmp_path, [
        "2026-01-06T12:00:00Z,100,101,99,100,1",
        "2026-01-06T12:02:00Z,100,101,99,100,1",
    ])
    blocked = load_bar_csv(path, _manifest())
    assert not blocked.ready and blocked.quality.blockers == ("timestamp_gaps",)
    reported = load_bar_csv(path, _manifest(gap_policy="report"))
    assert reported.ready and reported.quality.warnings == ("timestamp_gaps",)
    assert reported.quality.gaps[0][2] == 120


def test_data_quality_distinguishes_observed_no_quote_from_verified_closure(tmp_path):
    path = _write_bars(tmp_path, [
        "2026-01-06T12:00:00Z,100,101,99,100,1",
        "2026-01-06T12:02:00Z,100,101,99,100,1",
    ])
    observed = load_bar_csv(path, _manifest(
        gap_policy="report",
        observed_no_quote_intervals=(("2026-01-06T12:01:00Z", "2026-01-06T12:02:00Z"),)))
    assert observed.ready
    assert observed.quality.observed_no_quote_gaps
    assert observed.quality.market_closure_gaps == ()
    assert observed.quality.gaps == ()
    assert observed.quality.warnings == ("observed_no_quote_intervals",)

    verified = load_bar_csv(path, _manifest(
        gap_policy="report",
        market_closures=(("2026-01-06T12:01:00Z", "2026-01-06T12:02:00Z"),)))
    assert verified.quality.market_closure_gaps
    assert verified.quality.observed_no_quote_gaps == ()
    assert verified.quality.warnings == ("verified_market_closures",)


def test_provisional_timestamp_data_is_ingestible_but_not_performance_ready(tmp_path):
    path = _write_bars(tmp_path)
    dataset = load_bar_csv(path, _manifest(
        timestamp_interpretation="BROKER_WALL_CLOCK_EPOCH",
        timestamp_verification_status="PROVISIONAL_UNRESOLVED",
        timestamp_authority="bounded fixture hypothesis"))
    assert dataset.ready
    assert not dataset.performance_ready
    assert dataset.performance_blockers == ("timestamp_interpretation_provisional",)


def test_ingestion_rejects_bad_geometry_duplicates_and_ordering(tmp_path):
    bad = _write_bars(tmp_path, ["2026-01-06T12:00:00Z,100,99,98,100,1"])
    with pytest.raises(ValueError, match="OHLC"):
        load_bar_csv(bad, _manifest())
    duplicate = _write_bars(tmp_path, [
        "2026-01-06T12:00:00Z,100,101,99,100,1",
        "2026-01-06T12:00:00Z,100,101,99,100,1",
    ])
    dataset = load_bar_csv(duplicate, _manifest())
    assert not dataset.ready
    assert {"duplicate_timestamps", "out_of_order_timestamps"} <= set(dataset.quality.blockers)


def test_bid_ask_quote_ingestion_supports_irregular_ticks(tmp_path):
    path = tmp_path / "quotes.csv"
    path.write_text("time,bid,ask\n2026-01-06T12:00:00Z,100,100.02\n"
                    "2026-01-06T12:00:07Z,100.01,100.03\n", encoding="utf-8")
    manifest = _manifest(dataset_id="fixture-quotes", timeframe="TICK", quote_basis="bid_ask")
    dataset = load_quote_csv(path, manifest)
    assert dataset.ready and len(dataset.quotes) == 2
    assert dataset.quality.gaps == ()


def test_execution_costs_use_observed_spread_without_double_counting():
    quote = Quote("TEST", T, "100", "100.02", "synthetic-bid-ask")
    costs = ExecutionCostModel(
        asset="TEST", account_currency="USD", source="synthetic-cost-schedule",
        recorded_at_utc=T + timedelta(days=1),
        effective_from_utc=T - timedelta(days=1),
        effective_to_utc=T + timedelta(days=1),
        commission_per_quantity_per_side="0.5", fixed_fee_per_fill="1",
        adverse_slippage_price="0.01", funding_per_quantity_per_day="0.2",
        verification_status="SCENARIO")
    fill = estimate_fill(_contract(), quote, side="buy", quantity="1", costs=costs)
    assert fill.base_price == Decimal("100.02")
    assert fill.fill_price == Decimal("100.03")
    assert fill.commission_cash == Decimal("1.5")
    assert fill.spread_cash_from_mid == Decimal("0.10")
    assert fill.slippage_cash == Decimal("0.10")
    assert fill.reported_transaction_cost_cash == Decimal("1.70")


def test_manifest_fingerprint_is_reproducible_and_order_independent(tmp_path):
    data = _write_bars(tmp_path)
    code = tmp_path / "engine.py"
    code.write_text("# fixture\n", encoding="utf-8")
    d1, d2 = FileDigest.from_path(data, label="data/bars.csv"), FileDigest.from_path(code, label="code/engine.py")
    args = dict(run_id="prep-1", created_at_utc=T, route_ids=("ER01", "ER02"),
                specification="model2-stage4-prep-2026-11-12", policy="approval-records-2026-11-12",
                authorization="not-authorized-for-run", mode="PREP_ONLY",
                datasets=(d1,), code=(d2,), cost_model={"source": "fixture"},
                protocol={"ambiguity": "retain"}, seed=7)
    first = BacktestManifest(**args)
    second = BacktestManifest(**dict(args, route_ids=("ER01", "ER02")))
    assert first.fingerprint == second.fingerprint
    assert json.loads(first.to_json())["fingerprint"] == first.fingerprint


def test_manifest_fingerprint_includes_reference_content_and_role(tmp_path):
    data = _write_bars(tmp_path)
    code = tmp_path / "engine.py"
    code.write_text("# fixture\n", encoding="utf-8")
    reference = tmp_path / "policy.md"
    reference.write_text("version one\n", encoding="utf-8")
    args = dict(
        run_id="prep-reference", created_at_utc=T, route_ids=("ER01",),
        specification="spec", policy="policy", authorization="not-authorized",
        mode="PREP_ONLY",
        datasets=(FileDigest.from_path(data, role="bars"),),
        code=(FileDigest.from_path(code, role="code"),),
        cost_model={"source": "fixture"}, protocol={"ambiguity": "retain"},
        references=(FileDigest.from_path(reference, role="policy"),),
    )
    first = BacktestManifest(**args)
    reference.write_text("version two\n", encoding="utf-8")
    second = BacktestManifest(**dict(
        args, references=(FileDigest.from_path(reference, role="policy"),)))
    assert first.fingerprint != second.fingerprint
    assert first.as_dict()["references"][0]["role"] == "policy"


def test_authorized_readiness_requires_grant_roles_and_verified_timestamps(tmp_path):
    path = _write_bars(tmp_path)
    provisional = load_bar_csv(path, _manifest(
        timestamp_interpretation="BROKER_WALL_CLOCK_EPOCH",
        timestamp_verification_status="PROVISIONAL_UNRESOLVED",
        timestamp_authority="bounded fixture hypothesis"))
    code = tmp_path / "engine.py"
    code.write_text("# fixture\n", encoding="utf-8")
    manifest = BacktestManifest(
        "authorized-incomplete", T, ("ER01",), "spec", "policy", "not granted",
        "AUTHORIZED_OFFLINE",
        (FileDigest.from_path(path, role="bars"),),
        (FileDigest.from_path(code, role="code"),),
        {"source": "fixture"}, {"ambiguity": "retain"}, 0,
    )
    readiness = PreparedHistoricalRun(manifest, [provisional]).readiness("ER01")
    assert not readiness.dataset_ready
    assert "run_not_authorized:authorization_status_NOT_AUTHORIZED" in readiness.blockers
    assert any(reason.endswith("timestamp_interpretation_provisional")
               for reason in readiness.blockers)
    assert "manifest_missing_dataset_role:ticks" in readiness.blockers
    assert "manifest_missing_reference_role:contract" in readiness.blockers
    assert "manifest_missing_reference_role:cost" in readiness.blockers
    assert "manifest_missing_reference_role:policy" in readiness.blockers
    assert "manifest_missing_reference_role:specification" in readiness.blockers
    assert "manifest_missing_reference_role:timestamp_authority" in readiness.blockers


def test_prepared_run_validates_inputs_and_refuses_every_unresolved_route(tmp_path):
    path = _write_bars(tmp_path)
    dataset = load_bar_csv(path, _manifest())
    data_digest = FileDigest.from_path(path, label="data/bars.csv")
    code = tmp_path / "code.py"
    code.write_text("# pinned code\n", encoding="utf-8")
    manifest = BacktestManifest(
        "prep-routes", T, ("ER01", "ER02", "ER03"), "consolidated-blocker-report",
        "approved-operator-policy-record", "no-historical-run-authority", "PREP_ONLY",
        (data_digest,), (FileDigest.from_path(code, label="code/code.py"),),
        {"source": "unverified"}, {"performance": "not-computed"}, 0,
    )
    prepared = PreparedHistoricalRun(manifest, [dataset])
    for route in ("ER01", "ER02", "ER03"):
        readiness = prepared.readiness(route)
        assert readiness.dataset_ready and not readiness.executable
        assert f"route_contract_non_executable:{route}" in readiness.blockers
        assert "run_not_authorized:manifest_mode_PREP_ONLY" in readiness.blockers
        with pytest.raises(HistoricalRunBlocked):
            prepared.assert_can_execute(route)
    report = Stage4Report(manifest, (dataset,), tuple(prepared.readiness(r) for r in manifest.route_ids))
    assert report.status == "BLOCKED_PREPARATION"
    assert not report.executable_routes
    assert report.as_dict()["performance_computed"] is False


def test_explicit_event_replay_logs_accounting_without_strategy_execution():
    contract = _contract()
    events = [
        LedgerEvent.create("budget", T, "budget", source="fixture", narrative_id="n", total="25"),
        LedgerEvent.create("submit", T + timedelta(seconds=1), "submit", source="fixture",
                           narrative_id="n", order_id="o", quantity="1", entry_reference="100",
                           stop_price="98", target_price="105", allocation="25", cost_allowance="2"),
    ]
    ledger, log = PreparedHistoricalRun.replay_explicit_events(
        "ER01", contract, starting_cash="1000", events=events)
    assert ledger.narratives["n"].budget.allocated == 25
    assert len(log.rows) == 2
    assert [row.sequence for row in log.rows] == [1, 2]
    assert [json.loads(line)["event_id"] for line in log.to_jsonl().splitlines()] == ["budget", "submit"]


def test_route_metrics_keep_empty_denominators_null_and_report_costs():
    assert compute_route_metrics("ER03", [], FunnelCounts(candidates=3, blocked_missing_rule=3)).expectancy_r is None
    rows = [
        TradeOutcome("ER03", "n1", "o1", "buy", T, T + timedelta(minutes=5),
                     "1", "30", "2", "10", "WIN"),
        TradeOutcome("ER03", "n2", "o2", "buy", T + timedelta(hours=1),
                     T + timedelta(hours=1, minutes=5), "1", "-10", "1", "10", "LOSS"),
        TradeOutcome("ER03", "n3", "o3", "buy", T + timedelta(hours=2), None,
                     "1", "0", "0.5", "10", "OPEN"),
    ]
    metrics = compute_route_metrics("ER03", rows, FunnelCounts(candidates=4, activated=3))
    assert metrics.n_closed == 2 and metrics.n_open == 1
    assert metrics.gross_cash == 20 and metrics.costs_cash == 3 and metrics.net_cash == 17
    assert metrics.expectancy_cash == Decimal("8.5")
    assert metrics.expectancy_r == Decimal("0.85")
    assert metrics.max_realized_drawdown_cash == 11
    json.dumps(metrics.as_dict(), allow_nan=False)
