"""Batch 2 dated contract/cost valuation tests — offline only."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path

import pytest

from backtesting.model2_stage4 import (
    ContractSchedule, DatedContractFacts, DatedFXRate, DatedMarginFacts,
    ExecutionCostModel, ExecutionCostSchedule, estimate_fill, funding_cost,
)
from trading.model2_stage3 import Quote

T = datetime(2026, 9, 2, 12)
METADATA = Path("data/history/metaquotes-demo-xauusd-2026-09-01_2026-09-05/XAUUSD_metadata.json")


def _snapshot():
    return json.loads(METADATA.read_text(encoding="utf-8"))["symbol_specification"]


def _facts(**changes):
    values = dict(
        asset="XAUUSD", account_currency="USD", profit_currency="USD",
        margin_currency="USD", tick_size="0.01", reported_tick_value="1",
        contract_size="100", quantity_min="0.01", quantity_step="0.01",
        quantity_max="100", cash_per_price_unit="100",
        valuation_method="EXPLICIT_VERIFIED",
        recorded_at_utc=datetime(2026, 11, 13, 12),
        effective_from_utc=datetime(2026, 9, 1),
        effective_to_utc=datetime(2026, 9, 5), source="verified-fixture",
        verification_status="VERIFIED", profit_to_account_fx=None,
    )
    values.update(changes)
    return DatedContractFacts(**values)


def _costs(**changes):
    values = dict(
        asset="XAUUSD", account_currency="USD", source="scenario-fixture",
        recorded_at_utc=datetime(2026, 11, 13, 12),
        effective_from_utc=datetime(2026, 9, 1),
        effective_to_utc=datetime(2026, 9, 5),
        commission_per_quantity_per_side="0.5", fixed_fee_per_fill="1",
        adverse_slippage_price="0.01", funding_per_quantity_per_day="0.2",
        verification_status="SCENARIO",
    )
    values.update(changes)
    return ExecutionCostModel(**values)


def test_pinned_metaquotes_snapshot_is_detected_as_provisional_and_internally_conflicted():
    facts = DatedContractFacts.from_symbol_snapshot(
        _snapshot(), account_currency="USD",
        recorded_at_utc=datetime(2026, 11, 13, 12, 40),
        effective_from_utc=datetime(2026, 9, 1),
        effective_to_utc=datetime(2026, 9, 5),
        source="pinned-XAUUSD_metadata.json")
    report = facts.valuation
    assert report.reported_cash_per_price_unit == Decimal("10")
    assert report.contract_implied_cash_per_price_unit == Decimal("100")
    assert "reported_tick_value_conflicts_with_contract_size" in report.blockers
    assert "cash_per_price_unit_missing" in report.blockers
    assert "contract_facts_provisional" in report.blockers
    assert not facts.usable
    with pytest.raises(ValueError, match="not usable"):
        facts.to_linear_contract()


def test_verified_consistent_contract_builds_explicit_linear_contract():
    facts = _facts()
    assert facts.usable
    contract = facts.to_linear_contract()
    assert contract.asset == "XAUUSD"
    assert contract.tick_size == Decimal("0.01")
    assert contract.cash_per_price_unit == Decimal("100")


def test_explicit_scenario_can_be_used_without_relabelling_conflicted_snapshot_as_verified():
    facts = DatedContractFacts.from_symbol_snapshot(
        _snapshot(), account_currency="USD",
        recorded_at_utc=datetime(2026, 11, 13, 12, 40),
        effective_from_utc=datetime(2026, 9, 1),
        effective_to_utc=datetime(2026, 9, 5),
        source="explicit-100-USD-per-price-unit-scenario",
        verification_status="SCENARIO", cash_per_price_unit="100",
        valuation_method="EXPLICIT_SCENARIO")
    report = facts.valuation
    assert report.blockers == ()
    assert "reported_tick_value_conflicts_with_contract_size" in report.warnings
    assert "explicit_cash_value_conflicts_with_reported_tick_value" in report.warnings
    assert facts.usable
    assert facts.to_linear_contract().cash_per_price_unit == Decimal("100")
    assert "SCENARIO" in facts.to_linear_contract().source


def test_cross_currency_contract_requires_explicit_effective_fx():
    facts = _facts(
        profit_currency="EUR", reported_tick_value=None, contract_size="100",
        cash_per_price_unit=None, valuation_method="UNRESOLVED",
        verification_status="PROVISIONAL")
    assert "profit_to_account_fx_missing" in facts.valuation.blockers
    assert not facts.usable


def test_contract_schedule_selects_effective_version_and_rejects_overlap():
    first = _facts(effective_to_utc=datetime(2026, 9, 3))
    second = _facts(
        recorded_at_utc=datetime(2026, 11, 14),
        effective_from_utc=datetime(2026, 9, 3),
        source="verified-fixture-v2")
    schedule = ContractSchedule((second, first))
    assert schedule.resolve("XAUUSD", datetime(2026, 9, 2)) is first
    assert schedule.resolve("XAUUSD", datetime(2026, 9, 4)) is second
    assert schedule.resolve("XAUUSD", datetime(2026, 8, 31)) is None
    with pytest.raises(ValueError, match="overlap"):
        ContractSchedule((first, _facts(
            effective_from_utc=datetime(2026, 9, 2), source="overlap")))


def test_margin_and_fx_facts_have_dated_effective_status():
    margin = DatedMarginFacts(
        "XAUUSD", "USD", "250", datetime(2026, 11, 13),
        datetime(2026, 9, 1), datetime(2026, 9, 5), "margin-scenario", "SCENARIO")
    fx = DatedFXRate(
        "EUR", "USD", "1.10", datetime(2026, 11, 13),
        datetime(2026, 9, 1), datetime(2026, 9, 5), "fx-scenario", "SCENARIO")
    assert margin.usable and margin.effective_at(T)
    assert fx.usable and fx.effective_at(T)
    assert not margin.effective_at(datetime(2026, 9, 5))


def test_cost_recording_time_is_separate_from_historical_effective_time():
    facts = _facts(verification_status="SCENARIO", valuation_method="EXPLICIT_SCENARIO",
                   reported_tick_value="1", source="contract-scenario")
    contract = facts.to_linear_contract()
    costs = _costs(recorded_at_utc=datetime(2026, 11, 13))
    quote = Quote("XAUUSD", T, "4400", "4400.34", "pinned-quote-fixture")
    fill = estimate_fill(contract, quote, side="buy", quantity="0.10", costs=costs)
    assert fill.fill_price == Decimal("4400.35")
    assert fill.scenario
    assert fill.cost_source == "scenario-fixture"


def test_provisional_or_out_of_interval_costs_fail_closed():
    facts = _facts(verification_status="SCENARIO", valuation_method="EXPLICIT_SCENARIO",
                   source="contract-scenario")
    contract = facts.to_linear_contract()
    quote = Quote("XAUUSD", T, "4400", "4400.34", "quote")
    with pytest.raises(ValueError, match="provisional"):
        estimate_fill(contract, quote, side="buy", quantity="0.10",
                      costs=_costs(verification_status="PROVISIONAL"))
    with pytest.raises(ValueError, match="not effective"):
        estimate_fill(contract, quote, side="buy", quantity="0.10",
                      costs=_costs(effective_from_utc=T + timedelta(minutes=1)))


def test_execution_cost_schedule_and_funding_use_effective_intervals():
    first = _costs(effective_to_utc=datetime(2026, 9, 3))
    second = _costs(
        effective_from_utc=datetime(2026, 9, 3), source="scenario-v2",
        funding_per_quantity_per_day="0.3")
    schedule = ExecutionCostSchedule((second, first))
    assert schedule.resolve("XAUUSD", datetime(2026, 9, 2)) is first
    assert schedule.resolve("XAUUSD", datetime(2026, 9, 4)) is second
    assert funding_cost(second, quantity="2", days="3", at_utc=T + timedelta(days=2)) == Decimal("1.8")
    with pytest.raises(ValueError, match="overlap"):
        ExecutionCostSchedule((first, _costs(
            effective_from_utc=datetime(2026, 9, 2), source="overlap")))
