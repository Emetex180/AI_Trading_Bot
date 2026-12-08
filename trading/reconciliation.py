"""Read-only MT5 reconciliation in the scanner's existing terminal session.

A submission is an attempt, an order is not a position, and an empty history is
not evidence of closure. These observations never edit a Trade or release a
risk hold. Broker timestamps are retained at their supplied precision.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from math import isfinite

from sqlalchemy.exc import SQLAlchemyError

from . import time_utils as tu
from .mt5_client import BOT_ORDER_MAGIC, MT5Error, broker_ticket
from .risk_limits import RiskUnavailable, account_key

POLL_SECONDS = 60.0
_ORDER_STATES = {0: "STARTED", 1: "PLACED", 2: "CANCELLED", 3: "PARTIAL",
                 4: "FILLED", 5: "REJECTED", 6: "EXPIRED", 7: "REQUEST_ADD",
                 8: "REQUEST_MODIFY", 9: "REQUEST_CANCEL"}
_TERMINAL = {"CANCELLED", "FILLED", "REJECTED", "EXPIRED"}


def history_start(now):
    """Previous NY midnight, independent of the machine and broker clocks."""
    if tu.NY_TZ is None:
        raise RiskUnavailable("America/New_York timezone data unavailable")
    ny_midnight = tu.utc_to_ny(now).replace(hour=0, minute=0, second=0, microsecond=0)
    return tu.ny_to_utc(ny_midnight - timedelta(days=1))


def _id(raw, field):
    value = broker_ticket(getattr(raw, field, None))
    if value is None:
        raise MT5Error(f"Invalid broker {field} in account view")
    return value


def _number(value, *, minimum=None):
    if type(value) not in (int, float) or not isfinite(value):
        return None
    if minimum is not None and value < minimum:
        return None
    return float(value)


def _account_trade_mode(info):
    """Raw broker ACCOUNT_TRADE_MODE_* int, or None when not reported.

    Phase 2 Task 3 capture: stored verbatim in poll evidence. Never mapped
    to demo/live labels here, and never guessed when the terminal account
    object carried no such field (uncertainty preserved as null).
    """
    value = getattr(info, "trade_mode", None)
    return value if type(value) is int else None


def _stamp(raw, field):
    msec = getattr(raw, field + "_msc", None)
    seconds = getattr(raw, field, None)
    if type(msec) is int and msec > 0:
        return msec
    return seconds * 1000 if type(seconds) is int and seconds > 0 else None


def _side(value):
    return "buy" if value == 0 else "sell" if value == 1 else None


def _symbol(raw):
    value = getattr(raw, "symbol", None)
    return value if isinstance(value, str) and value else None


def _order(raw):
    order_type = getattr(raw, "type", None)
    side = _side(order_type % 2) if type(order_type) is int and 0 <= order_type < 8 else None
    return {"ticket": _id(raw, "ticket"), "symbol": _symbol(raw), "direction": side,
            "state": _ORDER_STATES.get(getattr(raw, "state", None), "UNVERIFIED"),
            "volume_initial": _number(getattr(raw, "volume_initial", None), minimum=0),
            "volume_current": _number(getattr(raw, "volume_current", None), minimum=0),
            "broker_done_msc": _stamp(raw, "time_done"),
            "comment": getattr(raw, "comment", ""), "magic": getattr(raw, "magic", None)}


def _deal(raw):
    if getattr(raw, "type", None) not in (0, 1):  # cash adjustments are not fills
        return None
    # Broker-reported monetary fields, captured verbatim (Phase 2 Task 3).
    # Missing/non-finite reports stay None (JSON null) via _number: absence
    # must remain distinguishable from a genuine 0.0, and no value is ever
    # derived, converted or rounded. Older terminals may lack `fee`.
    return {"ticket": _id(raw, "ticket"), "order": _id(raw, "order"),
            "position": _id(raw, "position_id"), "symbol": _symbol(raw),
            "direction": _side(raw.type), "entry": getattr(raw, "entry", None),
            "volume": _number(getattr(raw, "volume", None), minimum=0),
            "price": _number(getattr(raw, "price", None)), "broker_time_msc": _stamp(raw, "time"),
            "comment": getattr(raw, "comment", ""), "magic": getattr(raw, "magic", None),
            "profit": _number(getattr(raw, "profit", None)),
            "commission": _number(getattr(raw, "commission", None)),
            "swap": _number(getattr(raw, "swap", None)),
            "fee": _number(getattr(raw, "fee", None))}


def _position(raw):
    facts = {"identifier": _id(raw, "identifier"), "ticket": _id(raw, "ticket"),
             "symbol": _symbol(raw), "direction": _side(getattr(raw, "type", None)),
             "volume": _number(getattr(raw, "volume", None), minimum=0),
             "price_open": _number(getattr(raw, "price_open", None)),
             "broker_update_msc": _stamp(raw, "time_update")}
    if not all(facts[name] for name in ("symbol", "direction", "volume")):
        raise MT5Error("Incomplete open position in broker view")
    return facts


def _index(rows, normalize, key="ticket"):
    result = {}
    for raw in rows:
        if (row := normalize(raw)) is not None:
            ident = row[key]
            if ident in result and result[ident] != row:
                raise MT5Error(f"Conflicting broker rows for {key}")
            result[ident] = row
    return result


def _public(row):
    return {k: v for k, v in row.items() if k not in {"magic", "comment"}}


def _position_deals(deals):
    """Every deal fact known for one position, in deterministic order.

    Phase 2 Task 3: each deal keeps its own broker-reported monetary fields
    (captured in :func:`_deal`), so a position closed through several deals
    retains per-deal evidence - no later consumer has to (or may) treat the
    single closing deal as the whole position result.
    """
    def key(deal):
        try:
            ticket = int(deal.get("ticket"))
        except (TypeError, ValueError):
            ticket = 0
        return (deal.get("broker_time_msc") or 0, ticket)

    return [_public(deal) for deal in sorted(deals, key=key)]


def _merge_deals(target, rows):
    for ticket, row in rows.items():
        if ticket in target and _public(target[ticket]) != _public(row):
            raise MT5Error("Conflicting fill facts in broker history")
        target[ticket] = row


def _net_history(deals, checkpoint):
    """Replay broker BUY/SELL deals, including netting reversal (INOUT).

    Return None for a suffix, missing facts, or an inconsistent book. Match
    a previous live checkpoint before trusting a history to explain its closure.
    """
    if not deals or any(not d["broker_time_msc"] or not d["volume"] or not d["symbol"]
                        or d["price"] is None or d["entry"] not in (0, 1, 2, 3) for d in deals):
        return None
    fills = sorted(deals, key=lambda d: (d["broker_time_msc"], int(d["ticket"])))
    if fills[0]["entry"] != 0:
        return None
    symbol = fills[0]["symbol"]
    net = at_checkpoint = Decimal(0)
    ctime = checkpoint.get("broker_update_msc") if checkpoint else None
    for index, fill in enumerate(fills):
        if fill["symbol"] != symbol or (index and not net):
            return None
        size = Decimal(str(fill["volume"])) * (1 if fill["direction"] == "buy" else -1)
        entry = fill["entry"]
        if entry == 0 and net and (net > 0) != (size > 0):
            return None
        if entry != 0:
            if not net or (net > 0) == (size > 0) or ((abs(size) > abs(net)) != (entry == 2)):
                return None
        net += size
        if ctime is not None and fill["broker_time_msc"] <= ctime:
            at_checkpoint = net
    previous_ok = bool(ctime and checkpoint["symbol"] == symbol
        and at_checkpoint == Decimal(str(checkpoint["volume"])) * (1 if checkpoint["direction"] == "buy" else -1))
    return net, symbol, fills[-1], previous_ok, fills[0]


class BrokerReconciler:
    def __init__(self, client, repo):
        self.client, self.repo = client, repo

    def run(self) -> str:
        """Collect broker evidence without a SQLite writer lock; publish once."""
        now, account, error = tu.now_utc(), None, ""
        entries, trade_mode = {}, None
        try:
            info = self.client.account_info()
            account = account_key(info)
            trade_mode = _account_trade_mode(info)
            entries = self._compare(account, history_start(now), now)
            if account_key(self.client.account_info()) != account:
                raise MT5Error("Broker account changed during reconciliation")
        except SQLAlchemyError:
            self.repo.session.rollback()
            raise  # do not label a storage failure a broker outage
        except (MT5Error, RiskUnavailable) as exc:
            error = str(exc)
        except Exception as exc:
            error = f"Broker evidence unavailable ({type(exc).__name__})"
        self.repo.save_broker_observations(now, account=account, entries=entries,
                                            error=error, trade_mode=trade_mode)
        return error

    def _compare(self, account, since, now):
        client = self.client
        prior = self.repo.broker_observations(account)
        submissions = self.repo.broker_submissions(account)
        trades = self.repo.broker_submission_trades(account)
        working = _index(client.working_orders(), _order)
        historical = _index(client.order_history(since, now), _order)
        orders = working | {key: row for key, row in historical.items()
                            if key not in working or row["state"] in _TERMINAL}
        probed_orders = set(orders)

        def exact_order(ticket):
            if ticket not in probed_orders:
                loaded = _index(client.order_by_ticket(ticket), _order)
                if set(loaded) - {ticket}:
                    raise MT5Error("Order history returned a different ticket")
                orders.update(loaded)
                probed_orders.add(ticket)
            return orders.get(ticket)

        for (kind, ticket), row in prior.items():
            if kind == "order" and row["state"] not in _TERMINAL:
                exact_order(ticket)
        for sub in submissions:
            old = prior.get(("submission", sub.reference), {})
            known = sub.order_ticket or old.get("order_ticket")
            if known is not None and old.get("state") not in _TERMINAL:
                exact_order(known)

        deals = _index(client.trade_deals(since, now), _deal)
        positions = _index(client.open_positions(), _position, "identifier")
        watches = set(positions) | {key for (kind, key), row in prior.items()
                                    if kind == "position" and row["state"] != "CLOSED"}
        position_deals = {}

        def exact_position(ident):
            if ident not in position_deals:
                loaded = _index(client.deals_for_position(ident), _deal)
                if any(d["position"] != ident for d in loaded.values()):
                    raise MT5Error("Position history returned a different identifier")
                position_deals[ident] = list(loaded.values())
                _merge_deals(deals, loaded)
            return position_deals[ident]

        for ident in sorted(watches):
            exact_position(ident)

        by_reference = defaultdict(set)
        for item in (working, historical, orders, deals):
            for row in item.values():
                if row["magic"] == BOT_ORDER_MAGIC and isinstance(row["comment"], str):
                    by_reference[row["comment"]].add(row.get("order", row["ticket"]))
        by_order = defaultdict(dict)
        for deal in deals.values():
            by_order[deal["order"]][deal["ticket"]] = deal
        candidates, owners = {}, defaultdict(set)
        for sub in submissions:
            old = prior.get(("submission", sub.reference), {})
            reply_deal = deals.get(sub.deal_ticket)
            tickets = by_reference[sub.reference] | {t for t in (
                sub.order_ticket, reply_deal["order"] if reply_deal else None,
                old.get("order_ticket")) if t is not None}
            candidates[sub.reference] = tickets
            for ticket in tickets:
                owners[ticket].add(sub.reference)

        entries, links, known_deals = {}, defaultdict(dict), defaultdict(set)
        for sub in submissions:
            old = prior.get(("submission", sub.reference), {})
            trade = trades.get(sub.trade_id)
            tickets = candidates[sub.reference]
            ticket = next(iter(tickets)) if len(tickets) == 1 else None
            if len(tickets) > 1 or (ticket is not None and len(owners[ticket]) > 1):
                details = dict(old, state="UNVERIFIED", issues=["ambiguous_broker_identity"],
                               candidate_order_tickets=sorted(tickets), trade_id=trade.id if trade else None,
                               fingerprint=sub.fingerprint)
            else:
                order = orders.get(ticket)
                fills = by_order[ticket]
                if ticket is not None:
                    # Use exact tickets after restart/rollover. Completed proofs
                    # survive normal truncation of broker history.
                    if order is None and old.get("state") not in _TERMINAL:
                        order = exact_order(ticket)
                    if (order is None or order["state"] != "PLACED") and (
                            old.get("state") not in _TERMINAL or "fill_history_incomplete" in old.get("issues", [])):
                        extra = _index(client.deals_for_order(ticket), _deal)
                        if any(d["order"] != ticket for d in extra.values()):
                            raise MT5Error("Deal history returned a different order ticket")
                        _merge_deals(fills, extra)
                details = self._submission(sub, ticket, order, fills, old, trade)
                for fill in details["deals"]:
                    ident = fill["position"]
                    links[ident][sub.reference] = details["trade_id"]
                    known_deals[ident].add(fill["ticket"])
                    watches.add(ident)
            entries[(account, "submission", sub.reference)] = details

        # Unattached bot orders remain broker facts, never synthesized trades.
        for ticket, order in orders.items():
            old = prior.get(("order", ticket), {})
            if order["magic"] != BOT_ORDER_MAGIC and ticket not in owners and not old:
                continue
            references = sorted(owners[ticket])
            issues = [] if len(references) == 1 and len(candidates[references[0]]) == 1 else [
                "order_without_unique_submission"]
            if old.get("state") in _TERMINAL and order["state"] not in _TERMINAL:
                entries[(account, "order", ticket)] = dict(old, issues=sorted(set(
                    issues + ["working_order_conflicts_with_terminal_history"])))
            else:
                entries[(account, "order", ticket)] = {"state": order["state"], "broker": _public(order),
                    "submission_references": references, "issues": issues}
        for (kind, ticket), old in prior.items():
            if kind == "order" and ticket not in orders and old["state"] not in _TERMINAL:
                entries[(account, kind, ticket)] = dict(old, state="UNVERIFIED",
                    issues=sorted(set(old.get("issues", ())) | {"order_missing_without_terminal_evidence"}))

        for ident in sorted(watches):
            old = prior.get(("position", ident), {})
            active = positions.get(ident)
            if active is None and old.get("state") == "CLOSED":
                # No new broker evidence to retract a confirmed close. Exact
                # associations can still be learned later (e.g. after a crash).
                if links[ident]:
                    match = old.get("links", {}) | links[ident]
                    issues = set(old["issues"])
                    if any(match.values()):
                        issues.discard("position_without_app_trade")
                    else:
                        issues.add("position_without_app_trade")
                    entries[(account, "position", ident)] = dict(old, links=match, issues=sorted(issues))
                continue
            entries[(account, "position", ident)] = self._position_result(
                ident, active, old, exact_position(ident), links[ident], known_deals[ident])

        for row in self.repo.unlinked_broker_trades(since, now):
            entries[("", "legacy_trade", str(row.id))] = {"state": "UNVERIFIED", "trade_id": row.id,
                "local_status": row.status, "issues": ["legacy_no_account_or_broker_id"]}
        return entries

    @staticmethod
    def _submission(sub, ticket, order, fills, old, trade):
        old_order = old.get("broker_order")
        # Keep positive terminal facts even if the current history has a gap.
        if old_order and old_order["state"] in _TERMINAL and (
                order is None or order["state"] not in _TERMINAL):
            order = old_order
        state = order["state"] if order else "REJECTED" if sub.rejected and not fills else "UNVERIFIED"
        observed = {d["ticket"]: d for d in old.get("deals", []) if d["order"] == ticket}
        observed.update({t: _public(fill) for t, fill in fills.items()})
        facts = [observed[t] for t in sorted(observed, key=int)]
        usable = all(d["volume"] and d["price"] is not None and d["broker_time_msc"] for d in facts)
        filled = sum((Decimal(str(d["volume"])) for d in facts), Decimal(0)) if facts and usable else None
        requested = Decimal(str(sub.requested_volume))
        issues = []
        if state == "UNVERIFIED":
            issues.append("order_status_unverified")
        if (order or facts) and trade is None:
            issues.append("broker_submission_without_app_trade")
        if trade is not None and ((trade.fingerprint, trade.symbol, trade.direction, trade.lots) != (
                sub.fingerprint, sub.symbol, sub.direction, sub.requested_volume) or trade.outcome):
            issues.append("app_trade_fields_mismatch")
        if trade is not None and trade.status == "FAILED" and facts:
            issues.append("app_failure_with_broker_fill")
        if order:
            if order["symbol"] != sub.symbol:
                issues.append("order_symbol_mismatch" if order["symbol"] else "order_symbol_unavailable")
            if order["direction"] != sub.direction:
                issues.append("order_direction_mismatch" if order["direction"] else "order_direction_unavailable")
            if order["volume_initial"] is None:
                issues.append("order_volume_unavailable")
            elif Decimal(str(order["volume_initial"])) != requested:
                issues.append("order_volume_mismatch")
        if any(d["symbol"] != sub.symbol or d["direction"] != sub.direction for d in facts):
            issues.append("fill_symbol_or_direction_mismatch")
        if filled is not None and filled > requested:
            issues.append("filled_volume_exceeds_request")
        remaining = order.get("volume_current") if order else None
        initial = order.get("volume_initial") if order else None
        expected = Decimal(str(initial)) if state == "FILLED" and initial else (
            requested if state == "FILLED" else None)
        reported = old.get("minimum_reported_fill_volume")
        minimum = Decimal(str(reported)) if reported is not None else Decimal(0)
        if state == "PARTIAL" and initial is not None and remaining is not None and initial > remaining:
            minimum = max(minimum, Decimal(str(initial)) - Decimal(str(remaining)))
        if expected is not None:
            minimum = max(minimum, expected)
        # Keep a known shortfall when the unfilled remainder is cancelled or
        # expires. The order's report is a lower bound, not an invented fill.
        if (not usable or (filled is None and (state == "PARTIAL" or old.get("partially_executed") is True))
                or (minimum > 0 and (filled is None or filled < minimum))
                or (expected is not None and filled != expected)):
            issues.append("fill_history_incomplete")
        if sub.rejected and (facts or (order and state not in {"REJECTED", "UNVERIFIED"})):
            issues.append("broker_rejection_conflicts_with_order_or_deal")
        if state == "PARTIAL":
            partial = True
        elif filled is not None:
            partial = 0 < filled < requested
        elif old.get("partially_executed") is True:
            partial = True
        else:
            partial = False if state == "REJECTED" and sub.rejected else None
        return {"state": state, "trade_id": trade.id if trade else None, "fingerprint": sub.fingerprint,
                "order_ticket": ticket, "response_deal_ticket": sub.deal_ticket, "retcode": sub.retcode,
                "broker_order": _public(order) if order else old_order, "deals": facts,
                "minimum_reported_fill_volume": float(minimum) if minimum else None,
                "observed_filled_volume": float(filled) if filled is not None else None,
                "partially_executed": partial, "issues": sorted(issues)}

    @staticmethod
    def _position_result(ident, active, old, deals, links, known_deals):
        # References associate a trade with specific deals on this position;
        # netted positions are not owned by any one trade or model.
        matched = old.get("links", {}) | links
        issues = set(old.get("issues", ()))
        if any(matched.values()):
            issues.discard("position_without_app_trade")
        else:
            issues.add("position_without_app_trade")
        last_open = old.get("last_open")
        book = _net_history(deals, last_open) if known_deals <= {d["ticket"] for d in deals} else None
        if active:
            issues.discard("position_missing_without_close_evidence")
            if old.get("state") == "CLOSED":
                issues.add("closed_position_reappeared")
            update = active["broker_update_msc"]
            if book is None or update is None or book[2]["broker_time_msc"] > update:
                issues.add("position_history_incomplete")
            else:
                issues.difference_update({"position_history_incomplete", "position_symbol_mismatch",
                    "position_volume_mismatch_or_incomplete_history", "position_direction_mismatch_or_incomplete_history"})
                net, symbol, _, _, _ = book
                if active["symbol"] != symbol:
                    issues.add("position_symbol_mismatch")
                if active["volume"] != float(abs(net)):
                    issues.add("position_volume_mismatch_or_incomplete_history")
                if net and active["direction"] != ("buy" if net > 0 else "sell"):
                    issues.add("position_direction_mismatch_or_incomplete_history")
            return {"state": "OPEN", "last_open": active,
                    "deals": _position_deals(deals),
                    "links": matched, "issues": sorted(issues)}

        if book is not None:
            net, _, last, checkpoint_ok, first = book
            # Without a live checkpoint, additionally require the opening
            # order that created this identifier. Never use ticket equality
            # to associate an arbitrary live position with an application row.
            origin_ok = checkpoint_ok if last_open else first["order"] == ident
            newer_than_open = not last_open or (last_open.get("broker_update_msc") is not None
                and last["broker_time_msc"] > last_open["broker_update_msc"])
            if not net and origin_ok and newer_than_open and last["entry"] in (1, 3):
                issues.discard("position_missing_without_close_evidence")
                issues.discard("position_history_incomplete")
                return {"state": "CLOSED", "last_open": last_open, "closing_deal": _public(last),
                        "deals": _position_deals(deals),
                        "links": matched, "issues": sorted(issues)}
        issues.add("position_missing_without_close_evidence")
        return {"state": "MISSING_UNVERIFIED", "last_open": last_open,
                "deals": _position_deals(deals),
                "links": matched, "issues": sorted(issues)}
