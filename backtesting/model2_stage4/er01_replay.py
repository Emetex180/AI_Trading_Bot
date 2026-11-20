"""Merged Stage 4 ER01-only replay with explicit simulation accounting.

Chronologically merges M1 bars, M5 aggregates, bid/ask ticks, supplied
annotations, explicit entry-fill scenarios and explicit management events.  It
never detects a daily-zone trigger, selects a protection price, invents a fill
or releases a production route.

Entry fills are named Batch 5 scenarios tied to an exact replay quote.  Exit
fills likewise require an exact quote reference plus explicit price, fee and
fill-model label.  Requests, acknowledgements and fills remain separate events.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Mapping, Sequence

from backtesting.model2_stage4.data import BarRecord, QuoteRecord
from trading.model2_stage3 import (
    APPROVED_ER01_POLICY, ER01AnnotatedInputs, ER01CausalEvaluator,
    ER01PlannerFacts, ER01RestrictedPlanner, ER01RestrictedPolicy,
    LinearContract, Quote, SimulationLedger, entry_events_from_plan,
)
from trading.model2_stage3.contracts import identity, number
from trading.model2_stage3.er01 import ER01Candidate
from trading.model2_stage3.er01_fills import (
    FillOutcome, FillScenario, apply_fill_scenario, cancel_before_scenario,
    cancel_race_scenario, expiry_scenario, gap_through_scenario,
    limit_protected_scenario, limit_touch_scenario, partial_fill_scenario,
)
from trading.model2_stage3.er01_management import (
    DailyObjectiveEvent, ER01ManagementPlanner, FullExitRequest,
    ManagementDecision, ManagementFacts, PartialExitRequest, ProtectionRequest,
    ResolutionEvent, protection_event_from_request,
)
from trading.model2_stage3.ledger import LedgerEvent
from trading.model2_policy import execution_blockers

_BAR_KINDS = {"m1_close", "m5_close"}
_STREAM_KINDS = _BAR_KINDS | {
    "quote", "annotation", "news", "supplied_fill", "management",
}


@dataclass(frozen=True)
class ReplayEvent:
    at_utc: datetime
    sequence: int
    kind: str
    source: str
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in _STREAM_KINDS:
            raise ValueError("Unsupported replay event kind")

    @property
    def sort_key(self) -> tuple[datetime, int, str]:
        return (self.at_utc, self.sequence, self.kind)


@dataclass(frozen=True)
class ReplayLogEntry:
    sequence: int
    at_utc: datetime
    kind: str
    detail: str
    payload: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "sequence": self.sequence,
            "at_utc": self.at_utc.isoformat(),
            "kind": self.kind,
            "detail": self.detail,
            "payload": {k: (str(v) if isinstance(v, Decimal) else v)
                        for k, v in self.payload.items()},
        }


@dataclass(frozen=True)
class ER01ReplayResult:
    mode: str = "ER01_MERGED_REPLAY_FAIL_CLOSED"
    events: tuple[ReplayLogEntry, ...] = ()
    candidates: tuple[dict, ...] = ()
    activations: tuple[dict, ...] = ()
    contacts: tuple[dict, ...] = ()
    supplied_fills: tuple[dict, ...] = ()
    management: tuple[dict, ...] = ()
    ledger_snapshot: Mapping[str, Any] = field(default_factory=dict)
    ledger_prefixes: tuple[dict, ...] = ()
    accounting: Mapping[str, Any] = field(default_factory=dict)
    prefix_consistent: bool = False
    blockers: tuple[str, ...] = ()

    @property
    def executable(self) -> bool:
        return False

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "event_count": len(self.events),
            "candidates": list(self.candidates),
            "activations": list(self.activations),
            "contacts": list(self.contacts),
            "supplied_fills": list(self.supplied_fills),
            "management": list(self.management),
            "ledger_snapshot": dict(self.ledger_snapshot),
            "ledger_prefixes": list(self.ledger_prefixes),
            "accounting": dict(self.accounting),
            "prefix_consistent": self.prefix_consistent,
            "blockers": list(self.blockers),
            "executable": False,
            "performance_computed": False,
        }


class ER01MergedReplay:
    """ER01-only merged chronological replay; no performance, no release.

    ``supplied_fills`` payloads require ``scenario``, ``order_id`` and
    ``quote_sequence``. Positive fills additionally require explicit quantity
    and fee fields appropriate to the named Batch 5 scenario.

    ``management_requests`` supports separate ``partial_exit_request``,
    ``full_exit_request``, ``exit_fill``, ``protection_request``,
    ``protection_applied``, ``protection_rejected``, ``daily_objective``,
    ``cancel_requested``, ``cancelled`` and ``resolve`` events. Exit fills must
    cite a prior request, exact quote sequence, explicit price/fee and a named
    fill model.
    """

    def __init__(self, *, contract: LinearContract,
                 bars: Sequence[BarRecord], quotes: Sequence[QuoteRecord],
                 inputs: ER01AnnotatedInputs,
                 candidates: Sequence[ER01Candidate] = (),
                 planner_facts: ER01PlannerFacts | None = None,
                 supplied_fills: Sequence[tuple[str, datetime, Mapping[str, Any]]] = (),
                 management_requests: Sequence[tuple[str, datetime, Mapping[str, Any]]] = (),
                 policy: ER01RestrictedPolicy = APPROVED_ER01_POLICY,
                 m5_minutes: int = 5):
        if not isinstance(contract, LinearContract):
            raise ValueError("Explicit linear contract required")
        if not bars:
            raise ValueError("Bars are required")
        if not quotes:
            raise ValueError("Quotes are required")
        if not isinstance(inputs, ER01AnnotatedInputs):
            raise ValueError("Typed ER01 annotated inputs required")
        if policy.fingerprint != APPROVED_ER01_POLICY.fingerprint:
            raise ValueError("Replay policy differs from approved fingerprint")
        if m5_minutes <= 0:
            raise ValueError("M5 aggregation minutes must be positive")
        self.contract = contract
        self.bars = tuple(bars)
        self.quotes = tuple(quotes)
        self.inputs = inputs
        self.policy = policy
        self.m5_minutes = m5_minutes
        self.candidates = tuple(sorted(
            (c for c in candidates if isinstance(c, ER01Candidate)),
            key=lambda c: (c.observed_at, c.observation_id)))
        self.planner_facts = planner_facts
        self._supplied_fills = tuple(supplied_fills)
        self._management_requests = tuple(management_requests)
        self._validate_streams()

    def _validate_streams(self) -> None:
        bar_times = [b.open_time_utc for b in self.bars]
        if any(left >= right for left, right in zip(bar_times, bar_times[1:])):
            raise ValueError("Bar open times must be strictly increasing")
        prev: tuple[datetime, int] | None = None
        for q in self.quotes:
            key = (q.at_utc, q.sequence)
            if prev is not None and key <= prev:
                raise ValueError("Quotes must be ordered by (time, sequence)")
            prev = key
        first_bar = self.bars[0].open_time_utc
        last_bar = self.bars[-1].open_time_utc + timedelta(minutes=1)
        if self.quotes[0].at_utc < first_bar or self.quotes[-1].at_utc > last_bar:
            raise ValueError("Quote range must fall within the bar range")
        for collection in (self._supplied_fills, self._management_requests):
            identities: set[str] = set()
            for event_id, at_utc, payload in collection:
                identity(event_id)
                if at_utc.tzinfo is not None or not isinstance(payload, Mapping):
                    raise ValueError("Replay instructions require naive UTC and mapping payloads")
                if event_id in identities:
                    raise ValueError("Duplicate replay instruction identity")
                identities.add(event_id)

    def _aggregate_m5(self) -> tuple[BarRecord, ...]:
        """Aggregate M1 bars into M5 bars; available at M5 open + m5_minutes."""
        result: list[BarRecord] = []
        bucket: list[BarRecord] = []
        for bar in self.bars:
            bucket.append(bar)
            if len(bucket) == self.m5_minutes:
                result.append(BarRecord(
                    bucket[0].open_time_utc,
                    bucket[0].open_time_utc + timedelta(minutes=self.m5_minutes),
                    bucket[0].open,
                    max(b.high for b in bucket),
                    min(b.low for b in bucket),
                    bucket[-1].close,
                    sum(b.volume for b in bucket),
                    bucket[0].source_row,
                ))
                bucket = []
        return tuple(result)

    def _build_event_stream(self) -> tuple[ReplayEvent, ...]:
        events: list[ReplayEvent] = []
        seq = 0
        for bar in self.bars:
            events.append(ReplayEvent(
                bar.open_time_utc + timedelta(minutes=1), seq, "m1_close", "bar",
                {"open_time": bar.open_time_utc.isoformat(),
                 "open": str(bar.open), "high": str(bar.high),
                 "low": str(bar.low), "close": str(bar.close)}))
            seq += 1
        for bar in self._aggregate_m5():
            events.append(ReplayEvent(
                bar.available_at_utc, seq, "m5_close", "m5_aggregate",
                {"open_time": bar.open_time_utc.isoformat(),
                 "close": str(bar.close), "low": str(bar.low)}))
            seq += 1
        for q in self.quotes:
            events.append(ReplayEvent(
                q.at_utc, seq, "quote", "tick",
                {"bid": str(q.bid), "ask": str(q.ask), "sequence": q.sequence}))
            seq += 1
        for annotation, known_at in (
                ("governing_range", self.inputs.governing_range.known_at_utc),
                ("opposing_gap", self.inputs.opposing_gap.known_at_utc),
                ("daily_zone", self.inputs.daily_zone.known_at_utc),
                ("news_calendar", self.inputs.news_calendar.known_at_utc)):
            events.append(ReplayEvent(known_at, seq, "annotation", annotation, {}))
            seq += 1
        for item in self.inputs.news_calendar.events:
            if item.known_at_utc <= self.inputs.snapshot_at_utc:
                events.append(ReplayEvent(
                    item.known_at_utc, seq, "news", item.event_type,
                    {"identity": item.identity,
                     "scheduled_at": item.scheduled_at_utc.isoformat()}))
                seq += 1
        for event_id, at_utc, payload in self._supplied_fills:
            events.append(ReplayEvent(
                at_utc, seq, "supplied_fill", event_id, dict(payload)))
            seq += 1
        for event_id, at_utc, payload in self._management_requests:
            events.append(ReplayEvent(
                at_utc, seq, "management", event_id, dict(payload)))
            seq += 1
        return tuple(sorted(events, key=lambda e: e.sort_key))

    def _quote_for(self, event: ReplayEvent,
                   payload: Mapping[str, Any]) -> Quote:
        if "quote_sequence" not in payload:
            raise ValueError("exact_quote_sequence_required")
        sequence = payload["quote_sequence"]
        if not isinstance(sequence, int):
            raise ValueError("quote_sequence_must_be_integer")
        matches = [q for q in self.quotes
                   if q.at_utc == event.at_utc and q.sequence == sequence]
        if len(matches) != 1:
            raise ValueError("referenced_quote_not_found_or_ambiguous")
        row = matches[0]
        return Quote(self.contract.asset, row.at_utc, row.bid, row.ask,
                     f"replay-quote:{row.source_row}:{row.sequence}")

    def _entry_scenario(self, *, event: ReplayEvent, ledger: SimulationLedger,
                        plans: Mapping[str, Any]) -> tuple[FillScenario, str]:
        payload = event.payload
        scenario_name = payload.get("scenario")
        if not isinstance(scenario_name, str) or not scenario_name:
            raise ValueError("named_fill_scenario_required")
        order_id = identity(payload.get("order_id"))
        order = ledger.orders.get(order_id)
        plan = plans.get(order_id)
        if order is None or plan is None or order.execution is None:
            raise ValueError("fill_requires_replay_created_order")
        quote = self._quote_for(event, payload)
        if quote.at_utc <= plan.known_at:
            raise ValueError("quote_not_strictly_after_plan")
        execution = order.execution
        source = f"replay-fill:{event.source}:{scenario_name}"

        if scenario_name == "limit_touch":
            scenario = limit_touch_scenario(
                quote=quote, contract=self.contract, execution=execution,
                quantity=payload["quantity"], fee=payload["fee"], source=source)
        elif scenario_name == "gap_through":
            scenario = gap_through_scenario(
                quote=quote, contract=self.contract, execution=execution,
                quantity=payload["quantity"], fee=payload["fee"], source=source)
        elif scenario_name == "partial_fill":
            scenario = partial_fill_scenario(
                quote=quote, contract=self.contract, execution=execution,
                requested_quantity=payload["requested_quantity"],
                filled_quantity=payload["filled_quantity"],
                fee=payload["fee"], source=source)
        elif scenario_name == "cancel_race":
            if order.status != "CANCEL_REQUESTED":
                raise ValueError("cancel_race_requires_prior_cancel_request")
            scenario = cancel_race_scenario(
                quote=quote, contract=self.contract, execution=execution,
                filled_before_cancel=payload["filled_before_cancel"],
                fee=payload["fee"], source=source)
        elif scenario_name == "limit_protected":
            scenario = limit_protected_scenario(
                quote=quote, contract=self.contract, execution=execution,
                quantity=payload["quantity"], fee=payload["fee"], source=source)
        elif scenario_name == "expiry":
            scenario = expiry_scenario(
                quote=quote, contract=self.contract, execution=execution,
                source=source)
        elif scenario_name == "cancel_before":
            scenario = cancel_before_scenario(
                quote=quote, contract=self.contract, execution=execution,
                source=source)
        else:
            raise ValueError("unsupported_fill_scenario")
        return scenario, order_id

    def _facts(self, ledger: SimulationLedger, at_utc: datetime, *,
               order_id: str | None = None,
               narrative_id: str | None = None) -> ManagementFacts:
        orders = ledger.orders
        narratives = ledger.narratives
        positions = ledger.positions
        order = orders.get(order_id) if order_id is not None else (
            next(iter(orders.values()), None))
        position = positions.get(order.order_id) if order is not None else None
        if narrative_id is None and order is not None:
            narrative_id = order.narrative_id
        narrative = narratives.get(narrative_id) if narrative_id is not None else (
            next(iter(narratives.values()), None))
        return ManagementFacts(
            asset=self.contract.asset, known_at_utc=at_utc,
            current_position=position, order=order, narrative=narrative,
            daily_zone=self.inputs.daily_zone, source="er01-merged-replay")

    def run(self) -> ER01ReplayResult:
        stream = self._build_event_stream()
        log: list[ReplayLogEntry] = []
        candidates_out: list[dict] = []
        activations: list[dict] = []
        contacts: list[dict] = []
        fills_out: list[dict] = []
        management_out: list[dict] = []
        prefixes: list[dict] = []
        blockers: list[str] = list(execution_blockers())
        blockers += ["route_contract_non_executable:ER01",
                     "offline_policy_implementation_not_released"]

        evaluator = ER01CausalEvaluator(self.policy)
        planner = ER01RestrictedPlanner(self.contract, self.policy)
        management = ER01ManagementPlanner(self.contract, self.policy)
        starting_cash = (Decimal("0") if self.planner_facts is None
                         else self.planner_facts.account_equity)
        ledger = SimulationLedger(self.contract, starting_cash=starting_cash)
        plans: dict[str, Any] = {}
        pending_exits: dict[str, ManagementDecision] = {}
        pending_protection: dict[str, ProtectionRequest] = {}
        candidate_idx = 0

        def capture_prefixes(before: int) -> None:
            rows = list(ledger.snapshot()["events"])
            for count in range(before + 1, len(rows) + 1):
                snapshot = dict(ledger.snapshot(), events=rows[:count])
                restored = SimulationLedger.restore(snapshot)
                if restored.snapshot() != snapshot:
                    raise AssertionError("ledger_prefix_restore_mismatch")
                prefixes.append(snapshot)

        def apply_event(event: LedgerEvent) -> bool:
            before = len(ledger.events)
            changed = ledger.apply(event)
            capture_prefixes(before)
            return changed

        def apply_batch(events: tuple[LedgerEvent, ...]) -> bool:
            before = len(ledger.events)
            changed = ledger.apply_batch(events)
            capture_prefixes(before)
            return changed

        for event in stream:
            # Evaluate and submit complete held plans before processing strictly
            # later fill events. A second narrative/order is never created.
            while (candidate_idx < len(self.candidates)
                   and self.candidates[candidate_idx].observed_at <= event.at_utc):
                candidate = self.candidates[candidate_idx]
                assessment = evaluator.evaluate(
                    candidate, self.inputs, at_utc=candidate.observed_at)
                candidate_row = {
                    "observation_id": candidate.observation_id,
                    "observed_at": candidate.observed_at.isoformat(),
                    "eligible": assessment.eligible,
                    "blockers": list(assessment.blockers),
                    "original_p": (None if assessment.original_p is None
                                   else str(assessment.original_p)),
                    "target_price": (None if assessment.target_price is None
                                     else str(assessment.target_price)),
                }
                candidates_out.append(candidate_row)
                if assessment.eligible and self.planner_facts is not None:
                    plan_result = planner.plan(
                        assessment=assessment, candidate=candidate,
                        facts=self.planner_facts,
                        narrative_id=f"er01:{candidate.observation_id}",
                        order_id=f"er01-order:{candidate.observation_id}")
                    activation = {
                        "observation_id": candidate.observation_id,
                        "draft_complete": plan_result.draft_complete,
                        "blockers": list(plan_result.blockers),
                        "plan": (None if plan_result.plan is None
                                 else plan_result.plan.as_dict()),
                        "submitted_to_ledger": False,
                    }
                    if plan_result.plan is not None:
                        if ledger.orders or ledger.narratives:
                            activation["integration_blocker"] = \
                                "existing_er01_order_or_narrative"
                        else:
                            entry_events = entry_events_from_plan(
                                plan_result.plan,
                                event_id=f"activation:{candidate.observation_id}",
                                at_utc=assessment.at_utc,
                                narrative_total=plan_result.allocation)
                            apply_batch(entry_events)
                            plans[plan_result.plan.order_id] = plan_result.plan
                            activation["submitted_to_ledger"] = True
                    activations.append(activation)
                candidate_idx += 1

            if event.kind == "m1_close":
                log.append(ReplayLogEntry(len(log), event.at_utc, "m1_close",
                                          "bar-close", event.payload))
            elif event.kind == "m5_close":
                log.append(ReplayLogEntry(len(log), event.at_utc, "m5_close",
                                          "m5-aggregate-close", event.payload))
            elif event.kind == "annotation":
                log.append(ReplayLogEntry(len(log), event.at_utc, "annotation",
                                          event.source, event.payload))
            elif event.kind == "news":
                log.append(ReplayLogEntry(len(log), event.at_utc, "news",
                                          event.source, event.payload))
            elif event.kind == "quote":
                quote = Quote(self.contract.asset, event.at_utc,
                              Decimal(event.payload["bid"]),
                              Decimal(event.payload["ask"]), "tick")
                contact = {"at_utc": event.at_utc.isoformat(),
                           "bid": str(quote.bid), "ask": str(quote.ask),
                           "sequence": event.payload["sequence"]}
                contacts.append(contact)
                log.append(ReplayLogEntry(len(log), event.at_utc, "quote",
                                          "bid-ask-contact", contact))
            elif event.kind == "supplied_fill":
                record = {"event_id": event.source,
                          "at_utc": event.at_utc.isoformat(),
                          "payload": dict(event.payload), "applied": False,
                          "blockers": []}
                try:
                    scenario, order_id = self._entry_scenario(
                        event=event, ledger=ledger, plans=plans)
                    before = len(ledger.events)
                    if scenario.outcome == FillOutcome.CANCELLED_BEFORE:
                        apply_event(LedgerEvent.create(
                            f"{event.source}:cancelled", event.at_utc,
                            "cancelled", source=scenario.source,
                            order_id=order_id))
                        record["applied"] = True
                    elif scenario.outcome == FillOutcome.EXPIRED:
                        apply_event(LedgerEvent.create(
                            f"{event.source}:expired", event.at_utc,
                            "expired", source=scenario.source,
                            order_id=order_id))
                        record["applied"] = True
                    elif scenario.quantity > 0:
                        record["applied"] = apply_fill_scenario(
                            ledger, scenario, order_id, event.source,
                            event.at_utc)
                        capture_prefixes(before)
                    record["scenario"] = scenario.as_dict()
                    record["outcome"] = scenario.outcome.value
                except (KeyError, TypeError, ValueError) as exc:
                    reason = f"{type(exc).__name__}:{exc}"
                    record["blockers"].append(reason)
                    blockers.append(f"supplied_fill_blocked:{event.source}:{reason}")
                fills_out.append(record)
                log.append(ReplayLogEntry(len(log), event.at_utc,
                                          "supplied_fill", "explicit-scenario",
                                          record))
            elif event.kind == "management":
                payload = event.payload
                action = payload.get("action", "")
                record = {"event_id": event.source,
                          "at_utc": event.at_utc.isoformat(),
                          "action": action, "blocked": False,
                          "blockers": [], "ledger_event_ids": []}
                try:
                    order_id = payload.get("order_id")
                    if action in {"partial_exit", "partial_exit_request"}:
                        req = PartialExitRequest(
                            order_id=order_id, quantity=payload["quantity"],
                            reason_ref=payload["reason_ref"],
                            asset=self.contract.asset,
                            known_at_utc=event.at_utc, source=event.source)
                        decision = management.plan_partial_exit(
                            facts=self._facts(ledger, event.at_utc,
                                              order_id=req.order_id),
                            request=req)
                        record["blocked"] = decision.blocked
                        record["blockers"] = list(decision.blockers)
                        if not decision.blocked:
                            pending_exits[event.source] = decision
                    elif action in {"full_exit", "full_exit_request"}:
                        req = FullExitRequest(
                            order_id=order_id, reason_ref=payload["reason_ref"],
                            asset=self.contract.asset,
                            known_at_utc=event.at_utc, source=event.source)
                        decision = management.plan_full_exit(
                            facts=self._facts(ledger, event.at_utc,
                                              order_id=req.order_id),
                            request=req)
                        record["blocked"] = decision.blocked
                        record["blockers"] = list(decision.blockers)
                        if not decision.blocked:
                            pending_exits[event.source] = decision
                    elif action == "exit_fill":
                        request_id = identity(payload.get("request_id"))
                        decision = pending_exits.get(request_id)
                        if decision is None:
                            raise ValueError("exit_fill_requires_prior_request")
                        self._quote_for(event, payload)
                        identity(payload.get("fill_model"))
                        request = decision.request
                        position = ledger.positions.get(request.order_id)
                        if position is None or position.quantity <= 0:
                            raise ValueError("exit_fill_requires_open_position")
                        quantity = number(payload["quantity"], positive=True)
                        if (isinstance(request, PartialExitRequest)
                                and quantity > request.quantity):
                            raise ValueError("exit_fill_exceeds_partial_request")
                        if quantity > position.quantity:
                            raise ValueError("exit_fill_exceeds_position")
                        exit_event = LedgerEvent.create(
                            event.source, event.at_utc, "exit_fill",
                            source=f"{event.source}:{payload['fill_model']}",
                            order_id=request.order_id, quantity=quantity,
                            price=number(payload["fill_price"], positive=True),
                            fee=number(payload["fee"], nonnegative=True),
                            reason=request.reason_ref)
                        apply_event(exit_event)
                        record["ledger_event_ids"].append(exit_event.event_id)
                    elif action in {"protection", "protection_request"}:
                        req = ProtectionRequest(
                            order_id=order_id,
                            stop_price=payload["stop_price"],
                            reference=payload["reference"],
                            asset=self.contract.asset,
                            known_at_utc=event.at_utc, source=event.source)
                        decision = management.plan_protection(
                            facts=self._facts(ledger, event.at_utc,
                                              order_id=req.order_id),
                            request=req)
                        record["blocked"] = decision.blocked
                        record["blockers"] = list(decision.blockers)
                        if not decision.blocked:
                            for ledger_event in decision.ledger_events:
                                apply_event(ledger_event)
                                record["ledger_event_ids"].append(
                                    ledger_event.event_id)
                            pending_protection[event.source] = req
                    elif action in {"protection_applied", "protection_rejected"}:
                        request_id = identity(payload.get("request_id"))
                        req = pending_protection.get(request_id)
                        if req is None:
                            raise ValueError("protection_outcome_requires_prior_request")
                        outcome = ("applied" if action == "protection_applied"
                                   else "rejected")
                        ledger_event = protection_event_from_request(
                            req, event_id=event.source, at_utc=event.at_utc,
                            outcome=outcome)
                        apply_event(ledger_event)
                        record["ledger_event_ids"].append(ledger_event.event_id)
                    elif action == "daily_objective":
                        req = DailyObjectiveEvent(
                            narrative_id=payload["narrative_id"],
                            reference=payload["reference"],
                            asset=self.contract.asset,
                            known_at_utc=event.at_utc, source=event.source)
                        decision = management.plan_daily_objective(
                            facts=self._facts(
                                ledger, event.at_utc,
                                narrative_id=req.narrative_id), request=req)
                        record["blocked"] = decision.blocked
                        record["blockers"] = list(decision.blockers)
                        if not decision.blocked:
                            for ledger_event in decision.ledger_events:
                                apply_event(ledger_event)
                                record["ledger_event_ids"].append(
                                    ledger_event.event_id)
                    elif action in {"cancel_requested", "cancelled"}:
                        identity(order_id)
                        ledger_event = LedgerEvent.create(
                            event.source, event.at_utc, action,
                            source=f"replay-management:{event.source}",
                            order_id=order_id)
                        apply_event(ledger_event)
                        record["ledger_event_ids"].append(ledger_event.event_id)
                    elif action == "resolve":
                        req = ResolutionEvent(
                            narrative_id=payload["narrative_id"],
                            reason=payload["reason"],
                            reference=payload["reference"],
                            asset=self.contract.asset,
                            known_at_utc=event.at_utc, source=event.source)
                        decision = management.plan_resolution(
                            facts=self._facts(
                                ledger, event.at_utc,
                                narrative_id=req.narrative_id), request=req)
                        record["blocked"] = decision.blocked
                        record["blockers"] = list(decision.blockers)
                        if not decision.blocked:
                            for ledger_event in decision.ledger_events:
                                apply_event(ledger_event)
                                record["ledger_event_ids"].append(
                                    ledger_event.event_id)
                    else:
                        raise ValueError("unsupported_management_action")
                except (KeyError, TypeError, ValueError) as exc:
                    reason = f"{type(exc).__name__}:{exc}"
                    record["blocked"] = True
                    record["blockers"].append(reason)
                    blockers.append(
                        f"management_blocked:{event.source}:{reason}")
                management_out.append(record)
                log.append(ReplayLogEntry(len(log), event.at_utc,
                                          "management", action or "unknown",
                                          record))

        prefix_consistent = True
        for snapshot in prefixes:
            try:
                if SimulationLedger.restore(snapshot).snapshot() != snapshot:
                    prefix_consistent = False
                    break
            except ValueError:
                prefix_consistent = False
                break
        if not prefix_consistent:
            blockers.append("ledger_prefix_inconsistent")

        return ER01ReplayResult(
            events=tuple(log), candidates=tuple(candidates_out),
            activations=tuple(activations), contacts=tuple(contacts),
            supplied_fills=tuple(fills_out), management=tuple(management_out),
            ledger_snapshot=ledger.snapshot(),
            ledger_prefixes=tuple(prefixes),
            accounting=ledger.diagnostics(),
            prefix_consistent=prefix_consistent,
            blockers=tuple(dict.fromkeys(blockers)))


def run_er01_merged_replay(*, contract: LinearContract,
                           bars: Sequence[BarRecord],
                           quotes: Sequence[QuoteRecord],
                           inputs: ER01AnnotatedInputs,
                           candidates: Sequence[ER01Candidate] = (),
                           planner_facts: ER01PlannerFacts | None = None,
                           supplied_fills: Sequence[tuple[str, datetime, Mapping[str, Any]]] = (),
                           management_requests: Sequence[tuple[str, datetime, Mapping[str, Any]]] = (),
                           m5_minutes: int = 5) -> ER01ReplayResult:
    """Convenience entry point for ER01-only merged replay."""
    replay = ER01MergedReplay(
        contract=contract, bars=bars, quotes=quotes, inputs=inputs,
        candidates=candidates, planner_facts=planner_facts,
        supplied_fills=supplied_fills,
        management_requests=management_requests, m5_minutes=m5_minutes)
    return replay.run()


__all__ = [
    "ReplayEvent", "ReplayLogEntry", "ER01ReplayResult", "ER01MergedReplay",
    "run_er01_merged_replay",
]
