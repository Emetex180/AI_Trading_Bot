"""Task 4: pre-dispatch volume checks with mocked MT5 and temporary SQLite."""
from dataclasses import replace

import pytest
from sqlalchemy import select

from database import models
from trading.asset_manager import Asset
from trading.executor import Executor
from trading.instrument import prepare_asset

from test_asset_preparation import _SpecClient
from test_execution_trace import scanner, signal
from test_executor import _broker_spec
from test_live_execution_models import _fake_mt5, _settings_for_execution

SYMBOL = "TEST.m"
SPEC = replace(_broker_spec(SYMBOL), volume_min=0.25, volume_max=1.0, volume_step=0.25)


def executor(repo, spec=SPEC):
    return Executor(spec=spec, repo=repo, settings=_settings_for_execution(
        broker_reconciliation_enabled=False, risk_emergency_stop=False,
        risk_max_daily_loss=None, risk_max_weekly_loss=None, risk_max_drawdown=None,
        risk_max_open_positions=None, risk_max_concurrent_exposure=None, risk_max_trades_per_model=None))


@pytest.mark.parametrize("side,order_type", [("buy", 10), ("sell", 11)])
@pytest.mark.parametrize("equity,expected", [(50, 0.25), (80, 0.25), (200, 1.0), (300, 1.0)])
def test_buy_and_sell_send_only_the_valid_risk_sized_amount(
        risk_store, monkeypatch, side, order_type, equity, expected):
    calls = _fake_mt5(monkeypatch)
    ex = executor(risk_store)
    result = ex.execute(signal(direction=side), symbol=SYMBOL, equity=equity)
    assert (result.status, result.lots) == ("SENT", expected)
    [request] = calls
    assert (request["symbol"], request["type"], request["volume"]) == (SYMBOL, order_type, expected)


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("lots,reason", [(0.249, "volume_below_min"), (1.01, "volume_above_max"),
                                        (0.26, "volume_off_step")])
def test_invalid_final_volumes_are_rejected_not_adjusted(risk_store, monkeypatch, side, lots, reason):
    calls = _fake_mt5(monkeypatch)
    ex = executor(risk_store)
    monkeypatch.setattr(ex.risk, "size_position", lambda *_: lots)
    result = ex.execute(signal(direction=side), symbol=SYMBOL, equity=100)
    assert (result.status, result.reason, result.lots) == ("SKIPPED", reason, lots)
    assert calls == []


@pytest.mark.parametrize("lots", [0, -1, float("nan"), float("inf"), -float("inf"), None,
                                  True, "0.50", 2**53 + 1, 10**400])
def test_invalid_sizing_outputs_do_not_reach_mt5(risk_store, monkeypatch, lots):
    calls = _fake_mt5(monkeypatch)
    ex = executor(risk_store)
    monkeypatch.setattr(ex.risk, "size_position", lambda *_: lots)
    result = ex.execute(signal(), symbol=SYMBOL, equity=100)
    assert (result.status, result.reason, result.lots) == ("SKIPPED", "invalid_lot_size", 0.0)
    assert calls == []


@pytest.mark.parametrize("equity", [float("nan"), float("inf"), 10**400])
def test_nonfinite_or_overflowing_sizing_input_fails_safely(risk_store, monkeypatch, equity):
    calls = _fake_mt5(monkeypatch)
    result = executor(risk_store).execute(signal(), symbol=SYMBOL, equity=equity)
    assert (result.status, result.reason) == ("SKIPPED", "invalid_lot_size")
    assert not calls


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("minimum,step,first_lot", [(0.25, 0.25, 0.25), (0.15, 0.1, 0.2)])
def test_sizing_does_not_raise_just_under_budget_to_first_tradable_step(
        risk_store, monkeypatch, side, minimum, step, first_lot):
    calls = _fake_mt5(monkeypatch)
    ex = executor(risk_store, replace(SPEC, volume_min=minimum, volume_step=step))
    # Both directions have a 2.0 stop; 1% of the equity is the risk budget.
    budget_lots = first_lot - 1e-12
    result = ex.execute(signal(direction=side), symbol=SYMBOL, equity=budget_lots * 200)
    assert (result.status, result.reason, result.lots) == ("SKIPPED", "invalid_lot_size", 0.0)
    assert calls == []
    result = ex.execute(signal(direction=side), symbol=SYMBOL, equity=first_lot * 200)
    assert (result.status, result.lots) == ("SENT", first_lot)
    assert calls[0]["volume"] == first_lot


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_fine_broker_steps_do_not_round_lots_up_to_eight_decimals(risk_store, monkeypatch, side):
    calls = _fake_mt5(monkeypatch)
    ex = executor(risk_store, replace(SPEC, volume_min=8e-9, volume_step=1e-9))
    result = ex.execute(signal(direction=side), symbol=SYMBOL, equity=8.1e-9 * 200)
    # A fixed eight-place round would send 1e-8 lots, beyond the risk budget.
    assert (result.status, result.lots) == ("SENT", 8e-9)
    assert calls[0]["volume"] == 8e-9


@pytest.mark.parametrize("step,quantity", [(0.1, 0.3), (0.03, 0.15), (0.001, 0.009)])
def test_decimal_grid_accepts_aligned_quantities_without_a_float_remainder(step, quantity):
    spec = replace(SPEC, volume_min=step, volume_step=step)
    assert spec.order_volume_rejection(SYMBOL, quantity) is None
    assert spec.order_volume_rejection(SYMBOL, quantity + step * 1e-8) == "volume_off_step"


def test_a_cap_that_produces_an_off_step_amount_is_not_forwarded(risk_store, monkeypatch):
    calls = _fake_mt5(monkeypatch)
    spec = replace(SPEC, volume_min=0.1, volume_max=0.95, volume_step=0.1)
    result = executor(risk_store, spec).execute(signal(), symbol=SYMBOL, equity=300)
    assert (result.status, result.reason, result.lots) == ("SKIPPED", "volume_off_step", 0.95)
    assert calls == []


@pytest.mark.parametrize("spec,reason", [
    (None, "broker_volume_limits_unavailable"),
    (replace(SPEC, symbol="TEST"), "broker_volume_symbol_mismatch"),
    (replace(SPEC, volume_min=0), "broker_volume_limits_unavailable"),
    (replace(SPEC, volume_max=0), "broker_volume_limits_unavailable"),
    (replace(SPEC, volume_step=0), "broker_volume_limits_unavailable"),
    (replace(SPEC, volume_step=float("nan")), "broker_volume_limits_unavailable"),
    (replace(SPEC, volume_max=float("inf")), "broker_volume_limits_unavailable"),
    (replace(SPEC, volume_step=-0.25), "broker_volume_limits_unavailable"),
    (replace(SPEC, volume_min=1.0, volume_max=0.75), "broker_volume_limits_invalid"),
    (replace(SPEC, volume_min=0.26, volume_max=0.49), "broker_volume_limits_invalid"),
])
def test_limits_must_be_usable_and_belong_to_the_resolved_symbol(risk_store, monkeypatch, spec, reason):
    calls = _fake_mt5(monkeypatch)
    ex = executor(risk_store, spec)
    monkeypatch.setattr(ex.risk, "size_position", lambda *_: 0.5)
    result = ex.execute(signal(), symbol=SYMBOL, equity=100)
    assert (result.status, result.reason) == ("SKIPPED", reason)
    assert not calls


@pytest.mark.parametrize("partial", [True, False])
def test_registry_fallbacks_can_size_offline_but_are_not_verified_broker_limits(
        risk_store, monkeypatch, partial):
    calls = _fake_mt5(monkeypatch)
    asset = Asset("TEST", SYMBOL, volume_min=0.25, volume_step=0.25, volume_max=1.0)
    client = _SpecClient({SYMBOL: {"name": SYMBOL, "volume_min": 0.25, "volume_max": 1.0}}) if partial else object()
    resolved, spec = prepare_asset(client, asset, resolve=False)
    assert resolved.spec is spec and spec.round_volume(0.55) == 0.5
    result = executor(risk_store, spec).execute(signal(), symbol=SYMBOL, equity=100)
    assert (result.status, result.reason) == ("SKIPPED", "broker_volume_limits_unavailable")
    assert not calls


def test_prepared_live_spec_validates_the_actual_broker_symbol(risk_store, monkeypatch):
    calls = _fake_mt5(monkeypatch)
    asset = Asset("TEST", "TEST", volume_min=0.01, volume_step=0.01, volume_max=100.0)
    client = _SpecClient({SYMBOL: {"name": SYMBOL, "volume_min": 0.25,
                                  "volume_step": 0.25, "volume_max": 1.0}})
    resolved, spec = prepare_asset(client, asset, resolve=True)
    result = executor(risk_store, spec).execute(signal(), symbol=resolved.broker_symbol, equity=160)
    assert (result.status, result.lots) == ("SENT", 0.75)
    assert calls[0]["symbol"] == SYMBOL and calls[0]["volume"] == 0.75


def test_blocked_volume_is_traced_without_reserving_capacity_or_anchoring_an_order(risk_store, monkeypatch):
    calls = _fake_mt5(monkeypatch)
    live = scanner(risk_store, None, broker_reconciliation_enabled=True,
                   risk_max_trades_per_model=1, risk_max_open_positions=1)
    monkeypatch.setattr(live.executor.risk, "size_position", lambda *_: 0.015)
    sig = signal()
    assert live._on_signal(sig)
    [trade] = risk_store.recent_trades()
    assert (trade.status, trade.reason, trade.lots) == ("SKIPPED", "volume_off_step", 0.015)
    events = risk_store.execution_events(signal_id=trade.signal_id)
    assert [e.stage for e in events] == ["SIGNAL_GENERATED", "SIGNAL_APPROVED", "RISK_VALIDATED",
                                        "INELIGIBLE", "TRADE_RECORDED"]
    assert events[-2].reason == "volume_off_step"
    assert not risk_store.risk_claims()
    assert risk_store.recent_events_by_source("risk_submission:MODEL_1") == []
    assert risk_store.session.scalars(select(models.BrokerSubmission)).all() == []
    assert calls == []
