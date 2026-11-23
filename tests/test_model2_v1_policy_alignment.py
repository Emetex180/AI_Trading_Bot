"""Frozen Model 2 v1.0 held-policy alignment; synthetic facts, never a backtest."""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from trading.model2_policy import GapEvidence, execution_blockers
from trading.model2_stage3 import (
    APPROVED_MODEL2_V1_POLICY, MODEL2_V1_POLICY_ID, MODEL2_V1_SPEC_SHA256,
    CompleteRoutePlanner, DAnnotation, DestinationAnnotation,
    EntryOrderStateAnnotation, EntryWindowAnnotation, ER01CompleteEvaluator,
    ER02CompleteEvaluator, ER03CompleteEvaluator, GapAnnotation,
    HistoricalNewsCalendar, HistoricalNewsEvent, LinearContract,
    MODEL2_V1_VERSION, MSSAnnotation, Model2RouteCandidate,
    Model2V1Annotations, Model2V1PolicyAdapter, OriginAnnotation, Quote,
    RouteContextEvidence, RouteLocationEvidence, RouteOwnershipDecision,
    RouteReadiness, StructuralExcursionAnnotation, SuppliedRoutePlanInputs,
    directional_contact, resolve_route_owner, select_nearest_target,
    select_structural_anchor,
)

T = datetime(2026, 9, 2, 14, 30)
WINDOW_START = datetime(2026, 9, 2, 14)
WINDOW_END = datetime(2026, 9, 2, 15)
PURGE_CLOSE = datetime(2026, 9, 2, 14, 5)
CISD = datetime(2026, 9, 2, 14, 10)
G_CLEAR = datetime(2026, 9, 2, 14, 20)
D_CLEAR = datetime(2026, 9, 2, 14, 22)
PRIOR_DAYS = ("2026-09-01", "2026-08-31", "2026-08-28")
EVALUATORS = {
    "ER01": ER01CompleteEvaluator,
    "ER02": ER02CompleteEvaluator,
    "ER03": ER03CompleteEvaluator,
}


def _direction_values(direction):
    if direction == "buy":
        return dict(entry=Decimal("95"), extreme=Decimal("93"),
                    opposing=(Decimal("96"), Decimal("98"), "bearish"),
                    d=Decimal("99"), d_close=Decimal("100"),
                    far_g=Decimal("98"), g_close=Decimal("100"),
                    target=Decimal("108"), farther=Decimal("110"),
                    quote=(Decimal("94.9"), Decimal("95")))
    return dict(entry=Decimal("105"), extreme=Decimal("107"),
                opposing=(Decimal("102"), Decimal("104"), "bullish"),
                d=Decimal("101"), d_close=Decimal("100"),
                far_g=Decimal("102"), g_close=Decimal("100"),
                target=Decimal("92"), farther=Decimal("90"),
                quote=(Decimal("105"), Decimal("105.1")))


def _calendar(events=(), **changes):
    values = dict(
        provider="verified-calendar", provider_version="2026-09-02-v1",
        coverage_from_utc=WINDOW_START - timedelta(days=1),
        coverage_to_utc=WINDOW_END + timedelta(days=1),
        known_at_utc=WINDOW_START - timedelta(days=1),
        fresh_until_utc=WINDOW_END + timedelta(hours=1),
        events=tuple(events), source="frozen-calendar-snapshot",
    )
    values.update(changes)
    return HistoricalNewsCalendar(**values)


def _news(kind="CPI"):
    return HistoricalNewsEvent(
        "news-1", kind, WINDOW_START + timedelta(minutes=45),
        WINDOW_START - timedelta(days=1), ("USD",), ("XAUUSD",),
        "verified-calendar", "2026-09-02-v1", "calendar-revision-0",
    )


def _location(route, direction):
    if route == "ER01":
        return None
    values = _direction_values(direction)
    if direction == "buy":
        lower, upper = Decimal("94"), Decimal("96")
        location_direction = "bullish" if route == "ER02" else "bearish"
        far_g = Decimal("96")
    else:
        lower, upper = Decimal("104"), Decimal("106")
        location_direction = "bearish" if route == "ER02" else "bullish"
        far_g = Decimal("104")
    opens = (datetime(2026, 9, 2, 14, 5),
             datetime(2026, 9, 2, 14, 10),
             datetime(2026, 9, 2, 14, 15))
    return RouteLocationEvidence(
        f"{route}-{direction}-location",
        "DIRECTIONAL_FVG" if route == "ER02" else "INVERSION_FVG",
        location_direction, lower, upper, datetime(2026, 9, 2, 14, 20),
        "selected-route-record", "M5", opens, opens[-1], WINDOW_END,
        values["entry"], "D-1", values["d"],
        None if route == "ER02" else "route-far-G",
        None if route == "ER02" else far_g,
        "route-annotation-provenance", "v1", True,
    )


def _context(direction):
    values = _direction_values(direction)
    return RouteContextEvidence(
        "XAUUSD", WINDOW_START - timedelta(hours=1), WINDOW_END,
        "90", "110", (("target-near", values["target"]),
                        ("target-far", values["farther"])),
        "governing-range-snapshot", identity="range-1", direction=direction,
        declared_eq="100", provenance="range-provider-record",
        annotation_version="v1", outcome_blind=True,
    )


def _candidate(route, direction):
    values = _direction_values(direction)
    lower, upper, gap_direction = values["opposing"]
    opposing_d = (values["d"] if route == "ER01" else
                   (Decimal("98.5") if direction == "buy" else Decimal("101.5")))
    gap = GapEvidence(
        gap_direction, float(lower), float(upper),
        datetime(2026, 9, 2, 13, 45), datetime(2026, 9, 2, 13, 50),
        "opposing-gap-record", "M5", float(opposing_d),
    )
    common = dict(
        observation_id=f"obs-{route}-{direction}", asset="XAUUSD",
        direction=direction, observed_at_utc=datetime(2026, 9, 2, 14, 25),
        purge_closed_at_utc=PURGE_CLOSE, original_p=values["entry"],
        structural_extreme=values["extreme"], origin_id="origin-1",
        cisd_at_utc=CISD, opposing_gap=gap, d_cleared_at_utc=D_CLEAR,
        stage2_blockers=(),
    )
    if route == "ER01":
        return Model2RouteCandidate.er01(
            **common, g_cleared_at_utc=G_CLEAR,
            g_validation_close=values["g_close"])
    if route == "ER02":
        return Model2RouteCandidate.er02(
            **common, location=_location(route, direction))
    route_location = _location(route, direction)
    g_close = Decimal("97") if direction == "buy" else Decimal("103")
    return Model2RouteCandidate.er03(
        **common, location=route_location, g_cleared_at_utc=G_CLEAR,
        g_validation_close=g_close)


def _annotations(route, direction, *, calendar=None, readiness=None,
                 ownership=None, mss_marker=True, order_state=None, **changes):
    values = _direction_values(direction)
    lower, upper, gap_direction = values["opposing"]
    opens = (datetime(2026, 9, 2, 13, 35),
             datetime(2026, 9, 2, 13, 40),
             datetime(2026, 9, 2, 13, 45))
    origin = OriginAnnotation(
        "origin-1", "2026-09-02", "m2_ny_am", direction, PURGE_CLOSE,
        PURGE_CLOSE, "origin-selection", "verified-session-provenance")
    opposing_d_identity = "D-1" if route == "ER01" else "opposing-D"
    opposing_d_price = (values["d"] if route == "ER01" else
                         (Decimal("98.5") if direction == "buy" else Decimal("101.5")))
    gap = GapAnnotation(
        "opposing-gap-1", "OPPOSING_M5", gap_direction, lower, upper,
        opens, opens[-1], datetime(2026, 9, 2, 13, 50), WINDOW_END,
        opposing_d_identity, opposing_d_price,
        "opposing-far-G", values["far_g"],
        "opposing-gap-record", "gap-provider-record", "v1", True)
    window = EntryWindowAnnotation(
        "window-1", "m2_ny_am", "2026-09-02", PRIOR_DAYS,
        WINDOW_START, WINDOW_END, WINDOW_START - timedelta(hours=1),
        "verified-feed-calendar", "2026-09-02-v1", "America/New_York",
        "calendar-window-record", "America/New_York conversion record")
    d = DAnnotation(
        "D-1", direction, values["d"], values["d_close"], D_CLEAR, D_CLEAR,
        "completed directional M5 body close strictly beyond D", "M5",
        "D-clearance-record", "D-provider-record")
    mss = None
    if route == "ER02" and mss_marker:
        mss = MSSAnnotation(
            "MSS-1", "source-defined formal structure shift", "M5",
            datetime(2026, 9, 2, 14, 21), datetime(2026, 9, 2, 14, 23),
            WINDOW_END, "MSS-record", "MSS-provider-record")
    if readiness is None:
        readiness = (RouteReadiness(
            route, D_CLEAR if route != "ER02" else datetime(2026, 9, 2, 14, 23),
            T, "route-readiness-record", "route-readiness-provenance", "v1", True),)
    if ownership is None:
        ownership = RouteOwnershipDecision(
            "narrative-1", route, (route,), T, "route-owner-record",
            "route-owner-provenance", True)
    if order_state is None:
        order_state = EntryOrderStateAnnotation(
            "narrative-1", 0, False, T, "entry-order-state",
            "order-journal-provenance")
    payload = dict(
        policy_id=MODEL2_V1_POLICY_ID,
        policy_fingerprint=APPROVED_MODEL2_V1_POLICY.fingerprint,
        asset="XAUUSD", snapshot_at_utc=T, origin=origin,
        opposing_gap=gap, entry_window=window,
        news_calendar=calendar or _calendar(),
        structural_excursions=(StructuralExcursionAnnotation(
            "excursion-1", "LOW" if direction == "buy" else "HIGH",
            values["extreme"], datetime(2026, 9, 2, 14, 18),
            datetime(2026, 9, 2, 14, 19), "structural-record",
            "tick-sequence-provenance"),),
        destinations=(
            DestinationAnnotation("target-near", values["target"], PRIOR_DAYS[0],
                                  WINDOW_START - timedelta(days=1),
                                  "destination-record", "inventory-provenance"),
            DestinationAnnotation("target-far", values["farther"], PRIOR_DAYS[1],
                                  WINDOW_START - timedelta(days=2),
                                  "destination-record", "inventory-provenance"),
        ),
        d_annotation=d, route_readiness=readiness, ownership=ownership,
        entry_order_state=order_state, source="v1-annotation-package",
        annotation_version="v1", outcome_blind=True, mss_annotation=mss,
    )
    payload.update(changes)
    return Model2V1Annotations(**payload)


def _case(route, direction, **annotation_changes):
    candidate = _candidate(route, direction)
    context = _context(direction)
    annotations = _annotations(route, direction, **annotation_changes)
    adapter = Model2V1PolicyAdapter(annotations, context)
    bid, ask = _direction_values(direction)["quote"]
    quote = Quote("XAUUSD", T, bid, ask, "native-bid-ask-fixture")
    result = EVALUATORS[route](v1_adapter=adapter).evaluate(candidate, quote, context)
    return candidate, context, annotations, adapter, quote, result


def _contract():
    return LinearContract("XAUUSD", "USD", "0.1", "0.1", "0.1", "100",
                          "1", "dated-contract-fixture")


@pytest.mark.parametrize("route", ["ER01", "ER02", "ER03"])
@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_all_frozen_routes_and_directions_are_policy_complete_but_held(route, direction):
    candidate, _, annotations, adapter, quote, result = _case(route, direction)
    assert result.observation_complete and result.policy_complete and result.eligible
    assert result.entry_reference == _direction_values(direction)["entry"]
    assert result.structural_extreme == _direction_values(direction)["extreme"]
    assert result.target_ids == ("target-near",)
    assert result.target_price == _direction_values(direction)["target"]
    assert result.policy_id == MODEL2_V1_POLICY_ID
    assert result.policy_fingerprint == APPROVED_MODEL2_V1_POLICY.fingerprint
    assert result.entry_window_end_utc == WINDOW_END
    assert result.narrative_id == "narrative-1"
    assert not result.executable and execution_blockers()
    assert all(not reason.startswith("unresolved:") for reason in result.policy_blockers)
    assert adapter.contacted(candidate, quote)
    assert annotations.policy_fingerprint == result.policy_fingerprint


def test_frozen_policy_is_immutable_hash_bound_and_excludes_post_entry_management():
    policy = APPROVED_MODEL2_V1_POLICY
    assert policy.version == MODEL2_V1_VERSION == "1.0"
    assert policy.specification_sha256 == MODEL2_V1_SPEC_SHA256
    assert policy.routes == ("ER01", "ER02", "ER03")
    assert policy.directions == ("buy", "sell")
    assert policy.risk_fraction_of_equity == Decimal("0.01")
    assert not policy.post_entry_management_in_scope
    with pytest.raises(ValueError, match="differs from approval"):
        replace(policy, buy_trigger_side="bid")


def test_asian_session_uses_the_existing_persisted_model2_key():
    annotations = _annotations("ER01", "buy")
    origin = annotations.origin
    assert replace(origin, session_key="m2_asian").session_key == "m2_asian"
    with pytest.raises(ValueError, match="approved Model 2 session"):
        replace(origin, session_key="m2_asia")
    with pytest.raises(ValueError, match="America/New_York"):
        replace(annotations.entry_window, timezone_name="UTC")


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_directional_limit_contact_uses_ask_for_buy_and_bid_for_sell(direction):
    entry = _direction_values(direction)["entry"]
    quote = Quote("XAUUSD", T, entry, entry, "quote")
    assert directional_contact(direction, quote, entry)
    if direction == "buy":
        assert not directional_contact(direction, replace(quote, ask=entry + 1), entry)
    else:
        assert not directional_contact(direction, replace(quote, bid=entry - 1), entry)


@pytest.mark.parametrize("route", ["ER01", "ER02", "ER03"])
def test_missing_D_blocks_every_route(route):
    candidate, context, annotations, adapter, quote, _ = _case(route, "buy")
    candidate = replace(candidate, d_cleared_at_utc=None)
    result = EVALUATORS[route](v1_adapter=adapter).evaluate(candidate, quote, context)
    assert any("D_clearance_missing" in reason for reason in result.policy_blockers)
    assert not result.eligible


@pytest.mark.parametrize("direction,price,close", [
    ("buy", "99", "99"), ("sell", "101", "101")])
def test_D_requires_a_strict_directional_completed_close(direction, price, close):
    with pytest.raises(ValueError, match="strict direction-symmetric"):
        DAnnotation("D", direction, price, close, D_CLEAR, D_CLEAR,
                    "criterion", "M5", "source", "provenance")


def test_ER02_requires_formal_MSS_but_ER01_and_ER03_do_not():
    _, _, _, _, _, er02 = _case("ER02", "buy", mss_marker=False)
    assert any("formal_MSS_missing" in reason for reason in er02.policy_blockers)
    for route in ("ER01", "ER03"):
        assert _case(route, "buy")[-1].policy_complete


@pytest.mark.parametrize("route", ["ER01", "ER03"])
def test_ER01_and_ER03_require_strict_far_G_completed_close(route):
    candidate, context, _, adapter, quote, _ = _case(route, "buy")
    far_g = (_direction_values("buy")["far_g"] if route == "ER01"
             else candidate.location.far_g_price)
    candidate = replace(candidate, g_validation_close=far_g)
    result = EVALUATORS[route](v1_adapter=adapter).evaluate(candidate, quote, context)
    assert any("far_G" in reason for reason in result.blockers)
    assert not result.eligible


def test_ER02_has_no_ER03_style_far_G_gate():
    candidate, context, _, adapter, quote, _ = _case("ER02", "sell")
    assert candidate.g_cleared_at_utc is None and candidate.g_validation_close is None
    result = ER02CompleteEvaluator(v1_adapter=adapter).evaluate(candidate, quote, context)
    assert result.eligible
    assert not any("far_G" in reason for reason in result.policy_blockers)


def test_ER03_pre_D_contact_and_same_time_contact_are_ineligible():
    candidate, context, _, adapter, _, _ = _case("ER03", "buy")
    pre_d_candidate = replace(candidate, observed_at_utc=G_CLEAR,
                              d_cleared_at_utc=None)
    pre_d_quote = Quote("XAUUSD", G_CLEAR + timedelta(seconds=1), "94.9", "95", "quote")
    pre_d = ER03CompleteEvaluator(v1_adapter=adapter).evaluate(
        pre_d_candidate, pre_d_quote, context)
    assert any("D_clearance_missing" in reason for reason in pre_d.policy_blockers)
    assert "no_causal_post_G_inversion_retracement" not in pre_d.input_blockers
    same_candidate = replace(candidate, observed_at_utc=D_CLEAR)
    same_quote = Quote("XAUUSD", D_CLEAR, "94.9", "95", "quote")
    same = ER03CompleteEvaluator(v1_adapter=adapter).evaluate(
        same_candidate, same_quote, context)
    assert "retracement_not_strictly_after_known_candidate" in same.input_blockers
    assert any("entry_contact_not_strictly_after" in reason
               for reason in same.policy_blockers)


def test_future_annotation_window_expiry_and_news_each_fail_closed():
    candidate, context, annotations, _, quote, _ = _case("ER01", "buy")
    future = replace(annotations, snapshot_at_utc=T + timedelta(seconds=1))
    result = ER01CompleteEvaluator(
        v1_adapter=Model2V1PolicyAdapter(future, context)).evaluate(
            candidate, quote, context)
    assert any("future_annotation_snapshot" in reason for reason in result.policy_blockers)

    expired_quote = replace(quote, at_utc=WINDOW_END)
    expired_candidate = replace(candidate, observed_at_utc=WINDOW_END - timedelta(seconds=1))
    expired = ER01CompleteEvaluator(
        v1_adapter=Model2V1PolicyAdapter(annotations, context)).evaluate(
            expired_candidate, expired_quote, context)
    assert any("entry_outside_initial_eligible_window" in reason
               for reason in expired.policy_blockers)

    news_annotations = replace(annotations, news_calendar=_calendar((_news(),)))
    news = ER01CompleteEvaluator(
        v1_adapter=Model2V1PolicyAdapter(news_annotations, context)).evaluate(
            candidate, quote, context)
    assert any("news_event_inside_initial_entry_window" in reason
               for reason in news.policy_blockers)

    stale_annotations = replace(
        annotations,
        news_calendar=_calendar(fresh_until_utc=T - timedelta(seconds=1)))
    stale = ER01CompleteEvaluator(
        v1_adapter=Model2V1PolicyAdapter(stale_annotations, context)).evaluate(
            candidate, quote, context)
    assert any("news_calendar_unavailable" in reason
               for reason in stale.policy_blockers)


def test_adapter_rejects_a_different_or_incomplete_governing_range_snapshot():
    candidate, context, annotations, _, quote, _ = _case("ER01", "buy")
    adapter = Model2V1PolicyAdapter(annotations, context)
    different = replace(context, identity="range-2")
    result = ER01CompleteEvaluator(v1_adapter=adapter).evaluate(
        candidate, quote, different)
    assert any("causal_context_annotation_incomplete_or_mismatched" in reason
               for reason in result.policy_blockers)
    incomplete = RouteContextEvidence(
        "XAUUSD", context.known_at_utc, context.valid_until_utc,
        context.range_low, context.range_high, context.destination_prices,
        "legacy-context-without-v1-provenance")
    result = ER01CompleteEvaluator(
        v1_adapter=Model2V1PolicyAdapter(annotations, incomplete)).evaluate(
            candidate, quote, incomplete)
    assert any("causal_context_annotation_incomplete_or_mismatched" in reason
               for reason in result.policy_blockers)


def test_annotation_geometry_is_exact_causal_and_outcome_blind():
    with pytest.raises(ValueError, match="three-candle tuple"):
        _location("ER02", "buy").__class__(
            "bad", "DIRECTIONAL_FVG", "bullish", "94", "96", CISD,
            "source", "M5", (CISD,), CISD, WINDOW_END, "95", "D-1", "99",
            None, None, "provenance", "v1", True)
    annotations = _annotations("ER01", "buy")
    with pytest.raises(ValueError, match="tuple is incomplete|three-candle tuple"):
        replace(annotations.opposing_gap,
                generating_candle_open_times_utc=(CISD, CISD + timedelta(minutes=5)))
    with pytest.raises(ValueError, match="outcome-blind"):
        replace(annotations.origin, outcome_blind=False)


def test_structural_anchor_uses_only_causal_excursions_from_purge_to_activation():
    old = StructuralExcursionAnnotation(
        "old", "LOW", "80", PURGE_CLOSE - timedelta(minutes=1),
        PURGE_CLOSE - timedelta(minutes=1), "source", "provenance")
    current = StructuralExcursionAnnotation(
        "current", "LOW", "93", PURGE_CLOSE + timedelta(minutes=1),
        PURGE_CLOSE + timedelta(minutes=1), "source", "provenance")
    assert select_structural_anchor(
        "buy", (old, current), activation_at_utc=T,
        starting_at_utc=PURGE_CLOSE) == Decimal("93")
    future = replace(current, identity="future", observed_at_utc=T + timedelta(seconds=1),
                     known_at_utc=T + timedelta(seconds=1))
    with pytest.raises(ValueError, match="future evidence"):
        select_structural_anchor("buy", (future,), activation_at_utc=T,
                                 starting_at_utc=PURGE_CLOSE)


def test_nearest_target_excludes_consumed_and_non_prior_day_then_preserves_same_price_ids():
    destinations = (
        DestinationAnnotation("consumed", "106", PRIOR_DAYS[0], WINDOW_START,
                              "source", "provenance", T - timedelta(seconds=1)),
        DestinationAnnotation("same-a", "108", PRIOR_DAYS[0], WINDOW_START,
                              "source", "provenance"),
        DestinationAnnotation("same-b", "108", PRIOR_DAYS[1], WINDOW_START,
                              "source", "provenance"),
        DestinationAnnotation("wrong-day", "107", "2026-08-27", WINDOW_START,
                              "source", "provenance"),
    )
    selected = select_nearest_target(
        "buy", "95", destinations, at_utc=T,
        eligible_trading_dates=PRIOR_DAYS)
    assert selected.price == Decimal("108")
    assert selected.identities == ("same-a", "same-b")


def test_origin_and_route_ownership_reject_ambiguity_and_apply_ER01_tie_precedence():
    ambiguous_origin = replace(
        _annotations("ER01", "buy").origin,
        competing_origin_ids=("origin-2",), chronology_proven=False)
    candidate, context, annotations, _, quote, _ = _case("ER01", "buy")
    annotations = replace(annotations, origin=ambiguous_origin)
    result = ER01CompleteEvaluator(
        v1_adapter=Model2V1PolicyAdapter(annotations, context)).evaluate(
            candidate, quote, context)
    assert any("ambiguous_origin" in reason for reason in result.policy_blockers)

    tied = tuple(RouteReadiness(
        route, D_CLEAR, T, "readiness", "provenance", "v1", True)
        for route in ("ER01", "ER02"))
    owner = resolve_route_owner(tied)
    assert owner.selected_route == "ER01"
    decision = RouteOwnershipDecision(
        "narrative-1", "ER01", ("ER01", "ER02"), T, "owner",
        "owner-provenance", True)
    order_state = EntryOrderStateAnnotation(
        "narrative-1", 0, False, T, "state", "journal")
    _, _, _, _, _, er01 = _case(
        "ER01", "buy", readiness=tied, ownership=decision,
        order_state=order_state)
    assert er01.eligible
    _, _, _, _, _, er02 = _case(
        "ER02", "buy", readiness=tied, ownership=decision,
        order_state=order_state)
    assert any("route_owned_by:ER01" in reason for reason in er02.policy_blockers)

    tied_without_er01 = tuple(RouteReadiness(
        route, D_CLEAR, T, "readiness", "provenance", "v1", True)
        for route in ("ER02", "ER03"))
    ambiguous = resolve_route_owner(tied_without_er01)
    assert ambiguous.selected_route is None
    assert ambiguous.ambiguity_reason == "ambiguous_route_owner"
    ambiguous_decision = RouteOwnershipDecision(
        "narrative-1", None, ("ER02", "ER03"), T, "owner",
        "owner-provenance", True,
        "same-time ER02/ER03 event cannot be ordered")
    _, _, _, _, _, blocked = _case(
        "ER02", "buy", readiness=tied_without_er01,
        ownership=ambiguous_decision, order_state=order_state)
    assert any("ambiguous_route_owner" in reason
               for reason in blocked.policy_blockers)


def test_one_order_lifecycle_state_blocks_reuse_after_submission_or_consumption():
    consumed = EntryOrderStateAnnotation(
        "narrative-1", 1, True, T, "state", "journal")
    _, _, _, _, _, result = _case("ER01", "sell", order_state=consumed)
    assert any("already_consumed" in reason for reason in result.policy_blockers)
    assert not result.eligible


@pytest.mark.parametrize("route", ["ER01", "ER02", "ER03"])
@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_planner_binds_exact_entry_stop_target_risk_and_direction_but_never_releases(route, direction):
    _, _, _, _, _, assessment = _case(route, direction)
    values = _direction_values(direction)
    stop = values["extreme"] - Decimal("0.2") if direction == "buy" \
        else values["extreme"] + Decimal("0.2")
    inputs = SuppliedRoutePlanInputs(
        T, values["entry"], stop, values["target"], "100", "1", "0.1",
        "LIMIT", "ask" if direction == "buy" else "bid", WINDOW_END,
        "verified-held-plan-facts", account_equity="10000",
        structural_anchor=values["extreme"], stop_allowance_ticks="2",
        target_reference="target-near", margin_per_quantity="1",
        available_margin="10000")
    result = CompleteRoutePlanner(_contract()).plan(
        assessment=assessment, inputs=inputs, narrative_id="narrative-1",
        order_id=f"order-{route}-{direction}")
    assert result.draft_complete and not result.executable
    assert result.plan.entry_reference == values["entry"]
    assert result.plan.stop_price == stop
    assert result.plan.target_price == values["target"]
    assert result.plan.direction == direction
    assert result.plan.execution.trigger_side == ("ask" if direction == "buy" else "bid")
    assert result.plan.execution.target_reference == "target-near"
    assert all(reason in result.blockers for reason in execution_blockers())


def test_planner_fails_closed_on_unverified_allowance_or_rebased_gap_entry():
    _, _, _, _, _, assessment = _case("ER02", "buy")
    base = SuppliedRoutePlanInputs(
        T, "95", "92.8", "108", "100", "1", "0.1", "LIMIT", "ask",
        WINDOW_END, "facts", account_equity="10000", structural_anchor="93",
        stop_allowance_ticks="2", target_reference="target-near",
        margin_per_quantity="1", available_margin="10000")
    planner = CompleteRoutePlanner(_contract())
    missing = planner.plan(
        assessment=assessment, inputs=replace(base, stop_allowance_ticks=None),
        narrative_id="narrative-1", order_id="order-1")
    assert not missing.draft_complete
    assert "missing_verified_plan_fact:stop_allowance_ticks" in missing.blockers
    rebased = planner.plan(
        assessment=assessment, inputs=replace(base, entry_price="95.1"),
        narrative_id="narrative-1", order_id="order-2")
    assert not rebased.draft_complete
    assert "entry_price_not_frozen_annotated_reference" in rebased.blockers
