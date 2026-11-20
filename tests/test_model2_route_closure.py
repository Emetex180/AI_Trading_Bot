"""Evidence-bounded ER01/ER02/ER03 rule closure; no historical replay."""
from dataclasses import replace
from datetime import timedelta

import pytest

from test_model2 import _feed, confirmation
from test_model2_stage2 import contact, directional_context, observed_engine
from trading.model2_policy import GapEvidence, execution_blockers
from trading.model2_stage3 import (
    ER01_BOUNDARIES, ER01Candidate, ER01Evaluator, ER02_BOUNDARIES, ER03_BOUNDARIES,
    PolicyBinding, PolicyPorts, PolicyVerdict, Quote, route_boundaries, route_contract,
    shared_decision_contract, shared_decision_contracts,
)


@pytest.mark.parametrize("route,boundaries,location", [
    ("ER01", ER01_BOUNDARIES, "original_P"),
    ("ER02", ER02_BOUNDARIES, "selected_directional_gap"),
    ("ER03", ER03_BOUNDARIES, "validated_inversion_gap"),
])
def test_route_contract_closes_only_supported_rules(route, boundaries, location):
    contract = route_contract(route)
    assert contract.location == location
    assert contract.boundaries == route_boundaries(route) == boundaries
    assert contract.supported_rules
    assert not contract.executable
    assert len(contract.blockers) == len(boundaries)
    assert all(reason.startswith("unresolved:") for reason in contract.blockers)
    assert contract.as_dict()["executable"] is False


def test_route_specific_boundaries_name_only_applicable_confirmation_decisions():
    er01 = dict(ER01_BOUNDARIES)["confirmation"]
    er02 = dict(ER02_BOUNDARIES)["confirmation"]
    er03 = dict(ER03_BOUNDARIES)["confirmation"]
    assert "D01.a/D02.a,c/D04.a-c" in er01
    assert "D04.a-c/D06.a-c,e/D08.c" in er02
    assert "D02.b,c/D04.a-c/D06.a-c/D14.a,b" in er03
    assert "D01" not in er02 and "D01" not in er03
    with pytest.raises(ValueError, match="Unknown Stage 3 route"):
        route_contract("ER01b")


@pytest.mark.parametrize("route", ["ER01", "ER02", "ER03"])
def test_even_all_positive_boundary_verdicts_do_not_make_a_route_executable(route):
    quote = Quote("TEST", observed_engine()._as_of_utc, "100", "100.1", "fixture")
    allow = lambda candidate, q: PolicyVerdict(True, q.at_utc, "fixture", "bounded-test-verdict")
    ports = PolicyPorts(tuple(PolicyBinding(key, allow) for key, _ in route_boundaries(route)),
                        research_id=route)
    assert ports.blockers(None, quote) == ()
    assert not route_contract(route).executable
    assert execution_blockers()  # production/legacy hold remains independent
    if route != "ER01":
        with pytest.raises(ValueError, match="ER01 policy ports"):
            ER01Evaluator(ports)


def test_ER01_closes_original_P_identity_and_causal_return_only():
    engine = observed_engine()
    assert _feed(engine, confirmation()) == []
    at = engine._as_of_utc + timedelta(seconds=1)
    candidate = ER01Candidate.from_stage2("TEST", engine.observations("buy"), as_of_utc=at)
    result = ER01Evaluator().evaluate(candidate, Quote("TEST", at, "64.9", "65", "fixture"))
    assert candidate.purge_open == 65
    assert candidate.opposing_gap.associated_open == 72
    assert dict(result.facts)["ask_equals_original_P"]
    assert dict(result.facts)["quote_strictly_after_P_CISD"]
    assert not result.executable
    assert any("D01.a/D02.a,c/D04.a-c" in reason for reason in result.blockers)


def test_ER02_closes_confirmed_causal_selected_gap_but_not_its_fill_contract():
    engine = observed_engine()
    assert _feed(engine, confirmation()) == []
    known = engine._as_of_utc + timedelta(minutes=5)
    selected = GapEvidence("bullish", 68, 70, known-timedelta(minutes=5), known,
                           "synthetic-selected-directional-gap")
    context = directional_context()
    engine.set_context(replace(context, known_at=known, valid_until=known+timedelta(minutes=10),
                               gaps=context.gaps+(selected,)))
    assert contact(engine, "buy", 69)["inside_directional_gaps"] == []
    assert _feed(engine, confirmation(mm=20)) == []
    observed = contact(engine, "buy", 69)["inside_directional_gaps"]
    assert len(observed) == 1 and observed[0]["source"] == selected.source
    contract = route_contract("ER02")
    assert any("selected directional FVG" in rule for rule in contract.supported_rules)
    assert any("D04.a-c/D06.a-c,e/D08.c" in reason for reason in contract.blockers)
    assert not contract.executable


def test_ER03_closes_far_G_validation_without_inventing_pre_D_entry_permission():
    engine = observed_engine()
    assert _feed(engine, confirmation(o=66, h=73, l=66, cl=71)) == []
    at = engine._as_of_utc + timedelta(seconds=1)
    candidate = ER01Candidate.from_stage2("TEST", engine.observations("buy"), as_of_utc=at)
    facts = dict(ER01Evaluator().evaluate(
        candidate, Quote("TEST", at, "68.9", "69", "fixture")).facts)
    assert facts["G_clearance_observed"]
    assert not facts["D_clearance_observed"]
    contract = route_contract("ER03")
    assert any("G clearance is validation, not entry" in rule for rule in contract.supported_rules)
    assert any("D02.b,c" in reason for reason in contract.blockers)
    assert not contract.executable


@pytest.mark.parametrize("decision,subfields,evidence_fragment,supported_fragment", [
    ("D05", ("D05.a", "D05.b", "D05.c", "D05.d"), "V08", "discount"),
    ("D06", ("D06.a", "D06.b", "D06.c", "D06.d", "D06.e"), "V06", "directional gap"),
    ("D07", ("D07.a", "D07.b", "D07.c"), "V04", "Strict excursion"),
    ("D08", ("D08.a", "D08.b", "D08.c", "D08.d", "D08.e"), "V01", "DST-aware"),
    ("D09", ("D09.a", "D09.b", "D09.c"), "V14", "structurally below"),
    ("D10", ("D10.a", "D10.b", "D10.c", "D10.d"), "V01", "Original P"),
    ("D11", ("D11.a", "D11.b", "D11.c"), "V13", "prior-three-trading-day"),
    ("D12", ("D12.a", "D12.b", "D12.c", "D12.d"), "V15", "trader-selected"),
    ("D13", ("D13.a", "D13.b", "D13.c", "D13.d"), "V13", "executed partial"),
    ("D14", ("D14.a", "D14.b", "D14.c", "D14.d", "D14.e"), "V15", "outlive a position"),
    ("D15", ("D15.a", "D15.b", "D15.c", "D15.d"), "V17", "universal blackout"),
    ("D16", ("D16.a", "D16.b", "D16.c", "D16.d"), "V14", "duplicate budgets"),
    ("D18", ("D18.a", "D18.b", "D18.c", "D18.d"), "V14", "risk total"),
])
def test_shared_decision_contract_closes_only_evidence_supported_boundary(
        decision, subfields, evidence_fragment, supported_fragment):
    contract = shared_decision_contract(decision)
    assert contract.unresolved_subfields == subfields
    assert any(evidence_fragment in item for item in contract.evidence)
    assert any(supported_fragment in item for item in contract.supported_rules)
    assert contract.blockers == tuple(f"unresolved:{field}" for field in subfields)
    assert not contract.complete
    assert contract.as_dict()["complete"] is False


def test_shared_contract_catalog_is_ordered_complete_and_fail_closed():
    contracts = shared_decision_contracts()
    assert tuple(item.decision_id for item in contracts) == (
        "D05", "D06", "D07", "D08", "D09", "D10", "D11",
        "D12", "D13", "D14", "D15", "D16", "D18",
    )
    assert all(item.approval_owner and item.evidence and item.blockers for item in contracts)
    assert shared_decision_contract("D09").resolved_subfields == (
        "D09.d: bounded object separation",)
    with pytest.raises(ValueError, match="Unknown shared Model 2 decision"):
        shared_decision_contract("D17")
