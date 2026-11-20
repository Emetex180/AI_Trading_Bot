"""Pure Stage 3 contracts. No settings, broker, database or execution imports.

Prices/cash are Decimal; timestamps are naive true UTC, matching Stage 2.
Policy ports express missing rule meaning, not a production approval switch.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from typing import Callable


def utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is not None:
        raise ValueError("Expected a naive true-UTC datetime")
    return value


def number(value, *, positive=False, nonnegative=False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Expected a finite decimal") from exc
    if not result.is_finite() or (positive and result <= 0) or (nonnegative and result < 0):
        raise ValueError("Invalid decimal value")
    return result


def identity(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("An explicit identity/provenance is required")
    return value


@dataclass(frozen=True)
class Quote:
    asset: str
    at_utc: datetime
    bid: Decimal
    ask: Decimal
    source: str

    def __post_init__(self):
        identity(self.asset)
        identity(self.source)
        utc(self.at_utc)
        object.__setattr__(self, "bid", number(self.bid, positive=True))
        object.__setattr__(self, "ask", number(self.ask, positive=True))
        if self.ask < self.bid:
            raise ValueError("Crossed bid/ask quote")


@dataclass(frozen=True)
class LinearContract:
    """Explicit linear, margin-style cash-P&L fixture/input contract.

    cash_per_price_unit is in account currency for one unit of quantity.
    It must be supplied, not guessed from symbol digits or broker leverage.
    Nonlinear contracts, changing FX valuations, funding and margin selection
    need separate supplied policies; this class does not claim to model them.
    """
    asset: str
    currency: str
    tick_size: Decimal
    quantity_min: Decimal
    quantity_step: Decimal
    quantity_max: Decimal
    cash_per_price_unit: Decimal
    source: str

    def __post_init__(self):
        for value in (self.asset, self.currency, self.source):
            identity(value)
        for name in ("tick_size", "quantity_min", "quantity_step", "quantity_max", "cash_per_price_unit"):
            object.__setattr__(self, name, number(getattr(self, name), positive=True))
        if self.quantity_max < self.quantity_min or self.quantity_min % self.quantity_step:
            raise ValueError("Unsupported quantity bounds/grid")

    def price(self, value) -> Decimal:
        value = number(value, positive=True)
        if value % self.tick_size:
            raise ValueError("Price is off the supplied tick grid")
        return value

    def quantity(self, value, *, order=False) -> Decimal:
        value = number(value, positive=True)
        if value % self.quantity_step or (order and not self.quantity_min <= value <= self.quantity_max):
            raise ValueError("Quantity is outside the supplied grid/bounds")
        return value

    def as_dict(self) -> dict:
        return {name: str(getattr(self, name)) for name in self.__dataclass_fields__}


@dataclass(frozen=True)
class ExecutionTerms:
    """Explicit planner outputs, not selected defaults or a fill model."""
    original_p: Decimal
    order_type: str
    trigger_side: str
    expires_at: datetime | None
    lifetime_reference: str
    target_reference: str

    def __post_init__(self):
        object.__setattr__(self, "original_p", number(self.original_p, positive=True))
        if self.order_type not in {"LIMIT", "MARKET"} or self.trigger_side not in {"bid", "ask"}:
            raise ValueError("Unsupported explicit order/trigger contract")
        if self.expires_at is not None:
            utc(self.expires_at)
        identity(self.lifetime_reference)
        identity(self.target_reference)

    def as_dict(self):
        return dict(original_p=str(self.original_p), order_type=self.order_type,
                    trigger_side=self.trigger_side,
                    expires_at=None if self.expires_at is None else self.expires_at.isoformat(),
                    lifetime_reference=self.lifetime_reference, target_reference=self.target_reference)

    @classmethod
    def from_dict(cls, row):
        row = dict(row)
        if row.get("expires_at") is not None:
            row["expires_at"] = datetime.fromisoformat(row["expires_at"])
        return cls(**row)


@dataclass(frozen=True)
class SimulationOrderPlan:
    """Typed handoff from a supplied route plan, never a production Signal.

    Every price, amount and cost allowance is required. Direction is explicit so
    the same simulation ledger can account for bullish and bearish Model 2
    routes without mirroring prices implicitly. No strategy selection or approval
    is implied; instrument grid/budget validation happens at submit.
    """
    asset: str
    narrative_id: str
    order_id: str
    known_at: datetime
    source: str
    quantity: Decimal
    entry_reference: Decimal
    stop_price: Decimal
    target_price: Decimal
    allocation: Decimal
    cost_allowance: Decimal
    execution: ExecutionTerms | None = None
    direction: str = "buy"

    def __post_init__(self):
        for value in (self.asset, self.narrative_id, self.order_id, self.source):
            identity(value)
        if self.direction not in {"buy", "sell"}:
            raise ValueError("Plan direction must be buy or sell")
        utc(self.known_at)
        for name in ("quantity", "entry_reference", "stop_price", "target_price", "allocation"):
            object.__setattr__(self, name, number(getattr(self, name), positive=True))
        object.__setattr__(self, "cost_allowance", number(self.cost_allowance, nonnegative=True))
        valid_geometry = (
            self.stop_price < self.entry_reference < self.target_price
            if self.direction == "buy"
            else self.target_price < self.entry_reference < self.stop_price
        )
        if not valid_geometry:
            raise ValueError(f"Explicit {self.direction} plan geometry is invalid")
        if self.execution is not None:
            if not isinstance(self.execution, ExecutionTerms):
                raise ValueError("Expected typed execution terms")
            if self.execution.original_p != self.entry_reference:
                raise ValueError("Original P/execution reference must remain the plan entry reference")
            if self.execution.expires_at is not None and self.execution.expires_at <= self.known_at:
                raise ValueError("Plan is already expired at its known-at time")

    def as_dict(self):
        row = {name: (value.isoformat() if isinstance(value, datetime) else
                      str(value) if isinstance(value, Decimal) else value)
               for name in self.__dataclass_fields__
               for value in [getattr(self, name)] if name != "execution"}
        row["execution"] = None if self.execution is None else self.execution.as_dict()
        return row


@dataclass(frozen=True)
class SizeEstimate:
    quantity: Decimal
    estimated_loss: Decimal


def size_long(contract: LinearContract, *, entry, stop, budget, fixed_cost, cost_per_quantity) -> SizeEstimate | None:
    """Arithmetic only: supplied long prices, budget and explicit cost model.

    No price, stop, percentage or cost is selected. Rounds quantity down to the
    supplied grid. An adverse actual fill can exceed the estimate. No margin,
    news, portfolio, or strategy approval is implied by a positive estimate.
    """
    entry, stop = contract.price(entry), contract.price(stop)
    budget = number(budget, positive=True)
    fixed_cost = number(fixed_cost, nonnegative=True)
    cost_per_quantity = number(cost_per_quantity, nonnegative=True)
    if stop >= entry:
        raise ValueError("Long sizing requires a stop below entry")
    per_unit = (entry - stop) * contract.cash_per_price_unit + cost_per_quantity
    available = budget - fixed_cost
    if available <= 0:
        return None
    raw = min(available / per_unit, contract.quantity_max)
    quantity = (raw / contract.quantity_step).to_integral_value(rounding=ROUND_FLOOR) * contract.quantity_step
    if quantity < contract.quantity_min:
        return None
    return SizeEstimate(quantity, quantity * per_unit + fixed_cost)


def size_short(contract: LinearContract, *, entry, stop, budget, fixed_cost,
               cost_per_quantity) -> SizeEstimate | None:
    """Arithmetic only: supplied short prices, budget and explicit cost model."""
    entry, stop = contract.price(entry), contract.price(stop)
    if stop <= entry:
        raise ValueError("Short sizing requires a stop above entry")
    return _size_distance(
        contract, distance=stop - entry, budget=budget, fixed_cost=fixed_cost,
        cost_per_quantity=cost_per_quantity)


def _size_distance(contract: LinearContract, *, distance, budget, fixed_cost,
                   cost_per_quantity) -> SizeEstimate | None:
    distance = number(distance, positive=True)
    budget = number(budget, positive=True)
    fixed_cost = number(fixed_cost, nonnegative=True)
    cost_per_quantity = number(cost_per_quantity, nonnegative=True)
    per_unit = distance * contract.cash_per_price_unit + cost_per_quantity
    available = budget - fixed_cost
    if available <= 0:
        return None
    raw = min(available / per_unit, contract.quantity_max)
    quantity = (raw / contract.quantity_step).to_integral_value(
        rounding=ROUND_FLOOR) * contract.quantity_step
    if quantity < contract.quantity_min:
        return None
    return SizeEstimate(quantity, quantity * per_unit + fixed_cost)


# Active dependency ports, not invented default trading predicates.  The three
# routes share lifecycle dependencies but retain their distinct evidence-backed
# confirmation boundary.  An unresolved boundary is never treated as optional.
_COMMON_ROUTE_BOUNDARIES = (
    ("context", "D05/D15.d: causal bias/range/context"),
    ("references", "D06/D07: gap/level selection and availability"),
    ("calendar", "D08: calendar and event-boundary semantics"),
    ("entry", "D10: exact quote/order/touch/expiry contract"),
    ("initial_stop", "D09: structural anchor/freeze/allowance"),
    ("target", "D11: target selection/freeze/completion"),
    ("partials", "D12: contact/quantity/repeat/full exit"),
    ("protection", "D13: swing/range/cost/timing/fallback"),
    ("lifecycle", "D14: failure/revalidation/lock/reset"),
    ("news", "D15.a,c: news and unavailable calendar policy"),
    ("ownership", "D16: same-asset origin/order ownership"),
    ("sizing", "D18: budget/cost/quantity/exposure policy"),
)

ER01_BOUNDARIES = (
    ("confirmation", "D01.a/D02.a,c/D04.a-c: ER01 pre-G and post-G/pre-D P permission; G/D/additional-FVG/MSS matrix"),
) + _COMMON_ROUTE_BOUNDARIES
ER02_BOUNDARIES = (
    ("confirmation", "D04.a-c/D06.a-c,e/D08.c: ER02 G/D/MSS matrix; directional-gap construction/selection and A1/A2 scope"),
) + _COMMON_ROUTE_BOUNDARIES
ER03_BOUNDARIES = (
    ("confirmation", "D02.b,c/D04.a-c/D06.a-c/D14.a,b: ER03 pre-D permission; D/additional-FVG/MSS and inversion validity/lifetime"),
) + _COMMON_ROUTE_BOUNDARIES

_ROUTE_BOUNDARIES = {
    "ER01": ER01_BOUNDARIES,
    "ER02": ER02_BOUNDARIES,
    "ER03": ER03_BOUNDARIES,
}


def route_boundaries(research_id: str) -> tuple[tuple[str, str], ...]:
    """Return the exact unresolved decision ports for an implemented route."""
    try:
        return _ROUTE_BOUNDARIES[research_id]
    except KeyError as exc:
        raise ValueError("Unknown Stage 3 route contract") from exc


@dataclass(frozen=True)
class RouteContract:
    """Evidence-closed route facts plus explicit unresolved execution ports."""
    research_id: str
    location: str
    supported_rules: tuple[str, ...]
    boundaries: tuple[tuple[str, str], ...]

    def __post_init__(self):
        if self.research_id not in _ROUTE_BOUNDARIES:
            raise ValueError("Unknown Stage 3 route contract")
        identity(self.location)
        object.__setattr__(self, "supported_rules", tuple(self.supported_rules))
        object.__setattr__(self, "boundaries", tuple(self.boundaries))
        if self.boundaries != route_boundaries(self.research_id):
            raise ValueError("Route boundaries do not match the evidence contract")
        if not self.supported_rules or any(not isinstance(rule, str) or not rule for rule in self.supported_rules):
            raise ValueError("Route contract needs supported evidence rules")

    @property
    def executable(self) -> bool:
        return False

    @property
    def blockers(self) -> tuple[str, ...]:
        return tuple(f"unresolved:{key}:{decision}" for key, decision in self.boundaries)

    def as_dict(self) -> dict:
        return dict(research_id=self.research_id, location=self.location,
                    supported_rules=list(self.supported_rules), blockers=list(self.blockers),
                    executable=False)


_ROUTE_CONTRACTS = {
    "ER01": RouteContract("ER01", "original_P", (
        "D04/UD-02: original directional P-CISD is a shared completed-close prerequisite",
        "D10/S11: immutable original P is the intended opening-entry reference",
        "D04/UD-02: one close may satisfy multiple observations without a fabricated wait candle",
        "D10/S06: contact before required information is available cannot be backfilled as a later return",
        # ER01 restricted-profile closures, 2026-11-14. Authority labels and transcript citations
        # are recorded in research/model_2_reconstruction/er01_closure_recovery_2026-11-14.md.
        # Every line is profile-scoped evidence or operator policy; none is a route release.
        "ER01 profile D01.a: OPERATOR-POLICY 2026-11-12 — a return to original P before completed far-G clearance is ineligible for this profile; a deliberate restriction, not a universal instructor rule",
        "ER01 profile D05.c: SOURCE-CONFIRMED — long location must be below the selected known range EQ (V09 02:28-02:34, V14 10:17-10:22, V16 10:59-11:03); equality is not discount",
        "ER01 profile D05.d: OPERATOR-POLICY 2026-11-12 — context is timestamped outcome-blind human annotation; profile/DXY/seasonality are recorded confluence only and cannot create or veto a setup",
        "ER01 profile D05.a: SOURCE-CONFIRMED — narrative direction follows the purged side, sell-side purged is bullish and buy-side purged is bearish (V14 06:11-06:19), framed weekly then daily (V07 16:32-17:02)",
        "ER01 profile D05.b: SOURCE-CONFIRMED — a purge-defined range needs a low after purging sell-side and a high after purging buy-side liquidity (V08 02:50-04:29) and is not replaced until either extreme is taken out (V17 21:21-22:28)",
        "ER01 profile D06.b: SOURCE-CONFIRMED — the opposing M5 inefficiency must exist before the purge, may be hosted by the immediate purge candle, carries no hard seven-candle maximum and may be very small (V14 03:23-03:58); generating polarity is CB for long / BC for short (V05 16:01-17:18)",
        "ER01 profile D04: SOURCE-CONFIRMED — MSS is taught as higher-probability confluence with no fixed timeframe (V09 07:00-07:31) and the instructor declines a model from these teachings (V14 12:38-13:12); no operator-added FVG or MSS filter is adopted for this profile and the instructor absence verdict stays open",
        "ER01 profile D07.a: SOURCE-CONFIRMED — unused session liquidity is consumed only by trading beyond the exact extreme (V04 25:25-25:47); the first qualifying purge identity survives later deeper candles (V14 05:28-06:05)",
        "ER01 profile D08: SOURCE-CONFIRMED — purge and entry are session-bound while original CISD may complete outside (V06 19:48-20:27, 27:04-27:29); V16 literal 06:30-06:40 bars are geometry evidence only",
        "ER01 profile D09: SOURCE-CONFIRMED — the developed long stop sits below the low that took out the session liquidity (V14 13:28-13:46); the spread-driven allowance wording is not a portable pip constant (V16 15:08-15:47)",
        "ER01 profile D10: OPERATOR-POLICY 2026-11-12 — LIMIT buy at immutable original P on the ask side, activated only once every required confirmation is causally known, first strictly subsequent eligible quote, explicit fills only, expiry at the initial eligible entry-window close, no replacement/retry/re-entry",
        "ER01 profile D11: SOURCE-CONFIRMED — exits must use previous-day liquidity while framing may use same-day (V01 57:37-57:52), same-day-created liquidity is not a preferred target (V13 13:48-14:00), nearest means price distance, and a daily-zone destination may coexist with a nearer ordinary level (V13 19:17-19:36, V14 17:38-18:08)",
        "ER01 profile D12: SOURCE-CONFIRMED — a retest of the daily key level after a pullback can justify another partial and multiple failed trials at that level can justify a full exit, with no count or threshold adopted (V15 01:19-01:54, V16 01:38-03:17)",
        "ER01 profile D13: SOURCE-CONFIRMED — illustrated post-objective management range runs from the setup-initiating low to the highest high made after price reached into the opposing daily key level, with protection below that range's 50% at the nearest swing low (V15 01:57-06:08); illustrated characteristics, not an adopted detector",
        "ER01 profile D14: SOURCE-CONFIRMED — the narrative resolves only when the frozen destination is delivered or the setup-initiating low is revisited (V15 07:45-08:33, 20:46-22:24); a CISD hold is illustrated by no later body close back below the CISD level (V16 13:44-14:44)",
        "ER01 profile D15: SOURCE-CONFIRMED — named heavy news is FOMC/NFP/CPI/PPI with a wait preference when flat and partials plus secured break-even when holding (V17 14:27-17:11, V06 03:45-04:16); no numeric blackout window is sourced",
        "ER01 profile D16: OPERATOR-POLICY 2026-11-12 — ER01 owns the executable opportunity; coincident associated-D, directional-gap or inversion-area matches stay diagnostic tags; one narrative keyed by ruleset, asset, direction, originating liquidity identity, first qualifying purge close and immutable original P permits one submitted entry order",
        "ER01 profile D18: OPERATOR-POLICY 2026-11-12 — one narrative budget of 1% of contemporaneous account equity, fully reserved for the single initial order; no released-risk reuse; no additional minimum net-R filter; one active narrative",
    ), ER01_BOUNDARIES),
    "ER02": RouteContract("ER02", "selected_directional_gap", (
        "D04/UD-03: the selected directional FVG must be confirmed and causally available",
        "D04/UD-02: original directional P-CISD remains a shared prerequisite",
        "D10/S06: the eligible retracement must follow availability and cannot be backfilled",
        "D10/S11: a directional gap is an entry area, not an evidence-backed midpoint or edge price",
    ), ER02_BOUNDARIES),
    "ER03": RouteContract("ER03", "validated_inversion_gap", (
        "D04/UD-04: inversion validation requires a completed close beyond selected far G",
        "D04/UD-05: G clearance is validation, not entry authorization",
        "D04/UD-02: original directional P-CISD remains a shared prerequisite",
        "D10/S06: a later eligible inversion-area return cannot be backfilled",
    ), ER03_BOUNDARIES),
}


def route_contract(research_id: str) -> RouteContract:
    """Read-only evidence closure for ER01, ER02 or ER03."""
    try:
        return _ROUTE_CONTRACTS[research_id]
    except KeyError as exc:
        raise ValueError("Unknown Stage 3 route contract") from exc


@dataclass(frozen=True)
class SharedDecisionContract:
    """Supported boundary and still-open fields for one shared D decision.

    Evidence references identify why the supported statements are safe and why
    the remaining fields cannot be guessed.  A partial contract is never an
    executable policy implementation.
    """
    decision_id: str
    supported_rules: tuple[str, ...]
    unresolved_subfields: tuple[str, ...]
    evidence: tuple[str, ...]
    approval_owner: str
    resolved_subfields: tuple[str, ...] = ()

    def __post_init__(self):
        if self.decision_id not in _SHARED_DECISION_IDS:
            raise ValueError("Unknown shared Model 2 decision")
        for name in ("supported_rules", "unresolved_subfields", "evidence", "resolved_subfields"):
            values = tuple(getattr(self, name))
            if any(not isinstance(value, str) or not value for value in values):
                raise ValueError("Decision contract entries need explicit text")
            object.__setattr__(self, name, values)
        identity(self.approval_owner)
        if not self.supported_rules or not self.unresolved_subfields or not self.evidence:
            raise ValueError("Shared decision closure must retain evidence and open fields")

    @property
    def complete(self) -> bool:
        return False

    @property
    def blockers(self) -> tuple[str, ...]:
        return tuple(f"unresolved:{field}" for field in self.unresolved_subfields)

    def as_dict(self) -> dict:
        return dict(decision_id=self.decision_id, supported_rules=list(self.supported_rules),
                    resolved_subfields=list(self.resolved_subfields),
                    unresolved_subfields=list(self.unresolved_subfields),
                    evidence=list(self.evidence), approval_owner=self.approval_owner,
                    complete=False)


_SHARED_DECISION_IDS = (
    "D05", "D06", "D07", "D08", "D09", "D10", "D11",
    "D12", "D13", "D14", "D15", "D16", "D18",
)

_SHARED_DECISION_CONTRACTS = {
    "D05": SharedDecisionContract("D05", (
        "Long entries use discount and short entries use premium in the selected known range",
        "EQ is the mathematical midpoint; a smaller fractal does not automatically replace an intact governing range",
    ), ("D05.a", "D05.b", "D05.c", "D05.d"),
       ("V08 02:50-04:29 and 15:05-19:40", "V13 01:43-02:54", "V17 21:21-22:28"), "instructor/operator"),
    "D06": SharedDecisionContract("D06", (
        "The developed opposing gap is M5 and role-specific",
        "ER02 uses a causally available selected directional gap; usually five-to-seven candles is not a hard maximum",
    ), ("D06.a", "D06.b", "D06.c", "D06.d", "D06.e"),
       ("V05 00:25-17:18", "V06 17:00-21:24 and 34:17-34:32", "V14 03:23-07:01", "V17 18:25-19:18"), "instructor/operator/fact"),
    "D07": SharedDecisionContract("D07", (
        "Strict excursion beyond an unused session extreme is the supported consumption reading",
        "The first qualifying M5 purge identity survives a later deeper candle; active references differ from unused inventory",
    ), ("D07.a", "D07.b", "D07.c"),
       ("V04 20:30-23:49 and 25:25-25:47", "V14 04:46-07:01"), "instructor/operator/fact"),
    "D08": SharedDecisionContract("D08", (
        "Use the five New-York-local session windows with DST-aware identity",
        "Purge and entry are session-bound, may span sessions, and original CISD may complete outside a session",
        "Hour-boundary macros are optional confluence rather than a universal gate",
    ), ("D08.a", "D08.b", "D08.c", "D08.d", "D08.e"),
       ("V01 24:17-26:53", "V06 19:48-20:27, 27:11-27:29 and 38:10-38:36", "V14 20:42-21:47", "V17 12:39-14:25"), "instructor/operator/fact"),
    "D09": SharedDecisionContract("D09", (
        "The developed long initial stop is structurally below the relevant liquidity-taking low and spread allowance matters",
        "Execution stop, position closure and narrative resolution are distinct objects",
    ), ("D09.a", "D09.b", "D09.c"),
       ("V14 13:28-14:48", "V16 15:08-15:47", "V15 08:16-09:29 and 14:15-16:12"),
       "instructor/operator/fact", ("D09.d: bounded object separation",)),
    "D10": SharedDecisionContract("D10", (
        "Original P is an intended opening-entry reference and selected gaps are later retracement areas",
        "A pre-activation touch cannot be backfilled; an already valid session-open opportunity need not wait for its entry candle close",
    ), ("D10.a", "D10.b", "D10.c", "D10.d"),
       ("V01 70:14-73:34", "V06 20:21-21:24", "V14 09:08-09:36 and 20:42-21:15"), "instructor/operator/fact"),
    "D11": SharedDecisionContract("D11", (
        "An eligible opposing prior-three-trading-day destination must exist",
        "Basic nearest means price distance; nearer ordinary exits can coexist with farther daily-zone liquidity",
    ), ("D11.a", "D11.b", "D11.c"),
       ("V13 11:50-15:16 and 19:17-21:31", "V14 17:38-18:08"), "instructor/operator/fact"),
    "D12": SharedDecisionContract("D12", (
        "Partial quantity is trader-selected rather than a mandatory 50 or 60 percent",
        "Repeated daily-level management and full exit when a meaningful partial is impractical are taught",
    ), ("D12.a", "D12.b", "D12.c", "D12.d"),
       ("V15 01:07-01:54, 07:45-08:33 and 19:59-20:02", "V16 01:38-03:17"), "instructor/operator/fact"),
    "D13": SharedDecisionContract("D13", (
        "After an executed partial, protect the remainder at entry or beyond even before prior-day liquidity progress",
        "A protection request is distinct from an effective amendment",
    ), ("D13.a", "D13.b", "D13.c", "D13.d"),
       ("V13 19:17-21:31", "V15 01:57-06:08"), "instructor/operator/fact"),
    "D14": SharedDecisionContract("D14", (
        "A narrative can span sessions and outlive a position",
        "After the daily objective, a protective exit does not release the narrative lock; target/extreme resolution requires reassessment",
    ), ("D14.a", "D14.b", "D14.c", "D14.d", "D14.e"),
       ("V14 18:11-21:47", "V15 08:16-09:29, 14:15-16:12 and 20:46-22:24", "V16 13:44-14:44"), "instructor/operator"),
    "D15": SharedDecisionContract("D15", (
        "News awareness, protected holding and wait/reduced-exposure examples coexist without a universal blackout",
        "Seasonality is confluence and intermarket context does not replace the asset's own setup",
    ), ("D15.a", "D15.b", "D15.c", "D15.d"),
       ("V06 00:45-04:16 and 33:09-33:45", "V10 16:10-19:00", "V12 05:15-06:38", "V17 14:27-17:33"), "instructor/operator/fact"),
    "D16": SharedDecisionContract("D16", (
        "Overlapping locations retain separate identities and cannot create duplicate budgets by relabelling",
        "A post-objective asset lock cannot be bypassed with another Model 2 route label",
    ), ("D16.a", "D16.b", "D16.c", "D16.d"),
       ("V04 21:43-22:34", "V14 13:58-14:48 and 18:57-19:54", "V15 14:15-16:12", "V16 13:44-14:44"), "instructor/operator/fact"),
    "D18": SharedDecisionContract("D18", (
        "One narrative risk total is predetermined before engagement",
        "Fully allocated drawdown permits no additional risk and partial profit does not automatically replenish allocation",
    ), ("D18.a", "D18.b", "D18.c", "D18.d"),
       ("V14 13:49-14:48",), "operator/fact"),
}


def shared_decision_contract(decision_id: str) -> SharedDecisionContract:
    """Return the evidence-bounded D05-D16/D18 contract."""
    try:
        return _SHARED_DECISION_CONTRACTS[decision_id]
    except KeyError as exc:
        raise ValueError("Unknown shared Model 2 decision") from exc


def shared_decision_contracts() -> tuple[SharedDecisionContract, ...]:
    return tuple(_SHARED_DECISION_CONTRACTS[key] for key in _SHARED_DECISION_IDS)


@dataclass(frozen=True)
class PolicyVerdict:
    allowed: bool | None
    known_at: datetime
    source: str
    detail: str

    def __post_init__(self):
        utc(self.known_at)
        identity(self.source)
        identity(self.detail)
        if self.allowed is not None and type(self.allowed) is not bool:
            raise ValueError("Policy verdict must be true, false or explicitly unknown")


@dataclass(frozen=True)
class PolicyBinding:
    key: str
    evaluate: Callable[[object, Quote], PolicyVerdict]

    def __post_init__(self):
        known = {key for boundaries in _ROUTE_BOUNDARIES.values() for key, _ in boundaries}
        if self.key not in known or not callable(self.evaluate):
            raise ValueError("Unknown policy port or non-callable implementation")


@dataclass(frozen=True)
class PolicyPorts:
    bindings: tuple[PolicyBinding, ...] = ()
    research_id: str = "ER01"

    def __post_init__(self):
        object.__setattr__(self, "bindings", tuple(self.bindings))
        allowed = dict(route_boundaries(self.research_id))
        if any(not isinstance(item, PolicyBinding) for item in self.bindings):
            raise ValueError("Expected typed policy bindings")
        if any(item.key not in allowed for item in self.bindings):
            raise ValueError("Policy binding does not belong to this route")
        if len({item.key for item in self.bindings}) != len(self.bindings):
            raise ValueError("Duplicate policy port")

    def blockers(self, candidate, quote: Quote) -> tuple[str, ...]:
        supplied = {item.key: item for item in self.bindings}
        reasons = []
        for key, decision in route_boundaries(self.research_id):
            binding = supplied.get(key)
            if binding is None:
                reasons.append(f"unresolved:{key}:{decision}")
                continue
            try:
                verdict = binding.evaluate(candidate, quote)
                if not isinstance(verdict, PolicyVerdict):
                    raise ValueError("Untyped policy result")
                if verdict.known_at > quote.at_utc:
                    reasons.append(f"future_policy:{key}")
                elif verdict.allowed is not True:
                    reasons.append(f"{'unknown' if verdict.allowed is None else 'rejected'}:{key}:{verdict.detail}")
            except Exception as exc:
                # A failing provider cannot silently become permission. Do not
                # expose exception text (potential credentials) to diagnostics.
                reasons.append(f"policy_error:{key}:{type(exc).__name__}")
        return tuple(reasons)
