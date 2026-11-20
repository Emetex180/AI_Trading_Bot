"""Isolated Stage 4 preparation primitives for Model 2.

Importing this package performs no I/O, route execution, Flask registration,
MT5 initialization, database access, or production setting changes.
"""
from .data import (
    BarRecord, DataQualityReport, DataSourceManifest, HistoricalDataset,
    QuoteRecord, load_bar_csv, load_quote_csv, parse_utc,
)
from .contract_schedule import (
    ContractSchedule, ContractValuationReport, DatedContractFacts,
    DatedFXRate, DatedMarginFacts,
)
from .execution import (
    CostedFill, ExecutionCostModel, ExecutionCostSchedule,
    estimate_fill, funding_cost,
)
from .manifest import BacktestManifest, FileDigest
from .metrics import FunnelCounts, RouteMetrics, TradeOutcome, compute_route_metrics
from .report import Stage4Report
from .replay import (
    HistoricalReplay, run_historical_replay, run_timestamp_hypothesis_comparison,
)
from .er01_replay import (
    ER01MergedReplay, run_er01_merged_replay,
)
from .d20_protocol import D20Protocol
from .data_package import (
    DataPackage, DataPackageArtifact, DataPackageInterval,
    baseline_warm_up_start, preparation_report,
)
from .authorization import D21cAuthorization, DatasetAdmissionRecord
from .performance_runner import (
    ER01OfflinePerformanceRunner, ER01PerformanceResult,
    ER01PerformanceRunBlocked,
)
from .historical_simulator import (
    ER01HistoricalSimulator, HistoricalScenarioResult,
    IntegratedSimulationResult,
)
from .historical_finance import (
    FinancialLedger, FinancialTimeline, FundingEvent, RacePolicy,
    VenueConstraints,
)
from .historical_inputs import BoundSimulatorArtifact, HistoricalStateBoundary
from .historical_observer import CalendarObserver, CalendarSession, HistoricalCalendar
from .timestamp_validation import (
    RawPricePoint, TimestampExperimentPlan, TimestampValidationResult,
    UTCReferencePoint, ValidationWindow, load_raw_price_csv,
    load_utc_reference_csv, run_timestamp_validation,
)
from .simulation import (
    EventLog, HistoricalRunBlocked, PreparedHistoricalRun, RunReadiness,
    SimulationLogEntry,
)

__all__ = [
    "BarRecord", "DataQualityReport", "DataSourceManifest", "HistoricalDataset",
    "QuoteRecord", "load_bar_csv", "load_quote_csv", "parse_utc",
    "CostedFill", "ExecutionCostModel", "ExecutionCostSchedule",
    "estimate_fill", "funding_cost", "ContractSchedule",
    "ContractValuationReport", "DatedContractFacts", "DatedFXRate",
    "DatedMarginFacts",
    "BacktestManifest", "FileDigest", "FunnelCounts", "RouteMetrics",
    "TradeOutcome", "compute_route_metrics", "Stage4Report", "EventLog",
    "HistoricalRunBlocked", "PreparedHistoricalRun", "RunReadiness",
    "SimulationLogEntry", "HistoricalReplay", "run_historical_replay",
    "run_timestamp_hypothesis_comparison",
    "ER01MergedReplay", "run_er01_merged_replay",
    "D20Protocol", "DataPackage", "DataPackageArtifact", "DataPackageInterval",
    "baseline_warm_up_start", "preparation_report",
    "D21cAuthorization", "DatasetAdmissionRecord",
    "ER01OfflinePerformanceRunner", "ER01PerformanceResult", "ER01PerformanceRunBlocked",
    "ER01HistoricalSimulator", "HistoricalScenarioResult", "IntegratedSimulationResult",
    "FinancialLedger", "FinancialTimeline", "FundingEvent", "RacePolicy",
    "VenueConstraints", "BoundSimulatorArtifact", "HistoricalStateBoundary",
    "CalendarObserver", "CalendarSession", "HistoricalCalendar",
    "RawPricePoint", "TimestampExperimentPlan", "TimestampValidationResult",
    "UTCReferencePoint", "ValidationWindow", "load_raw_price_csv",
    "load_utc_reference_csv", "run_timestamp_validation",
]
