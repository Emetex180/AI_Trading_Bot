"""ER01 closure-recovery pins: recovered rules are recorded, holds stay closed.

Additive verification only. These tests pin that the 2026-11-14 recovery recorded the
source-cited and operator-approved ER01-profile closures, and that no boundary,
unresolved subfield, blocker, executability flag or production hold moved.
"""
from datetime import datetime, timedelta

from trading.model2_policy import Model2Context, execution_blockers
from trading.model2_stage3 import (
    ER01_BOUNDARIES, ER02_BOUNDARIES, ER03_BOUNDARIES,
    route_boundaries, route_contract, shared_decision_contract,
)

_PREEXISTING_ER01_RULES = (
    "D04/UD-02: original directional P-CISD is a shared completed-close prerequisite",
    "D10/S11: immutable original P is the intended opening-entry reference",
    "D04/UD-02: one close may satisfy multiple observations without a fabricated wait candle",
    "D10/S06: contact before required information is available cannot be backfilled as a later return",
)

# Fragments of the closures recorded for this restricted profile. Each fragment must
# remain attributable: either SOURCE-CONFIRMED with a transcript citation, or
# OPERATOR-POLICY with the 2026-11-12 approval date.
_RECOVERED_ER01_FRAGMENTS = (
    "D01.a: OPERATOR-POLICY 2026-11-12",
    "D05.c: SOURCE-CONFIRMED",
    "equality is not discount",
    "D05.d: OPERATOR-POLICY 2026-11-12",
    "D05.a: SOURCE-CONFIRMED",
    "D05.b: SOURCE-CONFIRMED",
    "D06.b: SOURCE-CONFIRMED",
    "no operator-added FVG or MSS filter is adopted for this profile",
    "instructor absence verdict stays open",
    "D07.a: SOURCE-CONFIRMED",
    "D08: SOURCE-CONFIRMED",
    "D09: SOURCE-CONFIRMED",
    "D10: OPERATOR-POLICY 2026-11-12",
    "D11: SOURCE-CONFIRMED",
    "D12: SOURCE-CONFIRMED",
    "D13: SOURCE-CONFIRMED",
    "illustrated characteristics, not an adopted detector",
    "D14: SOURCE-CONFIRMED",
    "D15: SOURCE-CONFIRMED",
    "D16: OPERATOR-POLICY 2026-11-12",
    "D18: OPERATOR-POLICY 2026-11-12",
    "1% of contemporaneous account equity",
)

_SHARED_SUBFIELDS = {
    "D05": ("D05.a", "D05.b", "D05.c", "D05.d"),
    "D06": ("D06.a", "D06.b", "D06.c", "D06.d", "D06.e"),
    "D07": ("D07.a", "D07.b", "D07.c"),
    "D08": ("D08.a", "D08.b", "D08.c", "D08.d", "D08.e"),
    "D09": ("D09.a", "D09.b", "D09.c"),
    "D10": ("D10.a", "D10.b", "D10.c", "D10.d"),
    "D11": ("D11.a", "D11.b", "D11.c"),
    "D12": ("D12.a", "D12.b", "D12.c", "D12.d"),
    "D13": ("D13.a", "D13.b", "D13.c", "D13.d"),
    "D14": ("D14.a", "D14.b", "D14.c", "D14.d", "D14.e"),
    "D15": ("D15.a", "D15.b", "D15.c", "D15.d"),
    "D16": ("D16.a", "D16.b", "D16.c", "D16.d"),
    "D18": ("D18.a", "D18.b", "D18.c", "D18.d"),
}


def test_er01_records_the_recovered_profile_closures():
    contract = route_contract("ER01")
    rules = contract.supported_rules
    for rule in _PREEXISTING_ER01_RULES:
        assert rule in rules, f"pre-existing closure lost: {rule}"
    for fragment in _RECOVERED_ER01_FRAGMENTS:
        assert any(fragment in rule for rule in rules), f"missing recovered closure: {fragment}"
    for rule in rules:
        if rule.startswith("ER01 profile"):
            assert ("SOURCE-CONFIRMED" in rule) or ("OPERATOR-POLICY 2026-11-12" in rule), rule


def test_er01_boundaries_holds_and_executability_are_unchanged():
    assert dict(ER01_BOUNDARIES)["confirmation"] == (
        "D01.a/D02.a,c/D04.a-c: ER01 pre-G and post-G/pre-D P permission; "
        "G/D/additional-FVG/MSS matrix")
    assert dict(ER02_BOUNDARIES)["confirmation"] == (
        "D04.a-c/D06.a-c,e/D08.c: ER02 G/D/MSS matrix; directional-gap construction/selection "
        "and A1/A2 scope")
    assert dict(ER03_BOUNDARIES)["confirmation"] == (
        "D02.b,c/D04.a-c/D06.a-c/D14.a,b: ER03 pre-D permission; D/additional-FVG/MSS and "
        "inversion validity/lifetime")
    expected = {"ER01": ER01_BOUNDARIES, "ER02": ER02_BOUNDARIES, "ER03": ER03_BOUNDARIES}
    for research_id in ("ER01", "ER02", "ER03"):
        contract = route_contract(research_id)
        assert contract.boundaries == route_boundaries(research_id) == expected[research_id]
        assert not contract.executable
        assert len(contract.blockers) == len(contract.boundaries)
        assert all(reason.startswith("unresolved:") for reason in contract.blockers)
    assert execution_blockers() == ("unresolved_Q03", "unresolved_Q11", "trade_management_not_integrated")


def test_recovery_does_not_close_any_shared_unresolved_subfield():
    for decision_id, subfields in _SHARED_SUBFIELDS.items():
        contract = shared_decision_contract(decision_id)
        assert contract.unresolved_subfields == subfields, decision_id
        assert contract.blockers == tuple(f"unresolved:{field}" for field in subfields)
        assert not contract.complete
    assert shared_decision_contract("D09").resolved_subfields == ("D09.d: bounded object separation",)


def test_eq_equality_is_not_discount_for_the_long_only_profile():
    # D05.c recovery: the source makes discount strictly below EQ, so an exact-equality
    # candidate cannot be confirmed as discount. The observation layer already refuses to
    # classify equality; this pins that behaviour for the long-only profile.
    start = datetime(2026, 9, 2, 12, 0)
    context = Model2Context(
        asset="XAUUSD", known_at=start, valid_until=start + timedelta(minutes=10),
        source="er01-closure-recovery-fixture", range_low=100.0, range_high=200.0)
    assert context.location("buy", 150.0) is None
    assert context.location("buy", 149.0) is True
    assert context.location("buy", 151.0) is False
