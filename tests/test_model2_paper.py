"""Simplified Model 2 live paper-forward integration and broker isolation."""
from dataclasses import replace
from datetime import datetime

import pytest

from runner import _default_model2_scanner_factory
from scanner import AssetScanner
from trading.executor import Executor
from trading.model2_live import Model2LiveScanner
from trading.model2_paper import Model2PaperExecutor, Model2PaperScanner
from trading.model2_simple import SimplifiedModel2Strategy
from test_model2 import ASSET, _repo, _settings
from test_model2_lifecycle import example_signal


def test_default_model2_factory_uses_shared_executor_with_simplified_live_engine():
    settings, repo = _settings(), _repo()
    scanner = _default_model2_scanner_factory(ASSET, settings, repo, lambda: 1000)
    assert isinstance(scanner, AssetScanner)
    assert isinstance(scanner, Model2LiveScanner)
    assert isinstance(scanner.engine, SimplifiedModel2Strategy)
    assert type(scanner.executor) is Executor
    assert scanner.repo is repo
    assert scanner.settings is settings


def test_paper_executor_cannot_reach_order_send_even_when_master_is_enabled(monkeypatch):
    settings = _settings(auto_trading_override=True)
    executor = Model2PaperExecutor(settings=settings, asset=ASSET)
    calls = []
    monkeypatch.setattr(Executor, "_order_send", lambda *args:
                        calls.append(args) or pytest.fail("broker order attempted"))
    result = executor.execute(example_signal(), symbol="XAUUSD", equity=10000)
    assert result.status == "SKIPPED"
    assert result.reason == "model2_paper_forward_test_no_broker_order"
    assert result.lots == 0
    assert calls == []


def test_paper_scanner_reuses_database_reporting_pipeline_without_real_order():
    settings, repo = _settings(auto_trading_override=True), _repo()
    scanner = Model2PaperScanner(ASSET, settings=settings, repo=repo)
    signal = replace(example_signal(), setup_id="simple-paper-forward-1")
    assert scanner._on_signal(signal)
    assert repo.count_signals() == 1
    trade = repo.recent_trades()[0]
    assert trade.status == "SKIPPED"
    assert trade.reason == "model2_paper_forward_test_no_broker_order"
    assert trade.signal_id is not None


def test_paper_scanner_refuses_a_real_executor_injection():
    with pytest.raises(ValueError, match="non-broker executor"):
        Model2PaperScanner(
            ASSET, settings=_settings(), repo=_repo(),
            executor=Executor(settings=_settings(), asset=ASSET))


def test_paper_state_is_independent_and_restorable():
    settings, repo = _settings(), _repo()
    first = Model2PaperScanner(ASSET, settings=settings, repo=repo)
    first.engine._consumed["session/level"] = first.engine.m1[-1].t_utc \
        if first.engine.m1 else datetime(2026, 1, 1)
    first._persist_paper_state()
    second = Model2PaperScanner(ASSET, settings=settings, repo=repo)
    assert "session/level" in second.engine._consumed
    assert second._state_source.startswith("m2_simple_paper_state:")


def test_live_scanner_restores_the_existing_paper_consumption_state():
    settings, repo = _settings(), _repo()
    paper = Model2PaperScanner(ASSET, settings=settings, repo=repo)
    paper.engine._consumed["session/legacy-level"] = datetime(2026, 1, 1)
    paper._persist_paper_state()

    live = Model2LiveScanner(ASSET, settings=settings, repo=repo)
    assert "session/legacy-level" in live.engine._consumed
    live._persist_state()
    assert repo.recent_events_by_source(live._state_source)


def test_global_auto_trading_baseline_is_not_changed():
    settings = _settings(auto_trading=False, auto_trading_override=None)
    Model2PaperScanner(ASSET, settings=settings, repo=_repo())
    assert settings.auto_trading is False
    assert settings.auto_trading_override is None
