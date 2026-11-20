"""Model 2 v0.3: causal session inventory and five-minute observations.

R02/R03: three prior trading days, separate Asian trade-day attribution and
pre-existing prior-day destinations. R13/R15: first M5 purge polarity and a
subsequent opposite body close through its ORIGINAL opening. R19: observations
survive session changes; confirmation may occur outside a session.

Q03/Q11 still prevent EVERY executable entry. Gap/context inputs are explicit
evidence, not invented detectors. Quote location/clearance and narrative events
are diagnostics, never fills. No broker partials or protective stops are sent.
The old geometry/assembly helpers are retained behind the mandatory hold for
compatibility and later targeted work; they do not implement the new entries.
Model 1's shared helpers, strategy and execution remain unchanged.
"""
from __future__ import annotations
import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import isfinite
from typing import Callable
from config import Settings, get_settings, model_enabled

from .model2_policy import (RULESET, SPEC_SHA256, GapEvidence, Model2Context,
                            Model2Policy, RiskBudget, execution_blockers,
                            IMPLEMENTATION_SPEC_VERSION, IMPLEMENTATION_SPEC_SHA256,
                            entry_route_policies)

from . import model2_sessions as m2
from .asset_manager import Asset
from .bars import Candle, epoch_minute
from .indicators import atr
from .liquidity import Level, select_tp_target, session_extremes
from .risk_manager import (EfficiencyWeights, RiskDecision, RiskManager, compute_rr,
                           efficiency_score, risk_reward_points)
from .signal_engine import (APPROVED, MODEL_1, MODEL_2, Signal, build_setup_id)
from .sessions import is_trading_day, parse_trading_days
from . import time_utils as tu
from .stream import BarsStream

# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #
#: Purge and confirmation timeframes are fixed, independent of Model 1 settings.
TIMEFRAME = "M5"
CISD_TIMEFRAME = "M5"
TRIGGER_TIMEFRAME = CISD_TIMEFRAME

#: Session-map aggregation only; purge and CISD both use M5.
M15_MINUTES = 15
M5_MINUTES = 5
ENTRY_BLOCKED = "ENTRY_BLOCKED_UNRESOLVED"
OBSERVATION_LOCKED = "OBSERVATION_LOCKED"
REASSESSMENT_REQUIRED = "REASSESSMENT_REQUIRED"

# --------------------------------------------------------------------------- #
# Setup states (the lifecycle above, as string constants)
# --------------------------------------------------------------------------- #
WAITING = "WAITING"
LIQUIDITY_PURGED = "LIQUIDITY_PURGED"
#: The purge candle is identified the moment the purge is detected — Model 2
#: never waits for a further candle to qualify it. Kept as its own state so a
#: reader of the dashboard sees the same lifecycle this docstring describes.
PURGE_CANDLE_IDENTIFIED = "PURGE_CANDLE_IDENTIFIED"
WAITING_FOR_CISD = "WAITING_FOR_CISD"
CISD_CONFIRMED = "CISD_CONFIRMED"
ENTRY_TRIGGERED = "ENTRY_TRIGGERED"
EXPIRED = "EXPIRED"
INVALIDATED = "INVALIDATED"

#: The state a completed signal is filed under — the project's existing terminal
#: vocabulary, so a Model 2 row reads like any other confirmed setup.
TRADE_CONFIRMED = "TRADE_CONFIRMED"

# --------------------------------------------------------------------------- #
# Liquidity sides and directions
# --------------------------------------------------------------------------- #
BUYSIDE = "BUYSIDE"      # a session HIGH resting above price — taking it is bearish
SELLSIDE = "SELLSIDE"    # a session LOW resting below price  — taking it is bullish

#: The direction each purge side calls for.
_DIRECTION_FOR_SIDE: dict[str, str] = {BUYSIDE: "sell", SELLSIDE: "buy"}

#: How a session extreme is expressed as a shared
#: :class:`~trading.liquidity.Level` kind.
_HIGH_KIND = "SESSION_HIGH"
_LOW_KIND = "SESSION_LOW"

#: Cap on the in-process set of already-emitted setup ids, bounding the same
#: structure the strategy module bounds with its own cap.
TRIGGERED_ID_CAP = 5000

#: Prior trading days EXCLUDING today (R02). Legacy setting remains readable.
DEFAULT_LOOKBACK_DAYS = 3
# Existing operator safety floor, not a source-derived Model 2 rule.
MINIMUM_RR = 1.50


# --------------------------------------------------------------------------- #
# Liquidity
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SessionLevel:
    """One completed session extreme, with the provenance the model records.

    "Which session high was taken, and from when?" is a question the stored
    signal has to be able to answer, so the answer travels with the level rather
    than being reconstructed afterwards from the price.
    """

    kind: str                  # "SESSION_HIGH" | "SESSION_LOW"
    price: float
    source_session: str        # Model 2 session key, e.g. "m2_london"
    source_label: str          # "London"
    source_date: str           # NY date the session ran on, "YYYY-MM-DD"
    formed_at_ny: datetime     # the instant the session closed
    trading_date: str = ""     # separate from legacy calendar-date identity

    @property
    def identity(self) -> str:
        """Stable across replay, independent of reconstructed price precision."""
        return f"{self.source_date}/{self.source_session}/{self.kind}"

    @property
    def side(self) -> str:
        """``BUYSIDE`` for a high, ``SELLSIDE`` for a low."""
        return BUYSIDE if self.kind == _HIGH_KIND else SELLSIDE

    @property
    def buy_side(self) -> bool:
        return self.kind == _HIGH_KIND

    def as_level(self) -> Level:
        """This level in the shared :class:`~trading.liquidity.Level` form.

        That is the currency :func:`~trading.liquidity.select_tp_target` accepts,
        so take-profit selection is the project's existing implementation rather
        than a second, parallel one.
        """
        return Level(self.kind, self.price, self.formed_at_ny)

    @property
    def label(self) -> str:
        return (f"{self.source_label} {'High' if self.buy_side else 'Low'} "
                f"({self.source_date})")


# --------------------------------------------------------------------------- #
# Internal setup record
# --------------------------------------------------------------------------- #
@dataclass
class _Setup:
    """One pending Model 2 premise, from the purge to the entry (or expiry)."""

    direction: str                 # "buy" | "sell"
    level: SessionLevel            # the session level that was taken
    purge_high: float              # the purge candle's extremes, final at close
    purge_low: float
    purge_time_utc: datetime
    purge_time_ny: datetime
    purge_close_utc: datetime      # when the purge candle finished forming
    session_key: str               # the session the purge occurred in
    session_date: date             # ...and the NY day it ran on
    stop_price: float | None      # Q07/Q14 unresolved; no initial stop selected
    confirmation: Candle | None = None
    state: str = PURGE_CANDLE_IDENTIFIED
    purge_open: float = 0.0
    observed_high: float = 0.0
    observed_low: float = 0.0
    destinations: list[SessionLevel] = field(default_factory=list)
    opposing_gap: GapEvidence | None = None
    gap_cleared_at: datetime | None = None
    associated_open_cleared_at: datetime | None = None
    entry_observation: dict = field(default_factory=dict)
    events: dict[str, dict] = field(default_factory=dict)
    locked: bool = False
    risk_budget: RiskBudget | None = None

    @property
    def sl_price(self) -> float | None:
        """No fabricated stop while extreme/buffer policy remains unresolved."""
        return self.stop_price


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
class Model2RiskManager(RiskManager):
    """Shared policy with decimal-price geometry for Model 2's exact RR floor."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.min_rr = Decimal(str(max(MINIMUM_RR, self.min_rr)))

    def approve(self, entry, sl, tp, direction):
        if not all(isfinite(p) and p > 0 for p in (entry, sl, tp)):
            return RiskDecision(False, "invalid_sl_tp")
        return super().approve(*(Decimal(str(p)) for p in (entry, sl, tp)), direction)


class Model2Strategy:
    """Per-asset Model 2 engine: session liquidity → purge → CISD → entry."""

    def __init__(self, asset: Asset, *, settings: Settings | None = None,
                 server_offset_hours: float | None = None,
                 log: Callable[[str], None] | None = None,
                 quote_entries: bool = False):
        cfg = settings or get_settings()
        self.asset = asset
        self.stream = BarsStream(server_offset_hours=server_offset_hours)
        self.log = log
        self.policy = Model2Policy.from_settings(cfg, asset)
        self._context: Model2Context | None = None
        self._holds: set[str] = set()
        self._restore_watermark: datetime | None = None

        def asset_setting(key: str, fallback):
            return asset.settings_value(key, fallback, cfg)

        # --- liquidity pool ---------------------------------------------- #
        self.enabled = model_enabled(cfg, MODEL_2, asset)
        self.quote_entries = quote_entries
        self.max_cisd_candles = max(1, int(asset_setting("max_cisd_candles", cfg.max_cisd_candles)))
        self.sl_min_offset_ticks = max(1.0, float(asset_setting(
            "sl_min_offset_ticks", cfg.sl_min_offset_ticks)))
        self.quote_max_age = max(5.0, 2 * cfg.scanner_poll_interval_ms / 1000.0)
        # Retain the legacy field, but use R02's previous THREE trading days.
        # Holiday/feed exceptions remain explicit policy gaps, not guessed dates.
        self.lookback_days = DEFAULT_LOOKBACK_DAYS
        self.trading_days: frozenset[int] = parse_trading_days(
            asset_setting("trading_days", getattr(cfg, "trading_days", None)))

        # --- risk --------------------------------------------------------- #
        # The same policy Model 1 answers to: an operator's MIN_RR /
        # RISK_PERCENT apply to every model in the bot, so Model 2 cannot quietly
        # trade geometry the operator has already refused.
        configured_rr = float(asset_setting("min_rr", cfg.min_rr))
        if not isfinite(configured_rr):
            raise ValueError("Model 2 MIN_RR must be finite")
        self.min_rr = max(MINIMUM_RR, configured_rr)
        self.risk = Model2RiskManager(
            min_rr=self.min_rr,
            risk_percent=float(asset_setting("risk_percent", cfg.risk_percent)),
            spec=getattr(asset, "spec", None),
        )

        # --- efficiency score (shared formula, shared weights) ------------ #
        self.rr_target: float = float(asset_setting(
            "efficiency_rr_target", cfg.efficiency_rr_target))
        self.atr_target_multiple: float = float(asset_setting(
            "efficiency_atr_target_multiple",
            cfg.efficiency_atr_target_multiple))
        self.weights = EfficiencyWeights(
            rr=float(asset_setting("efficiency_weight_rr",
                                   cfg.efficiency_weight_rr)),
            liquidity=float(asset_setting("efficiency_weight_liquidity",
                                          cfg.efficiency_weight_liquidity)),
            distance=float(asset_setting("efficiency_weight_distance",
                                         cfg.efficiency_weight_distance)),
        )

        # --- setup state --------------------------------------------------- #
        # Keep at most one observational narrative for this asset. Competing
        # purges are recorded as Q20 holds, never silently replaced or traded.
        self._setups: dict[str, _Setup] = {}
        self._last_state: dict[str, str] = {"buy": WAITING, "sell": WAITING}
        self._triggered: set[str] = set()
        self._consumed: dict[str, datetime] = {}
        self._bucket_purges: dict[datetime, list[SessionLevel]] = {}
        self._closed_m15: list[Candle] = []
        self._last_quote: tuple | None = None
        self._as_of_utc: datetime | None = None
        if tu.NY_TZ is None:
            raise ValueError("Model 2 requires America/New_York timezone data")

        #: Session-extreme cache. The expensive part of building the pool is
        #: scanning M15 candles for every session on every day; those prices only
        #: move when a new M15 candle closes, so the scan runs then and every
        #: other call merely *filters* the result by formation time.
        self._level_cache_key: int | None = None
        self._level_cache: list[SessionLevel] = []
        #: The pool's day list only changes when the NY date does.
        self._days_key: date | None = None
        self._days: list[date] = []

    def set_context(self, context: Model2Context) -> None:
        """Inject explicit evidence; no production context provider is implied."""
        if context.asset != self.asset.name:
            raise ValueError("Context belongs to another asset")
        self._context = context

    def entry_blockers(self, direction: str = "") -> tuple[str, ...]:
        reasons = [*execution_blockers(), *sorted(self._holds),
                   "unresolved_context_gap_entry_stop_policy_Q04_Q12_Q13_Q14"]
        setup = self._setups.get(direction)
        if setup is not None:
            if setup.opposing_gap is None:
                reasons.append("missing_opposing_M5_gap_R14")
            if setup.locked:
                reasons.append("narrative_locked_R25")
            if not any(item.identity not in self._consumed for item in setup.destinations):
                reasons.append("original_destination_unavailable_R03")
        return tuple(reasons)

    def _directional_gaps(self, setup: _Setup, at_utc: datetime) -> tuple[GapEvidence, ...]:
        """Causally available R17 observations only, not selected entry zones."""
        context = self._context
        if not setup.confirmation or not context or not context.available(self.asset.name, at_utc):
            return ()
        confirmed_at = setup.confirmation.t_utc + timedelta(minutes=5)
        return tuple(gap for gap in context.gaps
                     if gap.timeframe == "M5"
                     and gap.direction == ("bullish" if setup.direction == "buy" else "bearish")
                     and confirmed_at <= gap.known_at <= at_utc)

    def observations(self, direction: str) -> dict:
        """Read-only diagnostic contract; never an APPROVED Signal."""
        setup = self._setups.get(direction)
        base = {"model": MODEL_2, "ruleset": RULESET, "spec_sha256": SPEC_SHA256,
                "executable": False, "entry_blockers": list(self.entry_blockers(direction)),
                "implementation_spec_version": IMPLEMENTATION_SPEC_VERSION,
                "implementation_spec_sha256": IMPLEMENTATION_SPEC_SHA256,
                "entry_route_policies": [dict(self._json_value(asdict(policy)),
                    executable=policy.executable,
                    requested=policy.runtime_route in self.policy.requested_routes)
                    for policy in entry_route_policies()]}
        if setup is None:
            return dict(base, state=self.state(direction))
        row = self._json_value(asdict(setup))
        directional = [self._json_value(asdict(gap)) for gap in
                       self._directional_gaps(setup, self._as_of_utc)] if self._as_of_utc else []
        return dict(base, **row,
                    observation_id=build_setup_id(self.asset.name, direction,
                        setup.purge_time_utc, None, None,
                        model=f"{MODEL_2}|{RULESET}|{setup.level.identity}"),
                    cisd_confirmed_at_utc=self._json_value(
                        setup.confirmation.t_utc + timedelta(minutes=5) if setup.confirmation else None),
                    directional_gap_observations=directional,
                    protection_required=any(e["kind"] == "partial_executed" for e in setup.events.values()))

    def record_simulated_event(self, direction: str, *, event_id: str,
                               kind: str, at_utc: datetime) -> bool:
        """R22–R25 state tests only: no broker callback or actual fill is claimed.

        Reset criteria/zone thresholds are not inferred. Explicit simulation
        events can lock or request reassessment; none can authorize re-entry.
        """
        allowed = {"daily_objective_reached", "partial_executed", "protective_exit",
                   "destination_reached", "origin_breached"}
        setup = self._setups[direction]
        if (not event_id or kind not in allowed or at_utc.tzinfo is not None
                or self._as_of_utc is None or not setup.purge_close_utc <= at_utc <= self._as_of_utc):
            raise ValueError("Invalid or future simulated narrative event")
        event = {"kind": kind, "at_utc": at_utc.isoformat(), "source": "simulation"}
        if event_id in setup.events:
            if setup.events[event_id] != event:
                raise ValueError("Conflicting narrative event identity")
            return False
        setup.events[event_id] = event
        if kind == "daily_objective_reached":
            setup.locked = True
            setup.state = OBSERVATION_LOCKED
        elif kind in {"destination_reached", "origin_breached"}:
            setup.locked = True
            setup.state = REASSESSMENT_REQUIRED  # Q17: no automatic opposite order/reset
        return True

    def reserve_simulated_risk(self, direction: str, *, total, amount) -> None:
        """Explicit R21 arithmetic, never an order or permission to scale in."""
        setup = self._setups[direction]
        if setup.locked:
            raise ValueError("Narrative is locked")
        budget = setup.risk_budget or RiskBudget(total)
        if budget.total != Decimal(str(total)):
            raise ValueError("Cannot change predetermined setup risk")
        setup.risk_budget = budget.reserve(amount)

    # ------------------------------------------------------------------ #
    # Introspection (read-only; the scanner and dashboard poll these)
    # ------------------------------------------------------------------ #
    def state(self, direction: str) -> str:
        setup = self._setups.get(direction)
        return (setup.state if setup is not None
                else self._last_state.get(direction, WAITING))

    def states(self) -> dict[str, str]:
        """``{"buy": state, "sell": state}`` — the shape the scanner publishes."""
        return {d: self.state(d) for d in ("buy", "sell")}

    @property
    def pending_setups(self) -> int:
        return len(self._setups)

    def session_levels(self, as_of_ny: datetime | None = None
                       ) -> list[SessionLevel]:
        """The liquidity pool, newest session first — a read-only view.

        Defaults to the pool as of the last closed candle, which is what the
        engine itself would use on the next feed. Never consulted by a decision:
        it exists so an operator (or a test) can see *what* is being watched
        without reading the database.
        """
        if as_of_ny is None:
            if self._as_of_utc is None:
                return []
            as_of_ny = tu.utc_to_ny(self._as_of_utc)
        return sorted(self._levels_as_of(as_of_ny),
                      key=lambda lvl: (lvl.source_date, lvl.source_session),
                      reverse=True)

    # ------------------------------------------------------------------ #
    # Warm-up / main entry point
    # ------------------------------------------------------------------ #
    def warm(self, candles: list) -> None:
        """Replay consumption/expiry too, but never publish historical signals."""
        live = self.quote_entries
        self.quote_entries = False
        try:
            for candle in sorted(candles, key=lambda c: c.t_utc):
                self.feed(candle)
        finally:
            self.quote_entries = live

    def feed(self, candle: Candle) -> list[Signal]:
        """Advance only closed M1 information; confirm at the actual M5 close."""
        last = self.stream.last_m1()
        if last is not None and candle.t_utc <= last.t_utc:
            return []
        self.stream.add(candle)
        if not self.enabled:
            return []
        observed = candle.t_utc + timedelta(minutes=1)
        if self._restore_watermark is not None and observed <= self._restore_watermark:
            # Rebuild only the candle cache, not the restored narrative's past.
            self._finalize_m15(candle)
            return []
        self._invalidate_stops(candle)
        self._consume(candle, observed)
        self._finalize_m15(candle)
        signals = self._confirm_m5(candle)
        self._as_of_utc = max(observed, self._as_of_utc or observed)
        return signals

    def _finalize_m15(self, candle: Candle) -> None:
        """Finalize on minute 14's close, without waiting for minute 15 to close.

        Local to Model 2: do not change Model 1's BarsStream cadence. Partial
        buckets cannot establish exact purge extremes; their levels stay spent.
        """
        start = candle.t_utc - timedelta(minutes=epoch_minute(candle.t_utc) % 15)
        if epoch_minute(candle.t_utc) % 15 != 14:
            return
        minutes = self.stream.m1[-15:]
        if len(minutes) != 15 or any(
                c.t_utc != start + timedelta(minutes=i)
                for i, c in enumerate(minutes)):
            return
        bar = Candle(start, tu.utc_to_ny(start), minutes[0].open,
                     max(c.high for c in minutes), min(c.low for c in minutes),
                     minutes[-1].close, sum(c.volume for c in minutes))
        self._closed_m15.append(bar)

    def _consume(self, candle: Candle, observed_utc: datetime) -> None:
        """Spend only breached levels, inside OR outside a trading session."""
        start = candle.t_utc - timedelta(
            minutes=epoch_minute(candle.t_utc) % 5,
            seconds=candle.t_utc.second, microseconds=candle.t_utc.microsecond)
        for old in list(self._bucket_purges):
            if old < start:
                self._bucket_purges.pop(old)
                self._holds.add("incomplete_first_purge_M5")
        for level in self._levels_as_of(candle.t_ny):
            crossed = (candle.high > level.price if level.buy_side
                       else candle.low < level.price)
            if crossed and level.identity not in self._consumed:
                self._consumed[level.identity] = observed_utc
                self._bucket_purges.setdefault(start, []).append(level)

    def feed_quote(self, *, t_utc: datetime, bid: float, ask: float) -> list[Signal]:
        """Observe an existing runner quote. Bid matches the broker OHLC chart;
        proposed market entry is ask for BUY and bid for SELL, never the trigger.
        """
        self.expire_at(t_utc)
        if not self.enabled or not all(isfinite(p) and p > 0 for p in (bid, ask)):
            return []
        if ask < bid or (self._as_of_utc is not None and t_utc < self._as_of_utc):
            return []
        key = (t_utc, bid, ask)
        if self._last_quote is not None and (
                key == self._last_quote or t_utc < self._last_quote[0]):
            return []
        self._last_quote = key
        candle = Candle(t_utc, tu.utc_to_ny(t_utc), bid, bid, bid, bid)
        # Chart extrema use bid like the OHLC feed; retain ask separately for
        # quote-side observations, never blend it into a future stop anchor.
        self._invalidate_stops(candle)
        self._consume(candle, t_utc)
        for direction, setup in self._setups.items():
            if setup.confirmation is None:
                continue
            confirmed_at = setup.confirmation.t_utc + timedelta(minutes=5)
            if t_utc < confirmed_at:
                continue
            price = ask if direction == "buy" else bid
            context = self._context
            setup.entry_observation = {
                "time_utc": t_utc.isoformat(), "quote_price": price,
                "bid": bid, "ask": ask, "chart_extreme_basis": "bid",
                "entry_session": m2.session_key_at(candle.t_ny),
                "in_session": self._session_still_open(setup, candle.t_ny),
                "correct_range_half": (context.location(direction, price) if context
                    and context.available(self.asset.name, t_utc) else None),
                "at_purge_open": price == setup.purge_open,
                "at_associated_open": (price == setup.opposing_gap.associated_open
                    if setup.opposing_gap and setup.opposing_gap.associated_open is not None else None),
                "inside_opposing_gap": (setup.opposing_gap.lower <= price <= setup.opposing_gap.upper
                    if setup.opposing_gap else None),
                "inside_directional_gaps": [self._json_value(asdict(gap)) for gap in
                    self._directional_gaps(setup, t_utc) if gap.lower <= price <= gap.upper],
                "executable": False,
            }
        self._as_of_utc = t_utc
        return []  # Q03/Q11: observations must never become executable signals.

    def expire_at(self, t_utc: datetime) -> None:
        """R19/R25: time alone does not terminate a narrative.

        Called outside the runner's per-model try block; no I/O or stateful
        replay watermark update here. Quote/context freshness is checked at use.
        """
        return None

    @staticmethod
    def _json_value(value):
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, dict):
            return {key: Model2Strategy._json_value(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [Model2Strategy._json_value(item) for item in value]
        return value

    def consumption_state(self) -> dict:
        """V2 adds observation narratives; no pending order or execution authority.

        Legacy calendar-date tombstone IDs stay stable. Never prune active
        narrative references just because the rolling unused pool moved on.
        """
        setups = {}
        for direction, setup in self._setups.items():
            row = asdict(setup)
            row.pop("entry_observation")  # ephemeral quote diagnostics, not fills
            setups[direction] = self._json_value(row)
        return {
            "version": 2, "ruleset": RULESET, "spec_sha256": SPEC_SHA256,
            "asset": self.asset.name, "as_of_utc": self._json_value(self._as_of_utc),
            "consumed": {key: stamp.isoformat() for key, stamp in sorted(self._consumed.items())},
            "setups": setups, "holds": sorted(self._holds),
            "unfinalized_purge": bool(self._bucket_purges),
            "last_state": dict(self._last_state), "executable": False,
        }

    def restore_consumption(self, state: dict) -> None:
        """Fail closed on unknown state; old tombstones are not complete narratives."""
        version = state.get("version")
        if version not in (1, 2):
            raise ValueError("Unsupported Model 2 consumption state")
        consumed = {key: datetime.fromisoformat(stamp)
                    for key, stamp in state["consumed"].items()}
        if any(stamp.tzinfo is not None for stamp in consumed.values()):
            raise ValueError("Invalid Model 2 state clock")
        setups = {}
        watermark = None
        if version == 2:
            if (state.get("ruleset") != RULESET or state.get("spec_sha256") != SPEC_SHA256
                    or state.get("asset") != self.asset.name or state.get("executable") is not False):
                raise ValueError("Incompatible Model 2 narrative snapshot")
            watermark = datetime.fromisoformat(state["as_of_utc"]) if state["as_of_utc"] else None
            if watermark is not None and watermark.tzinfo is not None:
                raise ValueError("Invalid Model 2 snapshot watermark")
            def level(row):
                return SessionLevel(**dict(row, formed_at_ny=datetime.fromisoformat(row["formed_at_ny"])))
            for direction, saved in state["setups"].items():
                row = dict(saved)
                if direction not in ("buy", "sell") or row["direction"] != direction:
                    raise ValueError("Invalid Model 2 narrative direction")
                row["level"] = level(row["level"])
                row["destinations"] = [level(item) for item in row["destinations"]]
                for key in ("purge_time_utc", "purge_time_ny", "purge_close_utc",
                            "gap_cleared_at", "associated_open_cleared_at"):
                    row[key] = datetime.fromisoformat(row[key]) if row[key] else None
                row["session_date"] = date.fromisoformat(row["session_date"])
                if row["confirmation"]:
                    candle = dict(row["confirmation"])
                    for key in ("t_utc", "t_ny"):
                        candle[key] = datetime.fromisoformat(candle[key])
                    row["confirmation"] = Candle(**candle)
                if row["opposing_gap"]:
                    gap = dict(row["opposing_gap"])
                    for key in ("formed_at", "known_at"):
                        gap[key] = datetime.fromisoformat(gap[key])
                    row["opposing_gap"] = GapEvidence(**gap)
                if row["risk_budget"]:
                    row["risk_budget"] = RiskBudget(**row["risk_budget"])
                if watermark is None or row["purge_close_utc"] > watermark:
                    raise ValueError("Narrative is newer than snapshot")
                confirmed = row["confirmation"]
                if confirmed is not None and (confirmed.t_utc < row["purge_close_utc"]
                        or confirmed.t_utc + timedelta(minutes=5) > watermark):
                    raise ValueError("Confirmation is outside the observed narrative")
                for key in ("gap_cleared_at", "associated_open_cleared_at"):
                    if row[key] is not None and not row["purge_close_utc"] <= row[key] <= watermark:
                        raise ValueError("Clearance is outside the observed narrative")
                setups[direction] = _Setup(**row)
        # Publish only after successful decoding; no partly restored authority.
        self._consumed.update(consumed)
        self._setups = setups
        self._bucket_purges.clear()
        self._as_of_utc = self._restore_watermark = watermark
        self._holds.update(state.get("holds", []))
        self._last_state.update(state.get("last_state", {}))
        if state.get("unfinalized_purge"):
            self._holds.add("incomplete_first_purge_restart")
        if version == 1:
            self._holds.add("legacy_state_requires_reconciliation_Q17")

    # ------------------------------------------------------------------ #
    # The liquidity pool
    # ------------------------------------------------------------------ #
    def _pool_days(self, today: date) -> list[date]:
        """Current trading day plus the previous three configured trading days."""
        if self._days_key != today:
            self._days = [today, *m2.previous_trading_days(today, self.lookback_days, self.trading_days)]
            self._days_key = today
        return self._days

    def _inventory_day(self, ny_dt: datetime) -> date:
        window = m2.session_at(ny_dt)
        if window is not None:
            trade_day = m2.trading_day_for_session(ny_dt.date(), window.key, self.trading_days)
            if trade_day is not None:
                return trade_day
        return ny_dt.date()

    def _rebuild_level_cache(self) -> None:
        """Every session extreme with data over the pool's day window.

        Availability is *not* decided here — this is the superset, and
        :meth:`_levels_as_of` filters it by formation time. Keeping the two
        apart keeps the scan off the per-candle path while leaving the causality
        rule in exactly one place, so the expensive part and the correct part
        cannot drift out of step.
        """
        m15 = self._closed_m15
        if not m15:
            self._level_cache = []
            return

        days = self._pool_days(self._inventory_day(m15[-1].t_ny))
        oldest = min(days) - timedelta(days=1)  # preceding evening's Asia
        pool = self._m15_from(m15, oldest)

        cached: list[SessionLevel] = []
        observed_buckets = {c.t_utc for c in pool}
        calendar_days = [oldest + timedelta(days=i)
                         for i in range((m15[-1].t_ny.date() - oldest).days + 1)]
        for day in calendar_days:
            day_key = day.strftime("%Y-%m-%d")
            for window in m2.MODEL_2_SESSIONS:
                trade_day = m2.trading_day_for_session(day, window.key, self.trading_days)
                if trade_day not in days:
                    continue
                opened_at, closed_at = m2.session_bounds_ny(day, window)
                # A warm-up starting mid-session cannot know that full range.
                if self.stream.m1[0].t_utc > tu.ny_to_utc(opened_at):
                    continue
                opened_utc, closed_utc = tu.ny_to_utc(opened_at), tu.ny_to_utc(closed_at)
                count = int((closed_utc - opened_utc).total_seconds() // 900)
                if any(opened_utc + timedelta(minutes=15 * i) not in observed_buckets
                       for i in range(count)):
                    # A missing part of the session is unknown, not a smaller
                    # high/low. UTC bucket coverage also handles repeated DST hours.
                    continue
                extremes = session_extremes(pool, window, day_key)
                if extremes is None:
                    continue
                high, low = extremes
                closed_at = m2.session_bounds_ny(day, window)[1]
                cached.append(SessionLevel(_HIGH_KIND, high, window.key,
                                           window.label, day_key, closed_at, trade_day.isoformat()))
                cached.append(SessionLevel(_LOW_KIND, low, window.key,
                                           window.label, day_key, closed_at, trade_day.isoformat()))
        self._level_cache = cached

    @staticmethod
    def _m15_from(m15: list[Candle], oldest: date) -> list[Candle]:
        """The tail of the M15 series reaching back to ``oldest`` inclusive.

        The pool window is a few days wide, so handing ``session_extremes`` only
        those candles keeps each rebuild proportional to the window rather than
        to however long the process has been running. The series is in time
        order, so the cut point is found from the end.
        """
        for i in range(len(m15) - 1, -1, -1):
            if m15[i].t_ny.date() < oldest:
                return m15[i + 1:]
        return m15

    def _levels_as_of(self, as_of_ny: datetime) -> list[SessionLevel]:
        """The liquidity pool that had actually formed by ``as_of_ny``.

        A session extreme is usable only once its session has closed
        (``formed_at_ny <= as_of_ny``), which is the model's no-lookahead rule
        stated as a single comparison. Levels whose session is still running are
        excluded even though :meth:`_rebuild_level_cache` has already measured
        them.
        """
        key = len(self._closed_m15)
        if key != self._level_cache_key:
            self._rebuild_level_cache()
            self._level_cache_key = key
        days = {day.isoformat() for day in self._pool_days(self._inventory_day(as_of_ny))}
        as_of_utc = tu.ny_to_utc(as_of_ny)
        return [lvl for lvl in self._level_cache
                if lvl.trading_date in days and lvl.formed_at_ny <= as_of_ny
                and (lvl.identity not in self._consumed
                     or self._consumed[lvl.identity] > as_of_utc)]

    # ------------------------------------------------------------------ #
    # Step 1 — first complete M5 purge, never relabel a later candle
    # ------------------------------------------------------------------ #
    def _on_m5_closed(self, candle: Candle) -> None:
        levels = self._bucket_purges.pop(candle.t_utc, [])
        window = m2.session_at(candle.t_ny)
        if window is None or not is_trading_day(candle.t_ny, self.trading_days):
            return  # outside-session breaches are still consumed
        if m2.trading_day_for_session(candle.t_ny.date(), window.key, self.trading_days) is None:
            if levels:
                self._holds.add("unresolved_session_trading_day_Q06")
            return
        if len(levels) > 1:
            self._holds.add("competing_purge_levels_Q20")
            return  # no inherited furthest/newest choice
        for level in levels:
            direction = "sell" if level.buy_side else "buy"
            valid_body = candle.close > candle.open if direction == "sell" else candle.close < candle.open
            if not valid_body:
                self._last_state[direction] = INVALIDATED
                self._reject("R13 first M5 purge has wrong polarity (or doji)")
                continue
            self._start_setup(direction, level, candle, window)

    @staticmethod
    def _furthest(levels: list[SessionLevel], side: str) -> SessionLevel:
        """Legacy cascade helper, retained but NOT used by v0.3 observations.

        Q20 has not approved this old furthest/newest precedence policy.
        A candle can sweep a cascade of resting levels at once (a London low and
        a previous day's NY AM low sitting a few points apart). The level
        anchored on is the one furthest along the sweep — the highest high of an
        upward sweep, the lowest low of a downward one — which is the deepest
        liquidity actually removed. Ties on price break towards the more
        recently formed level, and that is decisive: two sessions on two days
        close at different instants, so one candle and one level set always give
        one answer.

        Choosing here rather than in the caller is what keeps a cascade to
        exactly **one** setup, and therefore what stops a single market event
        from becoming several duplicate trades.
        """
        price = (max if side == BUYSIDE else min)(lvl.price for lvl in levels)
        tied = [lvl for lvl in levels if lvl.price == price]
        return max(tied, key=lambda lvl: lvl.formed_at_ny)

    def _start_setup(self, direction: str, level: SessionLevel, candle: Candle,
                     window) -> None:
        """Record a premise; no replacement, entry, stop choice or target refresh."""
        if self._setups:
            self._holds.add("competing_narrative_Q20")
            return
        closed = candle.t_utc + timedelta(minutes=5)
        today = self._inventory_day(candle.t_ny)
        previous = {day.isoformat() for day in m2.previous_trading_days(today, 3, self.trading_days)}
        # Record all existing eligible destinations, not an invented final target
        # for a not-yet-selected entry route. Current price is only a framing reference.
        destinations = [item for item in self._levels_as_of(tu.utc_to_ny(closed))
                        if item.trading_date in previous and (
                            item.buy_side and item.price > candle.close if direction == "buy"
                            else not item.buy_side and item.price < candle.close)]
        if not destinations:
            self._last_state[direction] = INVALIDATED
            self._reject("R03 no unused opposing prior-day destination at framing")
            return
        gap = None
        context = self._context
        if context and context.available(self.asset.name, closed):
            gaps = [item for item in context.gaps if item.timeframe == "M5"
                    and item.direction == ("bearish" if direction == "buy" else "bullish")
                    and item.known_at <= closed and item.formed_at <= candle.t_utc]
            if len(gaps) == 1:
                gap = gaps[0]
            elif len(gaps) > 1:
                self._holds.add("opposing_gap_selection_Q12")
        setup = _Setup(
            direction=direction, level=level,
            purge_high=candle.high, purge_low=candle.low,
            purge_open=candle.open, observed_high=candle.high, observed_low=candle.low,
            purge_time_utc=candle.t_utc, purge_time_ny=candle.t_ny,
            purge_close_utc=closed, session_key=window.key,
            session_date=candle.t_ny.date(), stop_price=None,
            destinations=destinations, opposing_gap=gap,
        )
        self._setups[direction] = setup
        self._last_state[direction] = PURGE_CANDLE_IDENTIFIED
        self._log(f"R13 {direction} first M5 purge observed; entry blocked by Q03/Q11")

    # ------------------------------------------------------------------ #
    # Step 2 — closed M5 through the original opening (shared CISD unchanged)
    # ------------------------------------------------------------------ #
    def _invalidate_stops(self, candle: Candle) -> None:
        # Q07/Q14: observe extensions separately, never invent a frozen stop or
        # invalidate simply because a later pre-entry candle makes a deeper low.
        for setup in self._setups.values():
            if candle.t_utc >= setup.purge_close_utc:
                setup.observed_high = max(setup.observed_high, candle.high)
                setup.observed_low = min(setup.observed_low, candle.low)

    def _confirm_m5(self, candle: Candle) -> list[Signal]:
        if epoch_minute(candle.t_utc) % 5 != 4:
            return []
        minutes = self.stream.m1[-5:]
        start = candle.t_utc - timedelta(minutes=4)
        # A partial aggregate is not a confirmed candle, including after gaps.
        if len(minutes) != 5 or any(
                c.t_utc != start + timedelta(minutes=i)
                for i, c in enumerate(minutes)):
            if self._bucket_purges.pop(start, None):
                self._holds.add("incomplete_first_purge_M5")
            return []
        bar = Candle(start, tu.utc_to_ny(start), minutes[0].open,
                     max(c.high for c in minutes), min(c.low for c in minutes),
                     minutes[-1].close, sum(c.volume for c in minutes))
        closed = candle.t_utc + timedelta(minutes=1)
        self._on_m5_closed(bar)
        for direction, setup in self._setups.items():
            if start < setup.purge_close_utc:
                continue
            if setup.confirmation is None:
                confirmed = (bar.close > bar.open and bar.close > setup.purge_open
                             if direction == "buy" else
                             bar.close < bar.open and bar.close < setup.purge_open)
                if confirmed:
                    setup.confirmation = bar
                    if not setup.locked:
                        setup.state = ENTRY_BLOCKED
                    self._log(f"R15 {direction} opening CISD observed at {closed}; Q03/Q11 block entry")
                elif not setup.locked:
                    setup.state = WAITING_FOR_CISD
            # Independent observations, never an invented confirmation AND/OR.
            gap = setup.opposing_gap
            if gap is not None and gap.known_at <= closed:
                cleared = bar.close > gap.upper if direction == "buy" else bar.close < gap.lower
                if cleared and setup.gap_cleared_at is None:
                    setup.gap_cleared_at = closed
                if gap.associated_open is not None:
                    passed = bar.close > gap.associated_open if direction == "buy" else bar.close < gap.associated_open
                    if passed and setup.associated_open_cleared_at is None:
                        setup.associated_open_cleared_at = closed
        return []

    def _finish_entry(self, setup: _Setup, candle: Candle, entry: float, *,
                      live_quote: bool = False) -> Signal | None:
        if execution_blockers():
            return None  # Do not consume the narrative on a disabled route.
        signal = self._build_signal(setup, candle, entry=entry, live_quote=live_quote)
        self._setups.pop(setup.direction, None)
        self._last_state[setup.direction] = ENTRY_TRIGGERED if signal else INVALIDATED
        return signal

    def _stop_price(self, candle: Candle, direction: str) -> float:
        """Legacy rounding helper, not a selected v0.3 initial stop policy.

        Round outward onto the broker tick grid; registry digits are the same
        offline fallback Model 1 uses. Unknown precision cannot invent a stop.
        """
        spec = getattr(self.asset, "spec", None)
        tick = float(getattr(spec, "tick_size", 0.0) or 0.0)
        digits = int(spec.digits if spec is not None else self.asset.digits)
        if tick <= 0 and digits > 0:
            tick = 10.0 ** -digits
        if not isfinite(tick) or tick <= 0:
            return float("nan")
        step = Decimal(str(tick))
        offset = Decimal(str(self.sl_min_offset_ticks)).to_integral_value(rounding=ROUND_CEILING)
        anchor = Decimal(str(candle.low if direction == "buy" else candle.high)) / step
        value = ((anchor.to_integral_value(rounding=ROUND_FLOOR) - offset) if direction == "buy"
                 else (anchor.to_integral_value(rounding=ROUND_CEILING) + offset)) * step
        return self._price(float(value))

    def _session_still_open(self, setup: _Setup, ny_dt: datetime) -> bool:
        """R19 entry-session membership, independent of the purge's session.

        Kept under the existing private name to avoid changing adapter callers.
        This is only a timing observation, not an entry authorization.
        """
        return (is_trading_day(ny_dt, self.trading_days)
                and m2.session_at(ny_dt) is not None
                and not setup.locked)

    # ------------------------------------------------------------------ #
    # Entry construction
    # ------------------------------------------------------------------ #
    def _build_signal(self, setup: _Setup, candle: Candle, *,
                      entry: float | None = None, live_quote: bool = False
                      ) -> Signal | None:
        # Retained legacy assembly is unreachable while Q03/Q11 are open.
        # No configuration/metadata value can bypass this boundary.
        if execution_blockers():
            return None
        direction = setup.direction
        if setup.confirmation is None or not self._session_still_open(setup, candle.t_ny):
            return None
        entry = self._price(setup.confirmation.close if entry is None else entry)
        sl = self._price(setup.sl_price)
        entry_ny = candle.t_ny
        if (not all(isfinite(p) and p > 0 for p in (entry, sl))
                or not (sl < setup.purge_low if direction == "buy" else sl > setup.purge_high)):
            self._reject("invalid SL/TP geometry")
            return None

        if not is_trading_day(entry_ny, self.trading_days):
            self._reject("not a trading day")
            return None

        # ---- take profit: the nearest still-available session level ------- #
        # Rebuilt as of *this* instant, so a level that had not yet formed when
        # the purge happened, or that formed between the purge and the break, is
        # handled correctly either way.
        pool = [lvl.as_level() for lvl in self._levels_as_of(entry_ny)]
        pick = select_tp_target(entry, direction, pool, offset=0.0)
        if pick is None:
            # The model is explicit: no valid session liquidity in the trade's
            # direction means the setup is refused, not given a fixed fallback.
            self._reject("no session liquidity in the trade direction to target")
            return None
        target, tp = pick
        tp = self._price(tp)

        if not isfinite(tp) or tp <= 0:
            self._reject("invalid SL/TP geometry")
            return None

        # ---- geometry, ratio and risk: Model 1's own gates ---------------- #
        risk_points, reward_points = risk_reward_points(entry, sl, tp, direction)
        # Decimal prices avoid rejecting exactly 1.50 because binary subtraction
        # turned, for example, 0.30 / 0.20 into 1.4999999999999998.
        prices = tuple(Decimal(str(p)) for p in (entry, sl, tp))
        rr = float(compute_rr(*prices, direction))
        if not all(isfinite(p) and p > 0 for p in (risk_points, reward_points, rr)):
            self._reject("invalid SL/TP geometry")
            return None
        if rr < self.min_rr:
            self._reject(f"RR below the minimum ({rr:.2f} < {self.min_rr:.2f})")
            return None
        decision = self.risk.approve(*prices, direction)
        if not decision.approved:
            self._reject(decision.reason)
            return None

        setup_id = build_setup_id(self.asset.name, direction,
                                  setup.purge_time_utc, None, None,
                                  model=MODEL_2)
        if setup_id in self._triggered:
            self._reject("duplicate setup")
            return None

        score = efficiency_score(
            rr=rr,
            rr_target=self.rr_target,
            liquidity_grade=target.grade,
            reward_points=reward_points,
            atr=atr(self.stream.m15(), period=14),
            atr_target_multiple=self.atr_target_multiple,
            weights=self.weights,
        )

        self._mark_triggered(setup_id)
        self._log_entry_block(setup, candle, entry, sl, tp, target, rr, score)

        return Signal(
            asset=self.asset.name,
            direction=direction,
            entry=entry,
            sl=sl,
            tp=tp,
            entry_time_utc=candle.t_utc,
            entry_time_ny=entry_ny,
            session_keys=[setup.session_key],
            session_primary=setup.session_key,
            silver_bullet=None,
            macro=None,
            # The level that was *taken*, and its strength.
            liquidity_type=setup.level.kind,
            liquidity_price=setup.level.price,
            purge_grade=setup.level.as_level().grade,
            purge_time_ny=setup.purge_time_ny,
            # M5 confirms; the immutable M15 candle still supplies the stop.
            # As with Model 1, this field labels the confirming candle's OPEN.
            cisd_tf=CISD_TIMEFRAME,
            cisd_confirm_time_ny=setup.confirmation.t_ny,
            structure_extreme_price=(setup.purge_low if direction == "buy" else setup.purge_high),
            structure_time_ny=setup.purge_time_ny,
            target_kind=target.kind,
            target_price=target.price,
            target_grade=target.grade,
            risk_points=risk_points,
            reward_points=reward_points,
            efficiency_score=score,
            setup_id=setup_id,
            state=TRADE_CONFIRMED,
            digits=int(getattr(self.asset, "digits", 0) or 0),
            rr=rr,
            status=APPROVED,
            risk_approved=True,
            alert_only=True,
            model=MODEL_2,
            model_meta=self._meta_json(setup, candle, live_quote=live_quote),
        )

    def _price(self, value: float) -> float:
        """Match Executor's broker-digits normalization before RR approval."""
        spec = getattr(self.asset, "spec", None)
        digits = int(spec.digits if spec is not None else self.asset.digits)
        return round(float(value), digits) if digits > 0 else float(value)

    def _meta_json(self, setup: _Setup, candle: Candle, *,
                   live_quote: bool = False) -> str:
        """The Model 2 provenance payload, as a JSON string.

        Stored as text rather than through the ORM's JSON type so the column
        behaves identically on SQLite and PostgreSQL — the two backends this
        project targets — with no type cast in the additive-migration DDL.
        """
        return json.dumps({
            "model": MODEL_2,
            "ruleset": RULESET,
            "spec_sha256": SPEC_SHA256,
            "executable": False,
            "entry_blockers": list(self.entry_blockers(setup.direction)),
            "timeframe": TIMEFRAME,
            "direction": setup.direction,
            "liquidity_side": setup.level.side,
            "liquidity_level": setup.level.price,
            "liquidity_source_session": setup.level.source_session,
            "liquidity_source_session_label": setup.level.source_label,
            "liquidity_source_date": setup.level.source_date,
            "liquidity_trading_date": setup.level.trading_date,
            "purge_candle_open": setup.purge_open,
            "purge_candle_time_ny": setup.purge_time_ny.isoformat(),
            "purge_candle_high": setup.purge_high,
            "purge_candle_low": setup.purge_low,
            "originating_session": setup.session_key,
            "entry_trigger_candle_ny": candle.t_ny.isoformat(),
            "entry_session_observed": m2.session_key_at(candle.t_ny),
            "entry_trigger": "DISABLED_Q03_Q11",
            "cisd_timeframe": CISD_TIMEFRAME,
            "cisd_candle_time_ny": setup.confirmation.t_ny.isoformat() if setup.confirmation else None,
            "cisd_confirmed_at_ny": (tu.utc_to_ny(
                setup.confirmation.t_utc + timedelta(minutes=5)).isoformat() if setup.confirmation else None),
            "gap_cleared_at_ny": (tu.utc_to_ny(setup.gap_cleared_at).isoformat()
                                   if setup.gap_cleared_at else None),
            "associated_open_cleared_at_ny": (tu.utc_to_ny(setup.associated_open_cleared_at).isoformat()
                                               if setup.associated_open_cleared_at else None),
            "entry_basis": "quote_observation" if live_quote else "closed_bar_observation",
            "setup_status": setup.state,
        }, sort_keys=True)

    # ------------------------------------------------------------------ #
    # Bookkeeping
    # ------------------------------------------------------------------ #
    def _mark_triggered(self, setup_id: str) -> None:
        if len(self._triggered) >= TRIGGERED_ID_CAP:
            self._triggered.clear()
        self._triggered.add(setup_id)

    def _expire(self, direction: str, reason: str) -> None:
        """Drop a pending setup. An expired setup can never trigger later."""
        self._setups.pop(direction, None)
        self._last_state[direction] = EXPIRED
        self._log(f"setup EXPIRED — {reason}")

    # ------------------------------------------------------------------ #
    # Logging
    # ------------------------------------------------------------------ #
    def _log(self, message: str) -> None:
        if self.log is None:
            return
        try:
            self.log(f"[{self.asset.name}] [M2] {message}")
        except Exception:  # a broken log sink must never stop the engine
            pass

    def _reject(self, reason: str) -> None:
        self._log(f"setup rejected: {reason}")

    def _fmt(self, value: float) -> str:
        digits = int(getattr(self.asset, "digits", 0) or 0)
        return f"{value:.{digits}f}" if digits > 0 else f"{value:g}"

    def _log_setup_block(self, setup: _Setup, window) -> None:
        self._log(
            f"PURGE — {setup.level.label} @ {self._fmt(setup.level.price)} "
            f"({setup.level.side})\n"
            f"  M5 purge candle: {tu.format_ny_stamp(setup.purge_time_ny)} NY  "
            f"H {self._fmt(setup.purge_high)} / L {self._fmt(setup.purge_low)}\n"
            f"  Session: {window.label}\n"
            f"  Original opening {self._fmt(setup.purge_open)}; "
            "entry disabled (Q03/Q11), stop policy unresolved")

    def _log_entry_block(self, setup: _Setup, candle: Candle, entry: float,
                         sl: float, tp: float, target: Level, rr: float,
                         score: float) -> None:
        anchor = "high" if setup.direction == "sell" else "low"
        self._log(
            f"ENTRY — {setup.direction.upper()} {self._fmt(entry)} at "
            f"{tu.format_ny_stamp(candle.t_ny)} NY\n"
            f"  Stop loss {self._fmt(sl)} (purge candle {anchor})\n"
            f"  Take profit {self._fmt(tp)} ({target.kind})\n"
            f"  RR {rr:.2f}  |  Efficiency {score:.0f}%")


# --------------------------------------------------------------------------- #
# Reading a signal's model tag back
# --------------------------------------------------------------------------- #
def model_label(signal: Signal) -> str:
    """The model tag of a signal, defaulting to Model 1 when unset."""
    return getattr(signal, "model", "") or MODEL_1


def model_meta(signal: Signal) -> dict:
    """The decoded Model 2 provenance payload, or ``{}`` for any other model."""
    raw = getattr(signal, "model_meta", "") or ""
    if not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def is_model_2(signal: Signal) -> bool:
    return model_label(signal) == MODEL_2


__all__ = [
    "MODEL_1", "MODEL_2", "TIMEFRAME", "TRIGGER_TIMEFRAME", "Model2Strategy",
    "SessionLevel",
    "WAITING", "LIQUIDITY_PURGED", "PURGE_CANDLE_IDENTIFIED",
    "WAITING_FOR_CISD", "CISD_CONFIRMED", "CISD_TIMEFRAME", "ENTRY_TRIGGERED", "EXPIRED",
    "INVALIDATED", "TRADE_CONFIRMED", "BUYSIDE", "SELLSIDE",
    "is_model_2", "model_label", "model_meta",
]
