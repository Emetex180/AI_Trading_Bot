"""Batch 4 ER01 causal evaluator and held-planner tests."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json

import pytest

from test_model2_stage3 import observed
from test_model2_stage3_ledger import contract
from trading.model2_stage3 import (
    APPROVED_ER01_POLICY, POLICY_ID, AnnotatedDailyZone, AnnotatedOpposingGap,
    AnnotatedRange, ER01AnnotatedInputs, ER01CausalEvaluator, ER01PlannerFacts,
    ER01RestrictedPlanner, HistoricalNewsCalendar, HistoricalNewsEvent,
)


def _news_calendar(candidate, events=(), **changes):
    at = candidate.observed_at
    values = dict(
        provider="fixture-calendar", provider_version="v1",
        coverage_from_utc=at - timedelta(days=1),
        coverage_to_utc=at + timedelta(days=1),
        known_at_utc=at - timedelta(hours=1),
        fresh_until_utc=at + timedelta(hours=8),
        events=tuple(events), source="outcome-blind-news-fixture",
    )
    values.update(changes)
    return HistoricalNewsCalendar(**values)


def _news_event(candidate, scheduled_at, **changes):
    values = dict(
        identity="nfp-1", event_type="NFP", scheduled_at_utc=scheduled_at,
        known_at_utc=candidate.observed_at - timedelta(days=1),
        currencies=("USD",), relevant_assets=("XAUUSD",),
        provider="fixture-calendar", provider_version="v1",
        source="outcome-blind-news-fixture", revision=0,
    )
    values.update(changes)
    return HistoricalNewsEvent(**values)


def _annotations(candidate, **changes):
    p = candidate.purge_open
    target = min(price for _, price in candidate.destination_prices if price > p)
    formed = candidate.opposing_gap.formed_at
    gap = AnnotatedOpposingGap(
        identity="gap-annotated", asset=candidate.asset, role="OPPOSING_LONG", timeframe="M5",
        candle_open_times_utc=(formed - timedelta(minutes=10),
                               formed - timedelta(minutes=5), formed),
        lower=str(candidate.opposing_gap.lower), upper=str(candidate.opposing_gap.upper),
        associated_d=str(candidate.opposing_gap.associated_open),
        known_at_utc=candidate.opposing_gap.known_at,
        source=candidate.opposing_gap.source, annotation_version="v1", outcome_blind=True)
    governing = AnnotatedRange(
        identity="range-annotated", asset=candidate.asset, direction="buy",
        low=str(p - Decimal("10")), high=str(p + Decimal("20")),
        declared_eq=str(p + Decimal("5")),
        known_at_utc=candidate.purge_closed_at,
        valid_until_utc=candidate.observed_at + timedelta(days=1),
        source="outcome-blind-range-fixture", annotation_version="v1")
    zone_low = p + (target - p) / Decimal("2")
    zone = AnnotatedDailyZone(
        identity="daily-zone-annotated", asset=candidate.asset,
        role="OPPOSING_LONG_MANAGEMENT", lower=str(zone_low),
        upper=str(min(target - Decimal("0.01"), zone_low + Decimal("1"))),
        known_at_utc=candidate.purge_closed_at,
        valid_until_utc=candidate.observed_at + timedelta(days=1),
        source="outcome-blind-zone-fixture", annotation_version="v1")
    values = dict(
        policy_id=POLICY_ID, policy_fingerprint=APPROVED_ER01_POLICY.fingerprint,
        asset=candidate.asset, snapshot_at_utc=candidate.observed_at,
        governing_range=governing, opposing_gap=gap, daily_zone=zone,
        news_calendar=_news_calendar(candidate), source="ER01-batch4-inputs")
    values.update(changes)
    return ER01AnnotatedInputs(**values)


def _eligible():
    _engine, candidate, _quote = observed()
    inputs = _annotations(candidate)
    assessment = ER01CausalEvaluator().evaluate(
        candidate, inputs, at_utc=candidate.observed_at)
    return candidate, inputs, assessment


def _planner_facts(at, **changes):
    values = dict(
        known_at_utc=at, account_equity="10000", stop_allowance_ticks="2",
        fixed_cost="1", cost_per_quantity="2", margin_per_quantity="100",
        available_margin="1000", source="explicit-batch4-planning-fixture")
    values.update(changes)
    return ER01PlannerFacts(**values)


def test_stage2_adapter_preserves_first_and_lowest_causal_lows():
    _engine, candidate, _quote = observed()
    assert candidate.observed_low <= candidate.first_purge_low < candidate.purge_open


def test_complete_policy_inputs_produce_eligible_activation_not_execution():
    candidate, inputs, result = _eligible()
    assert result.eligible
    assert not result.executable
    assert result.policy_fingerprint == APPROVED_ER01_POLICY.fingerprint
    assert result.inputs_fingerprint == inputs.fingerprint
    assert result.original_p == candidate.purge_open
    assert result.frozen_structural_low == candidate.observed_low
    assert result.target_price == min(price for _, price in candidate.destination_prices)
    assert result.target_ids
    assert result.session_window == "m2_ny_am"
    assert result.entry_window_start_utc < result.at_utc < result.entry_window_end_utc
    assert result.blockers == ()
    json.dumps(result.as_dict(), allow_nan=False)


def test_D_is_mandatory_but_same_close_confirmations_need_no_extra_wait():
    candidate, inputs, result = _eligible()
    assert candidate.cisd_at and candidate.g_cleared_at and candidate.d_cleared_at
    assert result.eligible
    blocked = ER01CausalEvaluator().evaluate(
        replace(candidate, d_cleared_at=None), inputs, at_utc=candidate.observed_at)
    assert not blocked.eligible
    assert "D_clearance_not_observed" in blocked.blockers


def test_G_D_can_be_historical_before_current_entry_session():
    candidate, inputs, _ = _eligible()
    earlier = max(candidate.purge_closed_at, candidate.observed_at - timedelta(hours=2))
    candidate = replace(candidate, cisd_at=earlier, g_cleared_at=earlier, d_cleared_at=earlier)
    result = ER01CausalEvaluator().evaluate(candidate, inputs, at_utc=candidate.observed_at)
    assert result.eligible


def test_gap_annotation_must_match_the_selected_stage2_gap_exactly():
    candidate, inputs, _ = _eligible()
    wrong_gap = replace(inputs.opposing_gap, upper=inputs.opposing_gap.upper + Decimal("0.01"))
    inputs = replace(inputs, opposing_gap=wrong_gap)
    result = ER01CausalEvaluator().evaluate(candidate, inputs, at_utc=candidate.observed_at)
    assert not result.eligible
    assert "opposing_gap_annotation_mismatch" in result.blockers


def test_original_P_at_EQ_or_stale_context_fails_closed():
    candidate, inputs, _ = _eligible()
    equal_range = replace(inputs.governing_range, declared_eq=candidate.purge_open,
                          low=candidate.purge_open - Decimal("10"),
                          high=candidate.purge_open + Decimal("10"))
    equal_inputs = replace(inputs, governing_range=equal_range)
    result = ER01CausalEvaluator().evaluate(
        candidate, equal_inputs, at_utc=candidate.observed_at)
    assert "original_P_not_strictly_in_discount" in result.blockers
    with pytest.raises(ValueError, match="unavailable or stale"):
        replace(inputs, governing_range=replace(
            inputs.governing_range, valid_until_utc=candidate.observed_at))


def test_ambiguous_origin_and_locked_narrative_are_rejected():
    candidate, inputs, _ = _eligible()
    ambiguous = replace(
        candidate,
        stage2_blockers=candidate.stage2_blockers + ("competing_purge_levels_Q20",))
    result = ER01CausalEvaluator().evaluate(
        ambiguous, inputs, at_utc=ambiguous.observed_at)
    assert "stage2_hold:competing_purge_levels_Q20" in result.blockers
    locked = ER01CausalEvaluator().evaluate(
        replace(candidate, locked=True), inputs, at_utc=candidate.observed_at)
    assert "narrative_locked" in locked.blockers


def test_known_restricted_news_anywhere_in_initial_window_blocks_activation():
    candidate, inputs, assessment = _eligible()
    scheduled = assessment.entry_window_start_utc + timedelta(minutes=30)
    event = _news_event(candidate, scheduled)
    inputs = replace(inputs, news_calendar=_news_calendar(candidate, events=(event,)))
    result = ER01CausalEvaluator().evaluate(candidate, inputs, at_utc=candidate.observed_at)
    assert not result.eligible
    assert any(reason.startswith("news_event_inside_initial_entry_window:NFP")
               for reason in result.blockers)


def test_nearest_destination_is_frozen_and_same_price_tags_are_preserved():
    candidate, inputs, _ = _eligible()
    nearest = min(candidate.destination_prices, key=lambda item: item[1])
    candidate = replace(
        candidate,
        destination_ids=candidate.destination_ids + ("same-price-tag", "farther"),
        destination_prices=candidate.destination_prices + (
            ("same-price-tag", nearest[1]), ("farther", nearest[1] + Decimal("10"))))
    result = ER01CausalEvaluator().evaluate(candidate, inputs, at_utc=candidate.observed_at)
    assert result.eligible
    assert result.target_price == nearest[1]
    assert set(result.target_ids) == {nearest[0], "same-price-tag"}


def test_candidate_snapshot_must_include_state_through_activation():
    candidate, inputs, _ = _eligible()
    later = candidate.observed_at + timedelta(seconds=1)
    result = ER01CausalEvaluator().evaluate(candidate, inputs, at_utc=later)
    assert "candidate_snapshot_not_at_activation_time" in result.blockers


def test_planner_builds_complete_held_limit_draft_with_one_percent_budget():
    candidate, _inputs, assessment = _eligible()
    planner = ER01RestrictedPlanner(contract())
    result = planner.plan(
        assessment=assessment, candidate=candidate,
        facts=_planner_facts(assessment.at_utc), narrative_id="n", order_id="o")
    assert result.draft_complete and result.blocked and not result.executable
    assert result.allocation == Decimal("100")
    assert result.plan.entry_reference == candidate.purge_open
    assert result.plan.stop_price == candidate.observed_low - Decimal("0.02")
    assert result.plan.target_price == assessment.target_price
    assert result.plan.execution.order_type == "LIMIT"
    assert result.plan.execution.trigger_side == "ask"
    assert result.plan.execution.expires_at == assessment.entry_window_end_utc
    assert result.plan.execution.target_reference in assessment.target_ids
    assert result.estimated_loss <= result.allocation
    assert result.estimated_margin <= Decimal("1000")
    assert result.as_dict()["submit_events"] == []
    assert "route_contract_non_executable:ER01" in result.blockers


def test_lower_pre_activation_excursion_updates_frozen_stop_anchor():
    candidate, inputs, _ = _eligible()
    lower = candidate.observed_low - Decimal("1")
    candidate = replace(candidate, observed_low=lower)
    assessment = ER01CausalEvaluator().evaluate(
        candidate, inputs, at_utc=candidate.observed_at)
    result = ER01RestrictedPlanner(contract()).plan(
        assessment=assessment, candidate=candidate,
        facts=_planner_facts(assessment.at_utc), narrative_id="n", order_id="o")
    assert result.plan.stop_price == lower - Decimal("0.02")
    assert result.plan.quantity <= ER01RestrictedPlanner(contract()).plan(
        assessment=_eligible()[2], candidate=_eligible()[0],
        facts=_planner_facts(_eligible()[2].at_utc), narrative_id="n2", order_id="o2").plan.quantity


def test_planner_fails_closed_on_noncontemporaneous_facts_margin_and_grid():
    candidate, _inputs, assessment = _eligible()
    planner = ER01RestrictedPlanner(contract())
    stale = planner.plan(
        assessment=assessment, candidate=candidate,
        facts=_planner_facts(assessment.at_utc - timedelta(seconds=1)),
        narrative_id="n", order_id="o")
    assert not stale.draft_complete
    assert "planner_facts_not_contemporaneous_with_activation" in stale.blockers
    margin = planner.plan(
        assessment=assessment, candidate=candidate,
        facts=_planner_facts(assessment.at_utc, available_margin="1"),
        narrative_id="n", order_id="o")
    assert not margin.draft_complete and "insufficient_margin" in margin.blockers
    off_grid = replace(assessment, frozen_structural_low=assessment.frozen_structural_low + Decimal("0.001"))
    grid = planner.plan(
        assessment=off_grid, candidate=candidate,
        facts=_planner_facts(assessment.at_utc), narrative_id="n", order_id="o")
    assert not grid.draft_complete
    assert any(reason.startswith("contract_grid_error") for reason in grid.blockers)


def test_ineligible_activation_never_produces_a_plan():
    candidate, inputs, _ = _eligible()
    assessment = ER01CausalEvaluator().evaluate(
        replace(candidate, d_cleared_at=None), inputs, at_utc=candidate.observed_at)
    result = ER01RestrictedPlanner(contract()).plan(
        assessment=assessment, candidate=replace(candidate, d_cleared_at=None),
        facts=_planner_facts(assessment.at_utc), narrative_id="n", order_id="o")
    assert not result.draft_complete
    assert any(reason == "activation:D_clearance_not_observed" for reason in result.blockers)
