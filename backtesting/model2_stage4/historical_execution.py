"""Quote-driven restricted ER01 simulation; named assumptions, never venue facts.

Requests and fills/acknowledgements occur on separate ordered quote events.
No execution defaults, production transports, timestamp transforms or run grant.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from trading.model2_stage3 import Quote, SimulationLedger, SimulationOrderPlan
from trading.model2_stage3.contracts import identity, number
from trading.model2_stage3.er01_policy import APPROVED_ER01_POLICY, AnnotatedDailyZone, HistoricalNewsCalendar
from trading.model2_stage3.ledger import LedgerEvent
from .execution import ExecutionCostModel


@dataclass(frozen=True)
class ExecutionScenario:
    scenario_id: str
    entry_price_mode: str
    entry_fraction_per_contact: Decimal
    exit_fraction_per_quote: Decimal
    cancel_ack_delay_ms: int
    exit_delay_ms: int
    protection_ack_delay_ms: int
    protection_accepted: bool
    future_exit_fixed_fee: Decimal
    future_exit_fee_per_quantity: Decimal
    source: str

    def __post_init__(self):
        identity(self.scenario_id)
        identity(self.source)
        if self.entry_price_mode not in {"MISSED", "LIMIT", "ASK_LIMIT_PROTECTED"}:
            raise ValueError("Unsupported named entry scenario")
        for name in ("entry_fraction_per_contact", "exit_fraction_per_quote"):
            value = number(getattr(self, name), positive=True)
            if value > 1:
                raise ValueError("Fill fractions cannot exceed one")
            object.__setattr__(self, name, value)
        for name in ("cancel_ack_delay_ms", "exit_delay_ms", "protection_ack_delay_ms"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ValueError("Explicit nonnegative integer scenario latency required")
        if type(self.protection_accepted) is not bool:
            raise ValueError("Explicit protection acknowledgement scenario required")
        for name in ("future_exit_fixed_fee", "future_exit_fee_per_quantity"):
            object.__setattr__(self, name, number(getattr(self, name), nonnegative=True))


class ER01ExecutionRuntime:
    def __init__(self, scenario: ExecutionScenario, race_policy=None):
        if not isinstance(scenario, ExecutionScenario):
            raise ValueError("Typed named execution scenario required")
        self.scenario = scenario
        self.race_policy = race_policy
        if race_policy is not None:
            from .historical_finance import RacePolicy
            if not isinstance(race_policy, RacePolicy): raise ValueError("Typed explicit race policy required")
        self.contexts = {}
        self.last_key = None
        self.last_quote = None
        self.records = []
        self.blockers = []
        self.counter = 0

    def register(self, plan: SimulationOrderPlan, zone: AnnotatedDailyZone, *, structural_low,
                 window_start_utc):
        if plan.order_id in self.contexts:
            raise ValueError("Narrative/order cannot be registered twice")
        if zone.asset != plan.asset or not zone.available(plan.asset, plan.known_at):
            raise ValueError("Frozen zone unavailable at activation")
        low = number(structural_low, positive=True)
        if not plan.stop_price < low < plan.entry_reference or plan.execution is None:
            raise ValueError("Explicit frozen structural anchor and execution required")
        self.contexts[plan.order_id] = dict(
            plan=plan, zone=zone, low=low, window_start=window_start_utc,
            cancel=None, exits=[], protect=None, visited=False, partial_done=False,
            below_after_partial=False, protected_rejected=False, first_fill_key=None)
        if self.race_policy is not None:
            self.contexts[plan.order_id].update(partial_filled=Decimal("0"), partial_request_id=None, partial_amend=None)

    def _record(self, key, order_id, action, **payload):
        self.counter += 1
        row = dict(index=self.counter, at_utc=key[0].isoformat(), quote_sequence=key[1],
                   order_id=order_id, action=action, scenario_id=self.scenario.scenario_id,
                   source=self.scenario.source, **payload)
        self.records.append(row)
        return row

    def _apply(self, ledger, key, owner_id, kind, **payload):
        row = self._record(key, owner_id, kind)
        ledger.apply(LedgerEvent.create(
            f"scenario:{self.scenario.scenario_id}:{row['index']}", key[0], kind,
            source=self.scenario.source, **payload))

    def _cancel(self, ledger, ctx, key, reason):
        order = ledger.orders[ctx["plan"].order_id]
        if ctx["cancel"] is not None or order.status not in {"PENDING", "PARTIALLY_FILLED", "CANCEL_REQUESTED"}:
            return
        if order.status != "CANCEL_REQUESTED":
            self._apply(ledger, key, order.order_id, "cancel_requested", order_id=order.order_id)
        ctx["cancel"] = (key, key[0] + timedelta(milliseconds=self.scenario.cancel_ack_delay_ms))
        self._record(key, order.order_id, "cancel_intent", reason=reason)

    def _exit(self, ledger, ctx, key, reason, quantity=None):
        order_id = ctx["plan"].order_id
        position = ledger.positions.get(order_id)
        if position is None or position.quantity <= 0:
            return
        full = quantity is None
        if any(item["full"] == full for item in ctx["exits"]):
            return
        row = self._record(key, order_id, "full_exit_request" if full else "partial_exit_request",
                           reason=reason, quantity=str(position.quantity if full else quantity))
        ctx["exits"].append(dict(request_id=row["index"], key=key, due=key[0] + timedelta(milliseconds=self.scenario.exit_delay_ms),
                                  full=full, remaining=position.quantity if full else quantity, reason=reason))
        if not full and self.race_policy is not None and ctx["partial_request_id"] is None:
            ctx["partial_request_id"] = row["index"]

    def _protection(self, ledger, ctx, key):
        order_id = ctx["plan"].order_id
        order, position = ledger.orders[order_id], ledger.positions[order_id]
        if position.quantity <= 0 or ctx["protect"] is not None or ctx["protected_rejected"]:
            return
        contract = ledger.contract
        future_fees = self.scenario.future_exit_fixed_fee + position.quantity * self.scenario.future_exit_fee_per_quantity
        realized = ledger.net_realized(order_id) if hasattr(ledger, "net_realized") else position.realized_net
        cash_needed = max(Decimal("0"), future_fees - realized)
        floor = position.average_entry + cash_needed / (position.quantity * contract.cash_per_price_unit)
        floor = max(position.stop_price, (floor / contract.tick_size).to_integral_value(rounding=ROUND_CEILING) * contract.tick_size)
        self._apply(ledger, key, order_id, "protect_requested", order_id=order_id,
                    stop_price=str(floor), reference="cost-aware-floor:" + self.scenario.scenario_id)
        ctx["protect"] = (key, key[0] + timedelta(milliseconds=self.scenario.protection_ack_delay_ms), floor)

    @staticmethod
    def _due(item, key):
        return item["key"] < key and item["due"] <= key[0]

    def on_quote(self, ledger: SimulationLedger, quote: Quote, *, sequence: int,
                 costs: ExecutionCostModel, news: HistoricalNewsCalendar | None, venue=None):
        # The runtime and ledger commit together. A malformed late action must
        # not leave an effective cancel/fill while its request state rolls back.
        from copy import deepcopy
        trial, trial_ledger = deepcopy(self), deepcopy(ledger)
        events = trial._process_quote(trial_ledger, quote, sequence=sequence, costs=costs, news=news, venue=venue)
        ledger.apply_batch(events)
        self.__dict__.update(trial.__dict__)
        return events

    def _process_quote(self, ledger: SimulationLedger, quote: Quote, *, sequence: int,
                       costs: ExecutionCostModel, news: HistoricalNewsCalendar | None, venue=None):
        if type(sequence) is not int or sequence < 0:
            raise ValueError("Ordered quote sequence required")
        key = (quote.at_utc, sequence)
        if self.last_key == key:
            if self.last_quote != quote:
                raise ValueError("Conflicting quote identity")
            return ()
        if self.last_key is not None and key < self.last_key:
            raise ValueError("Quote chronology regresses")
        if quote.asset != ledger.contract.asset or not isinstance(costs, ExecutionCostModel):
            raise ValueError("Matching quote/dated cost model required")
        if not costs.usable or not costs.effective_at(quote.at_utc) or costs.asset != quote.asset or costs.account_currency != ledger.contract.currency:
            raise ValueError("Missing, provisional or mismatched dated execution costs")
        if costs.adverse_slippage_price % ledger.contract.tick_size:
            raise ValueError("Off-grid scenario slippage")
        if venue is not None and (venue.asset != quote.asset or not venue.effective_from_utc <= quote.at_utc < venue.effective_to_utc):
            raise ValueError("Venue constraints not effective at quote")
        before = len(ledger.events)
        for order_id, ctx in self.contexts.items():
            plan = ctx["plan"]
            order = ledger.orders[order_id]
            cancel = ctx["cancel"]
            defer_cancel = (cancel is not None and cancel[0] < key and cancel[1] <= key[0]
                            and self.race_policy is not None and self.race_policy.cancel_ack_order == "FILL_BEFORE_ACK")
            if cancel is not None and cancel[0] < key and cancel[1] <= key[0] and not defer_cancel:
                if order.status in {"PENDING", "PARTIALLY_FILLED", "CANCEL_REQUESTED"}:
                    self._apply(ledger, key, order_id, "cancelled", order_id=order_id)
                ctx["cancel"] = None
            protection = ctx["protect"]
            if protection is not None and protection[0] < key and protection[1] <= key[0]:
                position = ledger.positions.get(order_id)
                if position is not None and position.quantity > 0:
                    acceptable = self.scenario.protection_accepted and (venue is None or (
                        protection[2] < quote.bid and quote.bid - protection[2] >= venue.minimum_stop_distance_ticks * ledger.contract.tick_size))
                    kind = "protect_applied" if acceptable else "protect_rejected"
                    payload = dict(order_id=order_id, reference="cost-aware-floor:" + self.scenario.scenario_id)
                    if acceptable:
                        payload["stop_price"] = str(protection[2])
                    self._apply(ledger, key, order_id, kind, **payload)
                    ctx["protected_rejected"] = not acceptable
                ctx["protect"] = None
            amendment = ctx.get("partial_amend")
            if amendment is not None and amendment[0] < key and amendment[1] <= key[0]:
                outstanding = max(Decimal("0"), amendment[2] - ctx["partial_filled"])
                existing = next((v for v in ctx["exits"] if not v["full"]), None)
                if outstanding > 0 and not any(v["full"] for v in ctx["exits"]):
                    if existing is None:
                        ctx["exits"].append(dict(request_id=ctx["partial_request_id"], key=key,
                            due=key[0]+timedelta(milliseconds=self.scenario.exit_delay_ms), full=False,
                            remaining=outstanding, reason="first_strict_zone_penetration"))
                    else:
                        existing["remaining"] = outstanding
                self._record(key, order_id, "partial_amend_ack", target=str(amendment[2]))
                ctx["partial_amend"] = None
                ctx["partial_done"] = outstanding == 0
            # Fill only existing requests, at this later quote, at executable bid
            # plus the named adverse allowance. No request itself changes qty.
            for request in tuple(ctx["exits"]):
                if not self._due(request, key):
                    continue
                position = ledger.positions.get(order_id)
                if position is None or position.quantity <= 0:
                    ctx["exits"].remove(request)
                    continue
                available = position.quantity if request["full"] else min(position.quantity, request["remaining"])
                qty = (available * self.scenario.exit_fraction_per_quote / ledger.contract.quantity_step).to_integral_value(rounding=ROUND_FLOOR) * ledger.contract.quantity_step
                if qty <= 0 or (venue is not None and qty < venue.minimum_exit_quantity):
                    self._record(key, order_id, "exit_unfilled_off_grid", request_id=request["request_id"])
                    continue
                price = ledger.contract.price(quote.bid - costs.adverse_slippage_price)
                fee = costs.fixed_fee_per_fill + qty * costs.commission_per_quantity_per_side
                self._apply(ledger, key, order_id, "exit_fill", order_id=order_id,
                            quantity=str(qty), price=str(price), fee=str(fee), reason=request["reason"])
                request["remaining"] = ledger.positions[order_id].quantity if request["full"] else request["remaining"] - qty
                if not request["full"] and self.race_policy is not None:
                    ctx["partial_filled"] += qty
                if not request["full"] and request["remaining"] <= 0 and ctx.get("partial_amend") is None:
                    ctx["partial_done"] = True
                if (not request["full"] and request["remaining"] <= 0) or ledger.positions[order_id].quantity <= 0:
                    ctx["exits"].remove(request)
                if ledger.positions[order_id].quantity > 0:
                    self._protection(ledger, ctx, key)
            order = ledger.orders[order_id]
            expiry = plan.execution.expires_at
            if expiry is None:
                raise ValueError("Initial entry-window expiry required")
            if quote.at_utc >= expiry:
                self._cancel(ledger, ctx, key, "entry_window_expired")
            if order.status in {"PENDING", "PARTIALLY_FILLED", "CANCEL_REQUESTED"}:
                try:
                    if news is None:
                        raise ValueError("missing news")
                    events = news.known_restricted_events(as_of_utc=quote.at_utc,
                        window_start_utc=ctx["window_start"], window_end_utc=expiry)
                    if events:
                        self._cancel(ledger, ctx, key, "news_inside_initial_window")
                except ValueError:
                    self._cancel(ledger, ctx, key, "missing_or_stale_news")
            narrative = ledger.narratives[order.narrative_id]
            terminal = "destination_reached" if quote.bid > plan.target_price else (
                "origin_breached" if quote.bid < ctx["low"] else None)
            if terminal and not narrative.resolved and quote.at_utc > plan.known_at:
                self._cancel(ledger, ctx, key, terminal)
                self._exit(ledger, ctx, key, terminal)
                self._apply(ledger, key, order_id, "resolve", narrative_id=order.narrative_id,
                            reference="frozen-quote-trigger", reason=terminal)
            # Cancellation request is not an effective cancellation. This named
            # scenario permits pre-ack racing contacts inside the entry window.
            order = ledger.orders[order_id]
            expiry_race = (self.race_policy is not None and self.race_policy.allow_expiry_racing_fill
                           and order.status == "CANCEL_REQUESTED" and ctx["cancel"] is not None)
            if (order.status in {"PENDING", "PARTIALLY_FILLED", "CANCEL_REQUESTED"}
                    and plan.known_at < quote.at_utc and (quote.at_utc < expiry or expiry_race)
                    and self.scenario.entry_price_mode != "MISSED" and quote.ask <= plan.entry_reference):
                from trading.model2_stage3.er01_state import ER01CausalEvaluator
                if ER01CausalEvaluator._session(quote.at_utc)[3] is None or expiry_race:
                    remaining = order.quantity - order.filled_quantity
                    qty = (remaining * self.scenario.entry_fraction_per_contact / ledger.contract.quantity_step).to_integral_value(rounding=ROUND_FLOOR) * ledger.contract.quantity_step
                    if qty > 0:
                        price = plan.entry_reference if self.scenario.entry_price_mode == "LIMIT" else min(
                            plan.entry_reference, quote.ask + costs.adverse_slippage_price)
                        fee = costs.fixed_fee_per_fill + qty * costs.commission_per_quantity_per_side
                        self._apply(ledger, key, order_id, "entry_fill", order_id=order_id,
                                    quantity=str(qty), price=str(ledger.contract.price(price)), fee=str(fee))
                        if ctx["first_fill_key"] is None:
                            ctx["first_fill_key"] = key
                        if ctx["visited"]:
                            if self.race_policy is None:
                                blocker = "entry_race_changes_partial_basis:" + order_id
                                if blocker not in self.blockers: self.blockers.append(blocker)
                            elif not any(v["full"] for v in ctx["exits"]):
                                target = ledger.orders[order_id].filled_quantity * APPROVED_ER01_POLICY.partial_fraction_of_initial
                                residual = ledger.positions[order_id].quantity - max(Decimal("0"), target-ctx["partial_filled"])
                                if target % ledger.contract.quantity_step or residual < ledger.contract.quantity_min:
                                    self._exit(ledger, ctx, key, "impractical_partial_full_exit")
                                else:
                                    ctx["partial_done"] = False
                                    ctx["partial_amend"] = (key, key[0]+timedelta(milliseconds=self.race_policy.partial_amend_delay_ms), target)
                                    self._record(key, order_id, "partial_amend_request", target=str(target),
                                                 objective_id=ctx["partial_request_id"])
                        if ledger.narratives[order.narrative_id].resolved:
                            self._exit(ledger, ctx, key, "racing_fill_after_resolution")
            if defer_cancel:
                if ledger.orders[order_id].status in {"PENDING", "PARTIALLY_FILLED", "CANCEL_REQUESTED"}:
                    self._apply(ledger, key, order_id, "cancelled", order_id=order_id)
                ctx["cancel"] = None
            position = ledger.positions.get(order_id)
            if position is None or position.quantity <= 0 or ctx["first_fill_key"] is None or key <= ctx["first_fill_key"]:
                continue
            if quote.bid <= position.stop_price:
                self._exit(ledger, ctx, key, "effective_stop_contact")
            if ledger.narratives[order.narrative_id].resolved or any(r["full"] for r in ctx["exits"]):
                continue
            near = ctx["zone"].near_boundary
            if not ctx["visited"] and quote.bid > near:
                ctx["visited"] = True
                self._cancel(ledger, ctx, key, "daily_objective")
                self._apply(ledger, key, order_id, "daily_objective", narrative_id=order.narrative_id,
                            reference=ctx["zone"].identity)
                half = ledger.orders[order_id].filled_quantity * APPROVED_ER01_POLICY.partial_fraction_of_initial
                if half % ledger.contract.quantity_step or half < ledger.contract.quantity_min or position.quantity - half < ledger.contract.quantity_min:
                    self._exit(ledger, ctx, key, "impractical_partial_full_exit")
                else:
                    self._exit(ledger, ctx, key, "first_strict_zone_penetration", half)
            elif ctx["partial_done"]:
                if quote.bid < near:
                    ctx["below_after_partial"] = True
                elif quote.bid > near and ctx["below_after_partial"]:
                    self._exit(ledger, ctx, key, "second_distinct_zone_penetration")
        self.last_key, self.last_quote = key, quote
        return ledger.events[before:]
