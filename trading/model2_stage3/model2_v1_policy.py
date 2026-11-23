"""Frozen Model 2 v1.0 policy adapter for held offline assessments.

This module binds the approved S1-S10 strategy decisions to supplied, causal
annotations.  It never selects market evidence, emits a production signal,
connects to a broker, or releases a route.  Missing provider/contract/execution
facts remain explicit blockers.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Any

from .contracts import (
    PolicyBinding, PolicyPorts, PolicyVerdict, Quote, identity, number,
    route_boundaries, utc,
)
from .er01_policy import HistoricalNewsCalendar

MODEL2_V1_POLICY_ID = "MODEL2-frozen-v1.0-2026-11-22"
MODEL2_V1_VERSION = "1.0"
MODEL2_V1_SPEC_SHA256 = "95f090194f60f41c2a1f856befad2c012d906506ec85aa8beeda3f09a2d699d4"
_APPROVED_AT = datetime(2026, 11, 22)
_ROUTES = ("ER01", "ER02", "ER03")
_DIRECTIONS = ("buy", "sell")
_NEWS_EVENTS = ("FOMC", "NFP", "CPI", "PPI")
_SESSIONS = ("m2_asian", "m2_london", "m2_ny_am", "m2_lunch", "m2_ny_pm")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _source(value: str, name: str = "source") -> str:
    try:
        return identity(value)
    except ValueError as exc:
        raise ValueError(f"{name} is required") from exc


def _ordered_times(values, *, minimum=1) -> tuple[datetime, ...]:
    result = tuple(values)
    if len(result) < minimum:
        raise ValueError("Timestamp tuple is incomplete")
    for value in result:
        utc(value)
    if any(left >= right for left, right in zip(result, result[1:])):
        raise ValueError("Timestamps must strictly increase")
    return result


@dataclass(frozen=True)
class FrozenModel2V1Policy:
    policy_id: str = MODEL2_V1_POLICY_ID
    version: str = MODEL2_V1_VERSION
    specification_sha256: str = MODEL2_V1_SPEC_SHA256
    routes: tuple[str, ...] = _ROUTES
    directions: tuple[str, ...] = _DIRECTIONS
    order_type: str = "LIMIT"
    buy_trigger_side: str = "ask"
    sell_trigger_side: str = "bid"
    entry_windows_per_narrative: int = 1
    orders_per_narrative: int = 1
    risk_fraction_of_equity: Decimal = Decimal("0.01")
    news_events: tuple[str, ...] = _NEWS_EVENTS
    post_entry_management_in_scope: bool = False
    approved_at_utc: datetime = _APPROVED_AT

    def __post_init__(self):
        identity(self.policy_id); identity(self.version); identity(self.specification_sha256)
        utc(self.approved_at_utc)
        object.__setattr__(self, "routes", tuple(self.routes))
        object.__setattr__(self, "directions", tuple(self.directions))
        object.__setattr__(self, "news_events", tuple(self.news_events))
        object.__setattr__(self, "risk_fraction_of_equity",
                           number(self.risk_fraction_of_equity, positive=True))
        expected = (
            MODEL2_V1_POLICY_ID, MODEL2_V1_VERSION, MODEL2_V1_SPEC_SHA256,
            _ROUTES, _DIRECTIONS,
            "LIMIT", "ask", "bid", 1, 1, Decimal("0.01"), _NEWS_EVENTS,
            False, _APPROVED_AT,
        )
        actual = (
            self.policy_id, self.version, self.specification_sha256,
            self.routes, self.directions,
            self.order_type, self.buy_trigger_side, self.sell_trigger_side,
            self.entry_windows_per_narrative, self.orders_per_narrative,
            self.risk_fraction_of_equity, self.news_events,
            self.post_entry_management_in_scope, self.approved_at_utc,
        )
        if actual != expected:
            raise ValueError("Frozen Model 2 v1.0 policy differs from approval")

    def as_dict(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id, "version": self.version,
            "specification_sha256": self.specification_sha256,
            "routes": list(self.routes), "directions": list(self.directions),
            "order_type": self.order_type,
            "buy_trigger_side": self.buy_trigger_side,
            "sell_trigger_side": self.sell_trigger_side,
            "entry_windows_per_narrative": self.entry_windows_per_narrative,
            "orders_per_narrative": self.orders_per_narrative,
            "risk_fraction_of_equity": str(self.risk_fraction_of_equity),
            "news_events": list(self.news_events),
            "post_entry_management_in_scope": self.post_entry_management_in_scope,
            "approved_at_utc": self.approved_at_utc.isoformat(),
            "confirmation_matrix": {
                "ER01": ["P_CISD", "G_CLEARANCE", "D_CLEARANCE"],
                "ER02": ["P_CISD", "SELECTED_DIRECTIONAL_FVG",
                         "D_CLEARANCE", "FORMAL_MSS"],
                "ER03": ["P_CISD", "FAR_G_CLEARANCE", "D_CLEARANCE"],
            },
            "authority": {
                "P_CISD_selected_ER02_gap_ER03_far_G": "SOURCE-CONFIRMED",
                "S1-S10_restricted_profile": "OPERATOR-POLICY",
            },
        }

    @property
    def fingerprint(self) -> str:
        return sha256(_canonical(self.as_dict())).hexdigest()


APPROVED_MODEL2_V1_POLICY = FrozenModel2V1Policy()


@dataclass(frozen=True)
class OriginAnnotation:
    identity: str
    trading_date: str
    session_key: str
    direction: str
    purge_closed_at_utc: datetime
    known_at_utc: datetime
    source: str
    provenance: str
    competing_origin_ids: tuple[str, ...] = ()
    chronology_proven: bool = True
    outcome_blind: bool = True

    def __post_init__(self):
        identity(self.identity); date.fromisoformat(self.trading_date)
        if self.session_key not in _SESSIONS:
            raise ValueError("Origin session is not an approved Model 2 session")
        if self.direction not in _DIRECTIONS:
            raise ValueError("Origin direction must be buy or sell")
        utc(self.purge_closed_at_utc); utc(self.known_at_utc)
        if self.known_at_utc < self.purge_closed_at_utc:
            raise ValueError("Origin cannot be known before the purge candle closes")
        _source(self.source); _source(self.provenance, "provenance")
        competitors = tuple(self.competing_origin_ids)
        if any(not isinstance(value, str) or not value.strip() for value in competitors) or \
                len(set(competitors)) != len(competitors) or self.identity in competitors:
            raise ValueError("Invalid competing origin identities")
        if type(self.chronology_proven) is not bool or self.outcome_blind is not True:
            raise ValueError("Origin selection must be outcome-blind with explicit chronology")
        object.__setattr__(self, "competing_origin_ids", competitors)

    def as_dict(self):
        return {"identity": self.identity, "trading_date": self.trading_date,
                "session_key": self.session_key, "direction": self.direction,
                "purge_closed_at_utc": self.purge_closed_at_utc.isoformat(),
                "known_at_utc": self.known_at_utc.isoformat(),
                "source": self.source, "provenance": self.provenance,
                "competing_origin_ids": list(self.competing_origin_ids),
                "chronology_proven": self.chronology_proven,
                "outcome_blind": self.outcome_blind}


@dataclass(frozen=True)
class GapAnnotation:
    identity: str
    role: str
    direction: str
    lower: Decimal
    upper: Decimal
    generating_candle_open_times_utc: tuple[datetime, ...]
    formed_at_utc: datetime
    known_at_utc: datetime
    valid_until_utc: datetime
    associated_d_identity: str
    associated_d_price: Decimal
    far_g_identity: str
    far_g_price: Decimal
    source: str
    provenance: str
    annotation_version: str
    outcome_blind: bool

    def __post_init__(self):
        for value in (self.identity, self.associated_d_identity, self.far_g_identity,
                      self.source, self.provenance, self.annotation_version):
            identity(value)
        if self.role != "OPPOSING_M5" or self.direction not in {"bullish", "bearish"}:
            raise ValueError("Invalid opposing-gap role or direction")
        lower, upper = number(self.lower, positive=True), number(self.upper, positive=True)
        if lower >= upper:
            raise ValueError("Gap bounds must be ordered")
        times = _ordered_times(self.generating_candle_open_times_utc, minimum=3)
        if len(times) != 3 or any(
                right - left != timedelta(minutes=5)
                for left, right in zip(times, times[1:])):
            raise ValueError("M5 gap requires one exact consecutive three-candle tuple")
        for value in (self.formed_at_utc, self.known_at_utc, self.valid_until_utc):
            utc(value)
        if self.formed_at_utc != times[-1] or \
                self.known_at_utc < self.formed_at_utc + timedelta(minutes=5) or \
                self.known_at_utc >= self.valid_until_utc:
            raise ValueError("Invalid opposing-gap causal interval")
        if self.outcome_blind is not True:
            raise ValueError("Opposing-gap annotation must be outcome-blind")
        object.__setattr__(self, "lower", lower); object.__setattr__(self, "upper", upper)
        d_price = number(self.associated_d_price, positive=True)
        far_g = number(self.far_g_price, positive=True)
        if far_g not in (lower, upper):
            raise ValueError("Selected far G must be one supplied gap boundary")
        object.__setattr__(self, "associated_d_price", d_price)
        object.__setattr__(self, "far_g_price", far_g)
        object.__setattr__(self, "generating_candle_open_times_utc", times)

    def as_dict(self):
        return {
            "identity": self.identity, "role": self.role,
            "direction": self.direction, "lower": str(self.lower),
            "upper": str(self.upper),
            "generating_candle_open_times_utc": [v.isoformat() for v in self.generating_candle_open_times_utc],
            "formed_at_utc": self.formed_at_utc.isoformat(),
            "known_at_utc": self.known_at_utc.isoformat(),
            "valid_until_utc": self.valid_until_utc.isoformat(),
            "associated_d_identity": self.associated_d_identity,
            "associated_d_price": str(self.associated_d_price),
            "far_g_identity": self.far_g_identity,
            "far_g_price": str(self.far_g_price),
            "source": self.source, "provenance": self.provenance,
            "annotation_version": self.annotation_version,
            "outcome_blind": self.outcome_blind,
        }


@dataclass(frozen=True)
class DAnnotation:
    identity: str
    direction: str
    price: Decimal
    clearance_close: Decimal
    cleared_at_utc: datetime
    known_at_utc: datetime
    criterion: str
    timeframe: str
    source: str
    provenance: str

    def __post_init__(self):
        for value in (self.identity, self.criterion, self.timeframe,
                      self.source, self.provenance):
            identity(value)
        if self.direction not in _DIRECTIONS:
            raise ValueError("D direction must be buy or sell")
        price = number(self.price, positive=True)
        close = number(self.clearance_close, positive=True)
        strict = close > price if self.direction == "buy" else close < price
        if not strict:
            raise ValueError("D clearance requires a strict direction-symmetric completed close")
        object.__setattr__(self, "price", price)
        object.__setattr__(self, "clearance_close", close)
        utc(self.cleared_at_utc); utc(self.known_at_utc)
        if self.timeframe != "M5" or self.known_at_utc < self.cleared_at_utc:
            raise ValueError("Invalid D annotation")

    def as_dict(self):
        return {"identity": self.identity, "direction": self.direction,
                "price": str(self.price), "clearance_close": str(self.clearance_close),
                "cleared_at_utc": self.cleared_at_utc.isoformat(),
                "known_at_utc": self.known_at_utc.isoformat(),
                "criterion": self.criterion, "timeframe": self.timeframe,
                "source": self.source, "provenance": self.provenance}


@dataclass(frozen=True)
class MSSAnnotation:
    identity: str
    criterion: str
    timeframe: str
    occurred_at_utc: datetime
    known_at_utc: datetime
    valid_until_utc: datetime
    source: str
    provenance: str

    def __post_init__(self):
        for value in (self.identity, self.criterion, self.timeframe,
                      self.source, self.provenance):
            identity(value)
        for value in (self.occurred_at_utc, self.known_at_utc, self.valid_until_utc):
            utc(value)
        if not self.occurred_at_utc <= self.known_at_utc < self.valid_until_utc:
            raise ValueError("Invalid MSS causal interval")

    def as_dict(self):
        return {"identity": self.identity, "criterion": self.criterion,
                "timeframe": self.timeframe,
                "occurred_at_utc": self.occurred_at_utc.isoformat(),
                "known_at_utc": self.known_at_utc.isoformat(),
                "valid_until_utc": self.valid_until_utc.isoformat(),
                "source": self.source, "provenance": self.provenance}


@dataclass(frozen=True)
class EntryWindowAnnotation:
    identity: str
    session_key: str
    trading_date: str
    preceding_trading_dates: tuple[str, ...]
    from_utc: datetime
    to_utc: datetime
    known_at_utc: datetime
    calendar_identity: str
    calendar_version: str
    timezone_name: str
    source: str
    provenance: str

    def __post_init__(self):
        for value in (self.identity, self.calendar_identity, self.calendar_version,
                      self.timezone_name, self.source, self.provenance):
            identity(value)
        if self.timezone_name != "America/New_York":
            raise ValueError("Model 2 entry windows require America/New_York")
        if self.session_key not in _SESSIONS:
            raise ValueError("Unknown Model 2 entry session")
        trading_day = date.fromisoformat(self.trading_date)
        preceding = tuple(self.preceding_trading_dates)
        try:
            parsed = tuple(date.fromisoformat(value) for value in preceding)
        except (TypeError, ValueError) as exc:
            raise ValueError("Entry window requires three verified prior trading dates") from exc
        if len(preceding) != 3 or len(set(preceding)) != 3 or \
                any(value >= trading_day for value in parsed) or \
                tuple(sorted(parsed, reverse=True)) != parsed:
            raise ValueError("Entry window requires three ordered prior trading dates")
        object.__setattr__(self, "preceding_trading_dates", preceding)
        for value in (self.from_utc, self.to_utc, self.known_at_utc):
            utc(value)
        if self.to_utc <= self.from_utc or self.known_at_utc > self.from_utc:
            raise ValueError("Entry window must be known before it opens")

    def contains(self, value: datetime) -> bool:
        utc(value)
        return self.from_utc <= value < self.to_utc

    def as_dict(self):
        return {"identity": self.identity, "session_key": self.session_key,
                "trading_date": self.trading_date,
                "preceding_trading_dates": list(self.preceding_trading_dates),
                "from_utc": self.from_utc.isoformat(), "to_utc": self.to_utc.isoformat(),
                "known_at_utc": self.known_at_utc.isoformat(),
                "calendar_identity": self.calendar_identity,
                "calendar_version": self.calendar_version,
                "timezone_name": self.timezone_name,
                "source": self.source, "provenance": self.provenance}


@dataclass(frozen=True)
class StructuralExcursionAnnotation:
    identity: str
    kind: str
    price: Decimal
    observed_at_utc: datetime
    known_at_utc: datetime
    source: str
    provenance: str

    def __post_init__(self):
        for value in (self.identity, self.source, self.provenance):
            identity(value)
        if self.kind not in {"LOW", "HIGH"}:
            raise ValueError("Structural excursion kind must be LOW or HIGH")
        object.__setattr__(self, "price", number(self.price, positive=True))
        utc(self.observed_at_utc); utc(self.known_at_utc)
        if self.known_at_utc < self.observed_at_utc:
            raise ValueError("Structural excursion cannot be known before observation")

    def as_dict(self):
        return {"identity": self.identity, "kind": self.kind,
                "price": str(self.price),
                "observed_at_utc": self.observed_at_utc.isoformat(),
                "known_at_utc": self.known_at_utc.isoformat(),
                "source": self.source, "provenance": self.provenance}


@dataclass(frozen=True)
class DestinationAnnotation:
    identity: str
    price: Decimal
    trading_date: str
    available_at_utc: datetime
    source: str
    provenance: str
    consumed_at_utc: datetime | None = None

    def __post_init__(self):
        identity(self.identity); date.fromisoformat(self.trading_date)
        object.__setattr__(self, "price", number(self.price, positive=True))
        utc(self.available_at_utc); _source(self.source); _source(self.provenance, "provenance")
        if self.consumed_at_utc is not None:
            utc(self.consumed_at_utc)
            if self.consumed_at_utc < self.available_at_utc:
                raise ValueError("Destination consumption predates availability")

    def as_dict(self):
        return {"identity": self.identity, "price": str(self.price),
                "trading_date": self.trading_date,
                "available_at_utc": self.available_at_utc.isoformat(),
                "consumed_at_utc": (None if self.consumed_at_utc is None
                                    else self.consumed_at_utc.isoformat()),
                "source": self.source, "provenance": self.provenance}


@dataclass(frozen=True)
class RouteReadiness:
    route_id: str
    causally_complete_at_utc: datetime
    eligible_entry_event_at_utc: datetime
    source: str
    provenance: str
    annotation_version: str
    outcome_blind: bool

    def __post_init__(self):
        if self.route_id not in _ROUTES:
            raise ValueError("Unknown route readiness identity")
        utc(self.causally_complete_at_utc); utc(self.eligible_entry_event_at_utc)
        identity(self.source); identity(self.provenance); identity(self.annotation_version)
        if self.outcome_blind is not True:
            raise ValueError("Route readiness annotation must be outcome-blind")
        if self.eligible_entry_event_at_utc < self.causally_complete_at_utc:
            raise ValueError("Eligible entry event predates causal completion")

    @property
    def ready_at_utc(self) -> datetime:
        return self.eligible_entry_event_at_utc

    def as_dict(self):
        return {"route_id": self.route_id,
                "causally_complete_at_utc": self.causally_complete_at_utc.isoformat(),
                "eligible_entry_event_at_utc": self.eligible_entry_event_at_utc.isoformat(),
                "source": self.source, "provenance": self.provenance,
                "annotation_version": self.annotation_version,
                "outcome_blind": self.outcome_blind}


@dataclass(frozen=True)
class RouteOwnershipDecision:
    narrative_id: str
    selected_route: str | None
    competing_routes: tuple[str, ...]
    known_at_utc: datetime
    source: str
    provenance: str
    outcome_blind: bool
    ambiguity_reason: str | None = None

    def __post_init__(self):
        identity(self.narrative_id); utc(self.known_at_utc)
        identity(self.source); identity(self.provenance)
        if self.outcome_blind is not True:
            raise ValueError("Route ownership decision must be outcome-blind")
        routes = tuple(sorted(self.competing_routes))
        if not routes or any(value not in _ROUTES for value in routes) or len(set(routes)) != len(routes):
            raise ValueError("Invalid competing route identities")
        if self.selected_route is not None and self.selected_route not in routes:
            raise ValueError("Selected route is not a competitor")
        if self.selected_route is None:
            identity(self.ambiguity_reason or "")
        elif self.ambiguity_reason is not None:
            raise ValueError("Resolved ownership cannot carry ambiguity")
        object.__setattr__(self, "competing_routes", routes)

    def as_dict(self):
        return {"narrative_id": self.narrative_id,
                "selected_route": self.selected_route,
                "competing_routes": list(self.competing_routes),
                "known_at_utc": self.known_at_utc.isoformat(),
                "source": self.source, "provenance": self.provenance,
                "outcome_blind": self.outcome_blind,
                "ambiguity_reason": self.ambiguity_reason}


@dataclass(frozen=True)
class EntryOrderStateAnnotation:
    """Causal one-window/one-order state at the proposed activation instant."""
    narrative_id: str
    submitted_order_count: int
    selected_annotations_consumed: bool
    known_at_utc: datetime
    source: str
    provenance: str

    def __post_init__(self):
        identity(self.narrative_id); utc(self.known_at_utc)
        _source(self.source); _source(self.provenance, "provenance")
        if not isinstance(self.submitted_order_count, int) or self.submitted_order_count < 0:
            raise ValueError("Submitted order count must be a nonnegative integer")
        if type(self.selected_annotations_consumed) is not bool:
            raise ValueError("Annotation-consumption state must be explicit")

    def as_dict(self):
        return {"narrative_id": self.narrative_id,
                "submitted_order_count": self.submitted_order_count,
                "selected_annotations_consumed": self.selected_annotations_consumed,
                "known_at_utc": self.known_at_utc.isoformat(),
                "source": self.source, "provenance": self.provenance}


@dataclass(frozen=True)
class RouteOwnerResult:
    selected_route: str | None
    competing_routes: tuple[str, ...]
    ready_at_utc: datetime
    ambiguity_reason: str | None = None


@dataclass(frozen=True)
class TargetSelection:
    identities: tuple[str, ...]
    price: Decimal


@dataclass(frozen=True)
class Model2V1Annotations:
    policy_id: str
    policy_fingerprint: str
    asset: str
    snapshot_at_utc: datetime
    origin: OriginAnnotation
    opposing_gap: GapAnnotation
    entry_window: EntryWindowAnnotation
    news_calendar: HistoricalNewsCalendar
    structural_excursions: tuple[StructuralExcursionAnnotation, ...]
    destinations: tuple[DestinationAnnotation, ...]
    d_annotation: DAnnotation
    route_readiness: tuple[RouteReadiness, ...]
    ownership: RouteOwnershipDecision
    entry_order_state: EntryOrderStateAnnotation
    source: str
    annotation_version: str
    outcome_blind: bool
    mss_annotation: MSSAnnotation | None = None

    def __post_init__(self):
        if self.policy_id != MODEL2_V1_POLICY_ID or \
                self.policy_fingerprint != APPROVED_MODEL2_V1_POLICY.fingerprint:
            raise ValueError("Annotation package does not name frozen Model 2 v1.0")
        identity(self.asset); utc(self.snapshot_at_utc)
        for value in (self.source, self.annotation_version): identity(value)
        if self.outcome_blind is not True:
            raise ValueError("Model 2 v1.0 annotations must be outcome-blind")
        typed = (
            (self.origin, OriginAnnotation), (self.opposing_gap, GapAnnotation),
            (self.entry_window, EntryWindowAnnotation),
            (self.news_calendar, HistoricalNewsCalendar),
            (self.d_annotation, DAnnotation),
            (self.ownership, RouteOwnershipDecision),
            (self.entry_order_state, EntryOrderStateAnnotation),
        )
        if any(not isinstance(value, cls) for value, cls in typed):
            raise ValueError("Typed v1.0 annotations required")
        excursions = tuple(self.structural_excursions)
        destinations = tuple(self.destinations)
        readiness = tuple(self.route_readiness)
        if not excursions or any(not isinstance(v, StructuralExcursionAnnotation) for v in excursions):
            raise ValueError("Structural excursion history is required")
        if not destinations or any(not isinstance(v, DestinationAnnotation) for v in destinations):
            raise ValueError("Destination inventory is required")
        if not readiness or any(not isinstance(v, RouteReadiness) for v in readiness):
            raise ValueError("Route readiness evidence is required")
        if len({v.identity for v in excursions}) != len(excursions) or \
                len({v.identity for v in destinations}) != len(destinations) or \
                len({v.route_id for v in readiness}) != len(readiness):
            raise ValueError("Duplicate v1.0 annotation identity")
        object.__setattr__(self, "structural_excursions", excursions)
        object.__setattr__(self, "destinations", destinations)
        object.__setattr__(self, "route_readiness", readiness)
        if self.mss_annotation is not None and not isinstance(self.mss_annotation, MSSAnnotation):
            raise ValueError("Typed MSS annotation required")

    def as_dict(self):
        return {
            "policy_id": self.policy_id,
            "policy_fingerprint": self.policy_fingerprint,
            "asset": self.asset, "snapshot_at_utc": self.snapshot_at_utc.isoformat(),
            "origin": self.origin.as_dict(), "opposing_gap": self.opposing_gap.as_dict(),
            "entry_window": self.entry_window.as_dict(),
            "news_calendar": self.news_calendar.as_dict(),
            "structural_excursions": [v.as_dict() for v in self.structural_excursions],
            "destinations": [v.as_dict() for v in self.destinations],
            "d_annotation": self.d_annotation.as_dict(),
            "route_readiness": [v.as_dict() for v in self.route_readiness],
            "ownership": self.ownership.as_dict(),
            "entry_order_state": self.entry_order_state.as_dict(),
            "source": self.source,
            "annotation_version": self.annotation_version,
            "outcome_blind": self.outcome_blind,
            "mss_annotation": (None if self.mss_annotation is None
                               else self.mss_annotation.as_dict()),
        }

    @property
    def fingerprint(self) -> str:
        return sha256(_canonical(self.as_dict())).hexdigest()


@dataclass(frozen=True)
class V1PolicyAssessment:
    entry_reference: Decimal | None
    structural_anchor: Decimal | None
    target_ids: tuple[str, ...]
    target_price: Decimal | None
    narrative_id: str | None
    window_end_utc: datetime | None
    facts: tuple[tuple[str, bool], ...]
    blockers_by_port: tuple[tuple[str, tuple[str, ...]], ...]
    known_at_utc: datetime

    @property
    def blockers(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(
            blocker for _, values in self.blockers_by_port for blocker in values))

    def port_blockers(self, key: str) -> tuple[str, ...]:
        return dict(self.blockers_by_port).get(key, ())


def directional_contact(direction: str, quote: Quote, entry) -> bool:
    if direction not in _DIRECTIONS or not isinstance(quote, Quote):
        raise ValueError("Typed direction and quote required")
    entry = number(entry, positive=True)
    return quote.ask <= entry if direction == "buy" else quote.bid >= entry


def select_structural_anchor(
        direction: str, excursions: tuple[StructuralExcursionAnnotation, ...],
        *, activation_at_utc: datetime,
        starting_at_utc: datetime | None = None) -> Decimal:
    if direction not in _DIRECTIONS:
        raise ValueError("Unknown trade direction")
    utc(activation_at_utc)
    if starting_at_utc is not None:
        utc(starting_at_utc)
        if starting_at_utc > activation_at_utc:
            raise ValueError("Structural interval is inverted")
    values = tuple(excursions)
    if any(v.known_at_utc > activation_at_utc or v.observed_at_utc > activation_at_utc
           for v in values):
        raise ValueError("Structural annotation contains future evidence")
    if starting_at_utc is not None:
        values = tuple(v for v in values if v.observed_at_utc >= starting_at_utc)
    kind = "LOW" if direction == "buy" else "HIGH"
    prices = [v.price for v in values if v.kind == kind]
    if not prices:
        raise ValueError("Required structural excursion is missing")
    return min(prices) if direction == "buy" else max(prices)


def select_nearest_target(
        direction: str, entry, destinations: tuple[DestinationAnnotation, ...],
        *, at_utc: datetime,
        eligible_trading_dates: tuple[str, ...] | None = None) -> TargetSelection:
    if direction not in _DIRECTIONS:
        raise ValueError("Unknown trade direction")
    entry = number(entry, positive=True); utc(at_utc)
    dates = None if eligible_trading_dates is None else set(eligible_trading_dates)
    available = [v for v in destinations if v.available_at_utc <= at_utc and
                 (dates is None or v.trading_date in dates) and
                 (v.consumed_at_utc is None or v.consumed_at_utc > at_utc) and
                 (v.price > entry if direction == "buy" else v.price < entry)]
    if not available:
        raise ValueError("No eligible unconsumed opposing prior-day destination")
    distance = min(abs(v.price - entry) for v in available)
    selected = [v for v in available if abs(v.price - entry) == distance]
    price = selected[0].price
    return TargetSelection(tuple(sorted(v.identity for v in selected if v.price == price)), price)


def news_blocks_window(
        calendar: HistoricalNewsCalendar, window: EntryWindowAnnotation,
        *, as_of_utc: datetime) -> tuple[str, ...]:
    if not isinstance(calendar, HistoricalNewsCalendar) or \
            not isinstance(window, EntryWindowAnnotation):
        raise ValueError("Typed news calendar and entry window required")
    events = calendar.known_restricted_events(
        as_of_utc=as_of_utc, window_start_utc=window.from_utc,
        window_end_utc=window.to_utc)
    return tuple(f"{v.event_type}:{v.identity}" for v in events)


def resolve_route_owner(readiness: tuple[RouteReadiness, ...]) -> RouteOwnerResult:
    values = tuple(readiness)
    if not values:
        raise ValueError("Route readiness is missing")
    earliest = min(v.ready_at_utc for v in values)
    tied = tuple(sorted(v.route_id for v in values if v.ready_at_utc == earliest))
    if len(tied) == 1:
        return RouteOwnerResult(tied[0], tied, earliest)
    if "ER01" in tied:
        return RouteOwnerResult("ER01", tied, earliest)
    return RouteOwnerResult(None, tied, earliest, "ambiguous_route_owner")


class Model2V1PolicyAdapter:
    """Bind frozen strategy decisions to one supplied annotation snapshot."""

    def __init__(self, annotations: Model2V1Annotations, context: Any):
        if not isinstance(annotations, Model2V1Annotations):
            raise ValueError("Typed Model 2 v1.0 annotations required")
        self.annotations = annotations
        self.context = context
        self.policy = APPROVED_MODEL2_V1_POLICY

    def policy_ports(self, route_id: str) -> PolicyPorts:
        if route_id not in _ROUTES:
            raise ValueError("Unknown frozen Model 2 route")
        bindings = []
        for key, _ in route_boundaries(route_id):
            def evaluate(candidate, quote, key=key):
                result = self.assess(candidate, quote, self.context)
                blockers = result.port_blockers(key)
                return PolicyVerdict(
                    not blockers, result.known_at_utc, MODEL2_V1_POLICY_ID,
                    "approved frozen v1.0 rule" if not blockers else ",".join(blockers))
            bindings.append(PolicyBinding(key, evaluate))
        return PolicyPorts(tuple(bindings), research_id=route_id)

    def exact_entry_reference(self, candidate) -> Decimal | None:
        if candidate is None:
            return None
        if candidate.route_id == "ER01":
            return candidate.original_p
        location = candidate.location
        return None if location is None else location.exact_entry_reference

    def contacted(self, candidate, quote: Quote) -> bool:
        entry = self.exact_entry_reference(candidate)
        return entry is not None and directional_contact(candidate.direction, quote, entry)

    def assess(self, candidate, quote: Quote, context: Any) -> V1PolicyAssessment:
        if candidate is None or not isinstance(quote, Quote):
            raise ValueError("A typed candidate and quote are required")
        known_at = quote.at_utc
        groups: dict[str, list[str]] = {
            key: [] for key, _ in route_boundaries(candidate.route_id)
        }
        facts: list[tuple[str, bool]] = []

        def block(port: str, reason: str):
            groups.setdefault(port, []).append(reason)

        annotations = self.annotations
        entry = self.exact_entry_reference(candidate)
        if candidate.asset != annotations.asset:
            block("context", "annotation_asset_mismatch")
        if annotations.snapshot_at_utc > quote.at_utc:
            block("context", "future_annotation_snapshot")

        origin = annotations.origin
        if origin.identity != candidate.origin_id:
            block("ownership", "origin_identity_mismatch")
        if origin.direction != candidate.direction or \
                origin.purge_closed_at_utc != candidate.purge_closed_at_utc:
            block("ownership", "origin_direction_or_purge_close_mismatch")
        if origin.known_at_utc > quote.at_utc:
            block("ownership", "origin_future_known")
        if not origin.chronology_proven:
            block("ownership", "ambiguous_origin")
        facts.append(("earliest_origin_chronology_proven", origin.chronology_proven))

        full_context = context is self.context and all(
            getattr(context, name, None) not in (None, "")
            for name in ("identity", "direction", "provenance", "annotation_version")
        ) and getattr(context, "outcome_blind", None) is True
        if not full_context or getattr(context, "asset", None) != candidate.asset:
            block("context", "causal_context_annotation_incomplete_or_mismatched")
        elif not context.available(candidate.asset, quote.at_utc):
            block("context", "causal_context_unavailable_or_stale")
        elif context.direction != candidate.direction or \
                context.declared_eq is None or context.declared_eq != context.eq:
            block("context", "governing_range_direction_or_EQ_mismatch")
        elif entry is None:
            block("entry", "exact_annotated_entry_missing")
        else:
            correct_half = entry < context.eq if candidate.direction == "buy" else entry > context.eq
            facts.append(("exact_entry_in_buy_discount_or_sell_premium", correct_half))
            if not correct_half:
                block("context", "exact_entry_not_in_directional_range_half")

        gap = annotations.opposing_gap
        raw_gap = candidate.opposing_gap
        expected_opposing = "bearish" if candidate.direction == "buy" else "bullish"
        expected_far_g = gap.upper if candidate.direction == "buy" else gap.lower
        if raw_gap is None:
            block("references", "opposing_gap_missing")
        else:
            matches = (
                gap.direction == expected_opposing and
                raw_gap.direction == gap.direction and
                Decimal(str(raw_gap.lower)) == gap.lower and
                Decimal(str(raw_gap.upper)) == gap.upper and
                raw_gap.formed_at == gap.formed_at_utc and
                raw_gap.known_at == gap.known_at_utc and
                raw_gap.associated_open is not None and
                Decimal(str(raw_gap.associated_open)) == gap.associated_d_price
            )
            if not matches:
                block("references", "opposing_gap_annotation_mismatch")
            if gap.far_g_price != expected_far_g:
                block("references", "opposing_gap_far_G_mismatch")
            if gap.known_at_utc > candidate.purge_closed_at_utc:
                block("references", "opposing_gap_not_causal_at_purge")
            if not gap.known_at_utc <= quote.at_utc < gap.valid_until_utc:
                block("references", "opposing_gap_future_or_expired")

        location = candidate.location
        if candidate.route_id != "ER01":
            if location is None or entry is None:
                block("references", "selected_route_location_missing")
            else:
                required = (
                    location.generating_candle_open_times_utc,
                    location.formed_at_utc, location.valid_until_utc,
                    location.exact_entry_reference, location.associated_d_identity,
                    location.associated_d_price, location.provenance,
                    location.annotation_version,
                )
                if any(value is None or value == () for value in required) or \
                        location.outcome_blind is not True:
                    block("references", "selected_route_annotation_incomplete")
                elif not location.known_at_utc <= quote.at_utc < location.valid_until_utc:
                    block("references", "selected_route_location_future_or_expired")
                elif not location.lower <= entry <= location.upper:
                    block("entry", "exact_entry_outside_selected_location")
                if candidate.route_id == "ER03" and (
                        location.far_g_identity is None or location.far_g_price is None):
                    block("references", "selected_far_G_missing")

        d = annotations.d_annotation
        if d.direction != candidate.direction:
            block("confirmation", "D_direction_mismatch")
        if candidate.d_cleared_at_utc is None:
            block("confirmation", "D_clearance_missing")
        elif d.cleared_at_utc != candidate.d_cleared_at_utc or d.known_at_utc > quote.at_utc:
            block("confirmation", "D_annotation_mismatch_or_future")
        if candidate.route_id == "ER01":
            if d.identity != gap.associated_d_identity or d.price != gap.associated_d_price:
                block("references", "D_identity_or_price_mismatch")
        elif location is None or location.associated_d_identity != d.identity or \
                location.associated_d_price != d.price:
            block("references", "route_location_D_mismatch")

        confirmations = [value for value in (candidate.cisd_at_utc, candidate.d_cleared_at_utc)
                         if value is not None]
        if candidate.cisd_at_utc is None:
            block("confirmation", "P_CISD_missing")
        if candidate.route_id == "ER01":
            strict_g = (
                candidate.g_cleared_at_utc is not None and
                candidate.g_validation_close is not None and
                (candidate.g_validation_close > gap.far_g_price
                 if candidate.direction == "buy"
                 else candidate.g_validation_close < gap.far_g_price)
            )
            facts.append(("ER01_completed_close_beyond_far_G", strict_g))
            if not strict_g:
                block("confirmation", "far_G_completed_close_missing_or_not_strict")
            else:
                confirmations.append(candidate.g_cleared_at_utc)
        elif candidate.route_id == "ER02":
            mss = annotations.mss_annotation
            if mss is None:
                block("confirmation", "formal_MSS_missing")
            elif not mss.known_at_utc <= quote.at_utc < mss.valid_until_utc:
                block("confirmation", "formal_MSS_future_or_expired")
            else:
                confirmations.append(mss.known_at_utc)
        else:
            strict_g = (
                location is not None and location.far_g_price is not None and
                candidate.g_cleared_at_utc is not None and
                candidate.g_validation_close is not None and
                (candidate.g_validation_close > location.far_g_price
                 if candidate.direction == "buy"
                 else candidate.g_validation_close < location.far_g_price)
            )
            facts.append(("ER03_completed_close_beyond_selected_far_G", strict_g))
            if not strict_g:
                block("confirmation", "far_G_completed_close_missing_or_not_strict")
            else:
                confirmations.append(candidate.g_cleared_at_utc)

        if location is not None and candidate.route_id != "ER01":
            confirmations.append(location.known_at_utc)
        final_confirmation = max(confirmations) if confirmations else None
        if final_confirmation is None or quote.at_utc <= final_confirmation:
            block("entry", "entry_contact_not_strictly_after_final_confirmation")
        if entry is None or not directional_contact(candidate.direction, quote, entry):
            block("entry", "directional_LIMIT_contact_not_observed")

        window = annotations.entry_window
        if not window.contains(quote.at_utc):
            block("calendar", "entry_outside_initial_eligible_window")
        if final_confirmation is not None and final_confirmation >= window.to_utc:
            block("calendar", "final_confirmation_not_available_before_window_end")
        validity_ends = [gap.valid_until_utc]
        if full_context:
            validity_ends.append(context.valid_until_utc)
        if location is not None and location.valid_until_utc is not None:
            validity_ends.append(location.valid_until_utc)
        if candidate.route_id == "ER02" and annotations.mss_annotation is not None:
            validity_ends.append(annotations.mss_annotation.valid_until_utc)
        if any(window.to_utc > value for value in validity_ends):
            block("calendar", "entry_window_exceeds_annotation_validity")
        try:
            restricted = news_blocks_window(
                annotations.news_calendar, window, as_of_utc=quote.at_utc)
            if restricted:
                block("news", "news_event_inside_initial_entry_window:" + ",".join(restricted))
        except ValueError as exc:
            block("news", f"news_calendar_unavailable:{type(exc).__name__}")

        anchor = None
        try:
            anchor = select_structural_anchor(
                candidate.direction, annotations.structural_excursions,
                activation_at_utc=quote.at_utc,
                starting_at_utc=candidate.purge_closed_at_utc)
            if entry is None or (candidate.direction == "buy" and anchor >= entry) or \
                    (candidate.direction == "sell" and anchor <= entry):
                block("initial_stop", "structural_anchor_wrong_side_of_entry")
        except (ValueError, TypeError):
            block("initial_stop", "structural_anchor_unavailable")

        target_ids: tuple[str, ...] = ()
        target_price = None
        try:
            target = select_nearest_target(
                candidate.direction, entry, annotations.destinations,
                at_utc=quote.at_utc,
                eligible_trading_dates=window.preceding_trading_dates)
            target_ids, target_price = target.identities, target.price
            context_destinations = dict(context.destination_prices) if full_context else {}
            if any(context_destinations.get(key) != target_price for key in target_ids):
                block("target", "target_annotation_context_mismatch")
        except (ValueError, TypeError):
            block("target", "nearest_target_unavailable_or_consumed")

        if any(value.ready_at_utc > quote.at_utc for value in annotations.route_readiness):
            block("ownership", "route_readiness_future_known")
        owner = resolve_route_owner(annotations.route_readiness)
        decision = annotations.ownership
        if decision.selected_route != owner.selected_route or \
                decision.competing_routes != owner.competing_routes:
            block("ownership", "ownership_decision_mismatch")
        if owner.selected_route is None:
            block("ownership", owner.ambiguity_reason or "ambiguous_route_owner")
        elif owner.selected_route != candidate.route_id:
            block("ownership", f"route_owned_by:{owner.selected_route}")
        if decision.known_at_utc > quote.at_utc or decision.known_at_utc < owner.ready_at_utc:
            block("ownership", "ownership_decision_not_causally_available")

        order_state = annotations.entry_order_state
        if order_state.narrative_id != decision.narrative_id:
            block("lifecycle", "entry_order_state_narrative_mismatch")
        if order_state.known_at_utc > quote.at_utc:
            block("lifecycle", "entry_order_state_future_known")
        if order_state.submitted_order_count != 0 or order_state.selected_annotations_consumed:
            block("lifecycle", "narrative_order_or_annotations_already_consumed")

        facts.extend((
            ("post_entry_partials_excluded", True),
            ("post_entry_protection_excluded", True),
            ("one_initial_entry_window", True),
            ("one_order_per_narrative", True),
            ("risk_budget_one_percent_no_recycling", True),
        ))
        return V1PolicyAssessment(
            entry, anchor, target_ids, target_price, decision.narrative_id,
            window.to_utc, tuple(facts),
            tuple((key, tuple(dict.fromkeys(values))) for key, values in groups.items()),
            known_at,
        )


__all__ = [
    "MODEL2_V1_POLICY_ID", "MODEL2_V1_VERSION", "MODEL2_V1_SPEC_SHA256",
    "FrozenModel2V1Policy",
    "APPROVED_MODEL2_V1_POLICY", "OriginAnnotation", "GapAnnotation",
    "DAnnotation", "MSSAnnotation", "EntryWindowAnnotation",
    "StructuralExcursionAnnotation", "DestinationAnnotation", "RouteReadiness",
    "RouteOwnershipDecision", "EntryOrderStateAnnotation", "RouteOwnerResult",
    "TargetSelection", "Model2V1Annotations", "V1PolicyAssessment", "Model2V1PolicyAdapter",
    "directional_contact", "select_structural_anchor", "select_nearest_target",
    "news_blocks_window", "resolve_route_owner",
]
