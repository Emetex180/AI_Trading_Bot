"""Held ER01 order planning from an approved causal activation snapshot.

Produces a complete simulation draft only.  It never submits ledger events and
always retains independent production/route holds.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from trading.model2_policy import execution_blockers
from .contracts import (
    ExecutionTerms, LinearContract, SimulationOrderPlan, identity, number,
    route_contract, size_long, utc,
)
from .er01 import ER01Candidate
from .er01_policy import APPROVED_ER01_POLICY, ER01RestrictedPolicy
from .er01_state import ER01ActivationAssessment


@dataclass(frozen=True)
class ER01PlannerFacts:
    known_at_utc: datetime
    account_equity: Decimal
    stop_allowance_ticks: Decimal
    fixed_cost: Decimal
    cost_per_quantity: Decimal
    margin_per_quantity: Decimal
    available_margin: Decimal
    source: str

    def __post_init__(self):
        utc(self.known_at_utc)
        identity(self.source)
        for name in ("account_equity", "stop_allowance_ticks", "margin_per_quantity",
                     "available_margin"):
            object.__setattr__(self, name, number(getattr(self, name), positive=True))
        for name in ("fixed_cost", "cost_per_quantity"):
            object.__setattr__(self, name, number(getattr(self, name), nonnegative=True))
        if self.stop_allowance_ticks != self.stop_allowance_ticks.to_integral_value():
            raise ValueError("Stop allowance must be an integral tick count")

    def as_dict(self) -> dict:
        return {
            "known_at_utc": self.known_at_utc.isoformat(),
            "account_equity": str(self.account_equity),
            "stop_allowance_ticks": str(self.stop_allowance_ticks),
            "fixed_cost": str(self.fixed_cost),
            "cost_per_quantity": str(self.cost_per_quantity),
            "margin_per_quantity": str(self.margin_per_quantity),
            "available_margin": str(self.available_margin),
            "source": self.source,
        }


@dataclass(frozen=True)
class ER01HeldPlanResult:
    policy_id: str
    policy_fingerprint: str
    assessment: ER01ActivationAssessment
    plan: SimulationOrderPlan | None
    allocation: Decimal | None
    estimated_loss: Decimal | None
    estimated_margin: Decimal | None
    blockers: tuple[str, ...]

    def __post_init__(self):
        object.__setattr__(self, "blockers", tuple(self.blockers))

    @property
    def draft_complete(self) -> bool:
        return self.plan is not None

    @property
    def executable(self) -> bool:
        return False

    @property
    def blocked(self) -> bool:
        return True

    def as_dict(self) -> dict:
        return {
            "mode": "ER01_HELD_ORDER_DRAFT",
            "policy_id": self.policy_id,
            "policy_fingerprint": self.policy_fingerprint,
            "assessment": self.assessment.as_dict(),
            "plan": None if self.plan is None else self.plan.as_dict(),
            "allocation": None if self.allocation is None else str(self.allocation),
            "estimated_loss": (None if self.estimated_loss is None
                               else str(self.estimated_loss)),
            "estimated_margin": (None if self.estimated_margin is None
                                 else str(self.estimated_margin)),
            "blockers": list(self.blockers),
            "draft_complete": self.draft_complete,
            "executable": False,
            "submit_events": [],
        }


class ER01RestrictedPlanner:
    def __init__(self, contract: LinearContract,
                 policy: ER01RestrictedPolicy = APPROVED_ER01_POLICY):
        if not isinstance(contract, LinearContract):
            raise ValueError("ER01 planner requires an explicit linear contract")
        if not isinstance(policy, ER01RestrictedPolicy):
            raise ValueError("Expected typed ER01 restricted policy")
        if policy.fingerprint != APPROVED_ER01_POLICY.fingerprint:
            raise ValueError("ER01 planner policy differs from approved fingerprint")
        self.contract = contract
        self.policy = policy

    @staticmethod
    def _holds() -> tuple[str, ...]:
        return tuple(dict.fromkeys((
            *execution_blockers(),
            *route_contract("ER01").blockers,
            "route_contract_non_executable:ER01",
            "offline_policy_implementation_not_released",
        )))

    def plan(self, *, assessment: ER01ActivationAssessment,
             candidate: ER01Candidate, facts: ER01PlannerFacts,
             narrative_id: str, order_id: str) -> ER01HeldPlanResult:
        if not isinstance(assessment, ER01ActivationAssessment):
            raise ValueError("Expected typed ER01 activation assessment")
        if not isinstance(candidate, ER01Candidate):
            raise ValueError("Expected typed ER01 candidate")
        if not isinstance(facts, ER01PlannerFacts):
            raise ValueError("Expected typed ER01 planner facts")
        identity(narrative_id)
        identity(order_id)
        blockers: list[str] = list(self._holds())
        input_blockers: list[str] = []

        if assessment.policy_fingerprint != self.policy.fingerprint:
            raise ValueError("Assessment and planner use different policy fingerprints")
        if candidate.asset != self.contract.asset:
            raise ValueError("Candidate belongs to another instrument contract")
        if assessment.observation_id != candidate.observation_id:
            raise ValueError("Assessment belongs to another candidate")
        if facts.known_at_utc != assessment.at_utc:
            input_blockers.append("planner_facts_not_contemporaneous_with_activation")
        if not assessment.eligible:
            input_blockers.extend(f"activation:{reason}" for reason in assessment.blockers)
        if assessment.entry_window_end_utc is None or assessment.entry_window_end_utc <= assessment.at_utc:
            input_blockers.append("entry_window_missing_or_expired")
        if not assessment.target_ids or assessment.target_price is None:
            input_blockers.append("frozen_target_missing")
        if assessment.original_p is None or assessment.frozen_structural_low is None:
            input_blockers.append("entry_or_structural_low_missing")
        if input_blockers:
            return ER01HeldPlanResult(
                self.policy.policy_id, self.policy.fingerprint, assessment,
                None, None, None, None,
                tuple(dict.fromkeys(blockers + input_blockers)))

        try:
            entry = self.contract.price(assessment.original_p)
            structural_low = self.contract.price(assessment.frozen_structural_low)
            target = self.contract.price(assessment.target_price)
        except ValueError as exc:
            return ER01HeldPlanResult(
                self.policy.policy_id, self.policy.fingerprint, assessment,
                None, None, None, None,
                tuple(dict.fromkeys(blockers + [f"contract_grid_error:{type(exc).__name__}"])))

        stop = structural_low - facts.stop_allowance_ticks * self.contract.tick_size
        if not 0 < stop < structural_low < entry < target:
            input_blockers.append("invalid_entry_stop_target_geometry")
        allocation = facts.account_equity * self.policy.risk_fraction_of_equity
        estimate = None
        if not input_blockers:
            estimate = size_long(
                self.contract, entry=entry, stop=stop, budget=allocation,
                fixed_cost=facts.fixed_cost,
                cost_per_quantity=facts.cost_per_quantity)
            if estimate is None:
                input_blockers.append("size_below_minimum_or_over_budget")
        estimated_margin = None if estimate is None else estimate.quantity * facts.margin_per_quantity
        if estimated_margin is not None and estimated_margin > facts.available_margin:
            input_blockers.append("insufficient_margin")
        if input_blockers or estimate is None:
            return ER01HeldPlanResult(
                self.policy.policy_id, self.policy.fingerprint, assessment,
                None, allocation, None if estimate is None else estimate.estimated_loss,
                estimated_margin, tuple(dict.fromkeys(blockers + input_blockers)))

        target_reference = sorted(assessment.target_ids)[0]
        execution = ExecutionTerms(
            entry, self.policy.order_type, self.policy.entry_trigger_side,
            assessment.entry_window_end_utc,
            self.policy.validation_lifetime, target_reference)
        cost_allowance = facts.fixed_cost + estimate.quantity * facts.cost_per_quantity
        plan = SimulationOrderPlan(
            self.contract.asset, narrative_id, order_id, assessment.at_utc,
            facts.source, estimate.quantity, entry, stop, target, allocation,
            cost_allowance, execution)
        return ER01HeldPlanResult(
            self.policy.policy_id, self.policy.fingerprint, assessment,
            plan, allocation, estimate.estimated_loss, estimated_margin,
            tuple(dict.fromkeys(blockers)))
