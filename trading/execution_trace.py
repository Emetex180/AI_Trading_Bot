"""Execution trace identity and conservative interpretation of broker evidence.

These helpers do not trade, poll MT5, or infer an individual trade's P/L from
an account position (which can aggregate several trades on a netting account).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from sys import float_info

# PLACED, DONE, and DONE_PARTIAL attest to the request, not an open position.
FILL_RETCODES = frozenset({10009, 10010})
ACCEPTED_RETCODES = FILL_RETCODES | {10008}


def observed_positive(value) -> float | None:
    """A usable native price or volume; reject missing values and zero sentinels."""
    if type(value) in (int, float) and 0 < value <= float_info.max:
        return float(value)
    return None


@dataclass(frozen=True)
class ExecutionTrace:
    attempt_id: str
    signal_id: int | None
    fingerprint: str
    model: str
    asset: str
    direction: str
    # Process-local clock for the synchronous live path; never reconstructed.
    started_ns: int | None = field(default=None, compare=False, repr=False)


_IDENTITY_CONFLICTS = frozenset({
    "ambiguous_broker_identity", "order_symbol_mismatch", "order_direction_mismatch",
    "fill_symbol_or_direction_mismatch", "broker_rejection_conflicts_with_order_or_deal",
})


def order_facts(submission, symbol, direction):
    """Return the observed order state, its evidence, and usable linked deals."""
    order = submission.get("broker_order") or {}
    state = submission["state"]
    issues = submission["issues"]
    deals = submission.get("deals", [])
    conflict = set(issues) & _IDENTITY_CONFLICTS
    # An order's rejection does not prove no execution when the reply also
    # reported a fill or a deal ticket, even if deal history is unavailable.
    if state == "REJECTED" and (deals or submission.get("response_deal_ticket")
                                or submission.get("retcode") in (10009, 10010)):
        conflict.add("broker_rejection_conflicts_with_order_or_deal")
    if conflict:
        return "UNVERIFIED", ",".join(sorted(conflict)), []

    ticket = submission.get("order_ticket")
    order_verified = (ticket is not None and order.get("ticket") == ticket
                      and order.get("symbol") == symbol and order.get("direction") == direction)
    linked = [d for d in deals if ticket is not None and d["order"] == ticket
              and d["symbol"] == symbol and d["direction"] == direction and d["volume"]]
    # A retained order state without verified order or deal identity is not a
    # new disposition. A no-fill reply is already recorded by the Executor.
    if not order_verified and not linked and state != "REJECTED":
        return "UNVERIFIED", "order_identity_or_history_unverified", []
    if state == "REJECTED" and order and not order_verified:
        return "UNVERIFIED", "order_identity_or_history_unverified", []
    return state, "", linked


def position_fact(position, opening_deals, symbol, direction):
    """An opening/increasing deal must actually link to the position evidence."""
    state = position["state"]
    if state == "OPEN":
        opened = position.get("last_open") or {}
        updated = opened.get("broker_update_msc")
        if (opened.get("symbol") == symbol and opened.get("direction") == direction
                and updated is not None and all(d["broker_time_msc"] <= updated for d in opening_deals)):
            return "CONFIRMED", opened, ""
        return "POSITION_UNVERIFIED", opened, "open_snapshot_does_not_confirm_linked_opening"
    if state == "CLOSED":
        closing = position.get("closing_deal") or {}
        if closing.get("symbol") == symbol and closing.get("broker_time_msc"):
            end = (closing["broker_time_msc"], int(closing["ticket"]))
            if all((d["broker_time_msc"], int(d["ticket"])) < end for d in opening_deals):
                return "POSITION_CLOSED", closing, ""
        return "POSITION_UNVERIFIED", None, "closure_not_verified_after_linked_opening"
    if state == "MISSING_UNVERIFIED":
        return "POSITION_UNVERIFIED", None, "position_missing_without_close_evidence"
    return None
