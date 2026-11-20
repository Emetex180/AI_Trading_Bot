"""Stage 2/Stage 3/Flask integration using synthetic data and injected services."""
from dataclasses import replace
from datetime import timedelta
import json

import pytest

from test_model2 import _feed, _settings, _strategy, confirmation
from test_model2_stage2 import observed_engine
from test_model2_stage3_ledger import contract, funded, fill, T
from trading import time_utils
from trading.model2_policy import execution_blockers
from trading.model2_stage3 import (
    ER01_BOUNDARIES, ER01Candidate, ER01Evaluator, PolicyBinding, PolicyPorts,
    PolicyVerdict, Quote, RouteBlocked, SimulationLedger,
)


def observed():
    engine = observed_engine()
    assert _feed(engine, confirmation()) == []
    at = engine._as_of_utc + timedelta(seconds=1)
    quote = Quote("TEST", at, "64.9", "65", "synthetic-quote")
    candidate = ER01Candidate.from_stage2("TEST", engine.observations("buy"), as_of_utc=at)
    return engine, candidate, quote


def test_stage2_positive_candidate_preserves_P_D_G_and_production_holds():
    engine, candidate, quote = observed()
    before = engine.consumption_state()
    assert candidate.purge_open == 65
    assert candidate.opposing_gap.associated_open == 72
    assert candidate.cisd_at and candidate.g_cleared_at and candidate.d_cleared_at
    assert candidate.destination_ids  # positive prerequisite, not silent no-signal fixture
    assessment = ER01Evaluator().evaluate(candidate, quote)
    facts = dict(assessment.facts)
    assert facts["ask_equals_original_P"] and not facts["ask_equals_associated_D"]
    assert facts["P_CISD_observed"] and facts["G_clearance_observed"]
    assert facts["quote_strictly_after_P_CISD"]
    assert assessment.session_window == "m2_ny_am"
    assert assessment.executable is False and assessment.signals == ()
    assert all(reason in assessment.blockers for reason in execution_blockers())
    assert sum(reason.startswith("unresolved:") for reason in assessment.blockers) == len(ER01_BOUNDARIES)
    assert engine.consumption_state() == before
    payload = assessment.as_dict()
    assert payload["initial_stop"] is None and payload["final_target"] is None
    assert payload["quantity"] is None
    json.dumps(payload, allow_nan=False)


def test_G_before_D_stays_a_separate_observation_without_invented_entry_permission():
    engine = observed_engine()
    _feed(engine, confirmation(o=66, h=73, l=66, cl=71))
    quote = Quote("TEST", engine._as_of_utc+timedelta(seconds=1), "64.9", "65", "fixture")
    candidate = ER01Candidate.from_stage2("TEST", engine.observations("buy"), as_of_utc=quote.at_utc)
    result = ER01Evaluator().evaluate(candidate, quote)
    assert dict(result.facts)["G_clearance_observed"]
    assert not dict(result.facts)["D_clearance_observed"]
    assert any("D02.a" in reason for reason in result.blockers)
    assert not result.executable


def test_pre_G_P_contact_is_recorded_not_assumed_allowed_or_forbidden():
    engine = observed_engine()
    _feed(engine, confirmation(o=64, h=69, l=63, cl=66))
    quote = Quote("TEST", engine._as_of_utc+timedelta(seconds=1), "65", "65.1", "fixture")
    result = ER01Evaluator().evaluate_stage2("TEST", engine.observations("buy"), quote)
    assert dict(result.facts)["bid_equals_original_P"]
    assert not dict(result.facts)["G_clearance_observed"]
    assert any("D01.a" in reason for reason in result.blockers)


def test_no_candidate_has_explicit_diagnostic():
    engine = _strategy()
    q = Quote("TEST", T, "100", "100.1", "fixture")
    result = ER01Evaluator().evaluate_stage2("TEST", engine.observations("buy"), q)
    assert result.observation_id is None
    assert "no_stage2_candidate" in result.blockers


def test_no_configuration_or_supplied_port_can_create_an_executable_signal_or_order():
    engine, candidate, quote = observed()
    allowed = lambda c, q: PolicyVerdict(True, q.at_utc, "fixture-only", "explicit hypothetical verdict")
    policies = PolicyPorts(tuple(PolicyBinding(key, allowed) for key, _ in ER01_BOUNDARIES))
    evaluator = ER01Evaluator(policies)
    ledger = SimulationLedger(contract(), starting_cash="1000")
    before = ledger.snapshot()
    result = evaluator.evaluate(candidate, quote)
    assert not any(reason.startswith("unresolved:") for reason in result.blockers)
    assert "stage3_ER01_execution_contract_unresolved" in result.blockers
    with pytest.raises(RouteBlocked):
        evaluator.submit_candidate(candidate, quote, ledger)
    assert ledger.snapshot() == before
    assert not result.executable and not result.signals
    configured = observed_engine(model_2_rules_approved=True, model_2_entry_routes=["purge_open"], auto_trading_override=True)
    assert _feed(configured, confirmation()) == []
    result = evaluator.evaluate_stage2("TEST", configured.observations("buy"), quote)
    assert not result.executable


@pytest.mark.parametrize("kind,prefix", [("reject", "rejected:context"), ("unknown", "unknown:context"),
    ("future", "future_policy:context"), ("invalid", "policy_error:context"), ("exception", "policy_error:context")])
def test_policy_boundary_is_active_and_fails_closed(kind, prefix):
    _, candidate, quote = observed()
    def provider(c, q):
        if kind == "exception":
            raise RuntimeError("do-not-leak-secret-value")
        if kind == "invalid":
            return True
        at = q.at_utc + timedelta(seconds=1) if kind == "future" else q.at_utc
        value = None if kind == "unknown" else kind != "reject"
        return PolicyVerdict(value, at, "fixture", "test verdict")
    result = ER01Evaluator(PolicyPorts((PolicyBinding("context", provider),))).evaluate(candidate, quote)
    assert any(reason.startswith(prefix) for reason in result.blockers)
    assert "do-not-leak" not in str(result.as_dict())
    assert not result.executable


def test_unknown_duplicate_or_untyped_policies_are_rejected():
    provider = lambda c, q: PolicyVerdict(True, q.at_utc, "fixture", "yes")
    with pytest.raises(ValueError):
        PolicyBinding("made_up_rule", provider)
    with pytest.raises(ValueError):
        PolicyPorts((PolicyBinding("entry", provider), PolicyBinding("entry", provider)))
    with pytest.raises(ValueError):
        PolicyPorts(("entry",))


def test_snapshot_adapter_rejects_future_and_wrong_contract_without_mutating_stage2():
    engine, candidate, quote = observed()
    row = engine.observations("buy")
    row["cisd_confirmed_at_utc"] = (quote.at_utc+timedelta(seconds=1)).isoformat()
    with pytest.raises(ValueError, match="Future"):
        ER01Candidate.from_stage2("TEST", row, as_of_utc=quote.at_utc)
    for change in ({"ruleset": "other"}, {"spec_sha256": "wrong"}, {"executable": True}):
        with pytest.raises(ValueError):
            ER01Candidate.from_stage2("TEST", dict(engine.observations("buy"), **change), as_of_utc=quote.at_utc)
    with pytest.raises(ValueError):
        ER01Evaluator().evaluate(candidate, replace(quote, asset="OTHER"))
    with pytest.raises(ValueError):
        ER01Evaluator().evaluate(candidate, replace(quote, at_utc=candidate.observed_at-timedelta(seconds=1)))


def test_confirmation_same_timestamp_is_not_backfilled_as_later_return():
    _, candidate, quote = observed()
    candidate = replace(candidate, observed_at=candidate.cisd_at)
    result = ER01Evaluator().evaluate(candidate, replace(quote, at_utc=candidate.cisd_at))
    assert not dict(result.facts)["quote_strictly_after_P_CISD"]
    assert "same_timestamp_retracement_order_unknown" in result.blockers


def test_stage2_lock_survives_adapter_and_missing_gap_never_selects_a_fallback():
    engine, candidate, quote = observed()
    engine.record_simulated_event("buy", event_id="daily", kind="daily_objective_reached", at_utc=engine._as_of_utc)
    result = ER01Evaluator().evaluate_stage2("TEST", engine.observations("buy"), quote)
    assert "narrative_locked" in result.blockers
    candidate = replace(candidate, opposing_gap=None, g_cleared_at=None, d_cleared_at=None)
    assert "missing_opposing_M5_gap" in ER01Evaluator().evaluate(candidate, quote).blockers


@pytest.mark.parametrize("month,utc_hour,expected", [(1, 12, "m2_ny_am"), (7, 11, "m2_ny_am"),
    (1, 11, ""), (7, 10, "")])
def test_session_window_reuses_DST_aware_shared_schedule(month, utc_hour, expected):
    from datetime import datetime
    result = ER01Evaluator().evaluate(None, Quote("TEST", datetime(2026, month, 6, utc_hour), "1", "1", "fixture"))
    assert result.session_window == expected


def test_timezone_failure_blocks_without_using_fixed_offset_fallback(monkeypatch):
    monkeypatch.setattr(time_utils, "NY_TZ", None)
    result = ER01Evaluator().evaluate(None, Quote("TEST", T, "1", "1", "fixture"))
    assert "timezone_data_unavailable" in result.blockers
    assert not result.session_window


def test_existing_flask_factory_serializes_stage3_without_registering_production_endpoints():
    from app.web import create_app
    from test_web import _repo, _FakeJobs
    engine, candidate, quote = observed()
    ledger = funded()
    fill(ledger)
    repo, jobs = _repo(), _FakeJobs()
    app = create_app(settings=_settings(), repository=repo, jobs=jobs, setup_db=False)
    before = {str(rule) for rule in app.url_map.iter_rules()}
    payload = dict(candidate=ER01Evaluator().evaluate(candidate, quote).as_dict(), ledger=ledger.diagnostics())
    decoded = app.json.loads(app.json.dumps(payload))
    assert decoded["candidate"]["original_p"] == "65"
    assert decoded["candidate"]["executable"] is False
    assert decoded["ledger"]["positions"][0]["quantity"] == "1"
    assert app.config["ENGINE"] is None  # injected in-memory repository only
    assert app.config["JOBS"] is jobs
    assert before == {str(rule) for rule in app.url_map.iter_rules()}
    assert not any("stage3" in rule for rule in before)
    repo.session.close()
