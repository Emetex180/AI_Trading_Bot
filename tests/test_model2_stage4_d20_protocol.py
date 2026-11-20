"""Batch 8 D20 evaluation protocol and data-package tests.

Tests cover protocol freeze validation, data-package coverage,
deterministic baseline warm-up, fingerprint immutability and
fail-closed behaviour (no run authority without every required field).
"""
from dataclasses import replace, fields
from datetime import datetime, timedelta
from decimal import Decimal
import json
import pytest

from pathlib import Path
from tempfile import NamedTemporaryFile

from backtesting.model2_stage4.contract_schedule import LinearContract
from backtesting.model2_stage4.data_package import (
    DataPackage, DataPackageArtifact, DataPackageInterval,
    baseline_warm_up_start, preparation_report,
)
from backtesting.model2_stage4.d20_protocol import (
    D20Population, D20TrialRecord, D20Splits, D20SampleRationale,
    D20StateHistory, D20Timestamp, D20GapPolicy, D20FillScenarios,
    D20CostPolicy, D20AmbiguityPolicy, D20NewsPolicy, D20AnnotationPolicy,
    D20MetricsPolicy, D20OutlierPolicy, D20Authority, D20Protocol,
)
from backtesting.model2_stage4.manifest import FileDigest
from trading.model2_stage3 import APPROVED_ER01_POLICY

T = datetime(2026, 9, 2, 12)


def _full_protocol(**changes) -> D20Protocol:
    values = dict(
        protocol_version="model2-er01-d20-v1",
        policy_id="ER01-restricted-long-XAUUSD-2026-11-15",
        policy_fingerprint=APPROVED_ER01_POLICY.fingerprint,
        seed=42,
        population=D20Population(
            route_id="ER01", direction="buy", asset="XAUUSD",
            contract="XAUUSD-MetaQuotes-Demo", feed="MetaTrader5",
            evaluation_from_utc=T,
            evaluation_to_utc=T + timedelta(days=4),
            exclusion_rules="no shorts, no variations",
            data_quality_policy="retain gaps",
        ),
        splits=D20Splits(
            development_from_utc=T - timedelta(days=45),
            development_to_utc=T - timedelta(days=30),
            validation_from_utc=T - timedelta(days=30),
            validation_to_utc=T - timedelta(days=15),
            untouched_test_from_utc=T,
            untouched_test_to_utc=T + timedelta(days=4),
            frozen_at_utc=T + timedelta(days=90),
            trials=(D20TrialRecord(trial_id="trial-1", at_utc=T - timedelta(days=45),
                                   purpose="warm-up",
                                   artifact_fingerprint="abc" * 20),),
            declared_trial_count=1,
        ),
        sample=D20SampleRationale(mode="MINIMUM_CANDIDATES",
                                  minimum_candidates=100,
                                  rationale="representative coverage"),
        state_history=D20StateHistory(
            warm_up_from_utc=T - timedelta(days=92),
            tail_to_utc=T + timedelta(days=4),
            convergence_rule="empty_state_at_warm_up",
            open_state_policy="no_open_positions_at_warm_up",
        ),
        timestamp=D20Timestamp(
            hypothesis="MT5_DOCUMENTED_UTC_RAW_EPOCH",
            authority="synthetic timestamp-authority fixture, not real verification",
            notes="synthetic contract test only; no historical admission",
        ),
        gaps=D20GapPolicy(
            closure_evidence="exchange_holiday_calendar_v2026-09",
            observed_no_quote_policy="retain_unexplained",
            missing_data_policy="block_run",
        ),
        fills=D20FillScenarios(
            scenarios=("limit_touch_full", "gap_through_limit_protected"),
            execution_model="explicit_limit_fill",
        ),
        costs=D20CostPolicy(
            spread_source="OBSERVED_TICK_SPREAD",
            commission_label="commission_schedule_v3",
            slippage_label="slippage_scenario_v1",
            funding_label="swap_2026-09",
            valuation_method="margin_style_cash_per_price_unit",
            double_count_policy="no_spread_double_count",
            zero_cost_used=False,
        ),
        ambiguity=D20AmbiguityPolicy(
            mode="RETAIN_FEASIBLE_PATHS",
            propagation="bidirectional_path_splitting",
        ),
        news=D20NewsPolicy(
            provider="fxstreet_calendar",
            provider_version="2026-09",
            relevance_set="USD_XAUUSD_high_impact",
            stale_threshold_hours=Decimal("24"),
            revision_policy="use_first_published_after_candle_close",
        ),
        annotations=D20AnnotationPolicy(
            outcome_blind=True,
            creator="operator_annotation_protocol_v1",
            annotation_version="v1",
            known_at_required=True,
        ),
        metrics=D20MetricsPolicy(
            setup_r_basis="ORIGINAL_NARRATIVE_BUDGET",
            win_definition="net_cash > 0",
            loss_definition="net_cash < 0",
            be_tolerance_cash=Decimal("0"),
            profit_factor=True,
            realized_drawdown=True,
            marked_drawdown=True,
            separate_state_reporting=True,
        ),
        outliers=D20OutlierPolicy(
            extreme_spread="REPORT_ONLY_NEVER_DELETE",
            reopen_quotes="REPORT_ONLY_NEVER_DELETE",
        ),
        authority=D20Authority(run_id=None, d21c_reference=None, granted=False),
    )
    values.update(changes)
    return D20Protocol(**values)


def _file_digest(path: Path, role: str) -> FileDigest:
    return FileDigest.from_path(path, role=role)


def test_full_protocol_is_frozen():
    proto = _full_protocol()
    assert proto.frozen
    assert proto.blockers == ()


def test_unfrozen_splits_block():
    frozen_splits = D20Splits(
        development_from_utc=T - timedelta(days=45),
        development_to_utc=T - timedelta(days=30),
        validation_from_utc=T - timedelta(days=30),
        validation_to_utc=T - timedelta(days=15),
        untouched_test_from_utc=T,
        untouched_test_to_utc=T + timedelta(days=4),
        frozen_at_utc=None,
        trials=(),
        declared_trial_count=0,
    )
    proto = _full_protocol(splits=frozen_splits)
    assert not proto.frozen
    assert "splits_not_frozen" in proto.blockers


def test_overlapping_splits_rejected_at_construction():
    with pytest.raises(ValueError, match="ordered and non-overlapping"):
        D20Splits(
            development_from_utc=T - timedelta(days=45),
            development_to_utc=T - timedelta(days=10),
            validation_from_utc=T - timedelta(days=30),
            validation_to_utc=T - timedelta(days=15),
            untouched_test_from_utc=T,
            untouched_test_to_utc=T + timedelta(days=4),
            frozen_at_utc=T - timedelta(days=50),
        )


def test_missing_fields_block():
    bad_population = D20Population(
        route_id="ER02", direction="buy", asset="XAUUSD",
        contract="XAUUSD-MetaQuotes-Demo", feed="MetaTrader5",
        evaluation_from_utc=T,
        evaluation_to_utc=T + timedelta(days=4),
        exclusion_rules="no shorts",
        data_quality_policy="retain gaps",
    )
    proto = _full_protocol(population=bad_population)
    assert not proto.frozen
    assert "population_route_must_be_ER01" in proto.blockers


def test_warm_up_after_development_blocks():
    bad_history = D20StateHistory(
        warm_up_from_utc=T - timedelta(days=20),
        tail_to_utc=T + timedelta(days=4),
        convergence_rule="empty_state_at_warm_up",
        open_state_policy="no_open_positions_at_warm_up",
    )
    proto = _full_protocol(state_history=bad_history)
    assert not proto.frozen
    assert "warm_up_starts_after_development" in proto.blockers


def test_annotations_must_be_outcome_blind():
    bad_annotations = D20AnnotationPolicy(
        outcome_blind=False,
        creator="operator",
        annotation_version="v1",
        known_at_required=True,
    )
    proto = _full_protocol(annotations=bad_annotations)
    assert not proto.frozen
    assert "annotations_not_outcome_blind" in proto.blockers


def test_outlier_policy_must_be_report_only():
    bad_outliers = D20OutlierPolicy(
        extreme_spread="delete_extremes",
        reopen_quotes="report_and_delete",
    )
    proto = _full_protocol(outliers=bad_outliers)
    assert not proto.frozen
    assert "extreme_spread_not_report_only" in proto.blockers
    assert "reopen_quotes_not_report_only" in proto.blockers


def test_fingerprint_changes_with_content():
    base = _full_protocol()
    altered = replace(base, protocol_version="model2-er01-d20-v1-different")
    assert base.fingerprint != altered.fingerprint


def test_preparation_report_requires_roles():
    pkg = DataPackage(
        package_id="dp-1",
        interval=DataPackageInterval(
            warm_up_from_utc=T - timedelta(days=92),
            evaluation_from_utc=T,
            evaluation_to_utc=T + timedelta(days=4),
            tail_to_utc=T + timedelta(days=5),
        ),
        artifacts=(),
        state_convergence="EMPTY_STATE_AT_WARM_UP",
        calendar="MetaQuotes-Demo XAUUSD feed as delivered",
        provenance="account-authorized MetaQuotes-Demo terminal",
        license="internal research use",
    )
    report = preparation_report(pkg, protocol_fingerprint="abcdef" * 11)
    assert report["mode"] == "DATA_PACKAGE_PREPARATION_ONLY"
    assert report["run_authority"] == "NOT_GRANTED"
    assert report["performance_computed"] is False
    blockers = pkg.blockers
    assert any("missing_data_role:bars" in b for b in blockers)
    assert any("missing_data_role:ticks" in b for b in blockers)
    assert any("missing_data_role:annotations" in b for b in blockers)
    assert any("missing_data_role:news" in b for b in blockers)
    assert any("missing_data_role:contract" in b for b in blockers)
    assert any("missing_data_role:cost" in b for b in blockers)
    assert any("missing_data_role:timestamp_authority" in b for b in blockers)


def test_baseline_warm_up_start_is_deterministic():
    assert baseline_warm_up_start(datetime(2026, 9, 2, 12)) == datetime(2026, 6, 1)
    assert baseline_warm_up_start(datetime(2026, 1, 5)) == datetime(2025, 10, 1)
    assert baseline_warm_up_start(datetime(2025, 1, 1)) == datetime(2024, 10, 1)


def test_data_package_coverage_blocks_missing_roles():
    bars = DataPackageArtifact(
        role="bars",
        digest=_file_digest(Path(__file__), "bars"),
        coverage_from_utc=T - timedelta(days=92),
        coverage_to_utc=T + timedelta(days=5),
    )
    quotes = DataPackageArtifact(
        role="ticks",
        digest=_file_digest(Path(__file__), "ticks"),
        coverage_from_utc=T,
        coverage_to_utc=T + timedelta(days=4),
        explains_gaps=True,
    )
    pkg = DataPackage(
        package_id="dp-2",
        interval=DataPackageInterval(
            warm_up_from_utc=T - timedelta(days=92),
            evaluation_from_utc=T,
            evaluation_to_utc=T + timedelta(days=4),
            tail_to_utc=T + timedelta(days=5),
        ),
        artifacts=(bars, quotes),
        state_convergence="EMPTY_STATE_AT_WARM_UP",
        calendar="MetaQuotes-Demo XAUUSD feed as delivered",
        provenance="account-authorized MetaQuotes-Demo terminal",
        license="internal research use",
    )
    assert not pkg.ready
    assert any("missing_data_role:annotations" in b for b in pkg.blockers)
    assert any("missing_data_role:news" in b for b in pkg.blockers)
    assert any("missing_data_role:contract" in b for b in pkg.blockers)
    assert any("missing_data_role:cost" in b for b in pkg.blockers)
    assert any("missing_data_role:timestamp_authority" in b for b in pkg.blockers)


def test_data_package_fingerprint_is_deterministic():
    bars = DataPackageArtifact(
        role="bars",
        digest=_file_digest(Path(__file__), "bars"),
        coverage_from_utc=T - timedelta(days=92),
        coverage_to_utc=T + timedelta(days=5),
    )
    quotes = DataPackageArtifact(
        role="ticks",
        digest=_file_digest(Path(__file__), "ticks"),
        coverage_from_utc=T,
        coverage_to_utc=T + timedelta(days=4),
        explains_gaps=True,
    )
    annotations = DataPackageArtifact(
        role="annotations",
        digest=_file_digest(Path(__file__), "annotations"),
        coverage_from_utc=T - timedelta(days=92),
        coverage_to_utc=T + timedelta(days=5),
    )
    pkg1 = DataPackage(
        package_id="dp-3",
        interval=DataPackageInterval(
            warm_up_from_utc=T - timedelta(days=92),
            evaluation_from_utc=T,
            evaluation_to_utc=T + timedelta(days=4),
            tail_to_utc=T + timedelta(days=5),
        ),
        artifacts=(bars, quotes, annotations),
        state_convergence="EMPTY_STATE_AT_WARM_UP",
        calendar="MetaQuotes-Demo XAUUSD feed as delivered",
        provenance="account-authorized MetaQuotes-Demo terminal",
        license="internal research use",
    )
    pkg2 = replace(pkg1, package_id="dp-3")
    assert pkg1.fingerprint == pkg2.fingerprint
    pkg3 = replace(pkg1, artifacts=(bars, quotes))
    assert pkg1.fingerprint != pkg3.fingerprint


def test_retrospective_freeze_is_distinct_from_market_time_and_grants_nothing():
    protocol = _full_protocol()
    assert protocol.splits.frozen_at_utc > protocol.population.evaluation_to_utc
    assert protocol.frozen and not protocol.authority.granted
    late = replace(protocol.splits.trials[0], at_utc=protocol.splits.frozen_at_utc + timedelta(seconds=1))
    changed = replace(protocol, splits=replace(protocol.splits, trials=(late,)))
    assert "trial_record_after_protocol_freeze" in changed.blockers
    assert not changed.frozen


def test_verified_wall_clock_label_is_available_but_provisional_still_blocks():
    protocol = _full_protocol()
    verified = replace(protocol, timestamp=replace(protocol.timestamp,
        hypothesis="BROKER_WALL_CLOCK_EPOCH_WITH_VERIFIED_OFFSET",
        authority="synthetic dated authority fixture, not real offset evidence"))
    assert verified.frozen and not verified.authority.granted
    provisional = replace(protocol, timestamp=replace(protocol.timestamp,
                                                      hypothesis="OFFSET_ADJUSTED_PROVISIONAL"))
    assert "timestamp_hypothesis_still_provisional" in provisional.blockers
    assert not provisional.frozen
    assert verified.fingerprint != protocol.fingerprint


def test_exploratory_mode_never_invents_a_minimum_count():
    protocol = _full_protocol()
    exploratory = replace(protocol, sample=D20SampleRationale(
        "EXPLORATORY_ONLY", None, "synthetic exploratory-only contract test"))
    assert exploratory.frozen and exploratory.sample.minimum_candidates is None
    with pytest.raises(ValueError):
        D20SampleRationale("EXPLORATORY_ONLY", 1, "invalid")
    with pytest.raises(ValueError):
        D20SampleRationale("MINIMUM_CANDIDATES", None, "invalid")


def test_boolean_counts_and_seed_are_not_valid_integers():
    protocol = _full_protocol()
    with pytest.raises(ValueError):
        replace(protocol, seed=True)
    with pytest.raises(ValueError):
        replace(protocol.splits, declared_trial_count=True)
    with pytest.raises(ValueError):
        D20SampleRationale("MINIMUM_CANDIDATES", True, "invalid")
