"""Phase 4 Task 4: Execution Intelligence (read-only, diagnostic only).

This module measures and diagnoses the *execution* half of the live trading
pipeline — what happened between a signal being generated, an order being sent
and a fill being reported by the broker — separately for Model 1, Model 2 and
Model 3. It is strictly measurement: nothing here submits or alters an order,
changes risk, enables/disables a model, touches MT5, writes to the database
or changes any trading setting. See
``docs/PHASE_4_TASK_4_EXECUTION_INTELLIGENCE.md``.

Evidence sources (existing tables only; no schema change)
---------------------------------------------------------
* ``execution_events`` — the live execution journal written by the scanner's
  execution trace: ``SIGNAL_GENERATED`` (with the producing signal's candle
  time in ``evidence.signal_time_utc``), ``SUBMISSION_PREPARED``,
  ``ORDER_SUBMITTED`` (sent price, monotonic submission latency),
  ``BROKER_RESPONSE`` (retcode, tickets, reported fill price/volume, monotonic
  response latency), the reconciliation ``ORDER_*`` / ``ACCEPTED`` facts and
  the executor's ``EXECUTION_FAILED`` / ``EXECUTION_UNCERTAIN`` outcomes.
* ``broker_observations`` — the reconciler's latest evidence per submission
  (order state, linked deals with broker clocks/prices/volumes, issues) and the
  detached order rows. ``broker_submissions`` itself is not needed: the
  prepared event carries the requested volume and symbol, and the observation
  carries the order/deal evidence.
* ``trade_outcomes`` — Phase 4 Task 1 outcome rows. Used only for their
  verified entry-fill boundary (``entry_fill_time_utc`` converted at capture
  under a verified broker offset) when that is consistent with the deal
  evidence; the deal evidence itself always comes from the observation above.
* ``signals`` / ``trades`` — stored attribution only (model, session, asset,
  direction). A paper/backtest attribution is never mixed with live broker
  execution facts.

Environments are never merged
-----------------------------
The live/broker execution journal only ever describes broker-bound attempts.
Paper-forward trades (``trading.intelligence.PAPER_REASONS``) and backtest
trades are separate simulated environments; they never appear as execution
samples, never contribute to latency/slippage/rejection metrics, and are
reported only as an explicit separation note with their counts.

What can and cannot be measured
-------------------------------
Measured from persisted evidence (all per attempt, one sample at most):

* signal generation timestamp — ``SIGNAL_GENERATED.occurred_at_utc`` (the
  journal observation time; the candle's own time travels alongside as
  ``signal_time_utc`` and is never substituted for a missing fill time);
* order submission timestamp — ``ORDER_SUBMITTED.occurred_at_utc``;
* broker acknowledgement (native reply) timestamp — ``BROKER_RESPONSE``
  ``occurred_at_utc``; an "acknowledged" flag comes from the retcode class;
* order fill timestamp — the broker's own linked opening-deal stamp
  (``broker_time_msc``) converted to UTC under a **verified** broker offset
  (Task 1's ``broker_msc_to_utc``), or the Task 1 outcome's verified
  ``entry_fill_time_utc`` when it matches the same deal; never from a guessed
  offset, never the signal time;
* signal-to-submission latency — wall-clock ``ORDER_SUBMITTED`` minus
  ``SIGNAL_GENERATED``; and the executor's process-local monotonic
  ``submission_latency_ns`` (trace start → native call) as a second, clock-jump
  immune measure;
* request-to-reply (broker response) latency — ``response_latency_ns`` and,
  when absent, the wall-clock difference if non-negative;
* submission-to-fill latency — verified fill UTC minus submission UTC (only
  when the verified fill is not before the submission by more than the small
  clock-synchronisation tolerance Task 1 already applies);
* expected entry price vs actual fill price and signed entry slippage — the
  price actually sent (``ORDER_SUBMITTED.evidence.requested_price``) against
  the exact linked deals' volume-weighted average price (or, absent complete
  deal history, the native reported fill price/volume tied to a deal ticket),
  reusing :func:`trading.execution_monitoring._slippage` verbatim;
* rejection frequency and reasons, partial fills, failure frequency,
  requested vs executed volume, broker response/retcode and derived status.

Explicitly **unavailable** (never estimated, never zero-filled):

* **spread at execution** — no execution record stores a bid/ask or spread at
  the moment of submission. ``EngineState.quotes`` is a latest-quote snapshot
  for the dashboard and is not tied to any execution, so it is not used.
* broker acknowledgement timestamp for attempts with no native reply
  (reconciliation-only evidence): the reconciler's poll time proves only that
  the order existed at or before the poll.
* broker response latency for reconciliation-only attempts; wall-clock latency
  for attempts whose journal rows lack a timestamp or where wall-clock order
  is not reliable (only monotonic measures are then used).
* fill latency for attempts whose broker offset is unverified, whose deal has
  no timestamp, or whose converted fill precedes the submission.

Data-integrity rules
--------------------
* Duplicate journal rows for the same fact are collapsed to one fact per
  attempt and counted; a repeated ``ORDER_SUBMITTED`` never creates a second
  order.
* Rows are grouped by attempt and interpreted by stage meaning, not by row
  order; timestamps that go backwards are disclosed as out-of-order and any
  wall-clock latency that would be negative is refused (monotonic durations
  are still used where recorded).
* Invalid prices (non-finite, zero, non-numeric) are treated as absent and are
  counted, never clipped or guessed.
* A native reply that disagrees with the reconciled evidence is reported as
  ``unconfirmed`` rather than resolved by preference.
* A broker observation whose submission cannot be matched to an attempt is
  counted as unmatched and never attached to a signal by symbol or time.
* Missing execution evidence is never treated as successful execution.

Execution-quality classification (deterministic engineering defaults)
--------------------------------------------------------------------
A slice is classified from its *submitted* attempts (native invocations plus
broker-evidenced dispatches; the same evidence-based denominators as the
Phase 1 execution monitoring).

Thresholds (engineering defaults, not proven profitability thresholds):

* ``MIN_EXECUTION_SAMPLES = 10`` — fewer submitted attempts than this is
  ``insufficient_evidence``.
* ``GOOD_MAX_REJECTION = 0.05`` and ``DEGRADED_MAX_REJECTION = 0.15`` —
  rejection frequency of confirmed rejections over submitted attempts.
* ``GOOD_MAX_UNCONFIRMED = 0.10`` and ``DEGRADED_MAX_UNCONFIRMED = 0.25`` —
  share of submitted attempts whose disposition could not be confirmed.
* ``GOOD_MAX_ABS_SLIPPAGE_BPS = 1.0`` and ``DEGRADED_MAX_ABS_SLIPPAGE_BPS = 5.0``
  — mean absolute signed entry slippage over slippage samples.
* ``GOOD_MAX_P95_FILL_LATENCY_MS = 2000`` and
  ``DEGRADED_MAX_P95_FILL_LATENCY_MS = 10_000`` — p95 submission-to-fill
  latency over fill-latency samples.

Assessment, in order:

1. submitted attempts below ``MIN_EXECUTION_SAMPLES`` →
   ``insufficient_evidence``;
2. any poor-level breach (rejection > degraded max, unconfirmed > degraded max,
   mean |slippage| > degraded max, p95 fill latency > degraded max) →
   ``poor_execution``;
3. any degraded-level breach → ``degraded_execution``;
4. otherwise → ``good_execution``.

A slice with no slippage or fill-latency samples cannot breach those
thresholds; the assessment says so in its reasons. Slices without data are
never classified. The classification describes observed execution quality
only; it does not claim that execution caused any particular P/L outcome.
"""
from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from trading import intelligence as intel
from trading import sessions as sess
from trading import time_utils as tu
from trading.execution_monitoring import (
    _known_cancel_without_fill, _order_evidence, _slippage)
from trading.execution_trace import (
    ACCEPTED_RETCODES, FILL_RETCODES, observed_positive)
from trading.outcomes import broker_msc_to_utc, verified_broker_offset

__all__ = [
    "ENVIRONMENTS", "EXECUTION_ENVIRONMENT", "MODELS", "SESSIONS",
    "ORDER_TYPES", "DIRECTIONS",
    "QUALITY_GOOD", "QUALITY_DEGRADED", "QUALITY_POOR", "QUALITY_INSUFFICIENT",
    "MIN_EXECUTION_SAMPLES", "GOOD_MAX_REJECTION", "DEGRADED_MAX_REJECTION",
    "GOOD_MAX_UNCONFIRMED", "DEGRADED_MAX_UNCONFIRMED",
    "GOOD_MAX_ABS_SLIPPAGE_BPS", "DEGRADED_MAX_ABS_SLIPPAGE_BPS",
    "GOOD_MAX_P95_FILL_LATENCY_MS", "DEGRADED_MAX_P95_FILL_LATENCY_MS",
    "METHODOLOGY", "UNAVAILABLE_METRICS",
    "build_execution_intelligence_report", "report_to_dict",
]

#: All evidence environments, kept separate in every report.
ENVIRONMENTS = (intel.ENV_BROKER, intel.ENV_PAPER, intel.ENV_BACKTEST)
#: The only environment that carries broker execution facts.
EXECUTION_ENVIRONMENT = intel.ENV_BROKER
MODELS = intel.KNOWN_MODELS
SESSIONS = tuple(w.key for w in sess.CORE_SESSIONS)
#: MT5 TRADE_ACTION_DEAL requests are market orders; no other order type is
#: recorded in the execution journal, so this is the only evidenced value.
ORDER_TYPES = ("market",)
DIRECTIONS = ("buy", "sell")

QUALITY_GOOD = "good_execution"
QUALITY_DEGRADED = "degraded_execution"
QUALITY_POOR = "poor_execution"
QUALITY_INSUFFICIENT = "insufficient_evidence"

# --- documented engineering-default classification thresholds ------------- #
MIN_EXECUTION_SAMPLES = 10
GOOD_MAX_REJECTION = 0.05
DEGRADED_MAX_REJECTION = 0.15
GOOD_MAX_UNCONFIRMED = 0.10
DEGRADED_MAX_UNCONFIRMED = 0.25
GOOD_MAX_ABS_SLIPPAGE_BPS = 1.0
DEGRADED_MAX_ABS_SLIPPAGE_BPS = 5.0
GOOD_MAX_P95_FILL_LATENCY_MS = 2_000.0
DEGRADED_MAX_P95_FILL_LATENCY_MS = 10_000.0

#: Same small tolerance Task 1 applies before treating a broker fill instant as
#: contradicting the application's own order-request clock.
_CLOCK_TOLERANCE = timedelta(seconds=5)

#: Observation issues that make linked deals unable to price the order - the
#: same gaps ``trading.execution_monitoring._slippage`` refuses.
_GAP_ISSUES = frozenset({
    "fill_history_incomplete", "filled_volume_exceeds_request",
    "order_volume_mismatch",
})

#: Mirrors ``trading.executor._NO_FILL_RETCODES`` (the executor is not imported
#: here: this diagnostic layer never reaches into the execution path). A test
#: asserts the two sets are equal so they cannot drift.
_NO_FILL_RETCODES = frozenset({
    10004, 10006, 10013, 10014, 10015, 10016, 10017, 10018, 10019, 10020,
    10021, 10022, 10026, 10027, 10030, 10032, 10033, 10034, 10035, 10040,
    10042, 10043, 10044, 10046,
})

UNAVAILABLE_METRICS = (
    {"metric": "spread_at_execution",
     "reason": "No execution event, submission anchor or observation stores the "
               "bid/ask spread at the moment of submission. The dashboard quote "
               "snapshot (EngineState.quotes) is not tied to any execution and "
               "is not used."},
    {"metric": "broker_acknowledgement_timestamp_without_native_reply",
     "reason": "Reconciliation-only evidence records when the reconciler first "
               "observed the order; that is a poll time, not the broker's "
               "acknowledgement instant."},
    {"metric": "signal_to_submission_wall_clock_when_rows_are_untimed",
     "reason": "Older journal rows can lack wall-clock stamps or carry a host "
               "clock that moved; only recorded monotonic durations are used "
               "for those attempts."},
)

METHODOLOGY = {
    "analysis_kind": "read_only_execution_diagnostics",
    "modifies_trading_behaviour": False,
    "thresholds_are_engineering_defaults": True,
    "classification_claims_causation": False,
    "environments": list(ENVIRONMENTS),
    "execution_environment": EXECUTION_ENVIRONMENT,
    "models": list(MODELS),
    "sessions": list(SESSIONS),
    "order_types": list(ORDER_TYPES),
    "directions": list(DIRECTIONS),
    "quality_classes": [QUALITY_GOOD, QUALITY_DEGRADED, QUALITY_POOR,
                        QUALITY_INSUFFICIENT],
    "min_execution_samples": MIN_EXECUTION_SAMPLES,
    "good_max_rejection": GOOD_MAX_REJECTION,
    "degraded_max_rejection": DEGRADED_MAX_REJECTION,
    "good_max_unconfirmed": GOOD_MAX_UNCONFIRMED,
    "degraded_max_unconfirmed": DEGRADED_MAX_UNCONFIRMED,
    "good_max_abs_slippage_bps": GOOD_MAX_ABS_SLIPPAGE_BPS,
    "degraded_max_abs_slippage_bps": DEGRADED_MAX_ABS_SLIPPAGE_BPS,
    "good_max_p95_fill_latency_ms": GOOD_MAX_P95_FILL_LATENCY_MS,
    "degraded_max_p95_fill_latency_ms": DEGRADED_MAX_P95_FILL_LATENCY_MS,
    "signal_time_convention":
        "Naive UTC. Signal generation timestamp is the journal observation "
        "time (SIGNAL_GENERATED.occurred_at_utc); the producing candle time "
        "(signal_time_utc) is carried separately and never substituted for a "
        "fill time.",
    "fill_time_convention":
        "Broker opening-deal time_msc converted to UTC under a verified broker "
        "offset via trading.outcomes.broker_msc_to_utc; NULL without one.",
    "slippage_formula":
        "(fill_price - sent_price) / sent_price * 10_000 * (+1 buy / -1 sell); "
        "positive is adverse. Fill price is the exact linked deals' volume-"
        "weighted average, else the native reported fill price tied to a deal.",
    "unavailable_metrics": [item["metric"] for item in UNAVAILABLE_METRICS],
    "environment_separation":
        "Only broker-bound live attempts are execution samples; paper-forward "
        "and backtest records are simulated and reported separately as counts "
        "only, never mixed into execution metrics.",
}


# --------------------------------------------------------------------------- #
# Dataclasses
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class LatencyStats:
    samples: int
    mean_ms: float | None
    p95_ms: float | None
    max_ms: float | None


@dataclass(frozen=True)
class SlippageStats:
    samples: int
    mean_bps: float | None
    mean_abs_bps: float | None
    p95_abs_bps: float | None
    adverse_samples: int
    favourable_samples: int
    reconciled_samples: int


@dataclass(frozen=True)
class RejectionReasonRow:
    reason: str
    count: int


@dataclass(frozen=True)
class RetcodeRow:
    retcode: int | None
    count: int
    status: str


@dataclass(frozen=True)
class VolumeStats:
    requested_total: float | None
    executed_total: float | None
    full_fill_attempts: int
    partial_fill_attempts: int
    zero_fill_attempts: int
    overfill_attempts: int
    unknown_fill_attempts: int
    mean_fill_ratio: float | None
    max_shortfall_volume: float | None


@dataclass(frozen=True)
class ExecutionQuality:
    classification: str
    reasons: tuple[str, ...]
    inputs: dict


@dataclass(frozen=True)
class ExecutionMetrics:
    signal_attempts: int
    ineligible_attempts: int
    prepared_unverified_attempts: int
    local_failure_attempts: int
    submitted_attempts: int
    native_submissions: int
    broker_evidence_only: int
    filled_attempts: int
    partial_fill_attempts: int
    rejected_attempts: int
    no_fill_attempts: int
    unconfirmed_attempts: int
    execution_success_rate: float | None
    rejection_frequency: float | None
    execution_failure_frequency: float | None
    partial_fill_rate: float | None
    unconfirmed_frequency: float | None
    signal_to_submission_latency_ms: LatencyStats
    submission_monotonic_latency_ms: LatencyStats
    submission_to_response_latency_ms: LatencyStats
    submission_to_fill_latency_ms: LatencyStats
    slippage: SlippageStats
    rejection_reasons: tuple[RejectionReasonRow, ...]
    volume: VolumeStats
    broker_statuses: tuple[RetcodeRow, ...]


@dataclass(frozen=True)
class DataQuality:
    journal_events_scanned: int
    attempts_total: int
    attempts_included: int
    attempts_out_of_range: int
    attempts_excluded_by_filter: int
    attempts_without_signal_event: int
    duplicate_events_collapsed: int
    missing_signal_time_evidence: int
    signal_time_mismatch: int
    out_of_order_attempts: int
    missing_signal_timestamp: int
    missing_submission_timestamp: int
    missing_reply_timestamp: int
    missing_fill_timestamp: int
    invalid_prices: int
    unverified_offset_fills: int
    unmatched_observations: int
    unmatched_deals: int
    detached_order_observations: int


@dataclass(frozen=True)
class ExecutionAttempt:
    attempt_id: str
    model: str
    asset: str
    direction: str
    session: str
    order_type: str
    status: str  # filled | rejected | no_fill | unconfirmed | not_submitted
    status_detail: str
    native_call: bool
    signal_generated_at_utc: datetime | None
    signal_time_utc: datetime | None
    order_submitted_at_utc: datetime | None
    broker_acknowledged_at_utc: datetime | None
    fill_time_utc: datetime | None
    fill_time_source: str
    requested_price: float | None
    fill_price: float | None
    fill_price_source: str
    slippage_bps: float | None
    slippage_source: str
    requested_volume: float | None
    executed_volume: float | None
    fill_ratio: float | None
    partial: bool
    retcode: int | None
    rejection_reason: str
    signal_to_submission_ms: float | None
    submission_monotonic_ms: float | None
    submission_to_response_ms: float | None
    submission_to_fill_ms: float | None
    spread_at_execution: float | None = None
    issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class SliceMetrics:
    dimension: str
    model: str
    key: str
    label: str
    sample: int
    metrics: ExecutionMetrics
    quality: ExecutionQuality


@dataclass(frozen=True)
class ModelExecution:
    model: str
    environment: str
    metrics: ExecutionMetrics
    quality: ExecutionQuality
    attempts: tuple[ExecutionAttempt, ...]


@dataclass(frozen=True)
class ModelComparisonRow:
    model: str
    sample: int
    filled_attempts: int
    execution_success_rate: float | None
    rejection_frequency: float | None
    execution_failure_frequency: float | None
    unconfirmed_frequency: float | None
    mean_slippage_bps: float | None
    mean_abs_slippage_bps: float | None
    p95_fill_latency_ms: float | None
    classification: str


@dataclass(frozen=True)
class SeparatedEnvironment:
    environment: str
    label: str
    record_count: int
    note: str


@dataclass(frozen=True)
class ExecutionIntelligenceReport:
    generated_at_utc: datetime
    execution_environment: str
    environments: tuple[str, ...]
    models: tuple[str, ...]
    date_from: datetime | None
    date_to: datetime | None
    broker_offset_hours: float | None
    broker_offset_source: str
    models_report: tuple[ModelExecution, ...]
    by_instrument: tuple[SliceMetrics, ...]
    by_session: tuple[SliceMetrics, ...]
    by_order_type: tuple[SliceMetrics, ...]
    by_direction: tuple[SliceMetrics, ...]
    daily: dict
    comparison: tuple[ModelComparisonRow, ...]
    other_environments: tuple[SeparatedEnvironment, ...]
    data_quality: DataQuality
    unavailable_metrics: tuple[dict, ...]
    methodology: dict


# --------------------------------------------------------------------------- #
# Small statistics helpers
# --------------------------------------------------------------------------- #
def _finite(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _r(value: float | None, digits: int = 4) -> float | None:
    if value is None or not _finite(value):
        return None
    return round(float(value), digits)


def _ratio(numerator: int, denominator: int) -> float | None:
    return _r(numerator / denominator, 6) if denominator else None


def _nearest_rank(values: list[float], pct: int) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = (pct * len(ordered) + 99) // 100
    return ordered[max(0, min(len(ordered) - 1, rank - 1))]


def _latency(values: list[float]) -> LatencyStats:
    clean = [float(v) for v in values if _finite(v) and v >= 0]
    if not clean:
        return LatencyStats(0, None, None, None)
    return LatencyStats(
        samples=len(clean),
        mean_ms=_r(sum(clean) / len(clean), 4),
        p95_ms=_r(_nearest_rank(clean, 95), 4),
        max_ms=_r(max(clean), 4),
    )


def _slippage_stats(attempts: list[ExecutionAttempt]) -> SlippageStats:
    samples = [(a.slippage_bps, a.slippage_source) for a in attempts
               if a.slippage_bps is not None and _finite(a.slippage_bps)]
    values = [float(v) for v, _ in samples]
    if not values:
        return SlippageStats(0, None, None, None, 0, 0, 0)
    abs_values = [abs(v) for v in values]
    return SlippageStats(
        samples=len(values),
        mean_bps=_r(sum(values) / len(values), 4),
        mean_abs_bps=_r(sum(abs_values) / len(abs_values), 4),
        p95_abs_bps=_r(_nearest_rank(abs_values, 95), 4),
        adverse_samples=sum(1 for v in values if v > 0),
        favourable_samples=sum(1 for v in values if v < 0),
        reconciled_samples=sum(1 for _, src in samples if src == "reconciled"),
    )


def _volume_stats(attempts: list[ExecutionAttempt],
                  filled: list[ExecutionAttempt]) -> VolumeStats:
    requested = [a.requested_volume for a in attempts
                 if a.requested_volume is not None and a.requested_volume > 0]
    executed = [a.executed_volume for a in attempts
                if a.executed_volume is not None]
    ratios = [a.fill_ratio for a in attempts if a.fill_ratio is not None]
    full = sum(1 for a in filled if a.fill_ratio is not None
               and a.fill_ratio >= 1.0 - 1e-9)
    partial = sum(1 for a in filled if a.partial)
    zero = sum(1 for a in attempts if a.executed_volume == 0)
    over = sum(1 for a in attempts
               if a.fill_ratio is not None and a.fill_ratio > 1.0 + 1e-9)
    unknown = sum(1 for a in attempts if a.executed_volume is None)
    shortfalls = [a.requested_volume - a.executed_volume for a in filled
                  if a.requested_volume is not None and a.executed_volume is not None
                  and a.fill_ratio is not None and a.fill_ratio < 1.0 - 1e-9]
    return VolumeStats(
        requested_total=_r(sum(requested), 6) if requested else None,
        executed_total=_r(sum(executed), 6) if executed else None,
        full_fill_attempts=full,
        partial_fill_attempts=partial,
        zero_fill_attempts=zero,
        overfill_attempts=over,
        unknown_fill_attempts=unknown,
        mean_fill_ratio=_r(sum(ratios) / len(ratios), 6) if ratios else None,
        max_shortfall_volume=_r(max(shortfalls), 6) if shortfalls else None,
    )


# --------------------------------------------------------------------------- #
# Journal grouping (pure over event rows)
# --------------------------------------------------------------------------- #
def _event_time(event) -> datetime | None:
    value = getattr(event, "occurred_at_utc", None)
    return value if isinstance(value, datetime) else None


def _parse_iso_time(raw) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    text = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _price_invalid(value) -> bool:
    """A present-but-unusable price in stored evidence (absent is not invalid)."""
    return value is not None and observed_positive(value) is None


@dataclass
class _AttemptDraft:
    """Mutable working state for one attempt while its rows are interpreted."""

    attempt_id: str
    first_row_id: int | None = None
    last_row_id: int | None = None
    model: str = ""
    asset: str = ""
    direction: str = ""
    signal_id: int | None = None
    duplicate_events: int = 0
    out_of_order: bool = False
    invalid_prices: int = 0
    stages: dict = None  # type: ignore[assignment]
    order_events: list = None  # type: ignore[assignment]
    local_failure: bool = False
    native_rejection: bool = False
    native_rejection_reason: str = ""
    executor_error: bool = False
    signal_time_mismatch: bool = False

    def __post_init__(self):
        self.stages = {}
        self.order_events = []


def _draft_from_events(attempt_id: str, events: list) -> _AttemptDraft:
    """Collapse one attempt's journal rows into one fact per stage.

    Rows arrive in insertion (primary key) order. Exact duplicate facts are
    collapsed and counted; timestamps that move backwards in insertion order
    mark the attempt out-of-order. Stage meaning, not row order, drives the
    interpretation.
    """
    draft = _AttemptDraft(attempt_id)
    seen: set = set()
    last_time: datetime | None = None
    for event in events:
        if draft.first_row_id is None:
            draft.first_row_id = event.id
            draft.model = getattr(event, "model", "") or ""
            draft.asset = getattr(event, "asset", "") or ""
            draft.direction = getattr(event, "direction", "") or ""
            draft.signal_id = getattr(event, "signal_id", None)
        draft.last_row_id = event.id
        when = _event_time(event)
        if when is not None and last_time is not None and when < last_time:
            draft.out_of_order = True
        if when is not None:
            last_time = when if last_time is None else max(last_time, when)
        stage = getattr(event, "stage", "") or ""
        subject = getattr(event, "subject", "") or ""
        evidence = getattr(event, "evidence", None) or {}
        reason = getattr(event, "reason", "") or ""
        if subject == "order":
            signature = (stage, "order", reason,
                         json.dumps(evidence, sort_keys=True, default=str))
        elif subject:
            signature = (stage, subject, evidence.get("source", ""))
        else:
            signature = (stage, "")
        if signature in seen:
            draft.duplicate_events += 1
            continue
        seen.add(signature)
        if stage == "EXECUTION_FAILED":
            if subject == "":
                draft.local_failure = True
            elif (subject == "broker_rejection"
                  and evidence.get("source") == "order_send"):
                draft.native_rejection = True
                draft.native_rejection_reason = draft.native_rejection_reason or reason
        if stage == "EXECUTOR_ERROR":
            draft.executor_error = True
        if subject == "order":
            draft.order_events.append(event)
        else:
            draft.stages.setdefault(stage, event)
        if stage == "ORDER_SUBMITTED":
            if _price_invalid(evidence.get("requested_price")):
                draft.invalid_prices += 1
        if stage == "BROKER_RESPONSE":
            if _price_invalid(evidence.get("reported_fill_price")):
                draft.invalid_prices += 1
    return draft


# --------------------------------------------------------------------------- #
# Attempt interpretation
# --------------------------------------------------------------------------- #
def _fill_price_from_slippage(requested_price: float, bps, direction: str) -> float:
    """Recover the broker fill price from monitoring._slippage's signed bps.

    monitoring._slippage computes ``(broker - base) / base * sign * 10_000``.
    Inverting it in Decimal keeps the fill price and the slippage sample
    exactly consistent with the Phase 1 monitoring definition.
    """
    sign = 1 if direction == "buy" else -1
    base = Decimal(str(requested_price))
    return float(base * (Decimal(1) + Decimal(bps) / Decimal(10_000) * sign))


def _direct_fill_price(fill_reply: dict, deals: list,
                       observation: dict) -> tuple[float | None, str]:
    """Fill price using the same exact-deal / reported-reply rules as
    monitoring._slippage, labelled with the source it used."""
    issues = set(observation.get("issues", ()))
    linked = {d["ticket"]: d for d in deals}
    reported_ticket = fill_reply.get("deal_ticket")
    reported_volume = observed_positive(fill_reply.get("reported_fill_volume"))
    has_gaps = issues & _GAP_ISSUES
    if linked and not has_gaps and (not reported_ticket or reported_ticket in linked):
        prices = [(observed_positive(d.get("price")),
                   observed_positive(d.get("volume"))) for d in linked.values()]
        if all(price is not None and volume is not None
               for price, volume in prices):
            weighted = [(Decimal(str(price)), Decimal(str(volume)))
                        for price, volume in prices]
            total = sum(v for _, v in weighted)
            if total > 0 and (reported_volume is None
                              or total >= Decimal(str(reported_volume))):
                return (float(sum(p * v for p, v in weighted) / total),
                        "reconciled_deals")
    price = observed_positive(fill_reply.get("reported_fill_price"))
    if price is None or reported_volume is None:
        return None, ""
    return float(price), "reported_reply"


def _opening_deal_msc(deals: list, issues: list[str]) -> tuple[int | None, bool]:
    """Earliest opening-deal broker stamp (raw msc) and whether deals existed."""
    if not deals:
        return None, False
    opening = [d for d in deals if d.get("entry") == 0]
    if not opening:
        issues.append("deals_without_opening_entry")
        return None, True
    stamps = [d["broker_time_msc"] for d in opening
              if type(d.get("broker_time_msc")) is int
              and d["broker_time_msc"] > 0]
    if len(stamps) != len(opening):
        issues.append("deal_timestamp_missing")
        return None, True
    return min(stamps), True


def _interpret_attempt(draft: _AttemptDraft, *, through: datetime,
                       offset_hours: float | None, stored_session: str | None,
                       outcome) -> tuple[ExecutionAttempt, dict]:
    """Interpret one attempt's collapsed journal rows.

    Returns the attempt record and a small flags dict used for the
    data-quality accounting (unverified_offset, invalid_deal_prices).
    """
    flags = {"unverified_offset": False}
    issues: list[str] = []
    generated = draft.stages.get("SIGNAL_GENERATED")
    generated_at = _event_time(generated) if generated is not None else None
    signal_time = None
    if generated is not None:
        signal_time = _parse_iso_time((generated.evidence or {}).get("signal_time_utc"))
    if generated_at is None:
        issues.append("missing_signal_timestamp")
    if signal_time is not None and generated_at is not None:
        delta = (generated_at - signal_time).total_seconds()
        if delta < -_CLOCK_TOLERANCE.seconds or delta > 3600:
            draft.signal_time_mismatch = True
    session_time = signal_time or generated_at
    session = stored_session if stored_session in SESSIONS else None
    if session is None:
        if session_time is not None:
            window = sess.primary_session(
                tu.minute_of_day(tu.utc_to_ny(session_time)))
            session = window.key if window is not None else "outside"
        else:
            session = "unknown"
    order_type = "market"

    prepared = draft.stages.get("SUBMISSION_PREPARED")
    call = draft.stages.get("ORDER_SUBMITTED")
    reply = draft.stages.get("BROKER_RESPONSE")
    if reply is not None and (reply.evidence or {}).get("source") != "order_send":
        reply = None
    ineligible = "INELIGIBLE" in draft.stages
    latest_order = draft.order_events[-1] if draft.order_events else None
    observation = dict((latest_order.evidence or {}) if latest_order is not None else {})
    observation.setdefault("issues", [])

    state, issue, deals = "", "", []
    if latest_order is not None and prepared is not None and "reported_state" in observation:
        state, issue, deals = _order_evidence(latest_order, prepared)
    if issue:
        issues.append(issue)
    # Reconciliation's own issue list travels with the attempt (e.g.
    # fill_history_incomplete, app_failure_with_broker_fill) so a reader can
    # see why a price or volume was not used.
    for observation_issue in observation.get("issues") or ():
        if isinstance(observation_issue, str) and observation_issue:
            issues.append(observation_issue)
    # Invalid deal prices/volumes are disclosed, never clipped.
    for deal in deals:
        for name in ("price", "volume"):
            value = deal.get(name)
            if value is not None and observed_positive(value) is None:
                draft.invalid_prices += 1

    call_present = call is not None
    submitted = not (not call_present and not deals
                     and state in {"", "UNVERIFIED"})
    status_detail = ""
    if not submitted:
        if ineligible:
            status_detail = "ineligible"
        elif draft.executor_error:
            status_detail = "executor_error"
        elif draft.local_failure:
            status_detail = "local_failure"
        elif prepared is not None:
            status_detail = "prepared_unverified"
        else:
            status_detail = "not_dispatched"

    returned = (reply.evidence or {}) if (call_present and reply is not None) else {}
    retcode = returned.get("retcode")
    if type(retcode) is not int:
        retcode = None
    if retcode is None and latest_order is not None:
        obs_code = observation.get("retcode")
        retcode = obs_code if type(obs_code) is int else None

    native_fill = (returned.get("retcode") in FILL_RETCODES
                   and bool(returned.get("deal_ticket")))
    filled = native_fill or bool(deals) or state in {"PARTIAL", "FILLED"}
    rejected = ((bool(returned) and draft.native_rejection)
                or state == "REJECTED")
    conflicting = issue not in {"", "order_identity_or_history_unverified"}
    status = "not_submitted"
    rejection_reason = ""
    if submitted:
        if conflicting or (rejected and (filled or state not in {"", "UNVERIFIED", "REJECTED"})):
            status = "unconfirmed"
            if conflicting:
                issues.append("conflicting_evidence")
            else:
                issues.append("rejection_conflicts_with_fill_evidence")
        elif filled:
            status = "filled"
        elif rejected:
            status = "rejected"
            if draft.native_rejection:
                rejection_reason = (draft.native_rejection_reason
                                    or (f"broker_rejected:{retcode}" if retcode is not None
                                        else "broker_rejected"))
            elif retcode is not None:
                rejection_reason = f"broker_order_rejected:{retcode}"
            else:
                rejection_reason = "broker_order_rejected"
        elif _known_cancel_without_fill(state, observation):
            status = "no_fill"
        else:
            status = "unconfirmed"
            issues.append("disposition_unconfirmed")

    # Requested facts.
    requested_price = None
    requested_volume = None
    if call is not None:
        requested_price = observed_positive((call.evidence or {}).get("requested_price"))
        if requested_price is None:
            issues.append("missing_requested_price")
    if prepared is not None:
        requested_volume = observed_positive((prepared.evidence or {}).get("requested_volume"))
        if requested_volume is None:
            issues.append("missing_requested_volume")
    elif observation.get("broker_order"):
        order_row = observation.get("broker_order") or {}
        requested_volume = observed_positive(order_row.get("volume_initial"))

    # Fill price / slippage. _slippage is the single source for both: the
    # fill price is recovered from its signed bps whenever a requested price
    # anchors the comparison; otherwise the deal/reply price is reported on
    # its own (with no slippage sample).
    fill_reply = returned if native_fill else {}
    fill_price, fill_price_source = (None, "")
    slippage_bps = None
    slippage_source = ""
    if status == "filled":
        fill_price, fill_price_source = _direct_fill_price(
            fill_reply, deals, observation)
        if call is not None and requested_price is not None:
            sample, reconciled = _slippage(call, fill_reply, deals, observation,
                                           draft.direction)
            if sample is not None:
                slippage_bps = float(sample)
                slippage_source = "reconciled" if reconciled else "reported"
                if fill_price is None:
                    try:
                        fill_price = _fill_price_from_slippage(
                            requested_price, sample, draft.direction)
                        fill_price_source = "derived_from_slippage"
                    except (ArithmeticError, ValueError):
                        fill_price = None
        if fill_price is None:
            issues.append("missing_fill_price")
        if slippage_bps is None:
            issues.append("slippage_unavailable")

    # Fill timestamp: verified broker clock only. The converted instant must
    # not contradict the application's own submission/preparation clock by
    # more than the small synchronisation tolerance Task 1 already applies; a
    # fill "before its order" is refused rather than reported as a latency.
    submitted_at = _event_time(call) if call is not None else None
    acknowledged_at = _event_time(reply) if reply is not None else None
    fill_lower_bound = submitted_at
    if fill_lower_bound is None and prepared is not None:
        fill_lower_bound = _event_time(prepared)
    fill_msc, _ = _opening_deal_msc(deals, issues)
    fill_time = None
    fill_time_source = ""
    if outcome is not None and outcome.entry_fill_time_utc is not None:
        if fill_msc is None or outcome.entry_fill_msc == fill_msc:
            fill_time = outcome.entry_fill_time_utc
            fill_time_source = "outcome"
    if fill_time is None and fill_msc is not None:
        if offset_hours is not None:
            converted = broker_msc_to_utc(fill_msc, offset_hours)
            if converted is not None:
                fill_time = converted
                fill_time_source = "deal_verified_offset"
        else:
            flags["unverified_offset"] = True
            issues.append("unverified_broker_offset")
    if (fill_time is not None and fill_lower_bound is not None
            and fill_time < fill_lower_bound - _CLOCK_TOLERANCE):
        issues.append("fill_before_submission")
        fill_time = None
        fill_time_source = ""
    if status == "filled" and fill_time is None and "unverified_broker_offset" not in issues:
        issues.append("missing_fill_timestamp")

    # Volumes.
    executed_volume: float | None = None
    if status == "filled":
        observed_volume = None
        raw_observed = observation.get("observed_filled_volume")
        if raw_observed is not None:
            observed_volume = observed_positive(raw_observed)
            if observed_volume is None:
                draft.invalid_prices += 1
        if observed_volume is None and deals:
            volumes = [observed_positive(d.get("volume")) for d in deals]
            if all(v is not None for v in volumes):
                observed_volume = float(sum(Decimal(str(v)) for v in volumes))
        if observed_volume is None:
            observed_volume = observed_positive(returned.get("reported_fill_volume"))
        executed_volume = observed_volume
        if executed_volume is None:
            issues.append("missing_executed_volume")
    elif status in {"rejected", "no_fill"}:
        executed_volume = 0.0
    elif status == "unconfirmed":
        raw_volume = observation.get("observed_filled_volume")
        if raw_volume is not None and observed_positive(raw_volume) is None:
            draft.invalid_prices += 1
        observed_volume = observed_positive(raw_volume)
        if observed_volume is None and deals:
            volumes = [observed_positive(d.get("volume")) for d in deals]
            if volumes and all(v is not None for v in volumes):
                observed_volume = float(sum(Decimal(str(v)) for v in volumes))
        executed_volume = observed_volume
    fill_ratio = None
    if (executed_volume is not None and requested_volume is not None
            and requested_volume > 0):
        fill_ratio = executed_volume / requested_volume

    partial_flag_value = observation.get("partially_executed")
    partial = bool(
        status == "filled" and (
            partial_flag_value is True
            or state == "PARTIAL"
            or returned.get("retcode") == 10010
            or (fill_ratio is not None and 0 < fill_ratio < 1.0 - 1e-9)
        ))

    # Timestamps and latencies.
    if submitted and submitted_at is None:
        # Reconciliation-only dispatch evidence: no recorded submission clock.
        issues.append("missing_submission_timestamp")
    if submitted and acknowledged_at is None:
        # No native reply timestamp (an unacknowledged or reconciliation-only
        # dispatch). Never filled in from a poll time.
        issues.append("missing_reply_timestamp")

    signal_to_submission = None
    if submitted and generated_at is not None and submitted_at is not None:
        delta = (submitted_at - generated_at).total_seconds() * 1000.0
        if delta >= 0:
            signal_to_submission = delta
        else:
            issues.append("signal_to_submission_wall_clock_negative")

    monotonic_submission = None
    if call is not None:
        value = (call.evidence or {}).get("submission_latency_ns")
        if type(value) is int and value >= 0:
            monotonic_submission = value / 1_000_000.0

    submission_to_response = None
    if reply is not None:
        value = (reply.evidence or {}).get("response_latency_ns")
        if type(value) is int and value >= 0:
            submission_to_response = value / 1_000_000.0
        elif acknowledged_at is not None and submitted_at is not None:
            delta = (acknowledged_at - submitted_at).total_seconds() * 1000.0
            if delta >= 0:
                submission_to_response = delta
            else:
                issues.append("response_before_submission_wall_clock")

    submission_to_fill = None
    if fill_time is not None and submitted_at is None and prepared is not None:
        issues.append("submission_to_fill_anchored_on_preparation")
    lower_bound = fill_lower_bound
    if fill_time is not None and lower_bound is not None:
        if fill_time >= lower_bound:
            submission_to_fill = (fill_time - lower_bound).total_seconds() * 1000.0
        else:
            issues.append("fill_within_clock_tolerance_of_submission")

    attempt = ExecutionAttempt(
        attempt_id=draft.attempt_id,
        model=draft.model,
        asset=draft.asset,
        direction=draft.direction,
        session=session,
        order_type=order_type,
        status=status,
        status_detail=status_detail,
        native_call=call_present,
        signal_generated_at_utc=generated_at,
        signal_time_utc=signal_time,
        order_submitted_at_utc=submitted_at,
        broker_acknowledged_at_utc=acknowledged_at,
        fill_time_utc=fill_time,
        fill_time_source=fill_time_source,
        requested_price=requested_price,
        fill_price=fill_price,
        fill_price_source=fill_price_source,
        slippage_bps=slippage_bps,
        slippage_source=slippage_source,
        requested_volume=requested_volume,
        executed_volume=executed_volume,
        fill_ratio=fill_ratio,
        partial=partial,
        retcode=retcode,
        rejection_reason=rejection_reason,
        signal_to_submission_ms=signal_to_submission,
        submission_monotonic_ms=monotonic_submission,
        submission_to_response_ms=submission_to_response,
        submission_to_fill_ms=submission_to_fill,
        spread_at_execution=None,
        issues=tuple(sorted(set(issues))),
    )
    return attempt, flags


# --------------------------------------------------------------------------- #
# Metrics, classification and comparisons
# --------------------------------------------------------------------------- #
def _retcode_status(code: int | None) -> str:
    if code is None:
        return "no_retcode"
    if code == 10010:
        return "partial_fill"
    if code in FILL_RETCODES:
        return "filled"
    if code in ACCEPTED_RETCODES:
        return "accepted_not_filled"
    if code in _NO_FILL_RETCODES:
        return "broker_rejected"
    return "other"


def _build_metrics(cohort: list[ExecutionAttempt]) -> ExecutionMetrics:
    submitted = [a for a in cohort if a.status != "not_submitted"]
    filled = [a for a in submitted if a.status == "filled"]
    partial = [a for a in filled if a.partial]
    rejected = [a for a in submitted if a.status == "rejected"]
    no_fill = [a for a in submitted if a.status == "no_fill"]
    unconfirmed = [a for a in submitted if a.status == "unconfirmed"]
    submitted_native = sum(1 for a in submitted if a.native_call)
    ineligible = sum(1 for a in cohort if a.status_detail == "ineligible")
    prepared_unverified = sum(1 for a in cohort
                              if a.status_detail == "prepared_unverified")
    local_failure = sum(1 for a in cohort
                        if a.status_detail in {"local_failure", "executor_error"})
    reasons = Counter(a.rejection_reason for a in rejected)
    statuses = Counter((a.retcode, _retcode_status(a.retcode)) for a in submitted)
    return ExecutionMetrics(
        signal_attempts=len(cohort),
        ineligible_attempts=ineligible,
        prepared_unverified_attempts=prepared_unverified,
        local_failure_attempts=local_failure,
        submitted_attempts=len(submitted),
        native_submissions=submitted_native,
        broker_evidence_only=len(submitted) - submitted_native,
        filled_attempts=len(filled),
        partial_fill_attempts=len(partial),
        rejected_attempts=len(rejected),
        no_fill_attempts=len(no_fill),
        unconfirmed_attempts=len(unconfirmed),
        execution_success_rate=_ratio(len(filled), len(submitted)),
        rejection_frequency=_ratio(len(rejected), len(submitted)),
        execution_failure_frequency=_ratio(len(rejected) + len(no_fill),
                                           len(submitted)),
        partial_fill_rate=_ratio(len(partial), len(filled)),
        unconfirmed_frequency=_ratio(len(unconfirmed), len(submitted)),
        signal_to_submission_latency_ms=_latency(
            [a.signal_to_submission_ms for a in submitted
             if a.signal_to_submission_ms is not None]),
        submission_monotonic_latency_ms=_latency(
            [a.submission_monotonic_ms for a in submitted
             if a.submission_monotonic_ms is not None]),
        submission_to_response_latency_ms=_latency(
            [a.submission_to_response_ms for a in submitted
             if a.submission_to_response_ms is not None]),
        submission_to_fill_latency_ms=_latency(
            [a.submission_to_fill_ms for a in submitted
             if a.submission_to_fill_ms is not None]),
        slippage=_slippage_stats(submitted),
        rejection_reasons=tuple(
            RejectionReasonRow(reason=reason or "unknown", count=count)
            for reason, count in sorted(reasons.items(),
                                        key=lambda item: (-item[1], item[0]))),
        volume=_volume_stats(submitted, filled),
        broker_statuses=tuple(
            RetcodeRow(retcode=code, count=count, status=status)
            for (code, status), count in sorted(
                statuses.items(),
                key=lambda item: (-item[1], item[0][0] is None,
                                  item[0][0] if item[0][0] is not None else 0))),
    )


def _classify(metrics: ExecutionMetrics) -> ExecutionQuality:
    """Deterministic engineering-default classification (see module docstring)."""
    inputs = {
        "submitted_attempts": metrics.submitted_attempts,
        "rejection_frequency": metrics.rejection_frequency,
        "unconfirmed_frequency": metrics.unconfirmed_frequency,
        "mean_abs_slippage_bps": metrics.slippage.mean_abs_bps,
        "slippage_samples": metrics.slippage.samples,
        "p95_fill_latency_ms": metrics.submission_to_fill_latency_ms.p95_ms,
        "fill_latency_samples": metrics.submission_to_fill_latency_ms.samples,
    }
    if metrics.submitted_attempts < MIN_EXECUTION_SAMPLES:
        return ExecutionQuality(
            QUALITY_INSUFFICIENT,
            (f"submitted attempts {metrics.submitted_attempts} < minimum "
             f"{MIN_EXECUTION_SAMPLES}",),
            inputs)
    poor: list[str] = []
    degraded: list[str] = []
    notes: list[str] = []

    def check(name: str, value: float | None, good_max: float, degraded_max: float):
        if value is None:
            notes.append(f"no {name} samples")
            return
        if value > degraded_max:
            poor.append(f"{name} {value:.4g} > degraded max {degraded_max:.4g}")
        elif value > good_max:
            degraded.append(f"{name} {value:.4g} > good max {good_max:.4g}")

    check("rejection_frequency", metrics.rejection_frequency,
          GOOD_MAX_REJECTION, DEGRADED_MAX_REJECTION)
    check("unconfirmed_frequency", metrics.unconfirmed_frequency,
          GOOD_MAX_UNCONFIRMED, DEGRADED_MAX_UNCONFIRMED)
    check("mean_abs_slippage_bps", metrics.slippage.mean_abs_bps,
          GOOD_MAX_ABS_SLIPPAGE_BPS, DEGRADED_MAX_ABS_SLIPPAGE_BPS)
    check("p95_fill_latency_ms", metrics.submission_to_fill_latency_ms.p95_ms,
          GOOD_MAX_P95_FILL_LATENCY_MS, DEGRADED_MAX_P95_FILL_LATENCY_MS)
    if poor:
        return ExecutionQuality(QUALITY_POOR, tuple(poor + degraded), inputs)
    if degraded:
        return ExecutionQuality(QUALITY_DEGRADED, tuple(degraded), inputs)
    good_reason = ("no threshold breached"
                   + (f" ({'; '.join(notes)})" if notes else ""))
    return ExecutionQuality(QUALITY_GOOD, (good_reason,), inputs)


def _slice(dimension: str, model: str, key: str, label: str,
           attempts: list[ExecutionAttempt]) -> SliceMetrics:
    metrics = _build_metrics(attempts)
    return SliceMetrics(
        dimension=dimension, model=model, key=key, label=label,
        sample=metrics.submitted_attempts, metrics=metrics,
        quality=_classify(metrics))


def _labels() -> dict[str, str]:
    labels = {w.key: w.label for w in sess.CORE_SESSIONS}
    labels.update({"outside": "Outside sessions", "unknown": "Unknown session"})
    return labels


def _breakdowns(submitted_by_model: dict[str, list[ExecutionAttempt]],
                models: tuple[str, ...]):
    labels = _labels()

    def rows(dimension: str, key_of, label_of) -> tuple[SliceMetrics, ...]:
        out: list[SliceMetrics] = []
        for model in models:
            groups: dict[str, list[ExecutionAttempt]] = {}
            for attempt in submitted_by_model.get(model, []):
                groups.setdefault(key_of(attempt), []).append(attempt)
            for key in sorted(groups):
                out.append(_slice(dimension, model, key, label_of(key),
                                  groups[key]))
        return tuple(out)

    by_instrument = rows("instrument", lambda a: a.asset or "unknown",
                         lambda k: k)
    by_session = rows("session", lambda a: a.session,
                      lambda k: labels.get(k, k))
    by_order_type = rows("order_type", lambda a: a.order_type,
                         lambda k: "Market order" if k == "market" else k)
    by_direction = rows("direction", lambda a: a.direction or "unknown",
                        lambda k: k.capitalize() if k in DIRECTIONS else k)
    return by_instrument, by_session, by_order_type, by_direction


def _comparison(models_report: tuple[ModelExecution, ...]) -> tuple[ModelComparisonRow, ...]:
    rows = []
    for model_row in models_report:
        m = model_row.metrics
        rows.append(ModelComparisonRow(
            model=model_row.model,
            sample=m.submitted_attempts,
            filled_attempts=m.filled_attempts,
            execution_success_rate=m.execution_success_rate,
            rejection_frequency=m.rejection_frequency,
            execution_failure_frequency=m.execution_failure_frequency,
            unconfirmed_frequency=m.unconfirmed_frequency,
            mean_slippage_bps=m.slippage.mean_bps,
            mean_abs_slippage_bps=m.slippage.mean_abs_bps,
            p95_fill_latency_ms=m.submission_to_fill_latency_ms.p95_ms,
            classification=model_row.quality.classification,
        ))
    return tuple(rows)


def _daily_series(attempts: list[ExecutionAttempt]) -> tuple[dict, ...]:
    """Per-NY-day execution counts (deterministic, ascending date order)."""
    groups: dict[str, list[ExecutionAttempt]] = {}
    for attempt in attempts:
        when = attempt.signal_generated_at_utc
        if when is None:
            continue
        day = tu.utc_to_ny(when).date().isoformat()
        groups.setdefault(day, []).append(attempt)
    rows = []
    for day in sorted(groups):
        items = groups[day]
        submitted = [a for a in items if a.status != "not_submitted"]
        rows.append({
            "date_ny": day,
            "signal_attempts": len(items),
            "submitted_attempts": len(submitted),
            "filled_attempts": sum(1 for a in submitted if a.status == "filled"),
            "rejected_attempts": sum(1 for a in submitted if a.status == "rejected"),
            "unconfirmed_attempts": sum(1 for a in submitted if a.status == "unconfirmed"),
        })
    return tuple(rows)


def _other_environments(repo) -> tuple[SeparatedEnvironment, ...]:
    paper = repo.execution_attempts_by_reason(intel.PAPER_REASONS)
    backtests = repo.all_backtest_trade_rows()
    return (
        SeparatedEnvironment(
            environment=intel.ENV_PAPER,
            label="Paper trading — simulated fills",
            record_count=len(paper),
            note=("Paper-forward trades have no broker order, acknowledgement or "
                  "fill clock; they are simulated execution and are excluded "
                  "from every execution metric."),
        ),
        SeparatedEnvironment(
            environment=intel.ENV_BACKTEST,
            label="Backtest — historical strategy simulation",
            record_count=len(backtests),
            note=("Backtest fills are simulated by the replay engine and carry "
                  "no broker evidence; they are excluded from every execution "
                  "metric."),
        ),
    )


def _validate(value: str, allowed, kind: str) -> None:
    if value not in allowed:
        raise ValueError(f"invalid {kind}: {value!r}")


def build_execution_intelligence_report(
    repo,
    *,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    through: datetime | None = None,
    models=None,
    assets=None,
    sessions=None,
    directions=None,
    order_types=None,
    include_attempts: bool = False,
    attempt_limit: int | None = 200,
) -> ExecutionIntelligenceReport:
    """Build the read-only execution intelligence report.

    ``date_from``/``date_to`` form a half-open naive-UTC range over each
    attempt's ``SIGNAL_GENERATED`` observation time (the same cohort boundary
    the NY-day execution monitoring uses); ``through`` is the read cutoff
    (defaults to now). The filter arguments restrict the view; invalid values
    raise ``ValueError``. Nothing is written and MT5 is never touched.
    """
    if date_from is not None and date_to is not None and date_to <= date_from:
        raise ValueError("date_to must be after date_from (half-open range)")
    now = tu.now_utc()
    cutoff = through if through is not None else now

    if models is None:
        mods = tuple(MODELS)
    else:
        mods = tuple(models)
        for model in mods:
            _validate(model, MODELS, "model")
        mods = tuple(m for m in MODELS if m in set(mods))
    asset_filter = {str(a) for a in assets} if assets is not None else None
    session_filter = None
    if sessions is not None:
        session_filter = tuple(sessions)
        for key in session_filter:
            _validate(key, SESSIONS, "session")
    direction_filter = None
    if directions is not None:
        direction_filter = tuple(directions)
        for value in direction_filter:
            _validate(value, DIRECTIONS, "direction")
    order_type_filter = None
    if order_types is not None:
        order_type_filter = tuple(order_types)
        for value in order_type_filter:
            _validate(value, ORDER_TYPES, "order_type")
    offset_hours, offset_source = verified_broker_offset()

    # --- read-only evidence loads -------------------------------------- #
    # ``execution_events()`` reads the journal only; nothing here mutates it.
    events = list(repo.execution_events())
    observations = list(repo.all_broker_observations())
    submission_obs: dict[tuple[str, str], dict] = {}
    order_obs_rows = 0
    observation_by_reference: dict[str, dict] = {}
    for row in observations:
        if row.kind == "submission":
            details = row.details or {}
            submission_obs[(row.account_key, row.record_key)] = details
            # A reference belongs to one account in normal operation; keep the
            # first deterministic match so an exotic duplicate cannot merge.
            observation_by_reference.setdefault(row.record_key, details)
        elif row.kind == "order":
            order_obs_rows += 1

    # Group journal rows by attempt, bounded by the read cutoff.
    grouped: dict[str, list] = {}
    scanned_events = 0
    for event in events:
        when = _event_time(event)
        if when is not None and when > cutoff:
            continue
        scanned_events += 1
        grouped.setdefault(event.attempt_id, []).append(event)

    # Stored attribution: signal rows for the attempts' signal ids.
    signal_ids = set()
    for rows in grouped.values():
        for event in rows:
            sid = getattr(event, "signal_id", None)
            if sid is not None:
                signal_ids.add(sid)
    signals = repo.signals_by_ids(sorted(signal_ids)) if signal_ids else {}

    # Task 1 broker outcome rows, joined only through an exact observation
    # trade link (never by fingerprint or symbol).
    broker_outcomes = {
        row.trade_id: row
        for row in repo.trade_outcomes(environment=intel.ENV_BROKER)
        if row.trade_id is not None
    }

    counter = Counter()
    attempts_in_scope: list[ExecutionAttempt] = []
    all_drafts: list[_AttemptDraft] = []
    attempts_without_signal = 0
    out_of_range = 0
    filtered_out = 0
    trace_refs: set[str] = set()

    for attempt_id in sorted(grouped, key=lambda key: (grouped[key][0].id, key)):
        draft = _draft_from_events(attempt_id, grouped[attempt_id])
        all_drafts.append(draft)
        counter["duplicate_events_collapsed"] += draft.duplicate_events
        if draft.out_of_order:
            counter["out_of_order_attempts"] += 1
        for event in grouped[attempt_id]:
            ref = getattr(event, "broker_reference", None)
            if ref:
                trace_refs.add(ref)
        generated = draft.stages.get("SIGNAL_GENERATED")
        if generated is None:
            attempts_without_signal += 1
            continue
        generated_at = _event_time(generated)
        if generated_at is None:
            # A SIGNAL_GENERATED row without a timestamp cannot be placed in
            # any date cohort; it is disclosed, never guessed.
            counter["missing_signal_timestamp"] += 1
            continue
        if generated_at > cutoff:
            out_of_range += 1
            continue
        if date_from is not None and generated_at < date_from:
            out_of_range += 1
            continue
        if date_to is not None and generated_at >= date_to:
            out_of_range += 1
            continue
        if draft.model not in mods:
            filtered_out += 1
            continue
        if _parse_iso_time((generated.evidence or {}).get("signal_time_utc")) is None:
            counter["missing_signal_time_evidence"] += 1
        signal = signals.get(draft.signal_id) if draft.signal_id is not None else None
        stored_session = getattr(signal, "session_primary", "") if signal is not None else ""
        reference = None
        for event in grouped[attempt_id]:
            ref = getattr(event, "broker_reference", None)
            if ref:
                reference = ref
                break
        sub_details = observation_by_reference.get(reference) if reference else None
        trade_id = sub_details.get("trade_id") if isinstance(sub_details, dict) else None
        outcome = broker_outcomes.get(trade_id) if type(trade_id) is int else None
        attempt, flags = _interpret_attempt(
            draft, through=cutoff, offset_hours=offset_hours,
            stored_session=stored_session, outcome=outcome)
        if flags["unverified_offset"]:
            counter["unverified_offset_fills"] += 1
        if draft.signal_time_mismatch:
            counter["signal_time_mismatch"] += 1
        # Explicit dimension filters restrict the view only.
        if asset_filter is not None and attempt.asset not in asset_filter:
            filtered_out += 1
            continue
        if session_filter is not None and attempt.session not in session_filter:
            filtered_out += 1
            continue
        if direction_filter is not None and attempt.direction not in direction_filter:
            filtered_out += 1
            continue
        if order_type_filter is not None and attempt.order_type not in order_type_filter:
            filtered_out += 1
            continue
        attempts_in_scope.append(attempt)

    # Every draft's invalid items are tallied once here, after interpretation:
    # journal-level invalid prices were recorded during row grouping and
    # deal/volume-level invalid items during _interpret_attempt().
    counter["invalid_prices"] = sum(d.invalid_prices for d in all_drafts)
    counter["missing_submission_timestamp"] = sum(
        1 for a in attempts_in_scope
        if "missing_submission_timestamp" in a.issues)
    counter["missing_reply_timestamp"] = sum(
        1 for a in attempts_in_scope if "missing_reply_timestamp" in a.issues)
    counter["missing_fill_timestamp"] = sum(
        1 for a in attempts_in_scope
        if a.status == "filled" and a.fill_time_utc is None)

    # Unmatched broker evidence: submission observations with no trace anchor,
    # and deals in a matched observation whose order ticket is not the
    # observation's own order (stray broker rows, never attached to a signal).
    unmatched_observations = sum(
        1 for (_account, reference) in submission_obs if reference not in trace_refs)
    unmatched_deals = 0
    for (_account, reference), details in submission_obs.items():
        if reference not in trace_refs:
            continue
        order_ticket = details.get("order_ticket")
        for deal in details.get("deals") or []:
            if order_ticket is None or str(deal.get("order")) != str(order_ticket):
                unmatched_deals += 1

    # --- per-model reports ---------------------------------------------- #
    model_rows: list[ModelExecution] = []
    submitted_by_model: dict[str, list[ExecutionAttempt]] = {m: [] for m in mods}
    cohort_by_model: dict[str, list[ExecutionAttempt]] = {m: [] for m in mods}
    for model in mods:
        cohort = [a for a in attempts_in_scope if a.model == model]
        submitted = [a for a in cohort if a.status != "not_submitted"]
        submitted_by_model[model] = submitted
        cohort_by_model[model] = cohort
        metrics = _build_metrics(cohort)
        shown: tuple[ExecutionAttempt, ...] = ()
        if include_attempts:
            ordered = sorted(
                cohort,
                key=lambda a: (a.signal_generated_at_utc or datetime.min,
                               a.attempt_id),
                reverse=True)
            if attempt_limit is not None:
                ordered = ordered[:max(0, int(attempt_limit))]
            shown = tuple(ordered)
        model_rows.append(ModelExecution(
            model=model,
            environment=EXECUTION_ENVIRONMENT,
            metrics=metrics,
            quality=_classify(metrics),
            attempts=shown,
        ))

    by_instrument, by_session, by_order_type, by_direction = _breakdowns(
        submitted_by_model, mods)
    daily = {model: _daily_series(cohort_by_model.get(model, []))
             for model in mods}

    data_quality = DataQuality(
        journal_events_scanned=scanned_events,
        attempts_total=sum(1 for d in all_drafts if "SIGNAL_GENERATED" in d.stages),
        attempts_included=len(attempts_in_scope),
        attempts_out_of_range=out_of_range,
        attempts_excluded_by_filter=filtered_out,
        attempts_without_signal_event=attempts_without_signal,
        duplicate_events_collapsed=counter["duplicate_events_collapsed"],
        missing_signal_time_evidence=counter["missing_signal_time_evidence"],
        signal_time_mismatch=counter["signal_time_mismatch"],
        out_of_order_attempts=counter["out_of_order_attempts"],
        missing_signal_timestamp=counter["missing_signal_timestamp"],
        missing_submission_timestamp=counter["missing_submission_timestamp"],
        missing_reply_timestamp=counter["missing_reply_timestamp"],
        missing_fill_timestamp=counter["missing_fill_timestamp"],
        invalid_prices=counter["invalid_prices"],
        unverified_offset_fills=counter["unverified_offset_fills"],
        unmatched_observations=unmatched_observations,
        unmatched_deals=unmatched_deals,
        detached_order_observations=order_obs_rows,
    )

    model_tuple = tuple(model_rows)
    return ExecutionIntelligenceReport(
        generated_at_utc=now,
        execution_environment=EXECUTION_ENVIRONMENT,
        environments=(EXECUTION_ENVIRONMENT,),
        models=mods,
        date_from=date_from,
        date_to=date_to,
        broker_offset_hours=offset_hours,
        broker_offset_source=offset_source,
        models_report=model_tuple,
        by_instrument=by_instrument,
        by_session=by_session,
        by_order_type=by_order_type,
        by_direction=by_direction,
        daily=daily,
        comparison=_comparison(model_tuple),
        other_environments=_other_environments(repo),
        data_quality=data_quality,
        unavailable_metrics=tuple(dict(item) for item in UNAVAILABLE_METRICS),
        methodology=dict(METHODOLOGY),
    )


# --------------------------------------------------------------------------- #
# JSON serialization (naive UTC datetimes become ISO-8601 with a trailing Z)
# --------------------------------------------------------------------------- #
def _jsonify(value):
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonify(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, datetime):
        return value.isoformat() + "Z"
    if isinstance(value, dict):
        return {str(k): _jsonify(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonify(v) for v in value]
    return value


def report_to_dict(report: ExecutionIntelligenceReport) -> dict:
    """The report as a JSON-safe dict (naive UTC datetimes gain a trailing Z)."""
    return _jsonify(report)
