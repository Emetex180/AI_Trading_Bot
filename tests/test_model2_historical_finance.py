"""Dated finance and exact typed-input tests; all values are synthetic."""
from datetime import datetime, timedelta
from decimal import Decimal
import json

import pytest

from backtesting.model2_stage4.contract_schedule import (
    DatedContractFacts, DatedFXRate, DatedMarginFacts,
)
from backtesting.model2_stage4.execution import ExecutionCostModel
from backtesting.model2_stage4.historical_finance import (
    FinancialLedger, FinancialTimeline, FundingEvent, RacePolicy,
    VenueConstraints, restore_ledger,
)
from backtesting.model2_stage4.historical_inputs import (
    HistoricalStateBoundary, load_simulator_artifact, wire,
)
from backtesting.model2_stage4.historical_observer import HistoricalCalendar
from backtesting.model2_stage4.historical_streams import (
    DatedPlanningRecord, PlanningTimeline,
)
from backtesting.model2_stage4.manifest import FileDigest
from trading.model2_stage3 import (
    ExecutionTerms, SimulationOrderPlan, entry_events_from_plan,
)
from trading.model2_stage3.ledger import LedgerEvent

T = datetime(2030, 1, 2, 12)


def record(start, end, *, fx, cash):
    contract = DatedContractFacts(
        "XAUUSD", "USD", "EUR", "USD", ".01", str(Decimal(cash) * Decimal(".01")),
        "10", ".01", ".01", "10", str(cash), "EXPLICIT_SCENARIO",
        T + timedelta(days=1), start, end, "synthetic cross-currency contract", "SCENARIO",
        profit_to_account_fx=str(fx))
    costs = ExecutionCostModel(
        "XAUUSD", "USD", "synthetic dated costs", T + timedelta(days=1),
        start, end, "1", "1", ".01", ".2", "SCENARIO")
    margin = DatedMarginFacts(
        "XAUUSD", "USD", "100", T + timedelta(days=1), start, end,
        "synthetic margin", "SCENARIO")
    return DatedPlanningRecord(contract, costs, margin, "2", "2", "3", "10000",
                               "synthetic planning")


def finance():
    switch = T + timedelta(hours=1)
    end = T + timedelta(hours=2)
    planning = PlanningTimeline((
        record(T, switch, fx="1.2", cash="12"),
        record(switch, end, fx="1.3", cash="13"),
    ))
    return FinancialTimeline(
        planning,
        (DatedFXRate("EUR", "USD", "1.2", T + timedelta(days=1), T, switch,
                     "synthetic FX 1", "SCENARIO"),
         DatedFXRate("EUR", "USD", "1.3", T + timedelta(days=1), switch, end,
                     "synthetic FX 2", "SCENARIO")),
        (VenueConstraints(T, switch, "XAUUSD", "1", ".01", "venue 1", "SCENARIO"),
         VenueConstraints(switch, end, "XAUUSD", "2", ".01", "venue 2", "SCENARIO")),
        (FundingEvent("roll", T + timedelta(minutes=30), "-1", "EUR",
                      "BEFORE_QUOTES", "synthetic funding"),),
        RacePolicy("FILL_BEFORE_ACK", 10, True, "synthetic races"))


def test_dated_fx_valuation_funding_and_restore_are_cash_exact():
    values = finance()
    ledger = FinancialLedger(values, starting_cash="1000", at_utc=T)
    plan = SimulationOrderPlan(
        "XAUUSD", "n1", "o1", T, "synthetic", "1", "65", "64", "70", "20", "2",
        ExecutionTerms("65", "LIMIT", "ask", T + timedelta(hours=1), "window", "target"))
    ledger.apply_batch(entry_events_from_plan(plan, event_id="activation", at_utc=T,
                                              narrative_total="20"))
    ledger.apply(LedgerEvent.create(
        "entry", T + timedelta(minutes=1), "entry_fill", source="synthetic",
        order_id="o1", quantity="1", price="65", fee="2"))
    ledger.fund(values.funding[0])
    assert ledger.funding_by_order["o1"] == Decimal("-1.2")
    assert ledger.cash == Decimal("996.8")
    ledger.apply(LedgerEvent.create(
        "exit", T + timedelta(hours=1, minutes=1), "exit_fill", source="synthetic",
        order_id="o1", quantity="1", price="66", fee="2", reason="synthetic exit"))
    # Exit uses the second effective EUR/USD valuation: 1 price unit * 13 cash.
    assert ledger.positions["o1"].realized_gross == Decimal("13")
    assert ledger.net_realized("o1") == Decimal("7.8")
    snapshot = json.loads(json.dumps(ledger.snapshot()))
    restored = restore_ledger(snapshot)
    assert restored.snapshot() == ledger.snapshot()
    assert restored.cash == ledger.cash


def test_missing_or_conflicting_fx_and_venue_fail_closed():
    values = finance()
    with pytest.raises(ValueError, match="FX"):
        replace = __import__("dataclasses").replace
        replace(values, fx=()).at(T)
    with pytest.raises(ValueError, match="venue"):
        replace = __import__("dataclasses").replace
        replace(values, venue=values.venue[:1]).at(T + timedelta(hours=1, minutes=1))


def test_hash_bound_finance_calendar_and_state_require_package_fingerprint(tmp_path):
    package_fp = "a" * 64
    rows = {
        "financial_inputs": {"value": wire(finance())},
        "calendar_inputs": {"value": wire(HistoricalCalendar(
            T, T + timedelta(hours=2), ("2030-01-02",), (), (),
            "synthetic calendar", True, "OPEN"))},
        "state_boundary": {"value": wire(HistoricalStateBoundary(
            T, "EMPTY_STATE_AT_WARM_UP", "synthetic boundary", True))},
    }
    for role, payload in rows.items():
        path = tmp_path / "data/history/synthetic" / f"{role}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(
            version="er01-simulator-input-v1", package_fingerprint=package_fp,
            **payload)), encoding="utf-8")
        file = FileDigest.from_path(path, label=path.relative_to(tmp_path).as_posix(), role=role)
        loaded = load_simulator_artifact(tmp_path, file, package_fingerprint=package_fp)
        assert loaded.digest == file
        with pytest.raises(ValueError, match="package fingerprint"):
            load_simulator_artifact(tmp_path, file, package_fingerprint="b" * 64)
