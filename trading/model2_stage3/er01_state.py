"""Pure causal ER01 activation evaluation for the approved restricted profile.

Consumes public Stage 2 candidate snapshots plus fingerprinted Batch 3 annotations.
It selects no fill and emits no order/signal.  Policy eligibility is distinct from
route executability, which remains held elsewhere.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from trading import model2_sessions, time_utils
from trading.model2_stage3.contracts import number, utc
from trading.model2_stage3.er01 import ER01Candidate
from trading.model2_stage3.er01_policy import (
    APPROVED_ER01_POLICY, ER01AnnotatedInputs, ER01RestrictedPolicy,
)

_HARD_STAGE2_BLOCKERS = {
    "competing_narrative_Q20",
    "competing_purge_levels_Q20",
    "opposing_gap_selection_Q12",
    "unresolved_session_trading_day_Q06",
    "original_destination_unavailable_R03",
}


@dataclass(frozen=True)
class ER01ActivationAssessment:
    policy_id: str
    policy_fingerprint: str
    inputs_fingerprint: str
    observation_id: str | None
    at_utc: datetime
    eligible: bool
    session_window: str
    entry_window_start_utc: datetime | None
    entry_window_end_utc: datetime | None
    original_p: Decimal | None
    frozen_structural_low: Decimal | None
    target_ids: tuple[str, ...]
    target_price: Decimal | None
    daily_zone_id: str | None
    daily_zone_lower: Decimal | None
    daily_zone_upper: Decimal | None
    facts: tuple[tuple[str, bool], ...]
    blockers: tuple[str, ...]

    def __post_init__(self):
        utc(self.at_utc)
        for value in (self.entry_window_start_utc, self.entry_window_end_utc):
            if value is not None:
                utc(value)
        object.__setattr__(self, "target_ids", tuple(self.target_ids))
        object.__setattr__(self, "facts", tuple(self.facts))
        object.__setattr__(self, "blockers", tuple(self.blockers))

    @property
    def executable(self) -> bool:
        return False

    def as_dict(self) -> dict:
        return {
            "mode": "ER01_POLICY_ACTIVATION_ONLY",
            "policy_id": self.policy_id,
            "policy_fingerprint": self.policy_fingerprint,
            "inputs_fingerprint": self.inputs_fingerprint,
            "observation_id": self.observation_id,
            "at_utc": self.at_utc.isoformat(),
            "eligible": self.eligible,
            "session_window": self.session_window,
            "entry_window_start_utc": (None if self.entry_window_start_utc is None
                                       else self.entry_window_start_utc.isoformat()),
            "entry_window_end_utc": (None if self.entry_window_end_utc is None
                                     else self.entry_window_end_utc.isoformat()),
            "original_p": None if self.original_p is None else str(self.original_p),
            "frozen_structural_low": (None if self.frozen_structural_low is None
                                      else str(self.frozen_structural_low)),
            "target_ids": list(self.target_ids),
            "target_price": None if self.target_price is None else str(self.target_price),
            "daily_zone_id": self.daily_zone_id,
            "daily_zone_lower": (None if self.daily_zone_lower is None
                                 else str(self.daily_zone_lower)),
            "daily_zone_upper": (None if self.daily_zone_upper is None
                                 else str(self.daily_zone_upper)),
            "facts": dict(self.facts),
            "blockers": list(self.blockers),
            "executable": False,
        }


class ER01CausalEvaluator:
    def __init__(self, policy: ER01RestrictedPolicy = APPROVED_ER01_POLICY):
        if not isinstance(policy, ER01RestrictedPolicy):
            raise ValueError("Expected typed ER01 restricted policy")
        if policy.fingerprint != APPROVED_ER01_POLICY.fingerprint:
            raise ValueError("ER01 evaluator policy differs from approved fingerprint")
        self.policy = policy

    @staticmethod
    def _session(at_utc: datetime):
        if time_utils.NY_TZ is None:
            return None, None, None, "timezone_data_unavailable"
        ny = time_utils.utc_to_ny(at_utc)
        window = model2_sessions.session_at(ny)
        if window is None:
            return None, None, None, "outside_session_window"
        start_ny, end_ny = model2_sessions.session_bounds_ny(ny.date(), window)
        return (window, time_utils.ny_to_utc(start_ny),
                time_utils.ny_to_utc(end_ny), None)

    def evaluate(self, candidate: ER01Candidate | None,
                 inputs: ER01AnnotatedInputs, *, at_utc: datetime) -> ER01ActivationAssessment:
        utc(at_utc)
        if not isinstance(inputs, ER01AnnotatedInputs):
            raise ValueError("Expected typed ER01 annotated inputs")
        if inputs.policy_fingerprint != self.policy.fingerprint:
            raise ValueError("Inputs and evaluator use different policy fingerprints")

        window, window_start, window_end, session_error = self._session(at_utc)
        blockers: list[str] = []
        if session_error:
            blockers.append(session_error)
        if inputs.snapshot_at_utc > at_utc:
            blockers.append("future_annotated_input_snapshot")

        if candidate is None:
            blockers.append("no_stage2_candidate")
            return ER01ActivationAssessment(
                self.policy.policy_id, self.policy.fingerprint, inputs.fingerprint,
                None, at_utc, False, "" if window is None else window.key,
                window_start, window_end, None, None, (), None,
                inputs.daily_zone.identity, inputs.daily_zone.lower, inputs.daily_zone.upper,
                (), tuple(dict.fromkeys(blockers)))

        if candidate.asset != inputs.asset:
            raise ValueError("Candidate and annotations belong to different assets")
        if candidate.observed_at != at_utc:
            blockers.append("candidate_snapshot_not_at_activation_time")
        if candidate.direction != self.policy.direction:
            blockers.append("restricted_profile_long_only")
        if candidate.locked:
            blockers.append("narrative_locked")
        for reason in candidate.stage2_blockers:
            if reason in _HARD_STAGE2_BLOCKERS:
                blockers.append(f"stage2_hold:{reason}")

        p = candidate.purge_open
        facts: list[tuple[str, bool]] = []
        facts.append(("P_CISD_observed", candidate.cisd_at is not None))
        facts.append(("G_clearance_observed", candidate.g_cleared_at is not None))
        facts.append(("D_clearance_observed", candidate.d_cleared_at is not None))
        if candidate.cisd_at is None:
            blockers.append("P_CISD_not_observed")
        if candidate.g_cleared_at is None:
            blockers.append("G_clearance_not_observed")
        if candidate.d_cleared_at is None:
            blockers.append("D_clearance_not_observed")
        confirmation_times = tuple(item for item in (
            candidate.cisd_at, candidate.g_cleared_at, candidate.d_cleared_at) if item is not None)
        latest_confirmation = max(confirmation_times) if len(confirmation_times) == 3 else None
        if latest_confirmation is not None and latest_confirmation > at_utc:
            blockers.append("confirmation_future_at_activation")

        gap = candidate.opposing_gap
        gap_matches = False
        if gap is None:
            blockers.append("missing_opposing_M5_gap")
        else:
            gap_matches = (
                gap.timeframe == "M5" and gap.direction == "bearish"
                and number(gap.lower, positive=True) == inputs.opposing_gap.lower
                and number(gap.upper, positive=True) == inputs.opposing_gap.upper
                and gap.associated_open is not None
                and number(gap.associated_open, positive=True) == inputs.opposing_gap.associated_d
                and gap.formed_at == inputs.opposing_gap.candle_open_times_utc[-1]
                and gap.known_at == inputs.opposing_gap.known_at_utc
                and gap.source == inputs.opposing_gap.source)
            if not gap_matches:
                blockers.append("opposing_gap_annotation_mismatch")
        facts.append(("opposing_gap_matches_stage2", gap_matches))

        range_available = inputs.governing_range.available(candidate.asset, at_utc)
        gap_available = inputs.opposing_gap.available(candidate.asset, at_utc)
        zone_available = inputs.daily_zone.available(candidate.asset, at_utc)
        facts.extend((
            ("governing_range_available", range_available),
            ("opposing_gap_available", gap_available),
            ("daily_zone_available", zone_available),
            ("P_strictly_below_EQ", inputs.governing_range.in_discount(p)),
        ))
        if not range_available:
            blockers.append("governing_range_unavailable_or_stale")
        if not gap_available:
            blockers.append("opposing_gap_future_or_unavailable")
        if not zone_available:
            blockers.append("daily_zone_unavailable_or_stale")
        if not inputs.governing_range.in_discount(p):
            blockers.append("original_P_not_strictly_in_discount")

        destination_prices = dict(candidate.destination_prices)
        eligible_destinations = sorted(
            ((identity, price) for identity, price in destination_prices.items() if price > p),
            key=lambda item: (item[1], item[0]))
        target_ids: tuple[str, ...] = ()
        target_price: Decimal | None = None
        if not eligible_destinations:
            blockers.append("missing_attached_prior_day_destination")
        else:
            target_price = eligible_destinations[0][1]
            target_ids = tuple(identity for identity, price in eligible_destinations
                               if price == target_price)
        if target_price is not None:
            if not p < inputs.daily_zone.lower < target_price:
                blockers.append("daily_zone_near_boundary_not_between_P_and_target")

        structural_low = candidate.observed_low
        if not structural_low < p:
            blockers.append("causal_structural_low_not_below_P")
        facts.append(("structural_low_below_P", structural_low < p))

        known_news = ()
        if window_start is not None and window_end is not None:
            try:
                known_news = inputs.news_calendar.known_restricted_events(
                    as_of_utc=at_utc, window_start_utc=window_start,
                    window_end_utc=window_end)
            except ValueError as exc:
                blockers.append(f"news_calendar_blocked:{type(exc).__name__}")
        if known_news:
            blockers.append("news_event_inside_initial_entry_window:" + ",".join(
                f"{item.event_type}:{item.identity}" for item in known_news))
        facts.append(("entry_window_has_no_known_restricted_news", not known_news))

        unique_blockers = tuple(dict.fromkeys(blockers))
        return ER01ActivationAssessment(
            self.policy.policy_id, self.policy.fingerprint, inputs.fingerprint,
            candidate.observation_id, at_utc, not unique_blockers,
            "" if window is None else window.key, window_start, window_end,
            p, structural_low, target_ids, target_price,
            inputs.daily_zone.identity, inputs.daily_zone.lower, inputs.daily_zone.upper,
            tuple(facts), unique_blockers)
