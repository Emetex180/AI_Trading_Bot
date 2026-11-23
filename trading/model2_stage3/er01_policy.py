"""Historical pre-v1 ER01 restricted-profile policy and annotated inputs.

This module preserves the approved 2026-11-15 long-only ER01 profile for its
existing tests and historical records; it is not the frozen Model 2 v1.0 policy
identity.  The v1.0 BUY/SELL adapter lives in :mod:`model2_v1_policy`.
It has no settings,
broker, scanner, database or execution imports and no route-release switch.  The
policy is immutable and fingerprinted; annotations must be outcome-blind, causal,
versioned and asset-specific.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import MappingProxyType
from typing import Any, Mapping

from .contracts import identity, number, utc

POLICY_ID = "ER01-restricted-long-XAUUSD-2026-11-15"
_POLICY_APPROVED_AT = datetime(2026, 11, 15)
_NEWS_EVENTS = ("FOMC", "NFP", "CPI", "PPI")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _strict_times(values, *, minimum: int = 1) -> tuple[datetime, ...]:
    result = tuple(values)
    if len(result) < minimum:
        raise ValueError("Timestamp tuple is incomplete")
    for value in result:
        utc(value)
    if any(left >= right for left, right in zip(result, result[1:])):
        raise ValueError("Timestamps must be strictly increasing")
    return result


@dataclass(frozen=True)
class PolicyAuthority:
    rule_id: str
    authority: str
    statement: str
    references: tuple[str, ...]

    def __post_init__(self):
        for value in (self.rule_id, self.authority, self.statement):
            identity(value)
        refs = tuple(self.references)
        if not refs or any(not isinstance(item, str) or not item.strip() for item in refs):
            raise ValueError("Policy authority needs explicit references")
        object.__setattr__(self, "references", refs)
        if self.authority not in {
                "SOURCE-CONFIRMED", "OPERATOR-POLICY", "DETERMINISTIC-IMPLEMENTATION"}:
            raise ValueError("Unsupported policy authority")

    def as_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "authority": self.authority,
            "statement": self.statement,
            "references": list(self.references),
        }


_APPROVED_AUTHORITIES = (
    PolicyAuthority(
        "source.P_CISD", "SOURCE-CONFIRMED",
        "Preserve the first qualifying purge candle opening P; a subsequent completed bullish body close above P confirms long P-CISD and a pre-confirmation touch is never backfilled.",
        ("V01 70:14-73:34", "V14 07:03-09:36")),
    PolicyAuthority(
        "source.M5_prerequisites", "SOURCE-CONFIRMED",
        "Developed validation uses the first bearish M5 long purge candle and a causally available opposing M5 gap; later deeper candles do not replace first-purge identity.",
        ("V14 03:23-07:01",)),
    PolicyAuthority(
        "source.destination", "SOURCE-CONFIRMED",
        "An eligible opposing prior-three-trading-day destination must already exist before setup acceptance.",
        ("V01 53:39-57:52", "V13 11:50-15:16")),
    PolicyAuthority(
        "source.partial_protection", "SOURCE-CONFIRMED",
        "After an executed partial, protect the remainder at entry or beyond even before prior-day liquidity progress.",
        ("V13 20:10-21:31",)),
    PolicyAuthority(
        "A1.confirmation", "OPERATOR-POLICY",
        "Require completed P-CISD, far-G clearance and associated-D clearance before activation; a wick beyond D is insufficient and one close may satisfy all.",
        ("er01_bundle_approval_record_2026-11-15.md §2 A1", "V16 12:01-13:26")),
    PolicyAuthority(
        "A2.timing", "OPERATOR-POLICY",
        "G/D may complete outside entry sessions; purge and actual entry remain session-bound and confirmation cannot revive an expired opportunity.",
        ("er01_bundle_approval_record_2026-11-15.md §2 A2", "V06 19:48-20:16; 27:04-27:29")),
    PolicyAuthority(
        "A3.origin", "OPERATOR-POLICY",
        "Earliest chronologically proven qualifying purge owns; reject unordered multi-origin or both-side collisions.",
        ("er01_bundle_approval_record_2026-11-15.md §2 A3", "V14 05:28-06:05")),
    PolicyAuthority(
        "B1.target", "OPERATOR-POLICY",
        "Freeze the nearest eligible prior-day destination by price; same-price identities share one economic target and no retargeting occurs.",
        ("er01_bundle_approval_record_2026-11-15.md §3 B1", "V13 11:50-15:16")),
    PolicyAuthority(
        "B2.partials", "OPERATOR-POLICY",
        "First strict bid penetration of the frozen daily-zone near boundary requests 50 percent of initial filled quantity; second distinct penetration requests full exit.",
        ("er01_bundle_approval_record_2026-11-15.md §3 B2", "V15 01:07-01:54", "V16 01:38-03:17")),
    PolicyAuthority(
        "B3.lifetime", "OPERATOR-POLICY",
        "Completed validation persists through one initial eligible entry window without a separate close-back/reclaim rule; no validation or order opportunity is reusable.",
        ("er01_bundle_approval_record_2026-11-15.md §3 B3", "V16 13:44-14:44")),
    PolicyAuthority(
        "B4.stop", "OPERATOR-POLICY",
        "Track the lowest causal liquidity-taking low through activation, freeze it at activation, apply verified allowance and never widen afterward.",
        ("er01_bundle_approval_record_2026-11-15.md §3 B4", "V14 05:28-06:05; 13:28-13:46")),
    PolicyAuthority(
        "C1.news", "OPERATOR-POLICY",
        "A verified FOMC/NFP/CPI/PPI event anywhere inside the initial entry window makes that entire one-time window ineligible; no same-narrative resumption.",
        ("er01_bundle_approval_record_2026-11-15.md §4 C1", "V17 16:25-17:11")),
    PolicyAuthority(
        "R2.confluence", "OPERATOR-POLICY",
        "Additional directional FVG and formal MSS are diagnostic confluence, not hard ER01 gates.",
        ("er01_bundle_approval_record_2026-11-15.md §5 R2", "V06 17:00-19:35", "V09 07:00-07:31")),
    PolicyAuthority(
        "R4.context", "OPERATOR-POLICY",
        "Use timestamped outcome-blind governing-range annotations; long P must be strictly below EQ and equality is ineligible.",
        ("er01_bundle_approval_record_2026-11-15.md §5 R4", "V09 02:28-02:34", "V14 10:17-10:38")),
    PolicyAuthority(
        "R5.gap", "OPERATOR-POLICY",
        "Use supplied outcome-blind M5 opposing-gap evidence with exact tuple, endpoints, associated D, known-at and provenance; no automatic detector is claimed.",
        ("er01_bundle_approval_record_2026-11-15.md §5 R5", "V14 03:23-07:01")),
    PolicyAuthority(
        "R9.completion", "DETERMINISTIC-IMPLEMENTATION",
        "Frozen destination completion requires strict penetration, not equality or candle close; quote mechanics remain technical facts.",
        ("er01_bundle_approval_record_2026-11-15.md §5 R9", "V04 25:25-25:47")),
    PolicyAuthority(
        "R11.repeat", "DETERMINISTIC-IMPLEMENTATION",
        "Approved 50-percent-of-initial sizing plus the next-retest teaching yields one partial then full exit on the second distinct visit.",
        ("er01_bundle_approval_record_2026-11-15.md §5 R11", "V15 01:19-01:54")),
    PolicyAuthority(
        "R14.protection", "OPERATOR-POLICY",
        "After an executed partial use the approved cost-aware entry-or-beyond floor; no structural swing automation or independent no-partial break-even trigger.",
        ("er01_bundle_approval_record_2026-11-15.md §5 R14", "V13 20:10-21:31")),
    PolicyAuthority(
        "prior.scope", "OPERATOR-POLICY",
        "Long-only ER01, one active narrative and one submitted LIMIT buy at immutable P, ask contact, full initial allocation, no replacement/retry/re-entry.",
        ("er01_human_approval_packet_2026-11-12.md A1/D10",)),
    PolicyAuthority(
        "prior.risk", "OPERATOR-POLICY",
        "One narrative budget equals one percent of contemporaneous equity at activation, fully reserved, no recycling and no minimum net-R filter.",
        ("er01_human_approval_packet_2026-11-12.md D18",)),
    PolicyAuthority(
        "prior.context", "OPERATOR-POLICY",
        "Profile/DXY/seasonality are recorded confluence only; no extra macro filter and stale required inputs fail closed.",
        ("er01_human_approval_packet_2026-11-12.md C1/C4/D7",)),
)


_APPROVED_VALUES: Mapping[str, Any] = MappingProxyType({
    "policy_id": POLICY_ID,
    "direction": "buy",
    "route_id": "ER01",
    "required_confirmations": ("P_CISD", "G_CLEARANCE", "D_CLEARANCE"),
    "allow_same_close_confirmation": True,
    "allow_gd_outside_entry_session": True,
    "require_purge_in_session": True,
    "require_entry_in_session": True,
    "require_strict_discount": True,
    "eq_equality_eligible": False,
    "additional_directional_fvg_required": False,
    "mss_required": False,
    "origin_priority": "EARLIEST_CHRONOLOGICALLY_PROVEN",
    "ambiguous_origin_action": "REJECT",
    "target_selector": "NEAREST_ELIGIBLE_PRIOR_DAY_BY_PRICE",
    "same_price_target_action": "ONE_ECONOMIC_PRICE_ALL_TAGS",
    "destination_completion": "STRICT_PENETRATION",
    "order_type": "LIMIT",
    "entry_reference": "IMMUTABLE_ORIGINAL_P",
    "entry_trigger_side": "ask",
    "entry_contact_order": "STRICTLY_SUBSEQUENT_QUOTE",
    "entry_window_count": 1,
    "orders_per_narrative": 1,
    "allow_replacement": False,
    "allow_retry": False,
    "allow_reentry": False,
    "validation_lifetime": "INITIAL_ELIGIBLE_ENTRY_WINDOW",
    "closeback_reclaim_rule": "NONE",
    "stop_anchor": "LOWEST_CAUSAL_LIQUIDITY_TAKING_LOW_THROUGH_ACTIVATION",
    "stop_freeze": "AT_ACTIVATION",
    "allow_stop_widening": False,
    "partial_trigger": "FIRST_STRICT_BID_PENETRATION_DAILY_ZONE_NEAR_BOUNDARY",
    "partial_fraction_of_initial": "0.5",
    "second_visit_action": "FULL_EXIT_REMAINDER",
    "protection": "COST_AWARE_ENTRY_OR_BEYOND_AFTER_EXECUTED_PARTIAL",
    "risk_fraction_of_equity": "0.01",
    "risk_valuation_time": "ORDER_ACTIVATION",
    "risk_reuse": False,
    "minimum_net_r_filter": False,
    "news_events": _NEWS_EVENTS,
    "news_window_action": "WHOLE_INITIAL_ENTRY_WINDOW_INELIGIBLE",
    "missing_news_calendar_action": "FAIL_CLOSED_NEW_AND_PENDING_ENTRY",
    "held_news_action": "CONTINUE_APPROVED_MANAGEMENT",
    "extra_macro_filter": False,
})


@dataclass(frozen=True)
class ER01RestrictedPolicy:
    policy_id: str
    direction: str
    route_id: str
    required_confirmations: tuple[str, ...]
    allow_same_close_confirmation: bool
    allow_gd_outside_entry_session: bool
    require_purge_in_session: bool
    require_entry_in_session: bool
    require_strict_discount: bool
    eq_equality_eligible: bool
    additional_directional_fvg_required: bool
    mss_required: bool
    origin_priority: str
    ambiguous_origin_action: str
    target_selector: str
    same_price_target_action: str
    destination_completion: str
    order_type: str
    entry_reference: str
    entry_trigger_side: str
    entry_contact_order: str
    entry_window_count: int
    orders_per_narrative: int
    allow_replacement: bool
    allow_retry: bool
    allow_reentry: bool
    validation_lifetime: str
    closeback_reclaim_rule: str
    stop_anchor: str
    stop_freeze: str
    allow_stop_widening: bool
    partial_trigger: str
    partial_fraction_of_initial: Decimal
    second_visit_action: str
    protection: str
    risk_fraction_of_equity: Decimal
    risk_valuation_time: str
    risk_reuse: bool
    minimum_net_r_filter: bool
    news_events: tuple[str, ...]
    news_window_action: str
    missing_news_calendar_action: str
    held_news_action: str
    extra_macro_filter: bool
    approved_at_utc: datetime
    authorities: tuple[PolicyAuthority, ...]

    def __post_init__(self):
        utc(self.approved_at_utc)
        object.__setattr__(self, "required_confirmations", tuple(self.required_confirmations))
        object.__setattr__(self, "news_events", tuple(self.news_events))
        object.__setattr__(self, "authorities", tuple(self.authorities))
        object.__setattr__(
            self, "partial_fraction_of_initial",
            number(self.partial_fraction_of_initial, positive=True))
        object.__setattr__(
            self, "risk_fraction_of_equity",
            number(self.risk_fraction_of_equity, positive=True))
        actual = self._values()
        expected = dict(_APPROVED_VALUES)
        expected["partial_fraction_of_initial"] = Decimal(
            expected["partial_fraction_of_initial"])
        expected["risk_fraction_of_equity"] = Decimal(expected["risk_fraction_of_equity"])
        if actual != expected:
            changed = sorted(key for key in expected if actual.get(key) != expected[key])
            raise ValueError("ER01 restricted policy differs from approved rules: " + ", ".join(changed))
        if self.approved_at_utc != _POLICY_APPROVED_AT:
            raise ValueError("ER01 approval timestamp differs from approval record")
        if self.authorities != _APPROVED_AUTHORITIES:
            raise ValueError("ER01 policy authorities differ from approval record")

    @classmethod
    def approved(cls) -> "ER01RestrictedPolicy":
        values = dict(_APPROVED_VALUES)
        return cls(
            **values, approved_at_utc=_POLICY_APPROVED_AT,
            authorities=_APPROVED_AUTHORITIES)

    def _values(self) -> dict[str, Any]:
        names = tuple(_APPROVED_VALUES)
        return {name: getattr(self, name) for name in names}

    def as_dict(self) -> dict:
        values = self._values()
        values["partial_fraction_of_initial"] = str(self.partial_fraction_of_initial)
        values["risk_fraction_of_equity"] = str(self.risk_fraction_of_equity)
        values["required_confirmations"] = list(self.required_confirmations)
        values["news_events"] = list(self.news_events)
        values["approved_at_utc"] = self.approved_at_utc.isoformat()
        values["authorities"] = [item.as_dict() for item in self.authorities]
        return values

    @property
    def fingerprint(self) -> str:
        return sha256(_canonical(self.as_dict())).hexdigest()


@dataclass(frozen=True)
class AnnotatedRange:
    identity: str
    asset: str
    direction: str
    low: Decimal
    high: Decimal
    declared_eq: Decimal
    known_at_utc: datetime
    valid_until_utc: datetime
    source: str
    annotation_version: str
    outcome_blind: bool = True

    def __post_init__(self):
        for value in (self.identity, self.asset, self.source, self.annotation_version):
            identity(value)
        if self.direction != "buy":
            raise ValueError("Restricted ER01 range direction must be buy")
        utc(self.known_at_utc)
        utc(self.valid_until_utc)
        if self.valid_until_utc <= self.known_at_utc:
            raise ValueError("Range validity must follow availability")
        low = number(self.low, positive=True)
        high = number(self.high, positive=True)
        eq = number(self.declared_eq, positive=True)
        if low >= high or eq != (low + high) / Decimal("2"):
            raise ValueError("Range bounds/EQ are inconsistent")
        if self.outcome_blind is not True:
            raise ValueError("ER01 range annotation must be outcome-blind")
        object.__setattr__(self, "low", low)
        object.__setattr__(self, "high", high)
        object.__setattr__(self, "declared_eq", eq)

    def available(self, asset: str, at_utc: datetime) -> bool:
        utc(at_utc)
        return asset == self.asset and self.known_at_utc <= at_utc < self.valid_until_utc

    def in_discount(self, price) -> bool:
        price = number(price, positive=True)
        return price < self.declared_eq

    def as_dict(self) -> dict:
        return {
            "identity": self.identity, "asset": self.asset, "direction": self.direction,
            "low": str(self.low), "high": str(self.high),
            "declared_eq": str(self.declared_eq),
            "known_at_utc": self.known_at_utc.isoformat(),
            "valid_until_utc": self.valid_until_utc.isoformat(),
            "source": self.source, "annotation_version": self.annotation_version,
            "outcome_blind": self.outcome_blind,
        }


@dataclass(frozen=True)
class AnnotatedOpposingGap:
    identity: str
    asset: str
    role: str
    timeframe: str
    candle_open_times_utc: tuple[datetime, ...]
    lower: Decimal
    upper: Decimal
    associated_d: Decimal
    known_at_utc: datetime
    source: str
    annotation_version: str
    outcome_blind: bool = True

    def __post_init__(self):
        for value in (self.identity, self.asset, self.source, self.annotation_version):
            identity(value)
        if self.role != "OPPOSING_LONG" or self.timeframe != "M5":
            raise ValueError("Restricted ER01 requires an opposing-long M5 gap")
        raw_times = tuple(self.candle_open_times_utc)
        if len(raw_times) != 3:
            raise ValueError("Opposing gap annotation requires an exact three-candle tuple")
        times = _strict_times(raw_times, minimum=3)
        utc(self.known_at_utc)
        if self.known_at_utc < times[-1] + timedelta(minutes=5):
            raise ValueError("Gap cannot be known before its final M5 candle closes")
        lower = number(self.lower, positive=True)
        upper = number(self.upper, positive=True)
        associated = number(self.associated_d, positive=True)
        if lower >= upper:
            raise ValueError("Invalid opposing-gap bounds")
        if self.outcome_blind is not True:
            raise ValueError("ER01 gap annotation must be outcome-blind")
        object.__setattr__(self, "candle_open_times_utc", times)
        object.__setattr__(self, "lower", lower)
        object.__setattr__(self, "upper", upper)
        object.__setattr__(self, "associated_d", associated)

    def available(self, asset: str, at_utc: datetime) -> bool:
        utc(at_utc)
        return asset == self.asset and self.known_at_utc <= at_utc

    def as_dict(self) -> dict:
        return {
            "identity": self.identity, "asset": self.asset, "role": self.role,
            "timeframe": self.timeframe,
            "candle_open_times_utc": [item.isoformat() for item in self.candle_open_times_utc],
            "lower": str(self.lower), "upper": str(self.upper),
            "associated_d": str(self.associated_d),
            "known_at_utc": self.known_at_utc.isoformat(), "source": self.source,
            "annotation_version": self.annotation_version,
            "outcome_blind": self.outcome_blind,
        }


@dataclass(frozen=True)
class AnnotatedDailyZone:
    identity: str
    asset: str
    role: str
    lower: Decimal
    upper: Decimal
    known_at_utc: datetime
    valid_until_utc: datetime
    source: str
    annotation_version: str
    outcome_blind: bool = True

    def __post_init__(self):
        for value in (self.identity, self.asset, self.source, self.annotation_version):
            identity(value)
        if self.role != "OPPOSING_LONG_MANAGEMENT":
            raise ValueError("Restricted ER01 requires an opposing-long management zone")
        utc(self.known_at_utc)
        utc(self.valid_until_utc)
        if self.valid_until_utc <= self.known_at_utc:
            raise ValueError("Daily-zone validity must follow availability")
        lower = number(self.lower, positive=True)
        upper = number(self.upper, positive=True)
        if lower >= upper:
            raise ValueError("Invalid daily-zone bounds")
        if self.outcome_blind is not True:
            raise ValueError("ER01 daily-zone annotation must be outcome-blind")
        object.__setattr__(self, "lower", lower)
        object.__setattr__(self, "upper", upper)

    @property
    def near_boundary(self) -> Decimal:
        return self.lower

    def available(self, asset: str, at_utc: datetime) -> bool:
        utc(at_utc)
        return asset == self.asset and self.known_at_utc <= at_utc < self.valid_until_utc

    def as_dict(self) -> dict:
        return {
            "identity": self.identity, "asset": self.asset, "role": self.role,
            "lower": str(self.lower), "upper": str(self.upper),
            "known_at_utc": self.known_at_utc.isoformat(),
            "valid_until_utc": self.valid_until_utc.isoformat(),
            "source": self.source, "annotation_version": self.annotation_version,
            "outcome_blind": self.outcome_blind,
        }


@dataclass(frozen=True)
class HistoricalNewsEvent:
    identity: str
    event_type: str
    scheduled_at_utc: datetime
    known_at_utc: datetime
    currencies: tuple[str, ...]
    relevant_assets: tuple[str, ...]
    provider: str
    provider_version: str
    source: str
    revision: int = 0

    def __post_init__(self):
        for value in (self.identity, self.provider, self.provider_version, self.source):
            identity(value)
        if self.event_type not in _NEWS_EVENTS:
            raise ValueError("Event type is outside the approved ER01 news set")
        utc(self.scheduled_at_utc)
        utc(self.known_at_utc)
        currencies = tuple(self.currencies)
        assets = tuple(self.relevant_assets)
        if "USD" not in currencies or "XAUUSD" not in assets:
            raise ValueError("ER01 news event must be relevant to USD and XAUUSD")
        if len(set(currencies)) != len(currencies) or len(set(assets)) != len(assets):
            raise ValueError("Duplicate news currency/asset")
        if not isinstance(self.revision, int) or self.revision < 0:
            raise ValueError("Invalid news revision")
        object.__setattr__(self, "currencies", currencies)
        object.__setattr__(self, "relevant_assets", assets)

    def known_by(self, at_utc: datetime) -> bool:
        utc(at_utc)
        return self.known_at_utc <= at_utc

    def as_dict(self) -> dict:
        return {
            "identity": self.identity, "event_type": self.event_type,
            "scheduled_at_utc": self.scheduled_at_utc.isoformat(),
            "known_at_utc": self.known_at_utc.isoformat(),
            "currencies": list(self.currencies),
            "relevant_assets": list(self.relevant_assets),
            "provider": self.provider, "provider_version": self.provider_version,
            "source": self.source, "revision": self.revision,
        }


@dataclass(frozen=True)
class HistoricalNewsCalendar:
    provider: str
    provider_version: str
    coverage_from_utc: datetime
    coverage_to_utc: datetime
    known_at_utc: datetime
    fresh_until_utc: datetime
    events: tuple[HistoricalNewsEvent, ...]
    source: str

    def __post_init__(self):
        for value in (self.provider, self.provider_version, self.source):
            identity(value)
        for value in (self.coverage_from_utc, self.coverage_to_utc,
                      self.known_at_utc, self.fresh_until_utc):
            utc(value)
        if self.coverage_to_utc <= self.coverage_from_utc:
            raise ValueError("News coverage interval is invalid")
        if self.fresh_until_utc < self.known_at_utc:
            raise ValueError("News freshness cannot precede availability")
        raw_events = tuple(self.events)
        if any(not isinstance(item, HistoricalNewsEvent) for item in raw_events):
            raise ValueError("Expected typed news events")
        events = tuple(sorted(
            raw_events,
            key=lambda item: (item.scheduled_at_utc, item.identity, item.revision)))
        ids = [(item.identity, item.revision) for item in events]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate news event revision")
        if any(item.provider != self.provider or item.provider_version != self.provider_version
               for item in events):
            raise ValueError("News event provider/version mismatch")
        if any(not self.coverage_from_utc <= item.scheduled_at_utc < self.coverage_to_utc
               for item in events):
            raise ValueError("News event falls outside calendar coverage")
        object.__setattr__(self, "events", events)

    def assert_usable(self, *, as_of_utc: datetime, window_start_utc: datetime,
                      window_end_utc: datetime) -> None:
        for value in (as_of_utc, window_start_utc, window_end_utc):
            utc(value)
        if window_end_utc <= window_start_utc:
            raise ValueError("Entry window end must follow start")
        if not self.known_at_utc <= as_of_utc <= self.fresh_until_utc:
            raise ValueError("News calendar is unavailable or stale")
        if not (self.coverage_from_utc <= window_start_utc
                and window_end_utc <= self.coverage_to_utc):
            raise ValueError("News calendar does not cover the entry window")

    def known_restricted_events(
            self, *, as_of_utc: datetime, window_start_utc: datetime,
            window_end_utc: datetime) -> tuple[HistoricalNewsEvent, ...]:
        self.assert_usable(
            as_of_utc=as_of_utc, window_start_utc=window_start_utc,
            window_end_utc=window_end_utc)
        return tuple(item for item in self.events
                     if item.known_by(as_of_utc)
                     and window_start_utc <= item.scheduled_at_utc < window_end_utc)

    def as_dict(self) -> dict:
        return {
            "provider": self.provider, "provider_version": self.provider_version,
            "coverage_from_utc": self.coverage_from_utc.isoformat(),
            "coverage_to_utc": self.coverage_to_utc.isoformat(),
            "known_at_utc": self.known_at_utc.isoformat(),
            "fresh_until_utc": self.fresh_until_utc.isoformat(),
            "events": [item.as_dict() for item in self.events],
            "source": self.source,
        }


@dataclass(frozen=True)
class ER01AnnotatedInputs:
    policy_id: str
    policy_fingerprint: str
    asset: str
    snapshot_at_utc: datetime
    governing_range: AnnotatedRange
    opposing_gap: AnnotatedOpposingGap
    daily_zone: AnnotatedDailyZone
    news_calendar: HistoricalNewsCalendar
    source: str

    def __post_init__(self):
        if self.policy_id != POLICY_ID:
            raise ValueError("Annotated inputs belong to another policy")
        if self.policy_fingerprint != APPROVED_ER01_POLICY.fingerprint:
            raise ValueError("Annotated inputs target a different policy fingerprint")
        identity(self.asset)
        identity(self.source)
        utc(self.snapshot_at_utc)
        expected = (
            (self.governing_range, AnnotatedRange),
            (self.opposing_gap, AnnotatedOpposingGap),
            (self.daily_zone, AnnotatedDailyZone),
            (self.news_calendar, HistoricalNewsCalendar),
        )
        if any(not isinstance(value, kind) for value, kind in expected):
            raise ValueError("ER01 annotated input type mismatch")
        if any(value.asset != self.asset for value in (
                self.governing_range, self.opposing_gap, self.daily_zone)):
            raise ValueError("ER01 annotations belong to another asset")
        if not self.governing_range.available(self.asset, self.snapshot_at_utc):
            raise ValueError("Governing range is unavailable or stale")
        if not self.opposing_gap.available(self.asset, self.snapshot_at_utc):
            raise ValueError("Opposing gap is future or unavailable")
        if not self.daily_zone.available(self.asset, self.snapshot_at_utc):
            raise ValueError("Daily zone is unavailable or stale")
        if self.news_calendar.known_at_utc > self.snapshot_at_utc:
            raise ValueError("News calendar is future-known")

    def as_dict(self) -> dict:
        return {
            "policy_id": self.policy_id,
            "policy_fingerprint": self.policy_fingerprint,
            "asset": self.asset,
            "snapshot_at_utc": self.snapshot_at_utc.isoformat(),
            "governing_range": self.governing_range.as_dict(),
            "opposing_gap": self.opposing_gap.as_dict(),
            "daily_zone": self.daily_zone.as_dict(),
            "news_calendar": self.news_calendar.as_dict(),
            "source": self.source,
        }

    @property
    def fingerprint(self) -> str:
        return sha256(_canonical(self.as_dict())).hexdigest()


APPROVED_ER01_POLICY = ER01RestrictedPolicy.approved()
