"""Stage 4 historical replay tests — fail-closed observation over the September dataset.

These tests verify that the historical observation/backtest replay:
1. Loads the hash-pinned September 1–5 XAUUSD M1 dataset correctly.
2. Reproduces the known observation funnel (1 purge narrative, 1 CISD, 0 signals).
3. Keeps every route fail-closed with the exact blocker list.
4. Produces no trades, entries, stops, targets, fills, wins, losses, R or drawdown.
5. Does not modify Model 1, production settings, or NY session configuration.

All tests are isolated: no MT5, no network, no database, no production state.
"""
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from backtesting.model2_stage4.data import DataSourceManifest, load_bar_csv
from backtesting.model2_stage4.manifest import BacktestManifest, FileDigest
from backtesting.model2_stage4.replay import (
    COMMON_ROUTE_BLOCKERS, DATASET_DIR, M1_CSV, M1_SHA256, ROUTE_SPECIFIC_BLOCKERS,
    HistoricalReplay, run_historical_replay, run_timestamp_hypothesis_comparison,
)
from backtesting.model2_stage4.simulation import PreparedHistoricalRun
from trading.model2_policy import execution_blockers
from trading.model2_stage3 import route_contract


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def dataset():
    """Load the pinned September 1–5 M1 dataset through Stage 4."""
    bars_path = DATASET_DIR / M1_CSV
    if not bars_path.exists():
        pytest.skip(f"September dataset not present at {bars_path}")
    sha = FileDigest.from_path(bars_path, label="data/bars/XAUUSD_M1.csv")
    assert sha.sha256 == M1_SHA256, "Dataset hash mismatch — pin violated"
    manifest = DataSourceManifest(
        dataset_id="metaquotes-demo-xauusd-2026-09-01_2026-09-05-v1",
        asset="XAUUSD", contract="XAUUSD-MetaQuotes-Demo",
        source="MetaTrader5 Python API through tools/model2_mt5_export.py",
        provenance="Account-authorized MetaQuotes-Demo terminal, exact XAUUSD contract, terminal build 6316",
        timeframe="M1", timestamp_semantics="utc_iso", quote_basis="bid",
        calendar="MetaQuotes-Demo XAUUSD feed as delivered; no dated closure authority",
        gap_policy="report", expected_sha256=M1_SHA256,
        license="Internal research use from account-authorized MetaQuotes-Demo terminal; redistribution rights not asserted",
        timestamp_interpretation="BROKER_WALL_CLOCK_EPOCH",
        timestamp_verification_status="PROVISIONAL_UNRESOLVED",
        timestamp_authority="2026-11-13 offset evidence; conflicts with documented MT5 UTC semantics",
        observed_no_quote_intervals=(
            ("2026-09-01T20:00:00Z", "2026-09-01T22:00:00Z"),
            ("2026-09-02T20:00:00Z", "2026-09-02T22:00:00Z"),
            ("2026-09-03T20:00:00Z", "2026-09-03T22:00:00Z"),
        ),
    )
    return load_bar_csv(bars_path, manifest)


@pytest.fixture(scope="module")
def report(dataset):
    """Run the full historical replay and return the report dict."""
    return run_historical_replay(DATASET_DIR)


@pytest.fixture(scope="module")
def timestamp_comparison():
    return run_timestamp_hypothesis_comparison(DATASET_DIR)


# --------------------------------------------------------------------------- #
# Dataset validation
# --------------------------------------------------------------------------- #

class TestDatasetValidation:
    def test_dataset_hash_matches_pin(self):
        bars_path = DATASET_DIR / M1_CSV
        assert bars_path.exists(), "September dataset must be present"
        sha = FileDigest.from_path(bars_path, label="XAUUSD_M1.csv")
        assert sha.sha256 == M1_SHA256

    def test_dataset_loads_and_is_ready(self, dataset):
        assert dataset.ready
        assert dataset.quality.rows == 5160
        assert dataset.quality.duplicate_timestamps == ()
        assert dataset.quality.out_of_order_rows == ()
        assert dataset.quality.blockers == ()

    def test_dataset_time_range(self, dataset):
        assert dataset.quality.first_utc == datetime(2026, 9, 1, 0, 0, 0)
        assert dataset.quality.last_utc == datetime(2026, 9, 4, 19, 59, 0)

    def test_dataset_gaps_are_observed_no_quote_intervals_not_verified_closures(self, dataset):
        assert "observed_no_quote_intervals" in dataset.quality.warnings
        assert "verified_market_closures" not in dataset.quality.warnings
        assert dataset.quality.blockers == ()
        assert len(dataset.quality.observed_no_quote_gaps) == 3
        assert dataset.quality.market_closure_gaps == ()
        assert dataset.ready
        assert not dataset.performance_ready
        assert dataset.performance_blockers == ("timestamp_interpretation_provisional",)


# --------------------------------------------------------------------------- #
# Timestamp hypothesis comparison
# --------------------------------------------------------------------------- #

class TestTimestampHypothesisComparison:
    def test_both_hypotheses_are_reported_without_selecting_one(self, timestamp_comparison):
        assert timestamp_comparison["selected_hypothesis"] is None
        assert set(timestamp_comparison["hypotheses"]) == {
            "OFFSET_ADJUSTED_PROVISIONAL", "MT5_DOCUMENTED_UTC_RAW_EPOCH"}
        assert timestamp_comparison["mode"] == \
            "TIMESTAMP_HYPOTHESIS_COMPARISON_OBSERVATION_ONLY"

    def test_hypotheses_use_the_same_pinned_rows_but_different_instants(
            self, timestamp_comparison):
        adjusted = timestamp_comparison["hypotheses"]["OFFSET_ADJUSTED_PROVISIONAL"]
        documented = timestamp_comparison["hypotheses"]["MT5_DOCUMENTED_UTC_RAW_EPOCH"]
        assert adjusted["detector_replay"]["bars_fed"] == 5160
        assert documented["detector_replay"]["bars_fed"] == 5160
        assert adjusted["first_bar_utc"] == "2026-09-01T00:00:00Z"
        assert documented["first_bar_utc"] == "2026-09-01T03:00:00Z"
        assert not adjusted["performance_computed"]
        assert not documented["performance_computed"]

    def test_comparison_exposes_session_classification_effects(self, timestamp_comparison):
        adjusted = timestamp_comparison["hypotheses"]["OFFSET_ADJUSTED_PROVISIONAL"]
        documented = timestamp_comparison["hypotheses"]["MT5_DOCUMENTED_UTC_RAW_EPOCH"]
        assert (adjusted["rejected_setups"]["session_distribution"] !=
                documented["rejected_setups"]["session_distribution"] or
                adjusted["detector_replay"]["final_states"] !=
                documented["detector_replay"]["final_states"])


# --------------------------------------------------------------------------- #
# Replay funnel
# --------------------------------------------------------------------------- #

class TestReplayFunnel:
    def test_bars_fed(self, report):
        assert report["detector_replay"]["bars_fed"] == 5160

    def test_one_qualifying_setup(self, report):
        assert report["detector_replay"]["qualifying_setups"] == 1

    def test_one_cisd_confirmation(self, report):
        assert report["detector_replay"]["cisd_confirmations"] == 1

    def test_zero_signals_emitted(self, report):
        assert report["detector_replay"]["signals_emitted"] == 0

    def test_final_states(self, report):
        assert report["detector_replay"]["final_states"]["buy"] == "INVALIDATED"
        assert report["detector_replay"]["final_states"]["sell"] == "ENTRY_BLOCKED_UNRESOLVED"

    def test_final_holds(self, report):
        assert report["detector_replay"]["final_holds"] == [
            "competing_narrative_Q20", "competing_purge_levels_Q20",
        ]

    def test_setup_is_sell(self, report):
        assert report["setup"]["direction"] == "sell"
        assert report["setup"]["purged_level"] == "NY AM High (2026-09-02)"
        assert report["setup"]["purged_level_price"] == 4397.55

    def test_purge_session_is_asian(self, report):
        assert report["setup"]["purge_session"] == "m2_asian"

    def test_cisd_session_is_ny_am(self, report):
        assert report["setup"]["cisd_session"] == "m2_ny_am"

    def test_purge_timestamps(self, report):
        assert report["setup"]["purge_m5_open_utc"] == "2026-09-03T00:55:00Z"
        assert report["setup"]["purge_m5_available_utc"] == "2026-09-03T01:00:00Z"

    def test_cisd_timestamps(self, report):
        assert report["setup"]["cisd_m5_open_utc"] == "2026-09-04T13:00:00Z"
        assert report["setup"]["cisd_available_utc"] == "2026-09-04T13:05:00Z"


# --------------------------------------------------------------------------- #
# Rejections and holds
# --------------------------------------------------------------------------- #

class TestRejectionsAndHolds:
    def test_eight_rejected_setups(self, report):
        assert report["rejected_setups"]["count"] == 8

    def test_rejection_reason_counts(self, report):
        assert report["rejected_setups"]["reason_counts"] == {
            "R03 no unused opposing prior-day destination at framing": 7,
            "R13 first M5 purge has wrong polarity (or doji)": 1,
        }

    def test_rejection_session_distribution(self, report):
        assert report["rejected_setups"]["session_distribution"] == {
            "m2_ny_am": 4, "m2_ny_pm": 4,
        }

    def test_holds_recorded(self, report):
        assert report["holds"] == ["competing_narrative_Q20", "competing_purge_levels_Q20"]


# --------------------------------------------------------------------------- #
# Fail-closed route gates
# --------------------------------------------------------------------------- #

class TestRouteGates:
    @pytest.mark.parametrize("route", ["ER01", "ER02", "ER03"])
    def test_every_route_blocked(self, report, route):
        assert report["stage4_execution_attempt"][route] == "BLOCKED"

    @pytest.mark.parametrize("route", ["ER01", "ER02", "ER03"])
    def test_route_contract_not_executable(self, route):
        assert route_contract(route).executable is False

    @pytest.mark.parametrize("route", ["ER01", "ER02", "ER03"])
    def test_route_contract_blockers_present(self, route):
        assert len(route_contract(route).blockers) > 0

    def test_common_blockers_match_execution_blockers(self):
        assert COMMON_ROUTE_BLOCKERS[:3] == list(execution_blockers())

    def test_route_specific_blockers_present(self, report):
        for route in ("ER01", "ER02", "ER03"):
            assert route in report["route_specific_blockers"]
            assert len(report["route_specific_blockers"][route]) >= 2

    def test_route_specific_blockers_match_constants(self, report):
        assert report["route_specific_blockers"] == ROUTE_SPECIFIC_BLOCKERS


# --------------------------------------------------------------------------- #
# No trades, no performance
# --------------------------------------------------------------------------- #

class TestNoTrades:
    def test_trade_metrics_all_undefined(self, report):
        tm = report["trade_metrics"]
        assert tm["simulated_entries"] is None
        assert tm["simulated_trades"] is None
        assert tm["wins"] is None
        assert tm["losses"] is None
        assert tm["win_rate"] is None
        assert tm["net_r"] is None
        assert tm["maximum_drawdown"] is None
        assert tm["status"] == "UNDEFINED_NO_EXECUTABLE_ROUTE"

    def test_no_representative_trades(self, report):
        assert report["representative_trade_examples"] == []

    def test_setup_has_no_entry_stop_target(self, report):
        assert report["setup"]["entry"] is None
        assert report["setup"]["stop_loss"] is None
        assert report["setup"]["take_profit"] is None
        assert report["setup"]["outcome"] is None


# --------------------------------------------------------------------------- #
# PreparedHistoricalRun readiness gates
# --------------------------------------------------------------------------- #

class TestPreparedRunGates:
    def test_readiness_blocks_all_routes(self, dataset):
        manifest = BacktestManifest(
            run_id="test-readiness",
            created_at_utc=datetime(2026, 11, 14, 12, 0, 0),
            route_ids=("ER01", "ER02", "ER03"),
            specification="consolidated_specification_v0.6.md",
            policy="ER01 operator policy (partial) — D21c not granted",
            authorization="no-historical-run-authority-D21c",
            mode="PREP_ONLY",
            datasets=(FileDigest.from_path(
                DATASET_DIR / M1_CSV, label="data/bars/XAUUSD_M1.csv", role="bars"),),
            code=(FileDigest.from_path(
                "trading/model2.py", label="trading/model2.py", role="code"),),
            cost_model={"source": "unverified"},
            protocol={"ambiguity": "retain", "performance": "not_computed"},
            seed=0,
        )
        prepared = PreparedHistoricalRun(manifest, [dataset])
        for route in ("ER01", "ER02", "ER03"):
            readiness = prepared.readiness(route)
            assert not readiness.executable
            assert f"route_contract_non_executable:{route}" in readiness.blockers
            assert "unresolved_Q03" in readiness.blockers
            assert "unresolved_Q11" in readiness.blockers

    def test_assert_can_execute_raises(self, dataset):
        manifest = BacktestManifest(
            run_id="test-assert",
            created_at_utc=datetime(2026, 11, 14, 12, 0, 0),
            route_ids=("ER01",),
            specification="consolidated_specification_v0.6.md",
            policy="ER01 operator policy (partial) — D21c not granted",
            authorization="no-historical-run-authority-D21c",
            mode="PREP_ONLY",
            datasets=(FileDigest.from_path(
                DATASET_DIR / M1_CSV, label="data/bars/XAUUSD_M1.csv", role="bars"),),
            code=(FileDigest.from_path(
                "trading/model2.py", label="trading/model2.py", role="code"),),
            cost_model={"source": "unverified"},
            protocol={"ambiguity": "retain", "performance": "not_computed"},
            seed=0,
        )
        prepared = PreparedHistoricalRun(manifest, [dataset])
        with pytest.raises(Exception) as exc_info:
            prepared.assert_can_execute("ER01")
        assert "ER01" in str(exc_info.value) or "blocked" in str(exc_info.value).lower()


# --------------------------------------------------------------------------- #
# Safety boundary
# --------------------------------------------------------------------------- #

class TestSafetyBoundary:
    def test_execution_blockers_unchanged(self):
        assert execution_blockers() == (
            "unresolved_Q03", "unresolved_Q11", "trade_management_not_integrated",
        )

    def test_no_stop_price_selected(self, report):
        assert report["setup"]["stop_loss"] is None

    def test_no_target_selected(self, report):
        assert report["setup"]["take_profit"] is None

    def test_no_entry_price_selected(self, report):
        assert report["setup"]["entry"] is None

    def test_report_id_is_dated(self, report):
        assert report["report_id"] == "model2-stage4-historical-execution-2026-11-14"

    def test_mode_is_prep_only_and_fail_closed(self, report):
        assert report["mode"] == "PREP_ONLY_FAIL_CLOSED"

    def test_report_does_not_claim_unloaded_tick_readiness(self, report):
        assert report["dataset_readiness"] == {"bars": True, "ticks": False}
