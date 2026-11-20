"""Final ER01 restricted-policy and typed annotation tests."""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json

import pytest

from trading.model2_stage3 import (
    APPROVED_ER01_POLICY, POLICY_ID, AnnotatedDailyZone, AnnotatedOpposingGap,
    AnnotatedRange, ER01AnnotatedInputs, HistoricalNewsCalendar,
    HistoricalNewsEvent,
)

T = datetime(2026, 9, 2, 12)
EXPECTED_POLICY_SHA256 = "7dcb51ad6344d871d992e8a66d2444ef0cd8b76b89cddbba4967967b62934082"


def _range(**changes):
    values = dict(
        identity="range-1", asset="XAUUSD", direction="buy",
        low="4000", high="4200", declared_eq="4100",
        known_at_utc=T - timedelta(hours=2), valid_until_utc=T + timedelta(days=1),
        source="outcome-blind-range-fixture", annotation_version="v1",
        outcome_blind=True,
    )
    values.update(changes)
    return AnnotatedRange(**values)


def _gap(**changes):
    values = dict(
        identity="gap-1", asset="XAUUSD", role="OPPOSING_LONG", timeframe="M5",
        candle_open_times_utc=(T - timedelta(minutes=30),
                               T - timedelta(minutes=25),
                               T - timedelta(minutes=20)),
        lower="4050", upper="4060", associated_d="4062",
        known_at_utc=T - timedelta(minutes=15),
        source="outcome-blind-gap-fixture", annotation_version="v1",
        outcome_blind=True,
    )
    values.update(changes)
    return AnnotatedOpposingGap(**values)


def _zone(**changes):
    values = dict(
        identity="zone-1", asset="XAUUSD", role="OPPOSING_LONG_MANAGEMENT",
        lower="4150", upper="4160", known_at_utc=T - timedelta(hours=1),
        valid_until_utc=T + timedelta(days=1), source="outcome-blind-zone-fixture",
        annotation_version="v1", outcome_blind=True,
    )
    values.update(changes)
    return AnnotatedDailyZone(**values)


def _event(**changes):
    values = dict(
        identity="fomc-1", event_type="FOMC",
        scheduled_at_utc=T + timedelta(hours=2), known_at_utc=T - timedelta(days=2),
        currencies=("USD",), relevant_assets=("XAUUSD",), provider="calendar-provider",
        provider_version="2026-09-02-v1", source="historical-calendar-fixture", revision=0,
    )
    values.update(changes)
    return HistoricalNewsEvent(**values)


def _calendar(**changes):
    values = dict(
        provider="calendar-provider", provider_version="2026-09-02-v1",
        coverage_from_utc=T - timedelta(days=1), coverage_to_utc=T + timedelta(days=1),
        known_at_utc=T - timedelta(hours=4), fresh_until_utc=T + timedelta(hours=8),
        events=(_event(),), source="calendar-snapshot-fixture",
    )
    values.update(changes)
    return HistoricalNewsCalendar(**values)


def _inputs(**changes):
    values = dict(
        policy_id=POLICY_ID, policy_fingerprint=APPROVED_ER01_POLICY.fingerprint,
        asset="XAUUSD", snapshot_at_utc=T,
        governing_range=_range(), opposing_gap=_gap(), daily_zone=_zone(),
        news_calendar=_calendar(), source="ER01-typed-input-fixture",
    )
    values.update(changes)
    return ER01AnnotatedInputs(**values)


def test_approved_policy_is_exactly_pinned_and_not_an_execution_switch():
    policy = APPROVED_ER01_POLICY
    assert policy.policy_id == POLICY_ID
    assert policy.route_id == "ER01" and policy.direction == "buy"
    assert policy.fingerprint == EXPECTED_POLICY_SHA256
    assert len(policy.authorities) == 21
    assert not hasattr(policy, "executable")
    json.dumps(policy.as_dict(), sort_keys=True, allow_nan=False)


def test_approved_policy_preserves_bundles_and_R1_R15_closures():
    policy = APPROVED_ER01_POLICY
    assert policy.required_confirmations == ("P_CISD", "G_CLEARANCE", "D_CLEARANCE")
    assert policy.allow_same_close_confirmation
    assert policy.allow_gd_outside_entry_session
    assert policy.require_purge_in_session and policy.require_entry_in_session
    assert policy.require_strict_discount and not policy.eq_equality_eligible
    assert not policy.additional_directional_fvg_required and not policy.mss_required
    assert policy.origin_priority == "EARLIEST_CHRONOLOGICALLY_PROVEN"
    assert policy.ambiguous_origin_action == "REJECT"
    assert policy.target_selector == "NEAREST_ELIGIBLE_PRIOR_DAY_BY_PRICE"
    assert policy.destination_completion == "STRICT_PENETRATION"
    assert policy.order_type == "LIMIT" and policy.entry_trigger_side == "ask"
    assert policy.entry_window_count == policy.orders_per_narrative == 1
    assert not policy.allow_replacement and not policy.allow_retry and not policy.allow_reentry
    assert policy.validation_lifetime == "INITIAL_ELIGIBLE_ENTRY_WINDOW"
    assert policy.closeback_reclaim_rule == "NONE"
    assert policy.stop_anchor == "LOWEST_CAUSAL_LIQUIDITY_TAKING_LOW_THROUGH_ACTIVATION"
    assert policy.stop_freeze == "AT_ACTIVATION" and not policy.allow_stop_widening
    assert policy.partial_fraction_of_initial == Decimal("0.5")
    assert policy.second_visit_action == "FULL_EXIT_REMAINDER"
    assert policy.risk_fraction_of_equity == Decimal("0.01")
    assert not policy.risk_reuse and not policy.minimum_net_r_filter
    assert policy.news_events == ("FOMC", "NFP", "CPI", "PPI")
    assert policy.news_window_action == "WHOLE_INITIAL_ENTRY_WINDOW_INELIGIBLE"
    assert not policy.extra_macro_filter


def test_policy_cannot_be_silently_modified():
    with pytest.raises(ValueError, match="required_confirmations"):
        replace(APPROVED_ER01_POLICY,
                required_confirmations=("P_CISD", "G_CLEARANCE"))
    with pytest.raises(ValueError, match="allow_retry"):
        replace(APPROVED_ER01_POLICY, allow_retry=True)
    with pytest.raises(ValueError, match="partial_fraction_of_initial"):
        replace(APPROVED_ER01_POLICY, partial_fraction_of_initial="0.6")


def test_policy_authorities_are_unique_explicit_and_scoped():
    rules = APPROVED_ER01_POLICY.authorities
    assert len({item.rule_id for item in rules}) == len(rules)
    assert {item.authority for item in rules} == {
        "SOURCE-CONFIRMED", "OPERATOR-POLICY", "DETERMINISTIC-IMPLEMENTATION"}
    assert all(item.references for item in rules)
    assert any(item.rule_id == "C1.news" for item in rules)
    assert all("ER02" not in item.statement and "ER03" not in item.statement for item in rules)


def test_range_requires_exact_midpoint_buy_direction_and_outcome_blindness():
    annotated = _range()
    assert annotated.declared_eq == Decimal("4100")
    assert annotated.in_discount("4099.99")
    assert not annotated.in_discount("4100")
    assert annotated.available("XAUUSD", T)
    with pytest.raises(ValueError, match="bounds/EQ"):
        _range(declared_eq="4100.01")
    with pytest.raises(ValueError, match="direction"):
        _range(direction="sell")
    with pytest.raises(ValueError, match="outcome-blind"):
        _range(outcome_blind=False)


def test_opposing_gap_requires_exact_M5_tuple_causal_close_and_annotation():
    gap = _gap()
    assert gap.associated_d == Decimal("4062")
    assert gap.available("XAUUSD", T)
    with pytest.raises(ValueError, match="three-candle"):
        _gap(candle_open_times_utc=(T - timedelta(minutes=10), T - timedelta(minutes=5)))
    with pytest.raises(ValueError, match="final M5 candle"):
        _gap(known_at_utc=T - timedelta(minutes=16))
    with pytest.raises(ValueError, match="opposing-long M5"):
        _gap(timeframe="M15")
    with pytest.raises(ValueError, match="outcome-blind"):
        _gap(outcome_blind=False)


def test_daily_zone_is_typed_frozen_context_not_an_automatic_detector():
    zone = _zone()
    assert zone.near_boundary == Decimal("4150")
    assert zone.available("XAUUSD", T)
    with pytest.raises(ValueError, match="management zone"):
        _zone(role="DIRECTIONAL_ENTRY")
    with pytest.raises(ValueError, match="bounds"):
        _zone(lower="4160", upper="4150")
    with pytest.raises(ValueError, match="outcome-blind"):
        _zone(outcome_blind=False)


def test_news_calendar_proves_coverage_freshness_and_known_restricted_events():
    calendar = _calendar()
    start, end = T + timedelta(hours=1), T + timedelta(hours=3)
    events = calendar.known_restricted_events(
        as_of_utc=T, window_start_utc=start, window_end_utc=end)
    assert [item.event_type for item in events] == ["FOMC"]
    with pytest.raises(ValueError, match="stale"):
        calendar.assert_usable(
            as_of_utc=T + timedelta(hours=9), window_start_utc=start, window_end_utc=end)
    with pytest.raises(ValueError, match="does not cover"):
        calendar.assert_usable(
            as_of_utc=T, window_start_utc=T - timedelta(days=2), window_end_utc=end)


def test_empty_but_fresh_news_calendar_is_distinct_from_missing_calendar():
    calendar = _calendar(events=())
    assert calendar.known_restricted_events(
        as_of_utc=T, window_start_utc=T, window_end_utc=T + timedelta(hours=1)) == ()
    with pytest.raises(ValueError, match="future-known"):
        _inputs(news_calendar=_calendar(known_at_utc=T + timedelta(minutes=1)))


def test_news_events_are_restricted_versioned_and_relevant():
    with pytest.raises(ValueError, match="approved ER01 news set"):
        _event(event_type="ECB")
    with pytest.raises(ValueError, match="USD and XAUUSD"):
        _event(currencies=("EUR",))
    with pytest.raises(ValueError, match="provider/version mismatch"):
        _calendar(events=(_event(provider_version="other"),))
    with pytest.raises(ValueError, match="Duplicate"):
        _calendar(events=(_event(), _event()))


def test_annotated_input_bundle_requires_same_asset_policy_and_causal_availability():
    bundle = _inputs()
    assert bundle.policy_id == POLICY_ID and bundle.asset == "XAUUSD"
    assert len(bundle.fingerprint) == 64
    assert bundle.fingerprint == _inputs().fingerprint
    json.dumps(bundle.as_dict(), sort_keys=True, allow_nan=False)
    with pytest.raises(ValueError, match="another policy"):
        _inputs(policy_id="ER02")
    with pytest.raises(ValueError, match="different policy fingerprint"):
        _inputs(policy_fingerprint="0" * 64)
    with pytest.raises(ValueError, match="another asset"):
        _inputs(daily_zone=_zone(asset="OTHER"))
    with pytest.raises(ValueError, match="future or unavailable"):
        _inputs(opposing_gap=_gap(known_at_utc=T + timedelta(minutes=5),
                                  candle_open_times_utc=(T - timedelta(minutes=10),
                                                         T - timedelta(minutes=5), T)))
    with pytest.raises(ValueError, match="unavailable or stale"):
        _inputs(governing_range=_range(valid_until_utc=T))
