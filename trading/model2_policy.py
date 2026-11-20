"""Model 2 v0.3 evidence contracts, not an approval or execution switch.

Q03 (routes) and Q11 (mandatory confirmations) remain unresolved. No setting,
context snapshot or observed pattern can enable an executable route. Keeping
this boundary here prevents a future caller from mistaking CISD for permission.
Gap/range inputs are explicitly supplied evidence; no unapproved detector is
inferred from Model 1. All timestamps are naive true UTC, as in the bot.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from math import isfinite

RULESET = "model2-v0.3-observation"
SPEC_SHA256 = "f07f9221ebdf2e71ff464192716127579cc7fccf4747fdf2c0010ec412d83853"
ENTRY_ROUTES = ("purge_open", "directional_fvg", "inversion_fvg", "later_narrative")
UNRESOLVED_ENTRY_RULES = ("unresolved_Q03", "unresolved_Q11")


def execution_blockers() -> tuple[str, ...]:
    """Deliberately not configurable while the user's Q03/Q11 hold is in force."""
    return (*UNRESOLVED_ENTRY_RULES, "trade_management_not_integrated")


# v0.5 is the Stage 2 implementation reference. Keep RULESET/SPEC_SHA256 above
# unchanged: they identify the existing persisted observation-state contract.
IMPLEMENTATION_SPEC_VERSION = "0.5"
IMPLEMENTATION_SPEC_SHA256 = "03b89159381cbc657db5acdb89e04cc9f7900cb47c59ae8164f1b971614e3d9f"


@dataclass(frozen=True)
class EntryRoutePolicy:
    """Separate research routes, not executable predicates or setting names.

    confirmed_sequence records causal prerequisites, not a demand for a separate
    candle per item. Unknown conditions are blockers, never optional defaults.
    """
    research_id: str
    family: str
    location: str
    runtime_route: str | None
    status: str
    confirmed_sequence: tuple[str, ...]
    unresolved_requirements: tuple[str, ...]

    @property
    def executable(self) -> bool:
        # No v0.5 route has a complete entry/SL/TP/lifecycle contract.
        return False


_COMMON_ROUTE_REQUIREMENTS = (
    "Q04_Q05_Q18: causal context, bias, governing range and detector policy",
    "Q06_Q07_Q08_Q09: calendar, original/extending extreme, event clocks and timeout policy",
    "Q10: complete short-side entry and management translation",
    "Q12: gap geometry, selection, mitigation and usable lifetime",
    "Q13: exact fill/order, quote side, touch eligibility and order expiry",
    "Q07_Q14: initial stop anchor/freeze, buffer units and protective-stop fallback",
    "Q06_Q15: target selection/freeze, daily-zone contact and partial-exit policy",
    "Q16_Q20: chosen risk, sizing, aggregate exposure and reserved allocations",
    "Q17_Q20: cancellation, lock/reset, overlaps and duplicate ownership",
    "Q19: news eligibility and missing-calendar policy",
    "trade_management_not_integrated: observations are not broker position management",
)
_BASE_SEQUENCE = (
    "prepared_context_and_unconsumed_prior_day_destination",
    "first_session_purge_M5_with_required_closed_body_polarity",
    "causally_available_opposing_M5_gap",
    "subsequent_directional_body_close_beyond_original_P",
)
_ENTRY_SEQUENCE = ("subsequent_eligible_retracement", "session_range_narrative_and_reserved_risk_checks")
_EXTRA_CONFIRMATIONS = "Q11c: route-specific additional directional-FVG/MSS requirements"

_ENTRY_ROUTE_POLICIES = (
    EntryRoutePolicy("ER01", "opening", "original_P", "purge_open", "blocked",
        _BASE_SEQUENCE + _ENTRY_SEQUENCE,
        ("Q11a: original-P return before G-clearance permission",
         "Q11b-P: actual P return after G but before D permission",
         _EXTRA_CONFIRMATIONS) + _COMMON_ROUTE_REQUIREMENTS),
    EntryRoutePolicy("ER01b", "opening_reference_variation", "associated_D", None, "blocked",
        _BASE_SEQUENCE + ("separate_G_and_D_closed_candle_observations",) + _ENTRY_SEQUENCE,
        ("Q03_Q11b: exact D selection and entry assignment remain provisional",
         "Q11b-P_Q11b-G: G-versus-D entry scope is unresolved",
         _EXTRA_CONFIRMATIONS) + _COMMON_ROUTE_REQUIREMENTS),
    EntryRoutePolicy("ER02", "directional_fvg", "confirmed_directional_gap", "directional_fvg", "blocked",
        _BASE_SEQUENCE + ("selected_directional_FVG_confirmed_and_available",) + _ENTRY_SEQUENCE,
        ("Q11: developed directional route G/D and MSS requirements",
         "A1_A2: gap-position qualifiers and provisional outside-session formation scope")
        + _COMMON_ROUTE_REQUIREMENTS),
    EntryRoutePolicy("ER03", "inversion_fvg", "validated_opposing_gap", "inversion_fvg", "blocked",
        _BASE_SEQUENCE + ("completed_body_close_beyond_selected_far_G_boundary",) + _ENTRY_SEQUENCE,
        ("Q11b-G: gap-only retest after G but before D permission",
         "Q11b: D-clearance requirement for inversion entry",
         _EXTRA_CONFIRMATIONS,
         "Q11c_Q12: inversion failure, deep-return revalidation and retest lifetime")
        + _COMMON_ROUTE_REQUIREMENTS),
    EntryRoutePolicy("ER04", "timing_lifecycle_variation", "existing_eligible_zone", "later_narrative", "blocked",
        ("underlying_family_already_validated", "no_daily_objective_lock",
         "eligible_session_open_inside_zone_or_later_retracement",
         "underlying_family_stop_target_risk_and_lifecycle_checks"),
        ("Q03_Q11: underlying entry family must be resolved first",
         "Q13_Q17: later-touch validity and pre-objective protective-exit reentry")
        + _COMMON_ROUTE_REQUIREMENTS),
    EntryRoutePolicy("ER05", "zone_selection_scaling_variation", "multiple_or_merged_directional_gaps", None, "blocked",
        ("underlying_ER02_confirmed", "multiple_confirmed_directional_gaps",
         "preplanned_locations_and_reserved_risk", "each_leg_meets_underlying_entry_policy"),
        ("Q03_Q12_Q13: merge geometry, M5/M15 scope, gap ranking and staged order coordination",
         "Q11: underlying ER02 confirmation policy remains unresolved") + _COMMON_ROUTE_REQUIREMENTS),
    EntryRoutePolicy("ER06", "excluded_personal_technique", "unspecified_late_or_support_candle", None, "excluded",
        (), ("UD-06: incomplete personal late-first-entry and separate support-candle addition excluded",
             "A3: unreliable 00:30 time does not create a session exception",
             "Q13_Q14: local candle selection, trigger, fill and stop are not defined")),
    EntryRoutePolicy("ER07", "reserved_risk_variation", "underlying_family_deeper_area", None, "blocked",
        ("predetermine_total_risk_and_reserve", "initial_allocation_below_total",
         "underlying_family_remains_eligible_without_daily_objective_lock",
         "genuine_remaining_allocation_and_aggregate_exposure_check"),
        ("Q03_Q11: selected underlying family must be resolved first",
         "Q16_Q20: live allocation accounting; no automatic risk recycling")
        + _COMMON_ROUTE_REQUIREMENTS),
)


def entry_route_policies() -> tuple[EntryRoutePolicy, ...]:
    """Read-only v0.5 catalog; adds no executable route or approval mechanism."""
    return _ENTRY_ROUTE_POLICIES


def entry_route_policy(research_id: str) -> EntryRoutePolicy:
    for policy in _ENTRY_ROUTE_POLICIES:
        if policy.research_id == research_id:
            return policy
    raise ValueError("Unknown Model 2 research route")


def _utc(value: datetime) -> None:
    if not isinstance(value, datetime) or value.tzinfo is not None:
        raise ValueError("Model 2 evidence requires naive UTC timestamps")


@dataclass(frozen=True)
class Model2Policy:
    requested_routes: tuple[str, ...] = ()
    approval_requested: bool = False

    @classmethod
    def from_settings(cls, settings, asset=None):
        # Same precedence as explicit model-enable overrides: registry wins over
        # an asset env value; global is the fallback. Never mutate shared settings.
        def value(key, default):
            fallback = getattr(settings, key, default)
            if asset is None:
                return fallback
            fallback = getattr(settings, "asset_env", {}).get(
                f"ASSET_{asset.name.upper()}_{key.upper()}", fallback)
            return asset.settings_value(key, fallback, settings)
        routes = value("model_2_entry_routes", ())
        if isinstance(routes, str):
            routes = [part.strip() for part in routes.split(",") if part.strip()]
        routes = tuple(routes)
        if any(route not in ENTRY_ROUTES for route in routes):
            raise ValueError("Unknown Model 2 entry route")
        approved = value("model_2_rules_approved", False)
        if isinstance(approved, str):
            approved = approved.strip().lower() in {"true", "1", "yes", "on"}
        return cls(routes, bool(approved))

    def blockers(self) -> tuple[str, ...]:
        return execution_blockers()


@dataclass(frozen=True)
class GapEvidence:
    """An externally supplied gap; geometry/selection remains Q05/Q12.

    formed_at is the third candle's OPEN, known_at its CLOSE (or later).
    associated_open is a separate reference, never substituted for purge_open.
    """
    direction: str
    lower: float
    upper: float
    formed_at: datetime
    known_at: datetime
    source: str
    timeframe: str = "M5"
    associated_open: float | None = None

    def __post_init__(self):
        _utc(self.formed_at)
        _utc(self.known_at)
        if self.direction not in {"bullish", "bearish"} or not self.source:
            raise ValueError("Gap evidence needs direction and provenance")
        if not all(isfinite(p) and p > 0 for p in (self.lower, self.upper)) or self.lower >= self.upper:
            raise ValueError("Invalid gap geometry")
        minutes = {"M1": 1, "M5": 5, "M15": 15, "D1": 1440}.get(self.timeframe)
        if minutes is None or (self.known_at - self.formed_at).total_seconds() < minutes * 60:
            raise ValueError("Gap cannot be known before its confirming candle closes")
        if self.associated_open is not None and (not isfinite(self.associated_open) or self.associated_open <= 0):
            raise ValueError("Invalid associated candle opening")


@dataclass(frozen=True)
class Model2Context:
    """Causal, expiring evidence input; not an automatic bias/zone detector."""
    asset: str
    known_at: datetime
    valid_until: datetime
    source: str
    range_low: float | None = None
    range_high: float | None = None
    gaps: tuple[GapEvidence, ...] = ()

    def __post_init__(self):
        _utc(self.known_at)
        _utc(self.valid_until)
        if not self.asset or not self.source or self.valid_until <= self.known_at:
            raise ValueError("Context needs provenance and an explicit validity interval")
        if (self.range_low is None) != (self.range_high is None):
            raise ValueError("Both range bounds are required")
        if self.range_low is not None and (
                not all(isfinite(p) and p > 0 for p in (self.range_low, self.range_high))
                or self.range_low >= self.range_high):
            raise ValueError("Invalid dealing range")
        object.__setattr__(self, "gaps", tuple(self.gaps))
        if any(gap.known_at > self.known_at for gap in self.gaps):
            raise ValueError("Context contains future gap evidence")

    def available(self, asset: str, at: datetime) -> bool:
        return self.asset == asset and self.known_at <= at < self.valid_until

    def location(self, direction: str, price: float) -> bool | None:
        if self.range_low is None or not isfinite(price):
            return None
        eq = (self.range_low + self.range_high) / 2
        if price == eq:  # Q13 equality is not silently called premium/discount.
            return None
        return price < eq if direction == "buy" else price > eq


@dataclass(frozen=True)
class RiskBudget:
    """Pure R21 budget arithmetic for explicit simulated allocations.

    No chosen percentage, automatic profit recycling or broker sizing is added.
    Entry/scaling remains disabled by execution_blockers().
    """
    total: Decimal
    allocated: Decimal = Decimal("0")

    def __post_init__(self):
        object.__setattr__(self, "total", Decimal(str(self.total)))
        object.__setattr__(self, "allocated", Decimal(str(self.allocated)))
        if (not self.total.is_finite() or not self.allocated.is_finite()
                or self.total <= 0 or not 0 <= self.allocated <= self.total):
            raise ValueError("Invalid predetermined risk budget")

    def reserve(self, amount) -> RiskBudget:
        amount = Decimal(str(amount))
        if not amount.is_finite() or amount <= 0 or self.allocated + amount > self.total:
            raise ValueError("Predetermined setup risk exceeded")
        return replace(self, allocated=self.allocated + amount)
