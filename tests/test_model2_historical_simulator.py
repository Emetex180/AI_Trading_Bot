"""Synthetic causal streams, hash binding and simulator orchestration tests."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path

import pytest

from test_model2_stage3 import observed
from test_model2_er01_evaluator_planner import _annotations, _news_calendar, _news_event
from trading.model2_stage3 import Quote, SimulationLedger
from backtesting.model2_stage4.contract_schedule import DatedContractFacts, DatedMarginFacts
from backtesting.model2_stage4.data import DataSourceManifest, load_bar_csv, load_quote_csv, BarRecord
from backtesting.model2_stage4.data_package import DataPackageInterval
from backtesting.model2_stage4.execution import ExecutionCostModel
from backtesting.model2_stage4.historical_execution import ExecutionScenario
from backtesting.model2_stage4.historical_inputs import load_simulator_artifact, wire
from backtesting.model2_stage4.historical_streams import AnnotationTimeline, PlanningTimeline, DatedPlanningRecord, causal_news, PublicObservationAdapter
from backtesting.model2_stage4.historical_simulator import ER01HistoricalSimulator, completed_m5, phase_at
from backtesting.model2_stage4.manifest import FileDigest


def bind(root, role, values):
    entries = values.entries if hasattr(values, "entries") else values
    path = root / "data/history/synthetic" / (role + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": "er01-simulator-input-v1", "entries": wire(entries)}, allow_nan=False), encoding="utf-8")
    digest = FileDigest.from_path(path, label=path.relative_to(root).as_posix(), role=role)
    return load_simulator_artifact(root, digest)


@pytest.fixture
def fixture(tmp_path):
    engine, candidate, _quote = observed()
    inputs = _annotations(candidate)
    t = candidate.observed_at
    contract = DatedContractFacts(candidate.asset, "USD", "USD", "USD", ".01", ".1", "10",
                                  ".01", ".01", "10", "10", "EXPLICIT_SCENARIO", t + timedelta(days=1),
                                  t - timedelta(days=1), t + timedelta(days=1), "synthetic contract", "SCENARIO")
    costs = ExecutionCostModel(candidate.asset, "USD", "synthetic costs", t + timedelta(days=1),
                               t - timedelta(days=1), t + timedelta(days=1), "1", "1", ".01", ".3", "SCENARIO")
    margin = DatedMarginFacts(candidate.asset, "USD", "100", t + timedelta(days=1),
                              t - timedelta(days=1), t + timedelta(days=1), "synthetic margin", "SCENARIO")
    record = DatedPlanningRecord(contract, costs, margin, "2", "2", "4", "10000", "explicit scenario planning")
    planning = PlanningTimeline((record,))
    scenarios = (ExecutionScenario("limit", "LIMIT", "1", "1", 0, 0, 0, True, "1", "1", "synthetic named assumptions"),
                 ExecutionScenario("missed", "MISSED", "1", "1", 0, 0, 0, False, "1", "1", "synthetic named assumptions"))
    return dict(root=tmp_path, candidate=candidate, inputs=inputs, t=t, record=record,
                planning=planning, scenarios=scenarios, public_row=engine.observations("buy"))


def test_annotation_snapshot_selection_is_causal_and_stale_latest_not_replaced(fixture):
    inputs, t = fixture["inputs"], fixture["t"]
    timeline = AnnotationTimeline((inputs,))
    with pytest.raises(ValueError, match="causally"):
        timeline.at(t - timedelta(seconds=1))
    assert timeline.at(t + timedelta(seconds=1)).snapshot_at_utc == t + timedelta(seconds=1)
    with pytest.raises(ValueError, match="stale"):
        timeline.at(inputs.governing_range.valid_until_utc)
    # News can continue managing held state independently of expired range/zone.
    assert timeline.news_at(inputs.governing_range.valid_until_utc).provider == inputs.news_calendar.provider


def test_news_revision_uses_latest_known_not_future_final(fixture):
    candidate, t = fixture["candidate"], fixture["t"]
    original = _news_event(candidate, t + timedelta(minutes=5), known_at_utc=t - timedelta(seconds=2))
    revision = replace(original, revision=1, known_at_utc=t + timedelta(seconds=2), scheduled_at_utc=t + timedelta(hours=2))
    calendar = _news_calendar(candidate, (original, revision))
    assert causal_news(calendar, t).events == (original,)
    assert causal_news(calendar, t + timedelta(seconds=2)).events == (revision,)
    with pytest.raises(ValueError, match="regresses"):
        causal_news(replace(calendar, events=(original, replace(revision, known_at_utc=t - timedelta(days=1)))), t)


def test_conflicting_revisions_across_snapshots_are_not_silently_overwritten(fixture):
    candidate, t, inputs = fixture["candidate"], fixture["t"], fixture["inputs"]
    event = _news_event(candidate, t + timedelta(minutes=5))
    first = replace(inputs, news_calendar=_news_calendar(candidate, (event,)))
    changed = replace(event, scheduled_at_utc=t + timedelta(minutes=6))
    second = replace(first, snapshot_at_utc=t + timedelta(seconds=1), news_calendar=_news_calendar(candidate, (changed,)))
    with pytest.raises(ValueError, match="Conflicting"):
        AnnotationTimeline((first, second))


def test_dated_capture_time_is_not_backdated_and_effective_gap_blocks(fixture):
    record, t = fixture["record"], fixture["t"]
    assert record.contract.recorded_at_utc > t
    assert fixture["planning"].at(t) == record
    with pytest.raises(ValueError, match="Missing"):
        fixture["planning"].at(record.end)
    with pytest.raises(ValueError, match="overlap"):
        PlanningTimeline((record, record))
    provisional = replace(record, costs=replace(record.costs, verification_status="PROVISIONAL"))
    with pytest.raises(ValueError, match="Provisional"):
        PlanningTimeline((provisional,)).at(t)


def test_planner_equity_uses_current_mark_and_reserves_pending_margin(fixture):
    t, record = fixture["t"], fixture["record"]
    ledger = SimulationLedger(record.contract.to_linear_contract(), starting_cash="10000")
    quote = Quote(record.contract.asset, t, "65", "65.01", "synthetic")
    facts = fixture["planning"].facts(ledger, quote)
    assert facts.account_equity == 10000 and facts.available_margin == 10000
    changed = replace(record, contract=replace(record.contract, cash_per_price_unit="20", reported_tick_value=".2", contract_size="20"))
    with pytest.raises(ValueError, match="Changing contract"):
        PlanningTimeline((changed,)).facts(ledger, quote)


@pytest.mark.parametrize("role", ["annotations", "planning_inputs", "execution_scenarios"])
def test_hash_bound_typed_artifacts_roundtrip_and_detect_modified_bytes(fixture, role):
    value = {"annotations": AnnotationTimeline((fixture["inputs"],)), "planning_inputs": fixture["planning"],
             "execution_scenarios": fixture["scenarios"]}[role]
    bound = bind(fixture["root"], role, value)
    expected = value if role != "execution_scenarios" else tuple(value)
    assert bound.value == expected
    assert load_simulator_artifact(fixture["root"], bound.digest).fingerprint == bound.fingerprint
    path = fixture["root"] / bound.digest.path
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="byte/hash"):
        load_simulator_artifact(fixture["root"], bound.digest)


@pytest.mark.parametrize("raw", [
    '{"version":"er01-simulator-input-v1","version":"x","entries":[]}',
    '{"version":"er01-simulator-input-v1","entries":[NaN]}',
    '{"version":"er01-simulator-input-v1","entries":[]}',
    '{"version":"wrong","entries":[{}]}',
])
def test_invalid_bound_json_does_not_become_execution_instructions(tmp_path, raw):
    path = tmp_path / "data/history/synthetic/raw.json"
    path.parent.mkdir(parents=True)
    path.write_text(raw, encoding="utf-8")
    digest = FileDigest.from_path(path, label="data/history/synthetic/raw.json", role="execution_scenarios")
    with pytest.raises(ValueError):
        load_simulator_artifact(tmp_path, digest)


def test_bound_record_dates_require_explicit_utc_and_extra_fields_rejected(fixture):
    bound = bind(fixture["root"], "annotations", AnnotationTimeline((fixture["inputs"],)))
    path = fixture["root"] / bound.digest.path
    data = json.loads(path.read_text(encoding="utf-8"))
    data["entries"][0]["snapshot_at_utc"] = data["entries"][0]["snapshot_at_utc"].removesuffix("Z")
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_simulator_artifact(fixture["root"], FileDigest.from_path(path, label=bound.digest.path, role="annotations"))
    bound = bind(fixture["root"], "execution_scenarios", fixture["scenarios"])
    path = fixture["root"] / bound.digest.path
    data = json.loads(path.read_text(encoding="utf-8"))
    data["entries"][0]["authorize"] = True
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="Exact typed"):
        load_simulator_artifact(fixture["root"], FileDigest.from_path(path, label=bound.digest.path, role="execution_scenarios"))


@pytest.mark.parametrize("path", ["../secret.json", ".env", "C:/Windows/input.json", "data/history/../../.env", "data\\history\\input.json"])
def test_bound_loader_refuses_secret_or_escape_paths(tmp_path, path):
    with pytest.raises(ValueError):
        load_simulator_artifact(tmp_path, FileDigest(path, 0, "0" * 64, "execution_scenarios"))


def test_m5_aggregation_is_grid_aligned_never_crosses_missing_minutes(fixture):
    start = fixture["t"].replace(minute=0, second=0, microsecond=0)
    bars = tuple(BarRecord(start + timedelta(minutes=i), start + timedelta(minutes=i + 1),
                           "65", "66", "64", "65", "1", i + 2) for i in range(12))
    m5 = completed_m5(bars[2:])
    assert len(m5) == 1 and m5[0].open_time_utc.minute == 5
    assert m5[0].available_at_utc == start + timedelta(minutes=10)
    with pytest.raises(ValueError, match="gap"):
        completed_m5((*bars[:2], *bars[3:]))


class ScriptedPublicPort:
    """Synthetic public-port fixture, not a certified historical detector."""
    def __init__(self, row, activation):
        self.row, self.activation = deepcopy(row), activation
        self.at = None
        self.feedback = []

    def feed(self, candle):
        self.at = candle.t_utc + timedelta(minutes=1)
        return []

    def feed_quote(self, *, t_utc, bid, ask):
        self.at = t_utc
        return []

    def observations(self, direction):
        if self.at is None or self.at < self.activation:
            return {k: self.row[k] for k in ("model", "ruleset", "spec_sha256", "executable")}
        return deepcopy(self.row)

    def record_simulated_event(self, direction, **event):
        self.feedback.append(event)
        self.row["locked"] = True
        return True


def simulator(fixture):
    root, candidate, t = fixture["root"], fixture["candidate"], fixture["t"]
    start = t.replace(second=0, microsecond=0) - timedelta(minutes=1)
    end = start + timedelta(minutes=5)
    bar_path = root / "data/history/synthetic/bars.csv"
    bar_path.parent.mkdir(parents=True, exist_ok=True)
    bar_path.write_text("time,open,high,low,close,volume\n" + "".join(
        f"{(start + timedelta(minutes=i)).isoformat()}Z,65,90,50,65,1\n" for i in range(5)), encoding="utf-8")
    target = min(price for _, price in candidate.destination_prices)
    tick_path = bar_path.parent / "ticks.csv"
    rows = [("65.01", "65.02"), ("64.99", "65"), (str(target + Decimal(".01")), str(target + Decimal(".02"))),
            (str(target + Decimal(".02")), str(target + Decimal(".03")))]
    tick_path.write_text("time,bid,ask\n" + "".join(f"{(t + timedelta(seconds=i)).isoformat()}Z,{bid},{ask}\n" for i, (bid, ask) in enumerate(rows)), encoding="utf-8")
    common = dict(asset=candidate.asset, contract="synthetic CFD", source="synthetic", provenance="synthetic unit test",
                  timestamp_semantics="utc_iso", calendar="synthetic uninterrupted interval",
                  timestamp_interpretation="SYNTHETIC_UTC", timestamp_verification_status="SYNTHETIC_VERIFIED", timestamp_authority="synthetic only")
    bars = load_bar_csv(bar_path, DataSourceManifest(dataset_id="synthetic-bars", timeframe="M1", quote_basis="bid", **common))
    ticks = load_quote_csv(tick_path, DataSourceManifest(dataset_id="synthetic-ticks", timeframe="TICK", quote_basis="bid_ask", **common))
    annotation = bind(root, "annotations", AnnotationTimeline((fixture["inputs"],)))
    planning = bind(root, "planning_inputs", fixture["planning"])
    scenarios = bind(root, "execution_scenarios", fixture["scenarios"])
    return ER01HistoricalSimulator(bars=bars, ticks=ticks, annotations=annotation, planning=planning, scenarios=scenarios,
        observation_factory=lambda: ScriptedPublicPort(fixture["public_row"], t),
        interval=DataPackageInterval(start, t, t + timedelta(seconds=2), end), starting_cash="10000")


def test_bound_inputs_drive_separate_paths_and_tail_management_without_metrics(fixture):
    sim = simulator(fixture)
    result = sim.run_correctness()
    assert result["performance_computed"] is False and result["historical_ready"] is False
    assert result["full_historical_adapter_accepted"] is False
    limit, missed = result["paths"]
    assert limit["scenario_id"] == "limit" and missed["scenario_id"] == "missed"
    limit_ledger = SimulationLedger.restore(limit["ledger_snapshot"])
    missed_ledger = SimulationLedger.restore(missed["ledger_snapshot"])
    assert len(limit_ledger.orders) == len(missed_ledger.orders) == 1
    assert len(limit_ledger.positions) == 1 and not missed_ledger.positions
    assert next(iter(limit_ledger.positions.values())).quantity == 0
    assert all(n.resolved for n in limit_ledger.narratives.values())
    assert limit["marks"][-1]["phase"] == "TAIL"
    assert not limit["blockers"]
    assert sim.run_correctness() == result
    assert not any("realized_r" in row for row in limit["marks"])


def test_provisional_timestamp_data_is_refused_before_correctness_or_source_calls(fixture):
    sim = simulator(fixture)
    bars = replace(sim.bars, manifest=replace(sim.bars.manifest,
        timestamp_interpretation="PROVISIONAL_UNRESOLVED", timestamp_verification_status="PROVISIONAL_UNRESOLVED"))
    with pytest.raises(ValueError, match="provisional"):
        ER01HistoricalSimulator(bars=bars, ticks=sim.ticks, annotations=sim.annotations, planning=sim.planning,
            scenarios=sim.scenarios, observation_factory=lambda: (_ for _ in ()).throw(AssertionError("source started")),
            interval=sim.interval, starting_cash="10000")


def test_population_boundaries_are_explicit_no_reset_or_new_tail_entries(fixture):
    sim = simulator(fixture)
    assert phase_at(sim.interval, fixture["t"] - timedelta(seconds=1)) == "WARM_UP"
    assert phase_at(sim.interval, fixture["t"]) == "EVALUATION"
    assert phase_at(sim.interval, sim.interval.evaluation_to_utc) == "TAIL"
    with pytest.raises(ValueError):
        phase_at(sim.interval, sim.interval.tail_to_utc + timedelta(seconds=1))


def test_observation_adapter_refuses_executable_signals(fixture):
    class Unsafe(ScriptedPublicPort):
        def feed(self, candle):
            return ["forbidden signal"]
    adapter = PublicObservationAdapter(lambda: Unsafe(fixture["public_row"], fixture["t"]), fixture["candidate"].asset)
    at = fixture["t"]
    bar = BarRecord(at, at + timedelta(minutes=1), "65", "66", "64", "65", "1", 2)
    with pytest.raises(ValueError, match="executable signals"):
        adapter.on_bar(bar)


def test_future_annotation_cannot_change_prior_simulator_path(fixture):
    sim = simulator(fixture)
    baseline = sim.run_correctness()
    inputs = fixture["inputs"]
    future = replace(inputs, snapshot_at_utc=sim.interval.tail_to_utc + timedelta(seconds=1),
                     source="future synthetic context")
    sim.annotations = bind(fixture["root"], "annotations", AnnotationTimeline((inputs, future)))
    changed = sim.run_correctness()
    assert changed["paths"] == baseline["paths"]
    assert changed["bound_input_fingerprints"] != baseline["bound_input_fingerprints"]


def test_scenario_paths_cannot_reuse_mutable_observer_instance(fixture):
    sim = simulator(fixture)
    shared = ScriptedPublicPort(fixture["public_row"], fixture["t"])
    sim.factory = lambda: shared
    with pytest.raises(ValueError, match="independent fresh"):
        sim.run_correctness()


def test_real_calendar_observer_context_and_full_public_journal_restore():
    from config import get_settings
    from trading.asset_manager import Asset
    from trading.model2_policy import Model2Context
    from backtesting.model2_stage4.historical_observer import (
        CalendarObserver, HistoricalCalendar,
    )
    from dataclasses import replace as dc_replace

    start = datetime(2030, 1, 2, 12)
    calendar = HistoricalCalendar(
        start, start + timedelta(hours=1), ("2029-12-31", "2030-01-01", "2030-01-02"),
        (), (), "synthetic exact calendar", True, "OPEN")
    settings = dc_replace(
        get_settings(), auto_trading=False, model_2_enabled=True,
        model_2_rules_approved=False, model_2_entry_routes=[], ai_enabled=False,
        telegram_enabled=False, telegram_bot_token="", telegram_chat_id="",
        telegram_channel_id="")
    factory = lambda: CalendarObserver(
        Asset("TEST", "TEST", enabled=True, digits=2), settings=settings,
        calendar=calendar)
    adapter = PublicObservationAdapter(factory, "TEST")
    context = Model2Context(
        "TEST", start, start + timedelta(hours=1), "synthetic context",
        50.0, 100.0, ())
    adapter.update_context(context)
    for index in range(5):
        opened = start + timedelta(minutes=index)
        adapter.on_bar(BarRecord(opened, opened + timedelta(minutes=1),
                                 "65", "66", "64", "65", "1", index + 2))
    adapter.on_quote(Quote("TEST", start + timedelta(minutes=5),
                           "65", "65.01", "synthetic quote"))
    state = json.loads(json.dumps(adapter.checkpoint()))
    restored = PublicObservationAdapter(factory, "TEST")
    restored.restore(state)
    assert restored.checkpoint() == adapter.checkpoint()
    assert restored.source._context == context


def test_public_adapter_does_not_silently_round_unrepresentable_prices(fixture):
    port = ScriptedPublicPort(fixture["public_row"], fixture["t"])
    adapter = PublicObservationAdapter(lambda: port, fixture["candidate"].asset)
    at = fixture["t"]
    bar = BarRecord(at, at + timedelta(minutes=1), "65.1234567890123456789", "66", "64", "65", "1", 2)
    with pytest.raises(ValueError, match="numeric loss"):
        adapter.on_bar(bar)
    assert port.at is None
