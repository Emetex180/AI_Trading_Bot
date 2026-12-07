"""Read-only metrics over the live execution journal, not the Trade table."""
from __future__ import annotations

from decimal import Decimal
from itertools import groupby
from math import isfinite
from operator import attrgetter

from . import time_utils as tu
from .execution_trace import FILL_RETCODES, observed_positive, order_facts
from .risk_limits import ny_period_starts


def _latency_ms(samples):
    if not samples:
        return {"samples": 0, "mean": None, "p95": None}
    count = len(samples)
    rank = (95 * count + 99) // 100  # nearest-rank percentile
    return {"samples": count, "mean": sum(samples) / count / 1_000_000,
            "p95": sorted(samples)[rank - 1] / 1_000_000}


def _sample_duration(samples, event, key):
    if event is not None:
        value = event.evidence.get(key)
        if type(value) is int and 0 <= value <= 2**63 - 1:
            samples.append(value)


def _order_evidence(order, prepared):
    if (order is None or prepared is None or not prepared.broker_reference
            or prepared.broker_reference != order.broker_reference):
        return "", "", []
    data = order.evidence
    state, reason, deals = order_facts({**data, "state": data["reported_state"]},
                                      prepared.evidence["symbol"], prepared.direction)
    if state == "REJECTED" and not data.get("broker_order"):
        # A poll can echo the stored reply flag without finding a broker
        # order. Only the original native trace can witness that rejection.
        return "UNVERIFIED", reason, []
    return state, reason, deals


def _known_cancel_without_fill(state, observation):
    if state not in {"CANCELLED", "EXPIRED"} or "fill_history_incomplete" in observation["issues"]:
        return False
    order = observation.get("broker_order") or {}
    initial = observed_positive(order.get("volume_initial"))
    return initial is not None and initial == observed_positive(order.get("volume_current"))


def _slippage(call, fill_reply, deals, observation, direction):
    """One attempt-level sample. Never use a position or a strategy price."""
    requested = observed_positive(call.evidence.get("requested_price")) if call is not None else None
    if requested is None or direction not in {"buy", "sell"}:
        return None, False
    broker_price = None
    # Raw reconciliation evidence can include unusable deals. Only the exact
    # linked ones passed by order_facts() can price this order, and not when
    # the reconciler knows execution history is incomplete.
    issues = set(observation.get("issues", ()))
    linked = {d["ticket"]: d for d in deals}
    reported_ticket = fill_reply.get("deal_ticket")
    reported_volume = observed_positive(fill_reply.get("reported_fill_volume"))
    has_gaps = issues & {"fill_history_incomplete", "filled_volume_exceeds_request", "order_volume_mismatch"}
    if linked and not has_gaps and (not reported_ticket or reported_ticket in linked):
        prices = [(observed_positive(d.get("price")), observed_positive(d.get("volume"))) for d in linked.values()]
        if all(price is not None and volume is not None for price, volume in prices):
            weighted = [(Decimal(str(price)), Decimal(str(volume))) for price, volume in prices]
            total = sum(v for _, v in weighted)
            if reported_volume is None or total >= Decimal(str(reported_volume)):
                broker_price = sum(p * v for p, v in weighted) / total
    reconciled = broker_price is not None
    if broker_price is None:
        price = observed_positive(fill_reply.get("reported_fill_price"))
        if price is None or reported_volume is None:
            return None, False
        broker_price = Decimal(str(price))
    base = Decimal(str(requested))
    sign = 1 if direction == "buy" else -1
    bps = (broker_price - base) / base * (sign * 10_000)
    return (bps, reconciled) if isfinite(float(bps)) else (None, False)


def execution_monitoring_report(repo, through):
    """Summarize attempts generated today in NY and order facts observed by `through`."""
    start, _ = ny_period_starts(through)
    counts = dict.fromkeys(("signal_attempts", "submitted_attempts", "native_submissions",
        "broker_evidence_only", "filled_attempts", "rejected_attempts", "other_no_fill_attempts",
        "unconfirmed_orders", "prepared_unverified"), 0)
    signals, executed_signals, submitted_signals = set(), set(), set()
    submission_ns, response_ns, slippage_bps = [], [], []
    reconciled_prices = 0
    events = repo.execution_monitoring_events(start, through)
    for _, history in groupby(events, key=attrgetter("attempt_id")):
        first, latest_order = {}, None
        local_failure = native_rejection = False
        for event in history:
            first.setdefault(event.stage, event)
            if event.subject == "order" and event.evidence.get("source") == "reconciliation":
                latest_order = event
            if event.stage == "EXECUTION_FAILED":
                local_failure |= event.subject == ""
                native_rejection |= (event.subject == "broker_rejection"
                                     and event.evidence.get("source") == "order_send")

        generated = first["SIGNAL_GENERATED"]
        signal = (generated.model, generated.fingerprint)
        signals.add(signal)
        counts["signal_attempts"] += 1
        prepared, call, reply = (first.get(stage) for stage in (
            "SUBMISSION_PREPARED", "ORDER_SUBMITTED", "BROKER_RESPONSE"))
        if reply is not None and reply.evidence.get("source") != "order_send":
            reply = None
        state, issue, deals = _order_evidence(latest_order, prepared)
        observation = latest_order.evidence if latest_order is not None else {}
        if call is None and not deals and state in {"", "UNVERIFIED"}:
            if prepared is not None and "INELIGIBLE" not in first and not local_failure:
                counts["prepared_unverified"] += 1
            continue
        counts["submitted_attempts"] += 1
        submitted_signals.add(signal)
        if call is not None:
            counts["native_submissions"] += 1
            _sample_duration(submission_ns, call, "submission_latency_ns")
            _sample_duration(response_ns, reply, "response_latency_ns")
        else:
            counts["broker_evidence_only"] += 1

        returned = reply.evidence if call is not None and reply is not None else {}
        native_fill = returned.get("retcode") in FILL_RETCODES and bool(returned.get("deal_ticket"))
        filled = native_fill or bool(deals) or state in {"PARTIAL", "FILLED"}
        rejected = (bool(returned) and native_rejection) or state == "REJECTED"
        # Mere missing history cannot revoke a native reply. A contradiction
        # can leave the dispatch known but the disposition unverified.
        conflicting = issue not in {"", "order_identity_or_history_unverified"}
        if conflicting or (rejected and (filled or state not in {"", "UNVERIFIED", "REJECTED"})):
            counts["unconfirmed_orders"] += 1
        elif filled:
            counts["filled_attempts"] += 1
            executed_signals.add(signal)
            sample, reconciled = _slippage(call, returned if native_fill else {}, deals, observation, generated.direction)
            if sample is not None:
                slippage_bps.append(sample)
                reconciled_prices += int(reconciled)
        elif rejected:
            counts["rejected_attempts"] += 1
        elif _known_cancel_without_fill(state, observation):
            counts["other_no_fill_attempts"] += 1
        else:
            counts["unconfirmed_orders"] += 1

    submitted = counts["submitted_attempts"]
    samples = len(slippage_bps)
    return dict(counts, date_ny=tu.utc_to_ny(through).date().isoformat(),
                from_utc=start.isoformat() + "Z", through_utc=through.isoformat() + "Z",
                signals_generated=len(signals), signals_executed=len(executed_signals),
                repeat_dispatches=submitted - len(submitted_signals),
                rejection_frequency=counts["rejected_attempts"] / submitted if submitted else None,
                execution_success_rate=counts["filled_attempts"] / submitted if submitted else None,
                signal_to_execution_conversion=len(executed_signals) / len(signals) if signals else None,
                order_submission_latency_ms=_latency_ms(submission_ns),
                broker_response_latency_ms=_latency_ms(response_ns),
                slippage_bps={"samples": samples, "mean": float(sum(slippage_bps) / samples) if samples else None,
                              "adverse_samples": sum(bps > 0 for bps in slippage_bps),
                              "reconciled_samples": reconciled_prices})
