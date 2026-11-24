"""Mocked broker execution tests for live-capable Model 2 and Model 3."""
from dataclasses import replace
from types import SimpleNamespace
import sys

import pytest

from trading.asset_manager import Asset
from trading.executor import Executor
from trading.model2_live import Model2LiveScanner
from trading.model3_live import Model3LiveScanner
from trading.symbol_spec import SymbolSpec
from test_executor import _signal
from test_model2 import _repo, _settings


SPEC = SymbolSpec(
    symbol="XAUUSD.demo", contract_size=1.0, digits=2,
    volume_min=0.01, volume_step=0.01, volume_max=100.0,
    tick_size=1.0, tick_value=1.0,
)
ASSET = Asset(name="EXEC", broker_symbol="XAUUSD.demo", enabled=True,
              digits=2, spec=SPEC)


def _fake_mt5(monkeypatch):
    requests = []

    def order_send(request):
        requests.append(request)
        return SimpleNamespace(retcode=10009)

    module = SimpleNamespace(
        TRADE_ACTION_DEAL=1,
        ORDER_TYPE_BUY=10,
        ORDER_TYPE_SELL=11,
        ORDER_TIME_GTC=20,
        ORDER_FILLING_FOK=30,
        ORDER_FILLING_IOC=31,
        ORDER_FILLING_RETURN=32,
        order_send=order_send,
    )
    monkeypatch.setitem(sys.modules, "MetaTrader5", module)
    return requests


def _settings_for_execution(**changes):
    base = _settings(
        auto_trading=False,
        auto_trading_override=True,
        model_2_enabled=True,
        model_3_enabled=True,
        risk_percent=1.0,
        min_rr=1.5,
        order_deviation=17,
    )
    return replace(base, **changes)


def _execution_signal(model, direction, setup_id):
    geometry = ({"entry": 100.0, "sl": 98.0, "tp": 104.0}
                if direction == "buy"
                else {"entry": 100.0, "sl": 102.0, "tp": 96.0})
    return _signal(
        asset="EXEC", model=model, direction=direction,
        setup_id=setup_id, rr=2.0, **geometry,
    )


@pytest.mark.parametrize("scanner_cls,model", [
    (Model2LiveScanner, "MODEL_2"),
    (Model3LiveScanner, "MODEL_3"),
])
@pytest.mark.parametrize("direction,order_type", [("buy", 10), ("sell", 11)])
def test_models_submit_buy_and_sell_with_exact_broker_request(
        monkeypatch, scanner_cls, model, direction, order_type):
    requests = _fake_mt5(monkeypatch)
    repo = _repo()
    scanner = scanner_cls(
        ASSET, settings=_settings_for_execution(), repo=repo,
        equity_provider=lambda: 1000.0,
    )
    signal = _execution_signal(model, direction, f"{model}-{direction}")

    assert scanner._on_signal(signal) is True
    assert len(requests) == 1
    request = requests[0]
    assert request["symbol"] == "XAUUSD.demo"
    assert request["type"] == order_type
    assert request["volume"] == pytest.approx(5.0)
    assert request["price"] == pytest.approx(100.0)
    assert request["sl"] == pytest.approx(signal.sl)
    assert request["tp"] == pytest.approx(signal.tp)
    assert request["deviation"] == 17
    trade = repo.recent_trades()[0]
    assert trade.status == "SENT"
    assert trade.symbol == "XAUUSD.demo"
    assert trade.lots == pytest.approx(5.0)


@pytest.mark.parametrize("scanner_cls,model,flag", [
    (Model2LiveScanner, "MODEL_2", "model_2_enabled"),
    (Model3LiveScanner, "MODEL_3", "model_3_enabled"),
])
def test_individual_model_switch_blocks_only_that_model(
        monkeypatch, scanner_cls, model, flag):
    requests = _fake_mt5(monkeypatch)
    settings = _settings_for_execution(**{flag: False})
    repo = _repo()
    scanner = scanner_cls(
        ASSET, settings=settings, repo=repo, equity_provider=lambda: 1000.0)

    assert scanner._on_signal(_execution_signal(model, "buy", f"{model}-off")) is False
    assert requests == []
    assert repo.count_signals() == 0
    assert repo.recent_trades() == []


@pytest.mark.parametrize("scanner_cls,model", [
    (Model2LiveScanner, "MODEL_2"),
    (Model3LiveScanner, "MODEL_3"),
])
def test_global_auto_trading_false_blocks_broker_submission(
        monkeypatch, scanner_cls, model):
    requests = _fake_mt5(monkeypatch)
    settings = _settings_for_execution(auto_trading=False,
                                       auto_trading_override=None)
    repo = _repo()
    scanner = scanner_cls(
        ASSET, settings=settings, repo=repo, equity_provider=lambda: 1000.0)

    assert scanner._on_signal(
        _execution_signal(model, "buy", f"{model}-global-off")) is True
    assert requests == []
    trade = repo.recent_trades()[0]
    assert trade.status == "SKIPPED"
    assert trade.reason == "auto_trading_disabled"


@pytest.mark.parametrize("scanner_cls,model", [
    (Model2LiveScanner, "MODEL_2"),
    (Model3LiveScanner, "MODEL_3"),
])
def test_duplicate_signal_cannot_submit_a_second_order(
        monkeypatch, scanner_cls, model):
    requests = _fake_mt5(monkeypatch)
    repo = _repo()
    signal = _execution_signal(model, "buy", f"{model}-dedupe")
    first = scanner_cls(
        ASSET, settings=_settings_for_execution(), repo=repo,
        equity_provider=lambda: 1000.0)
    restarted = scanner_cls(
        ASSET, settings=_settings_for_execution(), repo=repo,
        equity_provider=lambda: 1000.0)

    assert first._on_signal(signal) is True
    assert restarted._on_signal(signal) is False
    assert len(requests) == 1
    assert repo.count_signals() == 1
    assert repo.count_trades() == 1


def test_model_trade_records_and_statistics_stay_independent(monkeypatch):
    requests = _fake_mt5(monkeypatch)
    repo = _repo()
    settings = _settings_for_execution()
    model2 = Model2LiveScanner(
        ASSET, settings=settings, repo=repo, equity_provider=lambda: 1000.0)
    model3 = Model3LiveScanner(
        ASSET, settings=settings, repo=repo, equity_provider=lambda: 1000.0)

    assert model2._on_signal(
        _execution_signal("MODEL_2", "buy", "independent-model-2"))
    assert model3._on_signal(
        _execution_signal("MODEL_3", "sell", "independent-model-3"))

    assert len(requests) == 2
    assert repo.model_performance("MODEL_2")["orders_sent"] == 1
    assert repo.model_performance("MODEL_3")["orders_sent"] == 1
    assert repo.model_performance("MODEL_1")["orders_sent"] == 0
    rows = repo.recent_signals()
    assert {row.model for row in rows} == {"MODEL_2", "MODEL_3"}


def test_live_scanners_reuse_the_shared_executor_class():
    settings = _settings_for_execution(auto_trading_override=None)
    model2 = Model2LiveScanner(ASSET, settings=settings, repo=_repo())
    model3 = Model3LiveScanner(ASSET, settings=settings, repo=_repo())
    assert type(model2.executor) is Executor
    assert type(model3.executor) is Executor
