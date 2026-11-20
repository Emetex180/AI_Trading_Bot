"""Portable joint execution/ledger checkpoints, never production state."""
from __future__ import annotations

from decimal import Decimal

from trading.model2_stage3 import Quote, SimulationOrderPlan, ExecutionTerms, SimulationLedger
from trading.model2_stage3.er01_policy import AnnotatedDailyZone
from .data import parse_utc
from .historical_execution import ER01ExecutionRuntime, ExecutionScenario
from .historical_inputs import wire, _record
from .historical_finance import RacePolicy, restore_ledger


def checkpoint(runtime: ER01ExecutionRuntime, ledger: SimulationLedger):
    value = dict(version="er01-joint-simulation-checkpoint-v1", mode="CORRECTNESS_ONLY",
                ledger=ledger.snapshot(), scenario=wire(runtime.scenario), contexts=wire(runtime.contexts),
                last_key=wire(runtime.last_key), last_quote=wire(runtime.last_quote),
                records=wire(runtime.records), blockers=list(runtime.blockers), counter=runtime.counter,
                performance_computed=False, executable=False)
    if runtime.race_policy is not None: value["race_policy"] = wire(runtime.race_policy)
    return value


def restore_checkpoint(value):
    required = {"version", "mode", "ledger", "scenario", "contexts", "last_key", "last_quote",
                "records", "blockers", "counter", "performance_computed", "executable"}
    if isinstance(value, dict) and "race_policy" in value: required.add("race_policy")
    if (not isinstance(value, dict) or set(value) != required
            or value["version"] != "er01-joint-simulation-checkpoint-v1" or value["mode"] != "CORRECTNESS_ONLY"
            or value["performance_computed"] is not False or value["executable"] is not False):
        raise ValueError("Invalid simulation checkpoint")
    ledger = restore_ledger(value["ledger"])
    race = _record(RacePolicy, value["race_policy"]) if "race_policy" in value else None
    runtime = ER01ExecutionRuntime(_record(ExecutionScenario, value["scenario"]), race)
    def key(raw):
        if not isinstance(raw, list) or len(raw) != 2 or type(raw[1]) is not int or raw[1] < 0:
            raise ValueError("Invalid checkpoint quote key")
        return parse_utc(raw[0], "utc_iso"), raw[1]
    expected_ctx = {"plan", "zone", "low", "window_start", "cancel", "exits", "protect", "visited", "partial_done",
                    "below_after_partial", "protected_rejected", "first_fill_key"}
    if race is not None: expected_ctx |= {"partial_filled", "partial_request_id", "partial_amend"}
    for order_id, raw in value["contexts"].items():
        if set(raw) != expected_ctx or order_id not in ledger.orders:
            raise ValueError("Invalid checkpoint context")
        plan = dict(raw["plan"])
        plan["known_at"] = parse_utc(plan["known_at"], "utc_iso")
        terms = dict(plan["execution"])
        if terms["expires_at"] is not None:
            terms["expires_at"] = parse_utc(terms["expires_at"], "utc_iso")
        plan["execution"] = ExecutionTerms(**terms)
        plan = SimulationOrderPlan(**plan)
        order = ledger.orders[order_id]
        if (plan.order_id != order_id or plan.asset != ledger.contract.asset
                or any(getattr(plan, name) != getattr(order, name) for name in
                       ("narrative_id", "quantity", "entry_reference", "stop_price", "target_price", "allocation", "cost_allowance", "execution"))):
            raise ValueError("Checkpoint plan/order mismatch")
        zone = _record(AnnotatedDailyZone, raw["zone"])
        runtime.register(plan, zone, structural_low=raw["low"], window_start_utc=parse_utc(raw["window_start"], "utc_iso"))
        ctx = runtime.contexts[order_id]
        for name in ("visited", "partial_done", "below_after_partial", "protected_rejected"):
            if type(raw[name]) is not bool:
                raise ValueError("Invalid checkpoint lifecycle flag")
            ctx[name] = raw[name]
        if race is not None:
            ctx["partial_filled"] = Decimal(raw["partial_filled"])
            if not ctx["partial_filled"].is_finite() or ctx["partial_filled"] < 0: raise ValueError("Invalid partial checkpoint quantity")
            ctx["partial_request_id"] = raw["partial_request_id"]
            ctx["partial_amend"] = None if raw["partial_amend"] is None else (
                key(raw["partial_amend"][0]), parse_utc(raw["partial_amend"][1], "utc_iso"), Decimal(raw["partial_amend"][2]))
        ctx["first_fill_key"] = None if raw["first_fill_key"] is None else key(raw["first_fill_key"])
        ctx["cancel"] = None if raw["cancel"] is None else (key(raw["cancel"][0]), parse_utc(raw["cancel"][1], "utc_iso"))
        ctx["protect"] = None if raw["protect"] is None else (
            key(raw["protect"][0]), parse_utc(raw["protect"][1], "utc_iso"), Decimal(raw["protect"][2]))
        if ctx["cancel"] is not None and ctx["cancel"][1] < ctx["cancel"][0][0]:
            raise ValueError("Checkpoint cancellation acknowledgement predates request")
        if ctx["protect"] is not None and (
                not ctx["protect"][2].is_finite() or ctx["protect"][2] != ledger.orders[order_id].pending_stop
                or ctx["protect"][1] < ctx["protect"][0][0]):
            raise ValueError("Checkpoint protection does not match pending ledger amendment")
        for request in raw["exits"]:
            if set(request) != {"request_id", "key", "due", "full", "remaining", "reason"}:
                raise ValueError("Invalid pending checkpoint exit")
            item = dict(request, key=key(request["key"]), due=parse_utc(request["due"], "utc_iso"), remaining=Decimal(request["remaining"]))
            if (type(item["full"]) is not bool or not item["remaining"].is_finite() or item["remaining"] <= 0
                    or item["due"] < item["key"][0]):
                raise ValueError("Invalid pending checkpoint exit quantity or chronology")
            ctx["exits"].append(item)
    runtime.last_key = None if value["last_key"] is None else key(value["last_key"])
    runtime.last_quote = None if value["last_quote"] is None else _record(Quote, value["last_quote"])
    if (runtime.last_key is None) != (runtime.last_quote is None) or (
            runtime.last_key is not None and runtime.last_quote.at_utc != runtime.last_key[0]):
        raise ValueError("Checkpoint last quote/key mismatch")
    if ledger.events and (runtime.last_key is None or ledger.events[-1].at_utc > runtime.last_key[0]):
        later = [v for v in ledger.events if runtime.last_key is None or v.at_utc > runtime.last_key[0]]
        if any(v.kind not in {"budget", "submit_plan", "funding_cashflow"} for v in later):
            raise ValueError("Checkpoint journal is newer than runtime")
    if type(value["counter"]) is not int or value["counter"] != len(value["records"]):
        raise ValueError("Checkpoint execution journal counter mismatch")
    runtime.records, runtime.blockers, runtime.counter = list(value["records"]), list(value["blockers"]), value["counter"]
    return runtime, ledger
