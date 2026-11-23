"""Isolated Model 2 implementation and simulation primitives.

Importing this package neither registers Flask routes nor creates a strategy,
repository, worker, MT5 client or production Signal. Existing holds stay intact.
"""
from .contracts import (
    ER01_BOUNDARIES, ER02_BOUNDARIES, ER03_BOUNDARIES, ExecutionTerms, LinearContract,
    PolicyBinding, PolicyPorts, PolicyVerdict, Quote, RouteContract, SharedDecisionContract,
    SimulationOrderPlan, SizeEstimate, route_boundaries, route_contract,
    shared_decision_contract, shared_decision_contracts, size_long, size_short,
)
from .er01 import CandidateAssessment, ER01Candidate, ER01Evaluator, RouteBlocked
from .er01_policy import (
    APPROVED_ER01_POLICY, POLICY_ID, AnnotatedDailyZone, AnnotatedOpposingGap,
    AnnotatedRange, ER01AnnotatedInputs, ER01RestrictedPolicy,
    HistoricalNewsCalendar, HistoricalNewsEvent, PolicyAuthority,
)
from .er01_fills import (
    FillOutcome, FillScenario, limit_touch_scenario,
    gap_through_scenario, partial_fill_scenario, cancel_before_scenario,
    cancel_race_scenario, expiry_scenario, limit_protected_scenario,
    apply_fill_scenario,
)
from .er01_management import (
    ManagementFacts, PartialExitRequest, FullExitRequest,
    ProtectionRequest, DailyObjectiveEvent, ResolutionEvent,
    ManagementDecision, ER01ManagementPlanner,
    partial_fill_from_scenario, exit_fill_from_request,
    protection_event_from_request,
)
from .er01_planner import ER01HeldPlanResult, ER01PlannerFacts, ER01RestrictedPlanner
from .er01_state import ER01ActivationAssessment, ER01CausalEvaluator
from .routes import (
    CompleteRoutePlanner, ER01CompleteEvaluator, ER02CompleteEvaluator,
    ER03CompleteEvaluator, HeldRoutePlan, Model2RouteCandidate,
    Model2RouteEvaluator, RouteAssessment, RouteContextEvidence,
    RouteLifecycle, RouteLifecycleEvent, RouteLocationEvidence,
    SuppliedRoutePlanInputs, candidate_from_stage2,
)
from .model2_v1_policy import (
    APPROVED_MODEL2_V1_POLICY, MODEL2_V1_POLICY_ID, MODEL2_V1_SPEC_SHA256,
    MODEL2_V1_VERSION, DAnnotation, DestinationAnnotation,
    EntryOrderStateAnnotation, EntryWindowAnnotation,
    FrozenModel2V1Policy, GapAnnotation, Model2V1Annotations,
    Model2V1PolicyAdapter, MSSAnnotation, OriginAnnotation,
    RouteOwnerResult, RouteOwnershipDecision, RouteReadiness,
    StructuralExcursionAnnotation, TargetSelection, V1PolicyAssessment,
    directional_contact, news_blocks_window, resolve_route_owner,
    select_nearest_target, select_structural_anchor,
)
from .ledger import LedgerEvent, SimulationLedger
from .plan import (
    EntryPlanInputs, FullExitPlan, InitialStopTerms, ManagementPlanResult,
    OrderPlanResult, OrderPlanner, PartialExitPlan, ProtectionPlan, SizingTerms,
    apply_entry_plan, entry_events_from_plan, exit_fill_from_plan, protection_event_from_plan,
)

__all__ = [
    "ER01_BOUNDARIES", "ER02_BOUNDARIES", "ER03_BOUNDARIES", "ExecutionTerms",
    "LinearContract", "PolicyBinding", "PolicyPorts", "PolicyVerdict", "Quote",
    "RouteContract", "SharedDecisionContract", "route_boundaries", "route_contract",
    "shared_decision_contract", "shared_decision_contracts", "SimulationOrderPlan",
    "SizeEstimate", "size_long", "size_short", "CandidateAssessment",
    "ER01Candidate", "ER01Evaluator", "RouteBlocked", "APPROVED_ER01_POLICY",
    "POLICY_ID", "PolicyAuthority", "ER01RestrictedPolicy", "AnnotatedRange",
    "AnnotatedOpposingGap", "AnnotatedDailyZone", "HistoricalNewsEvent",
    "HistoricalNewsCalendar", "ER01AnnotatedInputs", "ER01ActivationAssessment",
    "ER01CausalEvaluator", "ER01PlannerFacts", "ER01HeldPlanResult",
    "ER01RestrictedPlanner", "LedgerEvent", "SimulationLedger",
    "EntryPlanInputs", "FullExitPlan", "InitialStopTerms", "ManagementPlanResult",
    "OrderPlanResult", "OrderPlanner", "PartialExitPlan", "ProtectionPlan", "SizingTerms",
    "apply_entry_plan", "entry_events_from_plan", "exit_fill_from_plan", "protection_event_from_plan",
    "FillOutcome", "FillScenario", "limit_touch_scenario", "gap_through_scenario",
    "partial_fill_scenario", "cancel_before_scenario", "cancel_race_scenario",
    "expiry_scenario", "limit_protected_scenario", "apply_fill_scenario",
    "ManagementFacts", "PartialExitRequest", "FullExitRequest",
    "ProtectionRequest", "DailyObjectiveEvent", "ResolutionEvent",
    "ManagementDecision", "ER01ManagementPlanner",
    "partial_fill_from_scenario", "exit_fill_from_request",
    "protection_event_from_request", "RouteLocationEvidence",
    "RouteContextEvidence", "Model2RouteCandidate", "candidate_from_stage2",
    "RouteAssessment", "Model2RouteEvaluator", "ER01CompleteEvaluator",
    "ER02CompleteEvaluator", "ER03CompleteEvaluator", "SuppliedRoutePlanInputs",
    "HeldRoutePlan", "CompleteRoutePlanner", "RouteLifecycleEvent",
    "RouteLifecycle", "APPROVED_MODEL2_V1_POLICY", "MODEL2_V1_POLICY_ID",
    "MODEL2_V1_SPEC_SHA256", "MODEL2_V1_VERSION", "FrozenModel2V1Policy",
    "OriginAnnotation", "GapAnnotation", "DAnnotation", "MSSAnnotation",
    "EntryWindowAnnotation", "EntryOrderStateAnnotation",
    "StructuralExcursionAnnotation", "DestinationAnnotation", "RouteReadiness",
    "RouteOwnershipDecision", "RouteOwnerResult", "TargetSelection",
    "Model2V1Annotations", "V1PolicyAssessment", "Model2V1PolicyAdapter",
    "directional_contact", "select_structural_anchor", "select_nearest_target",
    "news_blocks_window", "resolve_route_owner",
]
