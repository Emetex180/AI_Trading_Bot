"""Read-only Stage 2 -> ER01 candidate bridge with active unresolved-rule ports.

The bridge consumes Model2Strategy.observations(), never private mutable setup
state. No new purge/gap detector, P rebasing, SL/TP selector, or signal emitter.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Mapping

from trading import model2_sessions, time_utils
from trading.model2_policy import GapEvidence, RULESET, SPEC_SHA256, execution_blockers
from .contracts import PolicyPorts, Quote, identity, number, utc


def _time(value) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Expected an ISO true-UTC observation timestamp")
    return utc(datetime.fromisoformat(value))


def _level_id(row: Mapping) -> str:
    # Same public SessionLevel identity contract; do not infer from rounded price.
    return "/".join(identity(row[key]) for key in ("source_date", "source_session", "kind"))


@dataclass(frozen=True)
class ER01Candidate:
    observation_id: str
    asset: str
    direction: str
    observed_at: datetime
    purge_open: Decimal
    first_purge_low: Decimal
    observed_low: Decimal
    purge_closed_at: datetime
    origin_id: str
    destination_ids: tuple[str, ...]
    opposing_gap: GapEvidence | None
    cisd_at: datetime | None
    g_cleared_at: datetime | None
    d_cleared_at: datetime | None
    locked: bool
    stage2_blockers: tuple[str, ...]
    destination_prices: tuple[tuple[str, Decimal], ...] = ()

    def __post_init__(self):
        for item in (self.observation_id, self.asset, self.origin_id):
            identity(item)
        if self.direction not in {"buy", "sell"} or type(self.locked) is not bool:
            raise ValueError("Invalid Stage 2 direction/lock state")
        object.__setattr__(self, "purge_open", number(self.purge_open, positive=True))
        object.__setattr__(self, "first_purge_low", number(self.first_purge_low, positive=True))
        object.__setattr__(self, "observed_low", number(self.observed_low, positive=True))
        if self.observed_low > self.first_purge_low:
            raise ValueError("Observed low cannot exceed the first purge low")
        if self.direction == "buy" and self.first_purge_low >= self.purge_open:
            raise ValueError("Invalid causal long purge-low history")
        object.__setattr__(self, "destination_ids", tuple(self.destination_ids))
        object.__setattr__(self, "stage2_blockers", tuple(self.stage2_blockers))
        prices = tuple((identity(key), number(price, positive=True)) for key, price in self.destination_prices)
        if prices and (len(dict(prices)) != len(prices) or set(dict(prices)) != set(self.destination_ids)):
            raise ValueError("Destination prices must retain the attached identities")
        object.__setattr__(self, "destination_prices", prices)
        for item in self.destination_ids + self.stage2_blockers:
            identity(item)
        utc(self.observed_at)
        utc(self.purge_closed_at)
        if self.purge_closed_at > self.observed_at:
            raise ValueError("Purge candle is not closed at the observation time")
        for at in (self.cisd_at, self.g_cleared_at, self.d_cleared_at):
            if at is not None and not self.purge_closed_at <= utc(at) <= self.observed_at:
                raise ValueError("Future or pre-purge confirmation observation")
        if self.opposing_gap is not None:
            if not isinstance(self.opposing_gap, GapEvidence):
                raise ValueError("Expected Stage 2 gap evidence")
            if self.opposing_gap.known_at > self.purge_closed_at:
                raise ValueError("Selected Stage 2 gap was unavailable at framing")
        elif self.g_cleared_at is not None or self.d_cleared_at is not None:
            raise ValueError("Gap/reference clearance without gap evidence")

    @classmethod
    def from_stage2(cls, asset: str, observation: Mapping, *, as_of_utc: datetime):
        """None means no Stage 2 premise, not an empty profitable strategy run."""
        utc(as_of_utc)
        if observation.get("model") != "MODEL_2" or observation.get("ruleset") != RULESET:
            raise ValueError("Unsupported observation model/ruleset")
        if observation.get("spec_sha256") != SPEC_SHA256 or observation.get("executable") is not False:
            raise ValueError("Expected held Stage 2 observation contract")
        if "observation_id" not in observation:
            return None
        row = observation
        raw_gap = row.get("opposing_gap")
        gap = None if raw_gap is None else GapEvidence(
            direction=raw_gap["direction"], lower=raw_gap["lower"], upper=raw_gap["upper"],
            formed_at=_time(raw_gap["formed_at"]), known_at=_time(raw_gap["known_at"]),
            source=raw_gap["source"], timeframe=raw_gap["timeframe"],
            associated_open=raw_gap.get("associated_open"))
        return cls(row["observation_id"], identity(asset), row["direction"], as_of_utc,
                   number(row["purge_open"], positive=True),
                   number(row["purge_low"], positive=True),
                   number(row["observed_low"], positive=True),
                   _time(row["purge_close_utc"]),
                   _level_id(row["level"]), tuple(_level_id(level) for level in row["destinations"]),
                   gap, *(_time(row[key]) if row.get(key) is not None else None for key in
                          ("cisd_confirmed_at_utc", "gap_cleared_at", "associated_open_cleared_at")),
                   row["locked"], tuple(row["entry_blockers"]),
                   tuple((_level_id(level), number(level["price"], positive=True)) for level in row["destinations"]))


@dataclass(frozen=True)
class CandidateAssessment:
    observation_id: str | None
    at_utc: datetime
    original_p: Decimal | None
    associated_d: Decimal | None
    session_window: str
    facts: tuple[tuple[str, bool], ...]
    blockers: tuple[str, ...]
    input_blockers: tuple[str, ...] = ()

    @property
    def executable(self) -> bool:
        return False

    @property
    def signals(self) -> tuple:
        return ()

    def as_dict(self) -> dict:
        return dict(model="MODEL_2", research_route="ER01", mode="candidate_only",
                    observation_id=self.observation_id, at_utc=self.at_utc.isoformat(),
                    original_p=None if self.original_p is None else str(self.original_p),
                    associated_d=None if self.associated_d is None else str(self.associated_d),
                    session_window=self.session_window, observations=dict(self.facts),
                    blockers=list(self.blockers), input_blockers=list(self.input_blockers),
                    executable=False, signals=[],
                    initial_stop=None, final_target=None, quantity=None)


class RouteBlocked(ValueError):
    pass


class ER01Evaluator:
    def __init__(self, policies: PolicyPorts | None = None):
        self.policies = policies if policies is not None else PolicyPorts()
        if not isinstance(self.policies, PolicyPorts) or self.policies.research_id != "ER01":
            raise ValueError("Expected explicit ER01 policy ports")

    def evaluate(self, candidate: ER01Candidate | None, quote: Quote) -> CandidateAssessment:
        # Preserve the unconditional execution hold, separate from draft inputs.
        holds = [*execution_blockers(), "stage3_ER01_execution_contract_unresolved"]
        blockers = []
        if time_utils.NY_TZ is None:
            window = ""
            blockers.append("timezone_data_unavailable")
        else:
            window = model2_sessions.session_key_at(time_utils.utc_to_ny(quote.at_utc))
        if not window:
            blockers.append("outside_session_window")
        if candidate is None:
            return CandidateAssessment(None, quote.at_utc, None, None, window, (),
                                       tuple(holds + blockers + ["no_stage2_candidate"]),
                                       tuple(blockers + ["no_stage2_candidate"]))
        # A planner may assemble a held draft, never turn it into permission.
        if quote.asset != candidate.asset or quote.at_utc < candidate.observed_at:
            raise ValueError("Wrong asset or quote older than the candidate snapshot")
        if candidate.direction != "buy":
            blockers.append("stage3_short_route_not_implemented")
        if candidate.locked:
            blockers.append("narrative_locked")
        if not candidate.destination_ids:
            blockers.append("missing_attached_prior_day_destination")
        gap = candidate.opposing_gap
        if gap is None:
            blockers.append("missing_opposing_M5_gap")
        elif gap.timeframe != "M5" or gap.direction != ("bearish" if candidate.direction == "buy" else "bullish"):
            blockers.append("invalid_opposing_gap_role")
        if candidate.cisd_at is None:
            blockers.append("P_CISD_not_observed")
        elif quote.at_utc == candidate.cisd_at:
            blockers.append("same_timestamp_retracement_order_unknown")
        d = None if gap is None or gap.associated_open is None else number(gap.associated_open, positive=True)
        facts = (
            ("P_CISD_observed", candidate.cisd_at is not None),
            ("G_clearance_observed", candidate.g_cleared_at is not None),
            ("D_clearance_observed", candidate.d_cleared_at is not None),
            ("quote_strictly_after_P_CISD", candidate.cisd_at is not None and quote.at_utc > candidate.cisd_at),
            ("bid_equals_original_P", quote.bid == candidate.purge_open),
            ("ask_equals_original_P", quote.ask == candidate.purge_open),
            ("bid_equals_associated_D", d is not None and quote.bid == d),
            ("ask_equals_associated_D", d is not None and quote.ask == d),
        )
        # Bid/ask contact observations stay separate: no unapproved trigger side,
        # tolerance, fill guarantee, or universal post-G requirement is selected.
        input_blockers = tuple(dict.fromkeys(blockers))
        blockers = [*holds, *input_blockers, *candidate.stage2_blockers,
                    *self.policies.blockers(candidate, quote)]
        return CandidateAssessment(candidate.observation_id, quote.at_utc, candidate.purge_open,
                                   d, window, facts, tuple(dict.fromkeys(blockers)), input_blockers)

    def evaluate_stage2(self, asset, observation, quote):
        candidate = ER01Candidate.from_stage2(asset, observation, as_of_utc=quote.at_utc)
        return self.evaluate(candidate, quote)

    def submit_candidate(self, candidate, quote, ledger):
        """There is intentionally no path from a blocked candidate to a fill.

        Explicit fixture LedgerEvents exercise accounting independently; they
        cannot masquerade as an automatically generated, approved ER01 order.
        """
        assessment = self.evaluate(candidate, quote)
        raise RouteBlocked("ER01 remains non-executable: " + "; ".join(assessment.blockers))
