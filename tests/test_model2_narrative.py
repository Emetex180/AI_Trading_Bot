"""Durable Model 2 observation state and simulated R21–R25 events, not broker management."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json

import pytest

from test_model2 import ASSET, _settings, _repo, _strategy, _feed, history, confirmation, ready
from test_model2_lifecycle import scanner, quote, example_signal
from test_model2_reconstruction import context
from trading.model2 import OBSERVATION_LOCKED, REASSESSMENT_REQUIRED
from trading.model2_policy import RiskBudget, RULESET
from trading.model2_scanner import Model2Scanner
from trading.executor import Executor
from notifications.telegram import format_signal_alert


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_daily_objective_lock_survives_protective_exit_rollover_and_restart(direction):
    repo = _repo()
    first = scanner(repo)
    first.warm(history(direction) + confirmation(direction))
    engine = first.engine
    at = engine._as_of_utc
    assert engine.record_simulated_event(direction, event_id="daily", kind="daily_objective_reached", at_utc=at)
    assert engine.record_simulated_event(direction, event_id="protected-exit", kind="protective_exit", at_utc=at)
    assert engine.state(direction) == OBSERVATION_LOCKED
    first._persist_consumption()
    second = scanner(repo)
    second.warm(history(direction) + confirmation(direction))
    second.expire_at(at + timedelta(days=4))  # no calendar/session holding expiry
    assert second.engine.state(direction) == OBSERVATION_LOCKED
    assert second.engine.observations(direction)["locked"]
    assert second.engine.observations(direction)["events"]["daily"]["source"] == "simulation"
    assert second.step(confirmation(direction, mm=20)) == 0
    assert second.engine.state(direction) == OBSERVATION_LOCKED
    assert repo.count_signals() == 0 and repo.recent_trades() == []


@pytest.mark.parametrize("kind", ["destination_reached", "origin_breached"])
def test_completion_requests_reassessment_never_automatic_reset_or_opposite_entry(kind):
    engine = ready()
    _feed(engine, confirmation())
    engine.record_simulated_event("buy", event_id="finish", kind=kind, at_utc=engine._as_of_utc)
    assert engine.state("buy") == REASSESSMENT_REQUIRED
    assert engine.observations("buy")["locked"]
    assert _feed(engine, confirmation(mm=20)) == []
    assert engine.state("buy") == REASSESSMENT_REQUIRED
    assert engine.pending_setups == 1


def test_partial_execution_is_separate_from_daily_touch_and_requests_protection():
    engine = ready()
    _feed(engine, confirmation())
    at = engine._as_of_utc
    engine.record_simulated_event("buy", event_id="daily", kind="daily_objective_reached", at_utc=at)
    assert not engine.observations("buy")["protection_required"]
    engine.record_simulated_event("buy", event_id="partial", kind="partial_executed", at_utc=at)
    obs = engine.observations("buy")
    assert obs["protection_required"] and obs["stop_price"] is None
    assert obs["events"]["partial"]["source"] == "simulation"
    assert obs["executable"] is False


def test_simulated_partial_before_target_still_requests_protection():
    engine = ready()
    _feed(engine, confirmation())
    engine.record_simulated_event("buy", event_id="partial", kind="partial_executed", at_utc=engine._as_of_utc)
    assert engine.observations("buy")["protection_required"]
    assert not engine.observations("buy")["locked"]  # partial and daily-objective events differ
    assert engine.entry_blockers("buy")


def test_simulated_event_identity_and_causality():
    engine = ready()
    _feed(engine, confirmation())
    at = engine._as_of_utc
    assert engine.record_simulated_event("buy", event_id="daily", kind="daily_objective_reached", at_utc=at)
    assert not engine.record_simulated_event("buy", event_id="daily", kind="daily_objective_reached", at_utc=at)
    with pytest.raises(ValueError, match="Conflicting"):
        engine.record_simulated_event("buy", event_id="daily", kind="origin_breached", at_utc=at)
    with pytest.raises(ValueError):
        engine.record_simulated_event("buy", event_id="future", kind="partial_executed", at_utc=at+timedelta(seconds=1))
    assert len(engine.observations("buy")["events"]) == 1


def test_predetermined_risk_budget_does_not_expand_or_recycle_after_partial():
    engine = ready()
    engine.reserve_simulated_risk("buy", total="1", amount="0.7")
    engine.reserve_simulated_risk("buy", total="1", amount="0.3")
    with pytest.raises(ValueError):
        engine.reserve_simulated_risk("buy", total="1", amount="0.01")
    with pytest.raises(ValueError):
        engine.reserve_simulated_risk("buy", total="2", amount="0.1")
    _feed(engine, confirmation())
    engine.record_simulated_event("buy", event_id="partial", kind="partial_executed", at_utc=engine._as_of_utc)
    assert engine._setups["buy"].risk_budget.allocated == Decimal("1")
    with pytest.raises(ValueError):
        engine.reserve_simulated_risk("buy", total="1", amount="0.1")
    copy = _strategy()
    copy.restore_consumption(json.loads(json.dumps(engine.consumption_state())))
    assert copy._setups["buy"].risk_budget == RiskBudget("1", "1")
    assert copy.entry_blockers("buy")


@pytest.mark.parametrize("total,amount", [(0, 1), (1, 2), (1, -1), ("NaN", 1), (1, "Infinity")])
def test_risk_budget_invalid_input_fails_closed(total, amount):
    with pytest.raises(ValueError):
        RiskBudget(total).reserve(amount)


def test_gap_confirmation_state_roundtrips_without_future_warmup_mutation():
    engine = _strategy()
    engine.set_context(context())
    engine.warm(history() + confirmation())
    snapshot = json.loads(json.dumps(engine.consumption_state(), allow_nan=False))
    copy = _strategy()
    copy.restore_consumption(snapshot)
    copy.warm(history() + confirmation())
    assert copy.consumption_state() == snapshot
    assert copy._setups["buy"].opposing_gap == engine._setups["buy"].opposing_gap
    assert copy._setups["buy"].gap_cleared_at == engine._setups["buy"].gap_cleared_at
    assert copy.entry_blockers("buy")  # stored evidence never restores execution authority


def test_legacy_tombstones_require_reconciliation_and_cannot_revive_setup():
    engine = ready()
    old = {"version": 1, "consumed": engine.consumption_state()["consumed"]}
    copy = _strategy()
    copy.restore_consumption(old)
    copy.warm(history() + confirmation())
    assert copy.pending_setups == 0
    assert "legacy_state_requires_reconciliation_Q17" in copy.entry_blockers()
    assert copy.consumption_state()["version"] == 2


@pytest.mark.parametrize("bad", ["version", "ruleset", "asset", "executable", "spec_sha256"])
def test_incompatible_state_is_rejected_atomically(bad):
    engine = ready()
    snapshot = engine.consumption_state()
    snapshot[bad] = True if bad == "executable" else "invalid"
    copy = _strategy()
    with pytest.raises(ValueError):
        copy.restore_consumption(snapshot)
    assert copy.pending_setups == 0 and copy._consumed == {}


def test_duplicate_bars_quotes_and_restart_do_not_duplicate_semantic_events():
    repo = _repo()
    sc = scanner(repo, live_quotes=True)
    sc.warm(history() + confirmation())
    q = quote()
    assert sc.feed_quote(q, now_utc=q["time_utc"]) == 0
    count = len(repo.recent_events_by_source(sc._state_source, limit=1000))
    assert sc.step(confirmation()) == 0
    assert sc.feed_quote(q, now_utc=q["time_utc"]) == 0
    assert len(repo.recent_events_by_source(sc._state_source, limit=1000)) == count
    restored = scanner(repo, live_quotes=True)
    restored.warm(history() + confirmation())
    assert restored.feed_quote(q, now_utc=q["time_utc"]) == 0
    assert len(repo.recent_events_by_source(sc._state_source, limit=1000)) == count
    assert repo.count_signals() == 0 and repo.recent_trades() == []


def test_clock_callback_failure_holds_model2_without_raising_into_runner(monkeypatch):
    sc = scanner(_repo())
    def fail(_):
        raise OSError("callback failure")
    monkeypatch.setattr(sc.engine, "expire_at", fail)
    sc.expire_at(quote()["time_utc"])
    assert sc._held and sc.step(history()) == 0


def test_injected_executor_cannot_bypass_scanner_hold(monkeypatch):
    class ForbiddenExecutor:
        def execute(self, *args, **kwargs):
            pytest.fail("injected executor reached")
    cfg = _settings(auto_trading_override=True, model_2_rules_approved=True, model_2_entry_routes=["purge_open"])
    sc = Model2Scanner(ASSET, settings=cfg, repo=_repo(), executor=ForbiddenExecutor())
    assert not sc._on_signal(example_signal())
    assert sc.repo.count_signals() == 0


def test_actual_entry_session_not_purge_session_at_final_guard(monkeypatch):
    from trading import time_utils as tu
    signal = example_signal()
    # Yesterday's purge cannot cause a false same-day/session rejection.
    signal.purge_time_ny -= timedelta(days=1)
    monkeypatch.setattr(tu, "now_utc", lambda: signal.entry_time_utc)
    sc = scanner(_repo())
    monkeypatch.setattr(Executor, "_send", lambda *args: pytest.fail("live send"))
    assert sc.executor._send(signal, "TEST", 1, signal.entry_time_utc).reason == "model2_unresolved_Q03_Q11"


def test_new_metadata_format_is_explicitly_disabled_legacy_format_is_preserved():
    signal = example_signal()
    meta = json.loads(signal.model_meta)
    meta.update(ruleset=RULESET, timeframe="M5", purge_candle_open=65)
    text = format_signal_alert(replace(signal, model_meta=json.dumps(meta)))
    assert "observation only" in text and "DISABLED" in text and "Q03 / Q11" in text
    assert "Purge (M5)" in text and "Purge opening:" in text
    assert "Purge (M15)" in format_signal_alert(signal)


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_model1_signals_are_identical_with_model2_running_alongside(direction):
    from test_strategy import _engine, _run, build_buy_scenario, build_sell_scenario
    warm, bars = (build_buy_scenario() if direction == "buy" else build_sell_scenario())
    control = _run(_engine(), warm, bars)
    assert control  # positive Model 1 control; zero signals cannot prove isolation
    m1, m2 = _engine(), _strategy(model_2_rules_approved=True, model_2_entry_routes=["purge_open"])
    m1.warm(warm)
    m2.warm(warm)
    with_m2 = []
    for candle in bars:
        with_m2.extend(m1.feed(candle))
        assert m2.feed(candle) == []
    assert [s.__dict__ for s in control] == [s.__dict__ for s in with_m2]
    assert [s.fingerprint() for s in control] == [s.fingerprint() for s in with_m2]


def test_restart_mid_purge_preserves_tombstone_and_reports_incomplete_first_candle():
    repo = _repo()
    first = scanner(repo)
    rows = history()
    first.warm(rows[:-15])
    first.step(rows[-15:-14])
    assert first.engine.consumption_state()["unfinalized_purge"]
    second = scanner(repo)
    second.warm(rows)
    assert second.engine.pending_setups == 0
    assert "incomplete_first_purge_restart" in second.engine.entry_blockers()
    assert second.step(confirmation()) == 0


@pytest.mark.parametrize("key", ["confirmation", "gap_cleared_at", "associated_open_cleared_at"])
def test_snapshot_cannot_restore_future_confirmation_or_clearance(key):
    engine = ready()
    _feed(engine, confirmation())
    snapshot = engine.consumption_state()
    future = (engine._as_of_utc + timedelta(minutes=5)).isoformat()
    if key == "confirmation":
        snapshot["setups"]["buy"][key]["t_utc"] = future
    else:
        snapshot["setups"]["buy"][key] = future
    copy = _strategy()
    with pytest.raises(ValueError):
        copy.restore_consumption(snapshot)
    assert copy.pending_setups == 0 and copy._consumed == {}


def test_engine_metadata_never_claims_a_fill_and_uses_new_formatter():
    engine = ready()
    setup = engine._setups["buy"]
    before = json.loads(engine._meta_json(setup, history()[-1]))
    assert before["cisd_confirmed_at_ny"] is None and not before["executable"]
    _feed(engine, confirmation())
    payload = engine._meta_json(setup, confirmation()[-1], live_quote=True)
    meta = json.loads(payload)
    assert meta["entry_basis"] == "quote_observation"
    assert meta["purge_candle_open"] == 65 and meta["liquidity_trading_date"] == "2026-01-06"
    assert "DISABLED" in format_signal_alert(replace(example_signal(), model_meta=payload))


def test_bad_model2_policy_does_not_break_model1_construction():
    from scanner import AssetScanner
    cfg = _settings(model_2_entry_routes=["invalid-route"])
    sc = AssetScanner(ASSET, settings=cfg, repo=_repo())
    assert sc.engine is not None
    with pytest.raises(ValueError):
        Model2Scanner(ASSET, settings=cfg, repo=_repo())
