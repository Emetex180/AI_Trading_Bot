"""Safe trade execution module (MT5 order placement).

**This module is the ONLY place that may call ``order_send``.**

Safety contract (hard constraint, must never be relaxed):

* The master switch must be on ⇒ :meth:`Executor.execute` NEVER calls
  ``order_send`` otherwise. It returns a :class:`ExecutionResult` with
  ``executed=False`` and ``reason="auto_trading_disabled"`` so the intent is
  recorded (dashboard / audit trail) but no order reaches the broker.

  The switch is :func:`config.auto_trading_enabled`: the ``AUTO_TRADING``
  baseline from ``.env``, unless a runtime override is set. The dashboard may
  set that override (session-only — it is never written back to ``.env``), which
  makes this gate *operable*, not weaker: it is still a hard gate that no signal,
  no AI output and no code path here can bypass, and it is read fresh on every
  call so a running session obeys it on its next signal.
* Even with the switch on, an order is placed ONLY when **every** gate
  passes: and this is where the override's authority stops — the dashboard
  cannot reach any gate below.
    - the :class:`~trading.signal_engine.Signal` exists and is ``APPROVED``,
    - the signal was deterministically risk-approved (``risk_approved``), and
      the risk manager independently re-checks the geometry (AI can never
      change SL/TP/entry, so this is a tamper check),
    - the symbol resolves through the asset registry (no hardcoded symbols),
    - position size is computed by the risk manager from account equity — never
      from the AI or the signal's own numbers. The broker's own contract
      specification (:mod:`trading.symbol_spec`) converts that dollar risk into
      lots, so the same code is correct for FX, metals, indices and crypto.
* AI is structurally absent from this path: the method accepts a signal and an
  optional risk manager only. There is no ``ai_*`` parameter and no code path
  that consults AI output.

* A persisted global stop overrides every runtime setting. SQLite serializes
  stop changes with the final send gate, and configured portfolio limits are
  checked against verified risk inputs before a submission can be reserved.

Only the private broker helper can send an MT5 order.
"""
from __future__ import annotations

import logging
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from time import monotonic_ns
from uuid import uuid4

from config import Settings, auto_trading_enabled, get_settings, model_enabled
from database.repository import Repository

from . import time_utils as tu
from .execution_trace import ACCEPTED_RETCODES, FILL_RETCODES, ExecutionTrace, observed_positive
from .mt5_client import BOT_ORDER_MAGIC, MT5Client, MT5Error, broker_ticket
from .risk_limits import (ACCOUNT_LIMITS, RiskUnavailable, account_key, configured_limits,
                          evaluate_limits, ny_period_starts, observed_drawdown, validate_limits)
from .risk_manager import RiskManager
from .signal_engine import Signal
from .symbol_spec import (FILLING_FOK, FILLING_IOC, FILLING_RETURN, SymbolSpec,
                          valid_lot_size)

# Legacy Trade.status values. See execution_events for the broker disposition.
EXECUTION_SKIPPED = "SKIPPED"          # gated off (auto-trading disabled, etc.)
EXECUTION_SENT = "SENT"                # legacy status for TRADE_RETCODE_DONE
EXECUTION_FAILED = "FAILED"            # local error or any other reply (including ambiguous ones)

log = logging.getLogger(__name__)
MAX_RISK_DECISION_AGE_SECONDS = 10.0
# Explicit no-fill rejections. Do not release a capacity claim on timeouts,
# partials, placed orders, connection failures or an unfamiliar retcode.
_NO_FILL_RETCODES = frozenset({10004, 10006, 10013, 10014, 10015, 10016, 10017,
                               10018, 10019, 10020, 10021, 10022, 10026, 10027,
                               10030, 10032, 10033, 10034, 10035, 10040, 10042,
                               10043, 10044, 10046})


class _OrderBlocked(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.detail = detail


@dataclass(frozen=True)
class _RiskReservation:
    checked_at: datetime
    broker: MT5Client | None
    account_key: str | None
    claim: str | None
    broker_reference: str | None
    drawdown_limit: float | None = None
    positions_before: tuple = ()


@dataclass(frozen=True)
class _NativeOrderCall:
    """Witness returned only after the actual MT5 binding was invoked."""

    called_at_utc: datetime
    response: object | None = None
    error: str = ""
    requested_price: float | None = None
    called_ns: int | None = None
    replied_at_utc: datetime | None = None
    response_latency_ns: int | None = None


@dataclass(frozen=True)
class ExecutionResult:
    asset: str
    symbol: str | None              # broker symbol resolved from the registry
    direction: str
    signal_fingerprint: str
    entry: float
    sl: float
    tp: float
    lots: float
    status: str                     # EXECUTION_*
    reason: str                     # "" when SENT
    requested_at_utc: datetime
    # Optional paper-forward lifecycle. Broker execution results leave these at
    # their defaults; paper-only executors can mark an intent OPEN for later
    # closed-candle settlement without changing execution status semantics.
    outcome: str = ""
    exit_price: float | None = None
    exit_time_utc: datetime | None = None
    pnl_r: float = 0.0
    bars_held: int = 0
    # Private persistence join; not part of the public execution status schema.
    broker_reference: str | None = None

    def as_dict(self) -> dict:
        d = self.__dict__.copy()
        d.pop("broker_reference")
        d["requested_at_utc"] = self.requested_at_utc.isoformat()
        return d


class Executor:
    """Gate-and-execute approved signals. Never trades when auto-trading is off."""

    def __init__(self, settings: Settings | None = None,
                 risk_manager: RiskManager | None = None,
                 spec: SymbolSpec | None = None, asset=None,
                 *, repo: Repository | None = None, risk_client: MT5Client | None = None):
        self.settings = settings or get_settings()
        self.asset = asset
        self.spec = spec
        self.risk = risk_manager or RiskManager(settings=self.settings, spec=spec)
        self.repo = repo
        self.risk_client = risk_client

    # ------------------------------------------------------------------ #
    # Public entry point
    # ------------------------------------------------------------------ #
    def execute(self, signal: Signal, *, symbol: str | None = None,
                equity: float | None = None, trace: ExecutionTrace | None = None) -> ExecutionResult:
        """Attempt to execute an approved signal through MT5.

        ``symbol`` is the *broker* symbol for the signal's asset (resolved by
        the caller from the asset registry). ``equity`` defaults to the live
        account equity when omitted. ``trace`` is the live scanner's durable
        correlation context and uses the same repository as that scanner.
        """
        now = tu.now_utc()

        # The independent configuration hold can never be reset at runtime.
        if getattr(self.settings, "risk_emergency_stop", False):
            return self._skipped(signal, symbol, 0.0, "emergency_stop_configured", now)

        # ---- Gate 1: hard safety switch ---------------------------------- #
        if not auto_trading_enabled(self.settings):
            return self._skipped(signal, symbol, 0.0, "auto_trading_disabled", now)

        # ---- Gate 2: signal must be fully approved deterministically ------ #
        if signal is None or signal.status != "APPROVED":
            return self._skipped(signal, symbol, 0.0, "signal_not_approved", now)
        if not signal.risk_approved:
            return self._skipped(signal, symbol, 0.0, "signal_not_risk_approved", now)
        if not model_enabled(self.settings, getattr(signal, "model", "MODEL_1"), self.asset):
            return self._skipped(signal, symbol, 0.0, "model_disabled", now)

        # ---- Gate 3: risk manager re-check (tamper guard on SL/TP/entry) -- #
        decision = self.risk.approve(signal.entry, signal.sl, signal.tp, signal.direction)
        if trace is not None:
            with self.repo.risk_transaction():
                self.repo.append_execution_event(trace,
                    "RISK_VALIDATED" if decision.approved else "RISK_REJECTED",
                    reason="" if decision.approved else decision.reason, evidence={"check": "geometry"})
        if not decision.approved:
            return self._skipped(signal, symbol, 0.0, f"risk_recheck:{decision.reason}", now)

        # ---- Gate 4: size from the risk manager, never from elsewhere ----- #
        try:
            lots = self.risk.size_position(equity or 0.0,
                                           signal.entry, signal.sl, signal.direction)
        except (ArithmeticError, TypeError, ValueError):
            lots = 0.0
        if not valid_lot_size(lots):
            return self._skipped(signal, symbol, 0.0, "invalid_lot_size", now)

        if trace is None:
            return self._send(signal, symbol, lots, now)
        return self._send(signal, symbol, lots, now, trace=trace)

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #
    def _send(self, signal: Signal, symbol: str | None, lots: float,
              now: datetime, *, trace: ExecutionTrace | None = None) -> ExecutionResult:
        """Reserve risk capacity, then recheck the stop at the dispatch boundary."""
        if not symbol:
            return self._result(signal, None, lots, EXECUTION_FAILED,
                                "no_broker_symbol", now)
        repo = self.repo
        submitted = None
        try:
            scope = nullcontext(repo) if repo is not None else Repository(settings=self.settings)
            with scope as repo:
                try:
                    reservation = (self._reserve(repo, signal, symbol, lots) if trace is None
                                   else self._reserve(repo, signal, symbol, lots, trace=trace))
                    with repo.risk_transaction():
                        state = (repo.get_risk_state(reservation.account_key)
                                 if reservation.claim else None)
                        if reservation.claim and (state is None or state.capacity_claim != reservation.claim):
                            raise _OrderBlocked("risk_state_unavailable", "submission reservation changed")
                        blocked = self._recheck(repo, signal, reservation)
                        reference = reservation.broker_reference
                        if blocked is None:
                            if trace is not None:
                                repo.append_execution_event(trace, "ELIGIBLE", broker_reference=reference)
                            submitted, response, call = self._submit(signal, symbol, lots, now, reference)
                            if reference or trace is not None:
                                code = getattr(response, "retcode", None)
                                code = code if type(code) is int and 0 <= code <= 2**31 - 1 else None
                                order = broker_ticket(getattr(response, "order", None))
                                deal = broker_ticket(getattr(response, "deal", None))
                                if reference:
                                    submitted = replace(submitted, broker_reference=reference)
                                    repo.update_broker_submission(reference, retcode=code, order_ticket=order,
                                        deal_ticket=deal, rejected=code in _NO_FILL_RETCODES)
                                if trace is not None:
                                    self._trace_dispatch(repo, trace, reference, call,
                                                         submitted, response, code, order, deal)
                            if state is not None and self._capacity_settled(
                                    reservation, response, symbol=symbol, direction=signal.direction, lots=lots):
                                repo.clear_risk_claim(state)
                        else:
                            # This request never entered the MT5 call.
                            if state is not None:
                                repo.clear_risk_claim(state)
                            if reference:
                                repo.update_broker_submission(reference, voided=True)
                    if blocked:
                        raise blocked
                    if state is not None and state.capacity_claim is not None:
                        self._record_risk(repo, signal, "risk_submission_unverified",
                                          f"Retained capacity claim {reservation.claim}; review broker status")
                    return submitted
                except _OrderBlocked as exc:
                    self._record_risk(repo, signal, str(exc), exc.detail)
                    return self._skipped(signal, symbol, lots, str(exc), now)
                except (RiskUnavailable, MT5Error) as exc:
                    self._record_risk(repo, signal, "risk_state_unavailable", str(exc))
                    return self._skipped(signal, symbol, lots, "risk_state_unavailable", now)
                except Exception as exc:
                    self._record_risk(repo, signal, "risk_state_unavailable", type(exc).__name__)
        except Exception as exc:
            log.error("Could not open execution risk store (%s)", type(exc).__name__)
        # A failed write after dispatch does not mean the order was not sent.
        return submitted or self._skipped(signal, symbol, lots, "risk_state_unavailable", now)

    def _submission_block(self, repo, signal) -> str | None:
        stop = repo.get_emergency_stop()
        if stop is not None and stop.active:
            return "emergency_stop_active"
        if getattr(self.settings, "risk_emergency_stop", False):
            return "emergency_stop_configured"
        if not auto_trading_enabled(self.settings):
            return "auto_trading_disabled"
        if not model_enabled(self.settings, signal.model, self.asset):
            return "model_disabled"
        return None

    def _reserve(self, repo, signal, symbol, lots, *, trace=None) -> _RiskReservation:
        limits = configured_limits(self.settings)
        with repo.risk_transaction():
            if reason := self._submission_block(repo, signal):
                raise _OrderBlocked(reason)
            if repo.risk_claims():
                raise _OrderBlocked("risk_submission_unverified", "Outstanding broker capacity claim")
            validate_limits(limits)
            # Validate the exact sized lots before charging a model slot,
            # holding account capacity, or preparing a broker reference.
            if self.spec is None:
                raise _OrderBlocked("broker_volume_limits_unavailable")
            if reason := self.spec.order_volume_rejection(symbol, lots):
                raise _OrderBlocked(reason)
            broker = None
            reconcile = getattr(self.settings, "broker_reconciliation_enabled", False)
            if reconcile or any(limits[name] is not None for name in ACCOUNT_LIMITS):
                # This wrapper reads the connected terminal; it never initializes
                # a second session or runs from the Flask request thread.
                broker = self.risk_client or MT5Client(self.settings)
            checked_at = tu.now_utc()
            breaches, key, positions = evaluate_limits(limits, repo, broker, signal, symbol=symbol,
                lots=lots, entry=self._broker_price(signal.entry), sl=self._broker_price(signal.sl),
                now=checked_at)
            claim = reference = None
            if not breaches:
                if reconcile:
                    key = key or account_key(broker.account_info())
                    reference = "ICT#" + uuid4().hex[:26]
                    repo.prepare_broker_submission(reference=reference, account_key=key,
                        fingerprint=signal.fingerprint(), symbol=symbol, direction=signal.direction,
                        requested_volume=lots, prepared_at_utc=checked_at)
                if limits["open_positions"] is not None or limits["concurrent_exposure"] is not None:
                    claim = uuid4().hex
                    row = repo.get_risk_state(key, create=True)
                    row.capacity_claim = claim
                    row.claim_at_utc = checked_at
                    row.claim_fingerprint = signal.fingerprint()
                # Charge the daily model budget before dispatch. A crash or
                # ambiguous broker reply cannot give the slot back.
                repo.reserve_model_submission(signal.model, signal.fingerprint(), checked_at)
                if trace is not None:
                    repo.append_execution_event(trace, "SUBMISSION_PREPARED", broker_reference=reference,
                        evidence={"symbol": symbol, "requested_volume": lots})
        if breaches:
            codes = ",".join(item.limit for item in breaches)
            raise _OrderBlocked(f"risk_limit:{codes}", "; ".join(item.detail for item in breaches))
        return _RiskReservation(checked_at, broker, key, claim, reference,
                                drawdown_limit=limits["drawdown"], positions_before=positions)

    def _recheck(self, repo, signal, reservation) -> _OrderBlocked | None:
        limit = reservation.drawdown_limit
        try:
            account = None
            if reservation.broker is not None:
                account = reservation.broker.account_info()
                if account_key(account) != reservation.account_key:
                    return _OrderBlocked("risk_state_unavailable", "Broker account changed")
            now = tu.now_utc()
            age = (now - reservation.checked_at).total_seconds()
            if (not 0 <= age <= MAX_RISK_DECISION_AGE_SECONDS
                    or ny_period_starts(now) != ny_period_starts(reservation.checked_at)):
                return _OrderBlocked("risk_state_unavailable", "Risk decision expired before dispatch")
            drawdown = observed_drawdown(repo, account) if limit is not None else None
        except Exception as exc:
            return _OrderBlocked("risk_state_unavailable", f"Account verification failed ({type(exc).__name__})")
        if not reservation.claim and repo.risk_claims():
            return _OrderBlocked("risk_submission_unverified", "Outstanding broker capacity claim")
        if reason := self._submission_block(repo, signal):
            return _OrderBlocked(reason)
        if drawdown is not None and drawdown >= limit:
            return _OrderBlocked("risk_limit:drawdown", f"drawdown={drawdown:.8g}, limit={limit:.8g}")
        return None

    @staticmethod
    def _trace_dispatch(repo, trace, reference, call, result, response, code, order, deal) -> None:
        if call is None:
            # Injected adapters can return a legacy result without running the
            # native binding. Do not manufacture either an invocation or reply.
            if response is not None:
                repo.append_execution_event(trace, "EXECUTION_UNCERTAIN", broker_reference=reference,
                                            reason="native_invocation_not_observed")
            else:
                repo.append_execution_event(trace, "EXECUTION_FAILED", broker_reference=reference,
                                            reason=result.reason)
            return

        submitted = {}
        if (price := observed_positive(call.requested_price)) is not None:
            submitted["requested_price"] = price
        if trace.started_ns is not None and call.called_ns is not None:
            elapsed = call.called_ns - trace.started_ns
            if elapsed >= 0:
                submitted["submission_latency_ns"] = elapsed
        repo.append_execution_event(trace, "ORDER_SUBMITTED", occurred_at_utc=call.called_at_utc,
                                    broker_reference=reference, evidence=submitted)

        replied_at = call.replied_at_utc or tu.now_utc()
        evidence = {"source": "order_send", "retcode": code, "order_ticket": order, "deal_ticket": deal}

        def note(stage, *, reason="", subject="", observed=evidence):
            repo.append_execution_event(trace, stage, occurred_at_utc=replied_at, reason=reason,
                broker_reference=reference, evidence=observed, subject=subject)

        if response is not None:
            reply = dict(evidence)
            duration = call.response_latency_ns
            if duration is not None and duration >= 0:
                reply["response_latency_ns"] = duration
            if code in FILL_RETCODES and deal is not None:
                for name in ("price", "volume"):
                    if (value := observed_positive(getattr(response, name, None))) is not None:
                        reply[f"reported_fill_{name}"] = value
            note("BROKER_RESPONSE", observed=reply)
        if code in ACCEPTED_RETCODES:
            note("ACCEPTED", subject="acceptance")
        elif code in _NO_FILL_RETCODES and deal is None:
            note("EXECUTION_FAILED", reason=result.reason, subject="broker_rejection")
        elif response is None:
            reason = result.reason if result.reason.startswith("order_send_error:") else "broker_response_missing"
            note("EXECUTION_UNCERTAIN", reason=reason)
        else:
            note("EXECUTION_UNCERTAIN", reason=f"broker_disposition_unverified:{code}")

    def _submit(self, signal, symbol, lots, now, reference=None):
        call, error = None, ""
        try:
            if reference:
                response = self._order_send(symbol, signal, lots, broker_reference=reference)
            else:
                response = self._order_send(symbol, signal, lots)
            if isinstance(response, _NativeOrderCall):
                call = response
                error, response = call.error, call.response
        except Exception as exc:
            error, response = f"order_send_error:{type(exc).__name__}", None
        if error:
            return self._result(signal, symbol, lots, EXECUTION_FAILED, error, now), response, call
        code = getattr(response, "retcode", "?")
        if code != 10009:  # TRADE_RETCODE_DONE
            return self._result(signal, symbol, lots, EXECUTION_FAILED,
                                f"broker_rejected:{code}", now), response, call
        return self._result(signal, symbol, lots, EXECUTION_SENT, "", now), response, call

    @staticmethod
    def _capacity_settled(reservation, response, *, symbol: str, direction: str, lots: float) -> bool:
        code = getattr(response, "retcode", None)
        if type(code) is not int:
            return False
        deal = getattr(response, "deal", None)
        if code in _NO_FILL_RETCODES:
            # A nonzero deal contradicts a no-fill code. Keep the claim even
            # if that ticket cannot yet be verified in broker history.
            return deal is None or (type(deal) is int and deal == 0)
        if code != 10009:
            return False
        order = getattr(response, "order", None)
        if broker_ticket(order) is None or broker_ticket(deal) is None:
            return False
        try:
            broker = reservation.broker
            return (account_key(broker.account_info()) == reservation.account_key
                    and broker.submission_in_capacity_view(
                        order, deal, symbol=symbol, direction=direction, lots=lots,
                        positions_before=reservation.positions_before)
                    and account_key(broker.account_info()) == reservation.account_key)
        except Exception:
            return False

    def _record_risk(self, repo, signal, reason: str, detail: str = "") -> None:
        if reason in {"auto_trading_disabled", "model_disabled"}:
            return
        message = f"{signal.model} {signal.asset} {signal.direction} {signal.fingerprint()}: {reason}"
        if detail:
            message += f" ({detail})"
        cfg = self.settings
        alert_key = (reason if reason.startswith("risk_limit:") and getattr(cfg, "risk_telegram_alerts", False)
                     and cfg.telegram_enabled and cfg.telegram_bot_token and cfg.telegram_chat_id else None)
        try:
            notify = repo.record_risk_block(message, alert_key=alert_key)
        except Exception as exc:
            log.error("Could not record execution risk event: %s (%s)", reason, type(exc).__name__)
            return
        if notify:
            try:
                from notifications.telegram import TelegramNotifier

                sent = TelegramNotifier(settings=cfg).send_operator_alert(
                    f"Automatic order blocked by risk controls: {alert_key}.")
                if not sent.ok:
                    log.warning("Risk alert did not reach Telegram")
            except Exception:
                log.warning("Risk alert did not reach Telegram")

    def _broker_price(self, value: float) -> float:
        digits = self.spec.digits if self.spec is not None else 0
        return round(float(value), digits) if digits > 0 else float(value)

    def _order_send(self, symbol: str, signal: Signal, lots: float, *,
                    broker_reference: str | None = None) -> _NativeOrderCall:
        """The only order_send call in the codebase.

        Imported lazily so tests never need a live terminal.
        """
        import MetaTrader5 as mt5  # type: ignore

        spec = self.spec
        order_type = mt5.ORDER_TYPE_BUY if signal.direction == "buy" else mt5.ORDER_TYPE_SELL
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(lots),
            "type": order_type,
            "price": self._broker_price(signal.entry),
            "sl": self._broker_price(signal.sl),
            "tp": self._broker_price(signal.tp),
            "deviation": int(self.settings.order_deviation),
            "magic": BOT_ORDER_MAGIC,
            "comment": broker_reference or f"ICT {signal.direction} {signal.asset}",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._filling_mode(mt5, spec),
        }
        order_send = mt5.order_send
        if not callable(order_send):
            raise TypeError("MT5 order_send is unavailable")
        requested_price = request["price"]
        called_at = tu.now_utc()
        called_ns = monotonic_ns()
        try:
            response = order_send(request)
        except Exception as exc:
            return _NativeOrderCall(called_at, error=f"order_send_error:{type(exc).__name__}",
                                    requested_price=requested_price, called_ns=called_ns)
        latency = monotonic_ns() - called_ns if response is not None else None
        return _NativeOrderCall(called_at, response=response, requested_price=requested_price,
                                called_ns=called_ns, replied_at_utc=tu.now_utc() if response is not None else None,
                                response_latency_ns=latency)

    @staticmethod
    def _filling_mode(mt5, spec: SymbolSpec | None) -> int:
        """The symbol's allowed filling mode, defaulting to IOC.

        Brokers differ (many FX/gold symbols reject IOC), so the broker's own
        ``filling_mode`` wins when it is known and recognised.
        """
        mode = getattr(spec, "filling_mode", None)
        return {
            FILLING_FOK: mt5.ORDER_FILLING_FOK,
            FILLING_IOC: mt5.ORDER_FILLING_IOC,
            FILLING_RETURN: mt5.ORDER_FILLING_RETURN,
        }.get(mode, mt5.ORDER_FILLING_IOC)

    # ------------------------------------------------------------------ #
    # Result builders
    # ------------------------------------------------------------------ #
    def _skipped(self, signal: Signal | None, symbol: str | None, lots: float,
                 reason: str, now: datetime) -> ExecutionResult:
        if signal is None:
            raise ValueError("execute() requires a signal (never None when gating)")
        return self._result(signal, symbol, lots, EXECUTION_SKIPPED, reason, now)

    def _result(self, signal: Signal, symbol: str | None, lots: float,
                status: str, reason: str, now: datetime) -> ExecutionResult:
        return ExecutionResult(
            asset=signal.asset,
            symbol=symbol,
            direction=signal.direction,
            signal_fingerprint=signal.fingerprint(),
            entry=signal.entry,
            sl=signal.sl,
            tp=signal.tp,
            lots=lots,
            status=status,
            reason=reason,
            requested_at_utc=now,
        )
