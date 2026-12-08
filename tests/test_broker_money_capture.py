"""Task 3 (Phase 2): broker monetary evidence capture.

Money fields (profit/commission/swap/fee) and raw account trade_mode are
persisted verbatim into existing observation JSON for newly observed deals.
Missing reports stay null (never zero, never guessed); pre-existing
observation shapes are neither rewritten nor broken. MT5 is fully faked.
"""
from datetime import timedelta
from types import SimpleNamespace as Row

import pytest

from database import models
from trading import mt5_client, time_utils as tu
from trading.mt5_client import BOT_ORDER_MAGIC, MT5Client
from trading.reconciliation import BrokerReconciler
from trading.risk_limits import account_key
from test_broker_reconciliation import NOW, OPENED, Terminal, deal, order, position, register, view
from test_live_execution_models import _settings_for_execution

_ABSENT = object()


def money_deal(ticket=501, *, order=101, position=201, side=0, entry=0, lots=1.0,
               price=101.5, when=OPENED, profit=_ABSENT, commission=_ABSENT,
               swap=_ABSENT, fee=_ABSENT):
    """A terminal deal row; money fields are attributes only when passed."""
    fields = dict(ticket=ticket, order=order, position_id=position, type=side,
                  entry=entry, volume=lots, price=price, symbol="TEST",
                  time_msc=when, comment="rewritten", magic=BOT_ORDER_MAGIC)
    for name, value in (("profit", profit), ("commission", commission),
                        ("swap", swap), ("fee", fee)):
        if value is not _ABSENT:
            fields[name] = value
    return Row(**fields)


@pytest.fixture
def broker(monkeypatch):
    terminal = Terminal()
    monkeypatch.setattr(mt5_client, "_mt5", terminal)
    import sys
    monkeypatch.setitem(sys.modules, "MetaTrader5", terminal)
    return terminal, MT5Client(_settings_for_execution())


@pytest.fixture
def poll(broker, monkeypatch):
    _, client = broker
    clock = [NOW]
    monkeypatch.setattr(tu, "now_utc", lambda: clock[0])

    def run(repo):
        clock[0] += timedelta(seconds=1)
        return BrokerReconciler(client, repo).run()

    return run


def close_position_lifecycle(terminal, repo, poll, *, in_deal, closing_deal):
    """Drive one registered position from OPEN to proven CLOSED."""
    ref, trade = register(repo, terminal)
    terminal.orders = [order()]
    terminal.deals = [in_deal]
    terminal.active = [position()]
    assert poll(repo) == ""
    terminal.active = []
    terminal.deals.append(closing_deal)
    assert poll(repo) == ""
    return ref, trade


def poll_details(repo):
    return repo.broker_observations("")[( "poll", "terminal")]


# --------------------------------------------------------------------------- #
# Money capture
# --------------------------------------------------------------------------- #

def test_all_four_money_fields_captured_verbatim(risk_store, broker, poll):
    terminal, _ = broker
    ref, trade = close_position_lifecycle(
        terminal, risk_store, poll,
        in_deal=money_deal(profit=0.0, commission=-0.7, swap=0.0, fee=0.0),
        closing_deal=money_deal(502, order=306, side=1, entry=1, price=106.4,
                                when=OPENED + 20_000, profit=50.25,
                                commission=-0.7, swap=-1.25, fee=-0.05))

    submission = view(risk_store, terminal, "submission", ref)
    opening = submission["deals"][0]
    assert (opening["profit"], opening["commission"],
            opening["swap"], opening["fee"]) == (0.0, -0.7, 0.0, 0.0)

    position_obs = view(risk_store, terminal, "position", 201)
    assert position_obs["state"] == "CLOSED"
    closing = position_obs["closing_deal"]
    assert (closing["profit"], closing["commission"],
            closing["swap"], closing["fee"]) == (50.25, -0.7, -1.25, -0.05)
    # Per-deal retention on the position: opening fill and closing deal each
    # carry their own monetary evidence separately.
    by_ticket = {d["ticket"]: d for d in position_obs["deals"]}
    assert by_ticket["501"]["commission"] == -0.7
    assert by_ticket["502"]["profit"] == 50.25
    assert by_ticket["502"]["swap"] == -1.25


def test_missing_money_fields_are_null_not_zero(risk_store, broker, poll):
    terminal, _ = broker
    # Base fake deals carry no money attributes at all (older terminals).
    close_position_lifecycle(
        terminal, risk_store, poll,
        in_deal=deal(),
        closing_deal=deal(502, order=306, side=1, entry=1, price=106.4,
                          when=OPENED + 20_000))
    position_obs = view(risk_store, terminal, "position", 201)
    for record in (position_obs["closing_deal"], *position_obs["deals"]):
        for field in ("profit", "commission", "swap", "fee"):
            assert field in record
            assert record[field] is None


def test_reported_zero_money_is_zero_not_null(risk_store, broker, poll):
    terminal, _ = broker
    close_position_lifecycle(
        terminal, risk_store, poll,
        in_deal=money_deal(profit=0.0, commission=0.0, swap=0.0, fee=0.0),
        closing_deal=money_deal(502, order=306, side=1, entry=1, price=106.4,
                                when=OPENED + 20_000, profit=0.0,
                                commission=0.0, swap=0.0, fee=0.0))
    closing = view(risk_store, terminal, "position", 201)["closing_deal"]
    for field in ("profit", "commission", "swap", "fee"):
        assert closing[field] == 0.0
        assert closing[field] is not None


def test_nonfinite_or_non_numeric_money_becomes_null(risk_store, broker, poll):
    terminal, _ = broker
    close_position_lifecycle(
        terminal, risk_store, poll,
        in_deal=money_deal(profit=float("inf"), commission="bad"),
        closing_deal=money_deal(502, order=306, side=1, entry=1, price=106.4,
                                when=OPENED + 20_000, profit=1.0,
                                commission=0.0, swap=0.0, fee=0.0))
    opening = view(risk_store, terminal, "position", 201)["deals"][0]
    assert opening["profit"] is None
    assert opening["commission"] is None


def test_multiple_fills_retain_individual_money(risk_store, broker, poll):
    terminal, _ = broker
    ref, trade = register(risk_store, terminal)
    terminal.orders = [order()]
    terminal.deals = [
        money_deal(501, lots=0.4, price=101.5, commission=-0.3),
        money_deal(502, lots=0.6, price=101.6, commission=-0.4, when=OPENED + 1_000),
    ]
    terminal.active = [position(when=OPENED + 2_000)]
    assert poll(risk_store) == ""
    terminal.active = []
    terminal.deals.append(money_deal(
        503, order=306, side=1, entry=1, lots=1.0, price=106.4,
        when=OPENED + 20_000, profit=25.5, commission=-0.7, swap=0.0, fee=0.0))
    assert poll(risk_store) == ""

    submission = view(risk_store, terminal, "submission", ref)
    commissions = {d["ticket"]: d["commission"] for d in submission["deals"]}
    assert commissions == {"501": -0.3, "502": -0.4}

    position_obs = view(risk_store, terminal, "position", 201)
    money_by_ticket = {d["ticket"]: d.get("profit") for d in position_obs["deals"]}
    assert money_by_ticket["503"] == 25.5
    # The persisted closing deal alone is never the position's whole story:
    # its profit sits beside each opening fill's own evidence.
    assert len(position_obs["deals"]) == 3
    assert position_obs["closing_deal"]["ticket"] == "503"


# --------------------------------------------------------------------------- #
# Account trade_mode capture
# --------------------------------------------------------------------------- #

def test_trade_mode_captured_when_reported(risk_store, broker, poll):
    terminal, _ = broker
    terminal.account.trade_mode = 2  # raw broker int, as reported
    assert poll(risk_store) == ""
    details = poll_details(risk_store)
    assert details["trade_mode"] == 2
    assert details["account_key"] == account_key(terminal.account)
    assert details["state"] == "OBSERVED"


def test_trade_mode_missing_is_null_never_guessed(risk_store, broker, poll):
    terminal, _ = broker
    assert poll(risk_store) == ""  # fake account reports no trade_mode
    details = poll_details(risk_store)
    assert details["trade_mode"] is None
    # No classification keys are invented anywhere in the poll evidence.
    assert set(details) == {"state", "account_key", "error", "trade_mode"}
    assert "demo" not in str(details).lower() and "live" not in str(details).lower()


def test_trade_mode_null_when_broker_unavailable(risk_store, broker, poll):
    terminal, _ = broker
    terminal.account.trade_mode = 0
    terminal.connected = False
    assert poll(risk_store)  # error string: pass unavailable
    details = poll_details(risk_store)
    assert details["state"] == "UNAVAILABLE"
    assert details["trade_mode"] is None


# --------------------------------------------------------------------------- #
# Compatibility: old shapes readable, history never rewritten, no duplication
# --------------------------------------------------------------------------- #

def test_pre_task3_observation_shape_is_untouched(risk_store, broker, poll):
    terminal, _ = broker
    account = account_key(terminal.account)
    old_details = {
        "state": "CLOSED", "issues": [], "links": {},
        "last_open": {"identifier": "777", "ticket": "1", "symbol": "TEST",
                      "direction": "buy", "volume": 1.0, "price_open": 101.5,
                      "broker_update_msc": OPENED},
        "closing_deal": {"ticket": "778", "order": "779", "position": "777",
                         "symbol": "TEST", "direction": "sell", "entry": 1,
                         "volume": 1.0, "price": 106.4,
                         "broker_time_msc": OPENED + 5000},
    }
    row = models.BrokerObservation(account_key=account, kind="position",
                                   record_key="777", checked_at_utc=NOW,
                                   details=old_details)
    risk_store.session.add(row)
    risk_store.session.commit()
    checked_before = risk_store.session.get(
        models.BrokerObservation, (account, "position", "777")).checked_at_utc

    assert poll(risk_store) == ""  # terminal reports nothing new

    after = risk_store.session.get(
        models.BrokerObservation, (account, "position", "777"))
    assert after.details == old_details          # not rewritten, no new keys
    assert "deals" not in after.details
    assert "profit" not in after.details["closing_deal"]
    assert after.checked_at_utc == checked_before


def test_repeated_polls_do_not_duplicate_evidence(risk_store, broker, poll):
    terminal, _ = broker
    ref, trade = close_position_lifecycle(
        terminal, risk_store, poll,
        in_deal=money_deal(profit=0.0, commission=-0.7, swap=0.0, fee=0.0),
        closing_deal=money_deal(502, order=306, side=1, entry=1, price=106.4,
                                when=OPENED + 20_000, profit=50.25,
                                commission=-0.7, swap=-1.25, fee=-0.05))
    position_first = view(risk_store, terminal, "position", 201)
    submission_first = view(risk_store, terminal, "submission", ref)

    assert poll(risk_store) == ""
    assert poll(risk_store) == ""

    position_after = view(risk_store, terminal, "position", 201)
    submission_after = view(risk_store, terminal, "submission", ref)
    assert position_after["deals"] == position_first["deals"]
    assert submission_after["deals"] == submission_first["deals"]
    assert len(position_after["deals"]) == 2  # still in + out, exactly once each


def test_existing_evidence_fields_preserved(risk_store, broker, poll):
    terminal, _ = broker
    ref, trade = close_position_lifecycle(
        terminal, risk_store, poll,
        in_deal=money_deal(profit=0.0, commission=-0.7, swap=0.0, fee=0.0),
        closing_deal=money_deal(502, order=306, side=1, entry=1, price=106.4,
                                when=OPENED + 20_000, profit=50.25,
                                commission=-0.7, swap=-1.25, fee=-0.05))
    submission = view(risk_store, terminal, "submission", ref)
    for key in ("state", "trade_id", "fingerprint", "order_ticket",
                "response_deal_ticket", "retcode", "broker_order", "deals",
                "issues"):
        assert key in submission
    position_obs = view(risk_store, terminal, "position", 201)
    for key in ("state", "last_open", "closing_deal", "links", "issues"):
        assert key in position_obs
    # money fields are additive: the pre-Task-3 deal keys remain, and the
    # internal-only fields stay stripped from public evidence.
    for record in position_obs["deals"]:
        for key in ("ticket", "order", "position", "symbol", "direction",
                    "entry", "volume", "price", "broker_time_msc"):
            assert key in record
        assert "magic" not in record and "comment" not in record
