"""Complete evidence-bounded Model 2 route contracts.

ER01, ER02 and ER03 are distinct and direction-neutral here.  The module
implements every route fact established by the reconstruction while keeping
unresolved D-boundaries as active PolicyPorts.  An assessment or arithmetic
plan is never a production Signal, order submission, fill, or route release.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Mapping

from trading import model2_sessions, time_utils
from trading.model2_policy import (
    GapEvidence, RULESET, SPEC_SHA256, execution_blockers,
)
from .contracts import (
    ExecutionTerms, LinearContract, PolicyPorts, Quote, SimulationOrderPlan,
    identity, number, route_contract, size_long, size_short, utc,
)

_ROUTE_IDS = {"ER01", "ER02", "ER03"}
_TERMINAL_STATES = {"INVALIDATED", "EXPIRED", "RESOLVED"}
_HARD_STAGE2_BLOCKERS = {
    "competing_narrative_Q20", "competing_purge_levels_Q20",
    "opposing_gap_selection_Q12", "unresolved_session_trading_day_Q06",
    "original_destination_unavailable_R03",
}


def _opposite_gap_direction(direction: str) -> str:
    return "bearish" if direction == "buy" else "bullish"


def _directional_gap_direction(direction: str) -> str:
    return "bullish" if direction == "buy" else "bearish"


@dataclass(frozen=True)
class RouteLocationEvidence:
    """Explicit selected route location; selection itself remains a D06/D10 port."""
    identity: str
    role: str
    direction: str
    lower: Decimal
    upper: Decimal
    known_at_utc: datetime
    source: str
    timeframe: str = "M5"

    def __post_init__(self):
        identity(self.identity); identity(self.source); utc(self.known_at_utc)
        if self.role not in {"ORIGINAL_P", "DIRECTIONAL_FVG", "INVERSION_FVG"}:
            raise ValueError("Unsupported Model 2 route location role")
        if self.direction not in {"bullish", "bearish"}:
            raise ValueError("Route location direction must be bullish or bearish")
        lower, upper = number(self.lower, positive=True), number(self.upper, positive=True)
        if self.role == "ORIGINAL_P":
            if lower != upper:
                raise ValueError("Original-P location must be one immutable price")
        elif lower >= upper or self.timeframe != "M5":
            raise ValueError("Selected gap needs ordered M5 bounds")
        object.__setattr__(self, "lower", lower)
        object.__setattr__(self, "upper", upper)

    def intersects(self, quote: Quote) -> bool:
        """Observation only: the executable quote side/price remains D10."""
        return quote.ask >= self.lower and quote.bid <= self.upper


@dataclass(frozen=True)
class RouteContextEvidence:
    """Supplied causal range and destinations; no autonomous selector is claimed."""
    asset: str
    known_at_utc: datetime
    valid_until_utc: datetime
    range_low: Decimal
    range_high: Decimal
    destination_prices: tuple[tuple[str, Decimal], ...]
    source: str

    def __post_init__(self):
        identity(self.asset); identity(self.source)
        utc(self.known_at_utc); utc(self.valid_until_utc)
        if self.valid_until_utc <= self.known_at_utc:
            raise ValueError("Route context validity is empty")
        low, high = number(self.range_low, positive=True), number(self.range_high, positive=True)
        if low >= high:
            raise ValueError("Invalid governing range")
        destinations = tuple((identity(key), number(price, positive=True))
                             for key, price in self.destination_prices)
        if not destinations or len(dict(destinations)) != len(destinations):
            raise ValueError("Unique supplied destination identities required")
        object.__setattr__(self, "range_low", low)
        object.__setattr__(self, "range_high", high)
        object.__setattr__(self, "destination_prices", destinations)

    @property
    def eq(self) -> Decimal:
        return (self.range_low + self.range_high) / Decimal("2")

    def available(self, asset: str, at_utc: datetime) -> bool:
        utc(at_utc)
        return asset == self.asset and self.known_at_utc <= at_utc < self.valid_until_utc


@dataclass(frozen=True)
class Model2RouteCandidate:
    """One route candidate built from the shared purge/P-CISD narrative."""
    route_id: str
    observation_id: str
    asset: str
    direction: str
    observed_at_utc: datetime
    purge_closed_at_utc: datetime
    original_p: Decimal
    structural_extreme: Decimal
    origin_id: str
    location: RouteLocationEvidence | None
    cisd_at_utc: datetime | None
    opposing_gap: GapEvidence | None
    g_cleared_at_utc: datetime | None = None
    d_cleared_at_utc: datetime | None = None
    g_validation_close: Decimal | None = None
    locked: bool = False
    stage2_blockers: tuple[str, ...] = ()

    def __post_init__(self):
        if self.route_id not in _ROUTE_IDS:
            raise ValueError("Unknown complete Model 2 route")
        for value in (self.observation_id, self.asset, self.origin_id):
            identity(value)
        if self.direction not in {"buy", "sell"} or type(self.locked) is not bool:
            raise ValueError("Route direction must be buy or sell")
        utc(self.observed_at_utc); utc(self.purge_closed_at_utc)
        p = number(self.original_p, positive=True)
        extreme = number(self.structural_extreme, positive=True)
        if self.direction == "buy" and extreme >= p:
            raise ValueError("Bullish structural extreme must be below P")
        if self.direction == "sell" and extreme <= p:
            raise ValueError("Bearish structural extreme must be above P")
        object.__setattr__(self, "original_p", p)
        object.__setattr__(self, "structural_extreme", extreme)
        object.__setattr__(self, "stage2_blockers", tuple(self.stage2_blockers))
        if self.purge_closed_at_utc > self.observed_at_utc:
            raise ValueError("Candidate predates its purge close")
        for value in (self.cisd_at_utc, self.g_cleared_at_utc, self.d_cleared_at_utc):
            if value is not None:
                utc(value)
                if not self.purge_closed_at_utc <= value <= self.observed_at_utc:
                    raise ValueError("Candidate contains future/pre-purge confirmation")
        if self.location is not None:
            if not isinstance(self.location, RouteLocationEvidence):
                raise ValueError("Typed route location required")
            if self.location.known_at_utc > self.observed_at_utc:
                raise ValueError("Route location is future-known")
        expected_role = {
            "ER01": "ORIGINAL_P", "ER02": "DIRECTIONAL_FVG",
            "ER03": "INVERSION_FVG",
        }[self.route_id]
        if self.location is not None and self.location.role != expected_role:
            raise ValueError("Route location role does not match route")
        if self.location is not None:
            expected_location_direction = (
                _opposite_gap_direction(self.direction)
                if self.route_id == "ER03"
                else _directional_gap_direction(self.direction)
            )
            if self.location.direction != expected_location_direction:
                raise ValueError("Route location direction does not match route direction")
        if self.route_id == "ER01" and self.location is not None and (
                self.location.lower != p or self.location.upper != p):
            raise ValueError("ER01 location must retain immutable original P")
        if self.g_validation_close is not None:
            object.__setattr__(self, "g_validation_close",
                               number(self.g_validation_close, positive=True))

    @classmethod
    def er01(cls, **values) -> "Model2RouteCandidate":
        values = dict(values, route_id="ER01")
        p = number(values["original_p"], positive=True)
        values.setdefault("location", RouteLocationEvidence(
            values["observation_id"] + ":P", "ORIGINAL_P",
            "bullish" if values["direction"] == "buy" else "bearish", p, p,
            values["purge_closed_at_utc"], "immutable-original-P", "M5"))
        return cls(**values)

    @classmethod
    def er02(cls, **values) -> "Model2RouteCandidate":
        return cls(route_id="ER02", **values)

    @classmethod
    def er03(cls, **values) -> "Model2RouteCandidate":
        return cls(route_id="ER03", **values)


def candidate_from_stage2(
        route_id: str, asset: str, observation: Mapping, *,
        as_of_utc: datetime, selected_location: RouteLocationEvidence | None = None,
        g_validation_close=None) -> Model2RouteCandidate | None:
    """Bridge one public Stage-2 observation without selecting a gap/entry.

    ER02/ER03 callers must supply the already selected location evidence; this
    adapter never chooses among directional or inversion candidates.
    """
    utc(as_of_utc)
    if route_id not in _ROUTE_IDS:
        raise ValueError("Unknown Model 2 route")
    if observation.get("model") != "MODEL_2" or observation.get("ruleset") != RULESET:
        raise ValueError("Unsupported Stage 2 observation")
    if observation.get("spec_sha256") != SPEC_SHA256 or observation.get("executable") is not False:
        raise ValueError("Expected held Stage 2 observation contract")
    if "observation_id" not in observation:
        return None

    def at(key):
        raw = observation.get(key)
        if raw is None:
            return None
        value = datetime.fromisoformat(raw)
        return utc(value)

    raw_gap = observation.get("opposing_gap")
    gap = None
    if raw_gap is not None:
        gap = GapEvidence(
            raw_gap["direction"], raw_gap["lower"], raw_gap["upper"],
            utc(datetime.fromisoformat(raw_gap["formed_at"])),
            utc(datetime.fromisoformat(raw_gap["known_at"])), raw_gap["source"],
            raw_gap.get("timeframe", "M5"), raw_gap.get("associated_open"))
    direction = observation["direction"]
    level = observation["level"]
    origin_id = "/".join(identity(str(level[key]))
                         for key in ("source_date", "source_session", "kind"))
    structural = (observation["observed_low"] if direction == "buy"
                  else observation["observed_high"])
    values = dict(
        observation_id=observation["observation_id"], asset=identity(asset),
        direction=direction, observed_at_utc=as_of_utc,
        purge_closed_at_utc=at("purge_close_utc"),
        original_p=observation["purge_open"], structural_extreme=structural,
        origin_id=origin_id, location=selected_location,
        cisd_at_utc=at("cisd_confirmed_at_utc"), opposing_gap=gap,
        g_cleared_at_utc=at("gap_cleared_at"),
        d_cleared_at_utc=at("associated_open_cleared_at"),
        g_validation_close=g_validation_close, locked=bool(observation.get("locked")),
        stage2_blockers=tuple(observation.get("entry_blockers", ())),
    )
    if route_id == "ER01":
        values.pop("location")
        return Model2RouteCandidate.er01(**values)
    if selected_location is None:
        # Preserve a typed blocked candidate rather than auto-selecting a gap.
        values["location"] = None
    return (Model2RouteCandidate.er02(**values) if route_id == "ER02"
            else Model2RouteCandidate.er03(**values))


@dataclass(frozen=True)
class RouteAssessment:
    route_id: str
    observation_id: str | None
    direction: str | None
    at_utc: datetime
    session_window: str
    facts: tuple[tuple[str, bool], ...]
    input_blockers: tuple[str, ...]
    policy_blockers: tuple[str, ...]
    holds: tuple[str, ...]
    entry_reference: Decimal | None
    structural_extreme: Decimal | None

    def __post_init__(self):
        utc(self.at_utc)
        object.__setattr__(self, "facts", tuple(self.facts))
        object.__setattr__(self, "input_blockers", tuple(self.input_blockers))
        object.__setattr__(self, "policy_blockers", tuple(self.policy_blockers))
        object.__setattr__(self, "holds", tuple(self.holds))

    @property
    def observation_complete(self) -> bool:
        return not self.input_blockers

    @property
    def policy_complete(self) -> bool:
        return not self.policy_blockers

    @property
    def eligible(self) -> bool:
        """Research eligibility only; route executability remains independently false."""
        return self.observation_complete and self.policy_complete

    @property
    def executable(self) -> bool:
        return False

    @property
    def blockers(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.input_blockers, *self.policy_blockers,
                                   *self.holds)))

    def as_dict(self) -> dict:
        return {
            "mode": f"{self.route_id}_EVIDENCE_BOUNDED_ASSESSMENT",
            "route_id": self.route_id, "observation_id": self.observation_id,
            "direction": self.direction, "at_utc": self.at_utc.isoformat(),
            "session_window": self.session_window, "facts": dict(self.facts),
            "input_blockers": list(self.input_blockers),
            "policy_blockers": list(self.policy_blockers),
            "holds": list(self.holds), "blockers": list(self.blockers),
            "entry_reference": (None if self.entry_reference is None
                                else str(self.entry_reference)),
            "structural_extreme": (None if self.structural_extreme is None
                                   else str(self.structural_extreme)),
            "observation_complete": self.observation_complete,
            "policy_complete": self.policy_complete, "eligible": self.eligible,
            "executable": False, "signals": [],
        }


class Model2RouteEvaluator:
    """Shared evaluator shell; subclasses retain distinct route rules."""
    route_id = ""

    def __init__(self, policies: PolicyPorts | None = None):
        self.policies = policies if policies is not None else PolicyPorts(
            research_id=self.route_id)
        if not isinstance(self.policies, PolicyPorts) or \
                self.policies.research_id != self.route_id:
            raise ValueError(f"Expected explicit {self.route_id} policy ports")

    @staticmethod
    def _session(at_utc: datetime) -> str:
        if time_utils.NY_TZ is None:
            return ""
        return model2_sessions.session_key_at(time_utils.utc_to_ny(at_utc))

    def evaluate(self, candidate: Model2RouteCandidate | None, quote: Quote,
                 context: RouteContextEvidence | None) -> RouteAssessment:
        if not isinstance(quote, Quote):
            raise ValueError("Typed quote required")
        input_blockers: list[str] = []
        facts: list[tuple[str, bool]] = []
        window = self._session(quote.at_utc)
        if not window:
            input_blockers.append("outside_session_window")
        if candidate is None:
            return self._result(None, quote, window, (),
                                ("no_stage2_candidate",), (), None, None)
        if candidate.route_id != self.route_id:
            raise ValueError("Candidate belongs to another Model 2 route")
        if candidate.asset != quote.asset or quote.at_utc < candidate.observed_at_utc:
            raise ValueError("Wrong asset or quote older than candidate snapshot")
        if quote.at_utc == candidate.observed_at_utc:
            input_blockers.append("retracement_not_strictly_after_known_candidate")
        if candidate.locked:
            input_blockers.append("narrative_locked")
        input_blockers.extend(f"stage2_hold:{reason}" for reason in candidate.stage2_blockers
                              if reason in _HARD_STAGE2_BLOCKERS)
        if candidate.cisd_at_utc is None:
            input_blockers.append("P_CISD_not_observed")
        facts.append(("P_CISD_observed", candidate.cisd_at_utc is not None))

        if context is None:
            input_blockers.append("causal_context_missing")
        elif not context.available(candidate.asset, quote.at_utc):
            input_blockers.append("causal_context_unavailable_or_stale")
        else:
            reference = self._context_reference(candidate)
            correct_half = (reference < context.eq if candidate.direction == "buy"
                            else reference > context.eq)
            facts.append(("buy_discount_or_sell_premium", correct_half))
            if not correct_half:
                input_blockers.append("location_not_in_directional_range_half")
            destinations = dict(context.destination_prices)
            has_destination = any(
                price > reference if candidate.direction == "buy" else price < reference
                for price in destinations.values())
            facts.append(("opposing_destination_available", has_destination))
            if not has_destination:
                input_blockers.append("missing_opposing_prior_day_destination")

        opposing_ok = (candidate.opposing_gap is not None
                       and candidate.opposing_gap.timeframe == "M5"
                       and candidate.opposing_gap.direction ==
                       _opposite_gap_direction(candidate.direction)
                       and candidate.opposing_gap.known_at <= candidate.purge_closed_at_utc)
        facts.append(("causal_opposing_M5_gap", opposing_ok))
        if not opposing_ok:
            input_blockers.append("missing_or_invalid_opposing_M5_gap")

        self._route_checks(candidate, quote, facts, input_blockers)
        policy = self.policies.blockers(candidate, quote)
        return self._result(candidate, quote, window, tuple(facts),
                            tuple(dict.fromkeys(input_blockers)), policy,
                            self._entry_reference(candidate),
                            candidate.structural_extreme)

    def _result(self, candidate, quote, window, facts, input_blockers,
                policy_blockers, entry, extreme):
        holds = tuple(dict.fromkeys((
            *execution_blockers(), f"route_contract_non_executable:{self.route_id}",
            "complete_model2_production_release_not_granted",
        )))
        return RouteAssessment(
            self.route_id, None if candidate is None else candidate.observation_id,
            None if candidate is None else candidate.direction, quote.at_utc,
            window, tuple(facts), tuple(input_blockers), tuple(policy_blockers),
            holds, entry, extreme)

    def _context_reference(self, candidate: Model2RouteCandidate) -> Decimal:
        if candidate.location is None:
            return candidate.original_p
        return ((candidate.location.lower + candidate.location.upper)
                / Decimal("2"))

    def _entry_reference(self, candidate: Model2RouteCandidate) -> Decimal | None:
        # ER01 has a source-supported exact P. Gap routes deliberately do not
        # choose midpoint/edge; their executable price remains an explicit D10 input.
        return candidate.original_p if self.route_id == "ER01" else None

    def _route_checks(self, candidate, quote, facts, blockers):
        raise NotImplementedError

    def submit_candidate(self, candidate, quote, context):
        assessment = self.evaluate(candidate, quote, context)
        raise ValueError(
            f"{self.route_id} remains non-executable: " + "; ".join(assessment.blockers))


class ER01CompleteEvaluator(Model2RouteEvaluator):
    route_id = "ER01"

    def _route_checks(self, candidate, quote, facts, blockers):
        location_ok = candidate.location is not None and \
            candidate.location.role == "ORIGINAL_P" and \
            candidate.location.lower == candidate.original_p == candidate.location.upper
        facts.append(("immutable_original_P", location_ok))
        if not location_ok:
            blockers.append("immutable_original_P_missing_or_rebased")
            return
        returned = candidate.location.intersects(quote)
        facts.extend((("bid_at_or_below_P", quote.bid <= candidate.original_p),
                      ("ask_at_or_above_P", quote.ask >= candidate.original_p),
                      ("quote_interval_contains_P", returned)))
        if not returned:
            blockers.append("no_subsequent_original_P_retracement")


class ER02CompleteEvaluator(Model2RouteEvaluator):
    route_id = "ER02"

    def _route_checks(self, candidate, quote, facts, blockers):
        location = candidate.location
        gap_ok = location is not None and location.role == "DIRECTIONAL_FVG"
        facts.append(("selected_directional_FVG_supplied", gap_ok))
        if not gap_ok:
            blockers.append("selected_directional_FVG_missing")
            return
        direction_ok = (location.direction == _directional_gap_direction(candidate.direction)
                        and candidate.cisd_at_utc is not None
                        and location.known_at_utc >= candidate.cisd_at_utc)
        facts.append(("selected_gap_known_after_P_CISD", direction_ok))
        if not direction_ok:
            blockers.append("directional_FVG_precedes_P_CISD")
        returned = quote.at_utc > location.known_at_utc and location.intersects(quote)
        facts.append(("subsequent_directional_FVG_retracement", returned))
        if not returned:
            blockers.append("no_causal_directional_FVG_retracement")


class ER03CompleteEvaluator(Model2RouteEvaluator):
    route_id = "ER03"

    def _route_checks(self, candidate, quote, facts, blockers):
        location = candidate.location
        gap_ok = location is not None and location.role == "INVERSION_FVG"
        facts.append(("selected_inversion_FVG_supplied", gap_ok))
        if not gap_ok:
            blockers.append("selected_inversion_FVG_missing")
            return
        close = candidate.g_validation_close
        clearance = candidate.g_cleared_at_utc
        far_g_valid = close is not None and clearance is not None and (
            close > location.upper if candidate.direction == "buy"
            else close < location.lower)
        facts.append(("completed_close_beyond_selected_far_G", far_g_valid))
        if not far_g_valid:
            blockers.append("far_G_completed_close_not_validated")
        returned = clearance is not None and quote.at_utc > clearance and \
            quote.at_utc > location.known_at_utc and location.intersects(quote)
        facts.append(("later_inversion_area_retracement", returned))
        if not returned:
            blockers.append("no_causal_post_G_inversion_retracement")


@dataclass(frozen=True)
class SuppliedRoutePlanInputs:
    """Explicit D09/D10/D11/D18 outputs; no selector or broker fact is inferred."""
    known_at_utc: datetime
    entry_price: Decimal
    stop_price: Decimal
    target_price: Decimal
    allocation: Decimal
    fixed_cost: Decimal
    cost_per_quantity: Decimal
    order_type: str
    trigger_side: str
    expires_at_utc: datetime
    source: str

    def __post_init__(self):
        utc(self.known_at_utc); utc(self.expires_at_utc); identity(self.source)
        if self.expires_at_utc <= self.known_at_utc:
            raise ValueError("Supplied route order is already expired")
        for name in ("entry_price", "stop_price", "target_price", "allocation"):
            object.__setattr__(self, name, number(getattr(self, name), positive=True))
        for name in ("fixed_cost", "cost_per_quantity"):
            object.__setattr__(self, name, number(getattr(self, name), nonnegative=True))
        if self.order_type not in {"LIMIT", "MARKET"} or self.trigger_side not in {"bid", "ask"}:
            raise ValueError("Explicit order and trigger side required")


@dataclass(frozen=True)
class HeldRoutePlan:
    assessment: RouteAssessment
    plan: SimulationOrderPlan | None
    blockers: tuple[str, ...]

    @property
    def draft_complete(self) -> bool:
        return self.plan is not None

    @property
    def executable(self) -> bool:
        return False

    def as_dict(self) -> dict:
        return {
            "mode": f"{self.assessment.route_id}_HELD_ROUTE_DRAFT",
            "assessment": self.assessment.as_dict(),
            "plan": None if self.plan is None else self.plan.as_dict(),
            "blockers": list(self.blockers), "draft_complete": self.draft_complete,
            "executable": False, "submit_events": [],
        }


class CompleteRoutePlanner:
    """Build a held buy/sell draft from explicit supplied prices and costs."""
    def __init__(self, contract: LinearContract):
        if not isinstance(contract, LinearContract):
            raise ValueError("Explicit linear contract required")
        self.contract = contract

    def plan(self, *, assessment: RouteAssessment,
             inputs: SuppliedRoutePlanInputs | None, narrative_id: str,
             order_id: str) -> HeldRoutePlan:
        if not isinstance(assessment, RouteAssessment):
            raise ValueError("Typed route assessment required")
        identity(narrative_id); identity(order_id)
        blockers = list(assessment.blockers)
        if not assessment.observation_complete:
            return HeldRoutePlan(assessment, None, tuple(blockers))
        if inputs is None:
            return HeldRoutePlan(
                assessment, None,
                tuple(dict.fromkeys(blockers + [
                    "missing_explicit_D09_D10_D11_D18_plan_inputs"])))
        if not isinstance(inputs, SuppliedRoutePlanInputs):
            raise ValueError("Typed supplied route plan inputs required")
        if inputs.known_at_utc > assessment.at_utc:
            return HeldRoutePlan(
                assessment, None,
                tuple(dict.fromkeys(blockers + ["future_route_plan_inputs"])))
        try:
            entry = self.contract.price(inputs.entry_price)
            stop = self.contract.price(inputs.stop_price)
            target = self.contract.price(inputs.target_price)
            sizing = (size_long if assessment.direction == "buy" else size_short)(
                self.contract, entry=entry, stop=stop, budget=inputs.allocation,
                fixed_cost=inputs.fixed_cost,
                cost_per_quantity=inputs.cost_per_quantity)
        except ValueError as exc:
            return HeldRoutePlan(
                assessment, None,
                tuple(dict.fromkeys(blockers + [f"supplied_plan_invalid:{type(exc).__name__}"])))
        if sizing is None:
            return HeldRoutePlan(
                assessment, None,
                tuple(dict.fromkeys(blockers + ["size_below_minimum_or_over_budget"])))
        execution = ExecutionTerms(
            entry, inputs.order_type, inputs.trigger_side, inputs.expires_at_utc,
            f"{assessment.route_id}:explicit-lifetime",
            f"{assessment.route_id}:explicit-target")
        plan = SimulationOrderPlan(
            self.contract.asset, narrative_id, order_id, assessment.at_utc,
            inputs.source, sizing.quantity, entry, stop, target,
            inputs.allocation,
            inputs.fixed_cost + sizing.quantity * inputs.cost_per_quantity,
            execution, assessment.direction)
        return HeldRoutePlan(assessment, plan, tuple(dict.fromkeys(blockers)))


@dataclass(frozen=True)
class RouteLifecycleEvent:
    event_id: str
    at_utc: datetime
    kind: str
    source: str

    def __post_init__(self):
        identity(self.event_id); identity(self.source); utc(self.at_utc)
        if self.kind not in {
            "confirm", "invalidate", "submit", "partial_fill", "full_fill",
            "partial_exit", "protection_requested", "protection_applied",
            "protection_rejected", "position_closed", "cancel", "expire",
            "destination_reached", "origin_breached",
        }:
            raise ValueError("Unsupported explicit route lifecycle event")


@dataclass
class RouteLifecycle:
    """Separate event-sourced lifecycle per route/direction; no trigger detector."""
    route_id: str
    direction: str
    state: str = "OBSERVED"
    events: dict[str, RouteLifecycleEvent] = field(default_factory=dict)
    last_at_utc: datetime | None = None

    def __post_init__(self):
        if self.route_id not in _ROUTE_IDS or self.direction not in {"buy", "sell"}:
            raise ValueError("Invalid route lifecycle identity")

    def apply(self, event: RouteLifecycleEvent) -> bool:
        if not isinstance(event, RouteLifecycleEvent):
            raise ValueError("Typed route lifecycle event required")
        existing = self.events.get(event.event_id)
        if existing is not None:
            if existing != event:
                raise ValueError("Conflicting route lifecycle event identity")
            return False
        if self.last_at_utc is not None and event.at_utc < self.last_at_utc:
            raise ValueError("Route lifecycle event chronology regresses")
        if self.state in _TERMINAL_STATES:
            raise ValueError("Terminal route lifecycle cannot transition")
        transitions = {
            "confirm": ({"OBSERVED"}, "CONFIRMED"),
            "submit": ({"CONFIRMED"}, "ORDER_PENDING"),
            "partial_fill": ({"ORDER_PENDING", "PARTIALLY_FILLED"}, "PARTIALLY_FILLED"),
            "full_fill": ({"ORDER_PENDING", "PARTIALLY_FILLED"}, "OPEN"),
            "partial_exit": ({"OPEN", "PROTECTED"}, "PARTIAL_EXITED"),
            "protection_requested": ({"PARTIAL_EXITED"}, "PROTECTION_PENDING"),
            "protection_applied": ({"PROTECTION_PENDING"}, "PROTECTED"),
            "protection_rejected": ({"PROTECTION_PENDING"}, "PARTIAL_EXITED"),
            "position_closed": ({"OPEN", "PARTIAL_EXITED", "PROTECTED"}, "CLOSED"),
            "cancel": ({"ORDER_PENDING", "PARTIALLY_FILLED"}, "EXPIRED"),
            "expire": ({"CONFIRMED", "ORDER_PENDING", "PARTIALLY_FILLED"}, "EXPIRED"),
            "destination_reached": ({"CONFIRMED", "ORDER_PENDING", "PARTIALLY_FILLED", "OPEN",
                                     "PARTIAL_EXITED", "PROTECTION_PENDING", "PROTECTED", "CLOSED"},
                                    "RESOLVED"),
            "origin_breached": ({"OBSERVED", "CONFIRMED", "ORDER_PENDING", "PARTIALLY_FILLED", "OPEN",
                                 "PARTIAL_EXITED", "PROTECTION_PENDING", "PROTECTED", "CLOSED"},
                                "RESOLVED"),
            "invalidate": ({"OBSERVED", "CONFIRMED", "ORDER_PENDING"}, "INVALIDATED"),
        }
        allowed, target = transitions[event.kind]
        if self.state not in allowed:
            raise ValueError(f"Invalid {self.route_id} lifecycle transition: {self.state}->{event.kind}")
        # Expiry/cancel ends only the unfilled remainder. A partial fill leaves an
        # actual position to manage and therefore cannot become a flat terminal
        # state merely because the order remainder is gone.
        if event.kind in {"cancel", "expire"} and self.state == "PARTIALLY_FILLED":
            target = "OPEN"
        self.state = target
        self.events[event.event_id] = event
        self.last_at_utc = event.at_utc
        return True


__all__ = [
    "RouteLocationEvidence", "RouteContextEvidence", "Model2RouteCandidate",
    "candidate_from_stage2", "RouteAssessment", "Model2RouteEvaluator",
    "ER01CompleteEvaluator", "ER02CompleteEvaluator", "ER03CompleteEvaluator",
    "SuppliedRoutePlanInputs", "HeldRoutePlan", "CompleteRoutePlanner",
    "RouteLifecycleEvent", "RouteLifecycle",
]
