"""Task 2 integration tests. MT5 is mocked, including the sole test order send."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3
import sys
from types import SimpleNamespace as Row

import pytest
from sqlalchemy import create_engine, inspect

from database import models
from database.repository import Repository, ensure_schema
from trading import mt5_client, time_utils as tu
from trading.executor import ExecutionResult, Executor
from trading.mt5_client import BOT_ORDER_MAGIC, MT5Client
from trading.reconciliation import BrokerReconciler, history_start
from trading.risk_limits import account_key
from test_live_execution_models import _settings_for_execution
from test_executor import _broker_spec, _signal
from test_runner import _FakeClient, _env, _jobs, _wait_for

NOW = datetime(2026, 6, 2, 15)
OPENED = int((NOW - timedelta(minutes=10)).replace(tzinfo=timezone.utc).timestamp()) * 1000


def order(ticket=101, *, state=4, lots=1.0, remaining=0.0, symbol="TEST", side=0,
          comment="rewritten", magic=BOT_ORDER_MAGIC):
    return Row(ticket=ticket, state=state, volume_initial=lots, volume_current=remaining,
               symbol=symbol, type=side, comment=comment, magic=magic, time_done_msc=OPENED)


def deal(ticket=501, *, order=101, position=201, side=0, entry=0, lots=1.0, price=101.5,
         when=OPENED, comment="rewritten", magic=BOT_ORDER_MAGIC, symbol="TEST"):
    return Row(ticket=ticket, order=order, position_id=position, type=side, entry=entry,
               volume=lots, price=price, symbol=symbol, time_msc=when, comment=comment, magic=magic)


def position(ident=201, *, ticket=301, side=0, lots=1.0, when=OPENED, symbol="TEST"):
    return Row(identifier=ident, ticket=ticket, type=side, volume=lots, symbol=symbol,
               price_open=101.5, time_update_msc=when)


class Terminal:
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    TRADE_ACTION_DEAL = 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2

    def __init__(self):
        self.connected = True
        self.account = Row(login=77, server="FakeServer", name="", currency="USD", balance=1000,
                           equity=1000, margin_free=1000, leverage=30)
        self.active, self.working, self.orders, self.deals = [], [], [], []
        self.order_tickets = []
        self.position_ids = []
        self.order_window = None
        self.deal_window = None
        self.history_unavailable = False
        self.hide_range_history = False

    def terminal_info(self):
        return Row(connected=self.connected)

    def account_info(self):
        return self.account

    def orders_get(self):
        return self.working

    def positions_get(self):
        return self.active

    def history_orders_get(self, *dates, ticket=None):
        if self.history_unavailable:
            return None
        if ticket is not None:
            self.order_tickets.append(ticket)
            return [o for o in self.orders if o.ticket == ticket]
        self.order_window = dates
        return [] if self.hide_range_history else self.orders

    def history_deals_get(self, *dates, ticket=None, position=None):
        if self.history_unavailable:
            return None
        if ticket is not None:
            return [d for d in self.deals if d.order == ticket]
        if position is not None:
            self.position_ids.append(position)
            return [d for d in self.deals if d.position_id == position]
        self.deal_window = dates
        return [] if self.hide_range_history else self.deals

    def initialize(self, **_kwargs):
        pytest.fail("reconciliation must use the existing MT5 owner")

    def order_send(self, *_args):
        pytest.fail("reconciliation must never call order_send")


@pytest.fixture
def broker(monkeypatch):
    terminal = Terminal()
    monkeypatch.setattr(mt5_client, "_mt5", terminal)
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


def attempt(*, fingerprint="fp", reference=None, direction="buy", lots=1.0,
            status="SENT", reason="", outcome=""):
    return ExecutionResult(asset="TEST", symbol="TEST", direction=direction,
                           signal_fingerprint=fingerprint, entry=101.5, sl=99.0, tp=106.5,
                           lots=lots, status=status, reason=reason, requested_at_utc=NOW,
                           outcome=outcome, broker_reference=reference)


def register(repo, terminal, *, n=1, ticket=101, reply_deal=501, direction="buy", lots=1.0,
             retcode=10009, rejected=False, trade=True, status="SENT"):
    ref = f"ICT#{n:026x}"
    result = attempt(reference=ref, fingerprint=f"fp{n}", direction=direction, lots=lots, status=status)
    with repo.risk_transaction():
        repo.prepare_broker_submission(reference=ref, account_key=account_key(terminal.account),
            fingerprint=result.signal_fingerprint, symbol=result.symbol, direction=direction,
            requested_volume=result.lots, prepared_at_utc=NOW,
            order_ticket=str(ticket) if ticket else None, deal_ticket=str(reply_deal) if reply_deal else None,
            retcode=retcode, rejected=rejected)
    saved = repo.save_trade(result) if trade else None
    return ref, saved


def view(repo, terminal, kind, key):
    return repo.broker_observations(account_key(terminal.account))[(kind, str(key))]


def test_exact_native_tickets_match_distinct_position_and_keep_an_unrelated_hedge_unlinked(risk_store, broker, poll):
    terminal, _ = broker
    ref, trade = register(risk_store, terminal)
    terminal.orders = [order()]
    terminal.deals = [deal(), deal(502, order=102, position=202, side=1, magic=0)]
    terminal.active = [position(), position(202, ticket=302, side=1)]
    assert poll(risk_store) == ""
    obs = view(risk_store, terminal, "position", 201)
    assert obs["state"] == "OPEN" and obs["links"] == {ref: trade.id} and obs["issues"] == []
    assert obs["last_open"]["ticket"] == "301"
    stray = view(risk_store, terminal, "position", 202)
    assert stray["links"] == {} and "position_without_app_trade" in stray["issues"]
    assert view(risk_store, terminal, "submission", ref)["order_ticket"] == "101"
    assert terminal.position_ids == [201, 202]


def test_legacy_attempt_and_manual_position_do_not_match_by_symbol_volume_or_time(risk_store, broker, poll):
    terminal, _ = broker
    legacy = risk_store.save_trade(attempt())
    uncertain = risk_store.save_trade(attempt(fingerprint="old-uncertain", status="FAILED",
                                               reason="broker_rejected:10012"))
    paper = risk_store.save_trade(attempt(fingerprint="paper", status="SKIPPED", outcome="OPEN"))
    terminal.active = [position()]
    terminal.deals = [deal(magic=0)]
    assert not poll(risk_store)
    assert view(risk_store, terminal, "position", 201)["issues"] == ["position_without_app_trade"]
    records = risk_store.broker_observations("")
    assert records[("legacy_trade", str(legacy.id))]["state"] == "UNVERIFIED"
    assert records[("legacy_trade", str(uncertain.id))]["state"] == "UNVERIFIED"
    assert ("legacy_trade", str(paper.id)) not in records
    assert risk_store.count_trades() == 3 and paper.outcome == "OPEN"


def test_closed_position_after_restart_is_audited_without_rewriting_trade_or_signal(risk_store, broker, poll):
    terminal, _ = broker
    ref, trade = register(risk_store, terminal)
    terminal.orders, terminal.deals, terminal.active = [order()], [deal()], [position()]
    signal = risk_store.save_signal(_signal(setup_id="preserve-original"))
    assert not poll(risk_store)
    terminal.active = []
    terminal.deals.append(deal(502, order=306, side=1, entry=1, price=106.4, when=OPENED + 20_000))
    with Repository(settings=risk_store.settings) as reopened:
        assert not poll(reopened)
        obs = view(reopened, terminal, "position", 201)
        assert obs["state"] == "CLOSED" and obs["links"] == {ref: trade.id}
        assert obs["closing_deal"]["ticket"] == "502"
        assert obs["closing_deal"]["price"] == 106.4
        assert obs["closing_deal"]["volume"] == 1.0
        assert obs["closing_deal"]["broker_time_msc"] == OPENED + 20_000
        events = reopened.recent_events_by_source("reconciliation")
        assert any('"previous_state": "OPEN"' in e.message and '"state": "CLOSED"' in e.message
                   for e in events)
        terminal.deals.clear()  # no downgrade or fabricated close on truncated history
        assert not poll(reopened)
        assert view(reopened, terminal, "position", 201) == obs
        assert len(reopened.recent_events_by_source("reconciliation")) == len(events)
        old = reopened.recent_trades()[0]
        assert (old.status, old.outcome, old.exit_price, old.exit_time_utc) == ("SENT", "", None, None)
        assert reopened.get_signal(signal.id).setup_id == "preserve-original"


@pytest.mark.parametrize("truncated", [[], [deal(502, order=306, side=1, entry=1, when=OPENED + 2000)],
    [deal(lots=0.5), deal(502, order=306, side=1, entry=1, lots=0.5, when=OPENED + 2000)],
    [deal(), deal(502, order=306, side=1, entry=1, price=None, when=OPENED + 2000)]])
def test_absent_position_with_incomplete_history_does_not_close(risk_store, broker, poll, truncated):
    terminal, _ = broker
    register(risk_store, terminal)
    terminal.orders, terminal.deals, terminal.active = [order()], [deal()], [position()]
    assert not poll(risk_store)
    terminal.active, terminal.deals = [], truncated
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "position", 201)
    assert obs["state"] == "MISSING_UNVERIFIED"
    assert obs["last_open"]["volume"] == 1.0 and "closing_deal" not in obs
    assert "position_missing_without_close_evidence" in obs["issues"]
    assert risk_store.count_trades() == 1


@pytest.mark.parametrize("failure", ["disconnect", "positions_none", "history_none"])
def test_unavailable_broker_snapshot_never_resolves_existing_discrepancy(risk_store, broker, poll, failure):
    terminal, _ = broker
    terminal.active = [position()]
    terminal.deals = [deal()]
    assert not poll(risk_store)
    last = view(risk_store, terminal, "position", 201)
    terminal.active = None if failure == "positions_none" else []
    terminal.connected = failure != "disconnect"
    terminal.history_unavailable = failure == "history_none"
    assert poll(risk_store)
    assert view(risk_store, terminal, "position", 201) == last
    assert risk_store.broker_observations("")[("poll", "terminal")]["state"] == "UNAVAILABLE"
    events = risk_store.recent_events_by_source("reconciliation")
    assert poll(risk_store)
    assert len(risk_store.recent_events_by_source("reconciliation")) == len(events)


@pytest.mark.parametrize("state, expected", [(5, "REJECTED"), (2, "CANCELLED"), (6, "EXPIRED")])
def test_terminal_order_states_do_not_become_positions(risk_store, broker, poll, state, expected):
    terminal, _ = broker
    ref, trade = register(risk_store, terminal, reply_deal=None)
    terminal.working = [order(state=1, remaining=1.0)]
    assert not poll(risk_store)
    assert view(risk_store, terminal, "submission", ref)["state"] == "PLACED"
    terminal.working = []
    terminal.orders = [order(state=state)]
    terminal.hide_range_history = True  # ticket lookup still works across NY lookback
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "submission", ref)
    assert obs["state"] == expected and obs["observed_filled_volume"] is None and obs["deals"] == []
    assert view(risk_store, terminal, "order", 101)["state"] == expected
    assert terminal.order_tickets == [101]
    assert not any(k[0] == "position" for k in risk_store.broker_observations(account_key(terminal.account)))
    assert trade.status == "SENT"


def test_a_disappeared_working_order_cannot_be_called_cancelled(risk_store, broker, poll):
    terminal, _ = broker
    ref, _trade = register(risk_store, terminal, reply_deal=None)
    terminal.working = [order(state=1, remaining=1.0)]
    assert not poll(risk_store)
    terminal.working.clear()
    assert not poll(risk_store)
    assert view(risk_store, terminal, "order", 101)["state"] == "UNVERIFIED"
    assert view(risk_store, terminal, "submission", ref)["state"] == "UNVERIFIED"


def test_definitive_broker_rejection_without_an_order_record(risk_store, broker, poll):
    terminal, _ = broker
    ref, _ = register(risk_store, terminal, ticket=None, reply_deal=None, retcode=10006,
                      rejected=True, status="FAILED")
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "submission", ref)
    assert obs["state"] == "REJECTED" and obs["retcode"] == 10006
    assert obs["order_ticket"] is None and obs["observed_filled_volume"] is None


def test_partial_fill_and_cancelled_remainder_preserve_observed_deal_volume(risk_store, broker, poll):
    terminal, _ = broker
    ref, original = register(risk_store, terminal, retcode=10010, status="FAILED")
    terminal.working = [order(state=3, remaining=0.6)]
    terminal.deals = [deal(lots=0.4)]
    terminal.active = [position(lots=0.4)]
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "submission", ref)
    assert obs["state"] == "PARTIAL" and obs["partially_executed"] is True
    assert obs["observed_filled_volume"] == 0.4
    assert "app_failure_with_broker_fill" in obs["issues"]
    assert "fill_history_incomplete" not in obs["issues"]
    terminal.working, terminal.orders = [], [order(state=2)]
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "submission", ref)
    assert obs["state"] == "CANCELLED" and obs["partially_executed"] is True
    assert obs["observed_filled_volume"] == 0.4 and original.status == "FAILED"
    assert view(risk_store, terminal, "position", 201)["last_open"]["volume"] == 0.4


def test_cancelled_remainder_keeps_known_missing_deal_volume(risk_store, broker, poll):
    terminal, _ = broker
    ref, _ = register(risk_store, terminal)
    terminal.working = [order(state=3, remaining=0.4)]  # order reports at least 0.6 filled
    terminal.deals = [deal(lots=0.2)]                  # history only confirms 0.2
    assert not poll(risk_store)
    assert "fill_history_incomplete" in view(risk_store, terminal, "submission", ref)["issues"]
    terminal.working, terminal.orders = [], [order(state=2)]
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "submission", ref)
    assert obs["state"] == "CANCELLED" and obs["observed_filled_volume"] == 0.2
    assert obs["minimum_reported_fill_volume"] == 0.6
    assert "fill_history_incomplete" in obs["issues"]
    terminal.deals.append(deal(502, lots=0.4, when=OPENED + 2000))
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "submission", ref)
    assert obs["observed_filled_volume"] == 0.6 and obs["partially_executed"] is True
    assert "fill_history_incomplete" not in obs["issues"]


def test_position_can_open_and_close_between_polls_with_full_origin_history(risk_store, broker, poll):
    terminal, _ = broker
    register(risk_store, terminal, ticket=201)
    terminal.orders = [order(201)]
    terminal.deals = [deal(order=201), deal(502, order=302, entry=1, side=1, when=OPENED + 2000)]
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "position", 201)
    assert obs["state"] == "CLOSED" and obs["last_open"] is None
    assert obs["closing_deal"]["ticket"] == "502"


def test_receipt_or_reported_fill_without_deals_does_not_create_a_position(risk_store, broker, poll):
    terminal, _ = broker
    ref, _ = register(risk_store, terminal)
    assert not poll(risk_store)
    assert view(risk_store, terminal, "submission", ref)["state"] == "UNVERIFIED"
    terminal.orders = [order()]
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "submission", ref)
    assert obs["state"] == "FILLED"  # broker order state only
    assert obs["observed_filled_volume"] is None and "fill_history_incomplete" in obs["issues"]
    assert not any(k[0] == "position" for k in risk_store.broker_observations(account_key(terminal.account)))


def test_exact_attempt_is_durable_before_send_and_timeout_can_be_matched_after_restart(risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    requests = []
    account = account_key(terminal.account)
    path = str(risk_store.session.get_bind().url.database)

    def timeout(request):
        requests.append(request)
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("select reference, account_key from broker_submissions").fetchone() == (
                request["comment"], account)
        return None

    monkeypatch.setattr(terminal, "order_send", timeout)
    ex = Executor(settings=_settings_for_execution(broker_reconciliation_enabled=True),
                  spec=_broker_spec("TEST"), repo=risk_store, risk_client=client)
    result = ex.execute(_signal(), symbol="TEST", equity=1000)
    assert result.status == "FAILED" and result.reason == "broker_rejected:?"
    assert result.broker_reference
    assert requests[0]["magic"] == BOT_ORDER_MAGIC and len(requests[0]["comment"]) <= 31
    assert "broker_reference" not in result.as_dict()
    # Simulate a worker lost before save_trade, then broker evidence arrives.
    with Repository(settings=risk_store.settings) as reopened:
        assert not poll(reopened)
        ref = result.broker_reference
        assert view(reopened, terminal, "submission", ref)["state"] == "UNVERIFIED"
        terminal.orders = [order(comment=ref, lots=result.lots)]
        terminal.deals = [deal(lots=result.lots)]  # deal comment itself may be rewritten
        terminal.active = [position(lots=result.lots)]
        assert not poll(reopened)
        assert "broker_submission_without_app_trade" in view(reopened, terminal, "submission", ref)["issues"]
        assert "position_without_app_trade" in view(reopened, terminal, "position", 201)["issues"]
        assert reopened.count_trades() == 0
        actual = reopened.save_trade(result)
        assert reopened.save_trade(result).id == actual.id
        assert not poll(reopened)
        assert view(reopened, terminal, "position", 201)["links"] == {ref: actual.id}
        events = reopened.recent_events_by_source("reconciliation")
        assert not poll(reopened)
        assert len(reopened.recent_events_by_source("reconciliation")) == len(events)
        assert reopened.count_trades() == 1 and len(requests) == 1


def test_native_reply_ids_keep_full_precision_when_broker_rewrites_comments(risk_store, broker, poll, monkeypatch):
    terminal, client = broker
    native_order, native_deal = 2**63 + 101, 2**63 + 501
    monkeypatch.setattr(terminal, "order_send", lambda _request: Row(
        retcode=10009, order=native_order, deal=native_deal))
    ex = Executor(settings=_settings_for_execution(broker_reconciliation_enabled=True),
                  spec=_broker_spec("TEST"), repo=risk_store, risk_client=client)
    result = ex.execute(_signal(), symbol="TEST", equity=1000)
    trade = risk_store.save_trade(result)
    assert result.status == "SENT"
    [anchor] = risk_store.broker_submissions(account_key(terminal.account))
    assert (anchor.order_ticket, anchor.deal_ticket) == (str(native_order), str(native_deal))
    terminal.orders = [order(native_order, lots=result.lots)]
    terminal.deals = [deal(native_deal, order=native_order, lots=result.lots)]
    terminal.active = [position(lots=result.lots)]
    assert not poll(risk_store)
    assert view(risk_store, terminal, "position", 201)["links"] == {result.broker_reference: trade.id}


def test_ambiguous_native_id_or_reference_is_not_attached_to_two_trades(risk_store, broker, poll):
    terminal, _ = broker
    left, _ = register(risk_store, terminal, n=1)
    right, _ = register(risk_store, terminal, n=2)
    terminal.orders, terminal.deals, terminal.active = [order()], [deal()], [position()]
    assert not poll(risk_store)
    for ref in (left, right):
        assert view(risk_store, terminal, "submission", ref)["issues"] == ["ambiguous_broker_identity"]
    assert view(risk_store, terminal, "position", 201)["links"] == {}


def test_mismatches_remain_unresolved_when_history_later_goes_missing(risk_store, broker, poll):
    terminal, _ = broker
    ref, _ = register(risk_store, terminal)
    terminal.orders = [order(lots=2, symbol="OTHER", side=1)]
    terminal.deals = [deal()]
    terminal.active = [position(side=1, lots=0.8, symbol="OTHER")]
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "submission", ref)
    assert {"order_volume_mismatch", "order_symbol_mismatch", "order_direction_mismatch"} <= set(obs["issues"])
    mismatch = "position_volume_mismatch_or_incomplete_history"
    assert mismatch in view(risk_store, terminal, "position", 201)["issues"]
    terminal.deals.clear()
    assert not poll(risk_store)
    assert mismatch in view(risk_store, terminal, "position", 201)["issues"]


def test_netting_reversal_updates_same_identifier_and_does_not_attribute_total_to_one_trade(risk_store, broker, poll):
    terminal, _ = broker
    buy, first = register(risk_store, terminal)
    sell, second = register(risk_store, terminal, n=2, ticket=102, reply_deal=502, lots=1.5, direction="sell")
    terminal.orders = [order()]
    terminal.deals, terminal.active = [deal()], [position()]
    assert not poll(risk_store)
    reversed_at = OPENED + 30_000
    terminal.orders.append(order(102, lots=1.5, side=1))
    terminal.deals.append(deal(502, order=102, entry=2, side=1, lots=1.5, when=reversed_at))
    terminal.active = [position(ticket=777, side=1, lots=0.5, when=reversed_at)]
    assert not poll(risk_store)
    obs = view(risk_store, terminal, "position", 201)
    assert obs["state"] == "OPEN" and obs["issues"] == []
    assert obs["last_open"]["ticket"] == "777" and obs["last_open"]["volume"] == 0.5
    assert obs["links"] == {buy: first.id, sell: second.id}
    terminal.active.clear()
    terminal.deals.append(deal(503, order=103, entry=1, side=0, lots=0.5, when=reversed_at + 1000))
    assert not poll(risk_store)
    assert view(risk_store, terminal, "position", 201)["state"] == "CLOSED"


def test_other_account_view_and_empty_history_cannot_close_a_known_position(risk_store, broker, poll):
    terminal, _ = broker
    register(risk_store, terminal)
    terminal.active, terminal.deals, terminal.orders = [position()], [deal()], [order()]
    original_account = account_key(terminal.account)
    assert not poll(risk_store)
    terminal.account.login += 1
    terminal.active, terminal.deals, terminal.orders = [], [], []
    assert not poll(risk_store)
    assert risk_store.broker_observations(original_account)[("position", "201")]["state"] == "OPEN"
    assert risk_store.broker_observations(account_key(terminal.account)) == {}


def test_account_switch_during_probe_discards_the_entire_pass(risk_store, broker, poll, monkeypatch):
    terminal, _ = broker
    original = account_key(terminal.account)

    def switched():
        terminal.account.login += 1
        return [position()]

    monkeypatch.setattr(terminal, "positions_get", switched)
    assert "account changed" in poll(risk_store)
    assert risk_store.broker_observations(original) == {}
    assert risk_store.broker_observations(account_key(terminal.account)) == {}


def test_reconciliation_cannot_release_existing_capacity_hold(risk_store, broker, poll):
    terminal, _ = broker
    acct = account_key(terminal.account)
    with risk_store.risk_transaction():
        risk_store.get_risk_state(acct, create=True).capacity_claim = "original"
    terminal.active = [position()]
    assert not poll(risk_store)
    assert risk_store.get_risk_state(acct).capacity_claim == "original"


def test_stale_pass_cannot_overwrite_newer_observations(risk_store):
    key = ("account", "position", "42")
    risk_store.save_broker_observations(NOW, account="account", entries={key: {"state": "OPEN"}})
    risk_store.save_broker_observations(NOW - timedelta(seconds=1), account="account",
                                        entries={key: {"state": "CLOSED"}})
    assert risk_store.broker_observations("account")[("position", "42")] == {"state": "OPEN"}


def test_ny_history_window_uses_midnight_across_dst_and_mt5_receives_aware_boundaries(risk_store, broker, poll):
    assert history_start(datetime(2026, 3, 9, 4, 0)) == datetime(2026, 3, 8, 5, 0)
    assert history_start(datetime(2026, 3, 10, 4, 0)) == datetime(2026, 3, 9, 4, 0)
    terminal, _ = broker
    assert not poll(risk_store)
    assert terminal.order_window == terminal.deal_window
    assert terminal.deal_window[0] == history_start(NOW).replace(tzinfo=timezone.utc)
    assert terminal.deal_window[1] == (NOW + timedelta(seconds=1)).replace(tzinfo=timezone.utc)


def test_schema_upgrade_is_repeatable_and_keeps_original_records(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    try:
        old = [t for t in models.Base.metadata.sorted_tables if t.name not in
               {"broker_submissions", "broker_observations"}]
        models.Base.metadata.create_all(engine, tables=old)
        with Repository(engine=engine) as repo:
            original = repo.save_trade(attempt())
            oid = original.id
        ensure_schema(engine)
        ensure_schema(engine)
        assert {"broker_submissions", "broker_observations"} <= set(inspect(engine).get_table_names())
        with Repository(engine=engine) as repo:
            assert repo.count_trades() == 1 and repo.recent_trades()[0].id == oid
    finally:
        engine.dispose()


def test_live_runner_reconciles_in_the_owned_session_with_auto_trading_off(tmp_path, monkeypatch):
    settings, maker = _env(tmp_path, monkeypatch)
    class OwnedTerminal(_FakeClient):
        def account_info(self):
            assert self.connected
            return Row(login=77, server="FakeServer", currency="USD")

        def working_orders(self):
            assert self.connected
            return ()

        def order_history(self, *_args):
            assert self.connected
            return ()

        trade_deals = order_history

        def open_positions(self):
            assert self.connected
            return (position(),)

        def deals_for_position(self, ident):
            assert ident == "201" and self.connected
            return (deal(),)

    terminal = OwnedTerminal()
    jobs = _jobs(replace(settings, broker_reconciliation_enabled=True, auto_trading=False,
                         model_3_enabled=False), maker, client_factory=lambda _: terminal)
    monkeypatch.setattr(jobs, "_session_gate", lambda *_: (False, "sleeping", None))
    try:
        assert jobs.start_live()["ok"]

        def saw_snapshot():
            with maker() as session:
                repo = Repository(session=session)
                return bool(repo.broker_observations("").get(("poll", "terminal"), {}).get("account_key"))

        assert _wait_for(saw_snapshot)
        with maker() as session:
            repo = Repository(session=session)
            assert repo.count_trades() == 0
            assert any('"kind": "position"' in e.message
                       for e in repo.recent_events_by_source("reconciliation"))
    finally:
        jobs.shutdown()
