"""Per-asset live scanner.

An :class:`AssetScanner` owns one asset's ICT engine and routes every approved
signal through the full read-only pipeline, in order:

1. In-process dedupe (:class:`RecentSignals`) and DB fingerprint dedupe.
2. Persist the signal.
3. Telegram ALERT-ONLY broadcast (no-op when disabled).
4. Non-blocking intelligence-analysis enqueue (Task 5): a bounded queue
   hand-off only — the scanner never waits for, or runs, the analysis.
5. Safe execution attempt via :class:`trading.executor.Executor` — a no-op that
   records ``SKIPPED`` whenever AUTO_TRADING is off.

The legacy inline AI overlay that used to sit between persist and Telegram
ran synchronously on this path; it is retired here (Phase 3 Task 5). The
``analyzer`` constructor parameter is still accepted for injection
compatibility but is no longer invoked by the scanner.

Warm-up is a replay of historical *closed* M1 candles through the engine with
any signals they would have emitted **discarded** — this advances the engine's
episode state to "now" without re-alerting stale setups. Signals that form
*after* warm-up are handled normally. Restart safety: fingerprints are unique
in the DB, so a signal can never be alerted or executed twice.

Visibility: the engine's decision log (``[US100] ...`` lines — purge found,
CISD confirmed, FVG formed, and *why* a candidate was rejected) is routed to
the same two sinks as everything else here — the console stream and the
persisted event log — and :meth:`setup_states` exposes the per-symbol setup
state machine for the dashboard. Both are read-only views of the engine; neither
can influence a decision.

All downstream collaborators are injectable so the scanner is fully testable
without MT5, Telegram or an LLM. ``equity_provider`` supplies live account
equity to the executor when auto-trading is on.
"""
from __future__ import annotations

from typing import Callable

from config import Settings, get_settings, model_enabled
from trading.asset_manager import Asset
from trading.bars import Candle
from trading.executor import Executor
from trading.signal_engine import RecentSignals, Signal
from trading.strategy import ICTStrategy

from ai.analyzer import AiAnalyzer, apply_ai
from database.repository import Repository
from notifications.telegram import TelegramNotifier


class AssetScanner:
    """Run one asset through the ICT strategy + downstream pipeline."""

    def __init__(self, asset: Asset, *, settings: Settings | None = None,
                 engine: ICTStrategy | None = None,
                 repo: Repository | None = None,
                 analyzer: AiAnalyzer | None = None,
                 notifier: TelegramNotifier | None = None,
                 executor: Executor | None = None,
                 dedupe: RecentSignals | None = None,
                 symbol: str | None = None,
                 on_event: Callable[[str], None] | None = None,
                 equity_provider: Callable[[], float] | None = None,
                 analysis_enqueue: Callable[[dict], bool] | None = None):
        cfg = settings or get_settings()
        self.asset = asset
        self.settings = cfg
        self.symbol = symbol or asset.broker_symbol
        self.equity_provider = equity_provider
        self.on_event = on_event
        self.repo = repo or Repository(settings=cfg)
        # Constructed after the repo so the engine's decision log can reach the
        # event log from the very first candle. An injected engine keeps its own
        # sink — the caller owns how it was built.
        self.engine = engine or ICTStrategy(asset, settings=cfg,
                                            log=self._strategy_log)
        self.analyzer = analyzer or AiAnalyzer(settings=cfg)
        #: Task 5 async-analysis hand-off (runner-owned bounded queue).
        #: ``None`` in every non-intelligence context: no queue, no analysis,
        #: and the pipeline behaves exactly as it did before Phase 3.
        self.analysis_enqueue = analysis_enqueue
        self.notifier = notifier or TelegramNotifier(settings=cfg)
        self.executor = executor or Executor(settings=cfg, spec=getattr(asset, "spec", None),
                                             asset=asset)
        if isinstance(self.executor, Executor) and self.executor.repo is None:
            # Models 2/3 inject the same Executor with their own strategy wiring.
            self.executor.repo = self.repo
        # Only the production shared Executor makes live broker statements.
        # Keep the injected, observation-only and paper executors' interfaces.
        self._trace_execution = type(self.executor) is Executor
        self.dedupe = dedupe or RecentSignals()
        self.processed = 0

    # ------------------------------------------------------------------ #
    # Warm-up / live stepping
    # ------------------------------------------------------------------ #
    def warm(self, candles: list[Candle]) -> None:
        """Replay historical closed M1 candles to advance engine state to 'now'.

        Signals emitted during warm-up are intentionally discarded: they
        represent setups that fired before this process attached, and re-alerting
        them would spam stale entries. Fingerprint dedupe still protects against
        double-alerting if a warm-up replay overlaps a live boundary.
        """
        for candle in candles:
            self.engine.feed(candle)

    def step(self, candles: list[Candle]) -> int:
        """Feed newly closed M1 candles; return how many signals were handled."""
        handled = 0
        for candle in sorted(candles, key=lambda c: c.t_utc):
            for signal in self.engine.feed(candle):
                if self._on_signal(signal):
                    handled += 1
        return handled

    def feed_new(self, candles: list[Candle]) -> int:
        """Like :meth:`step` but filters to candles after the engine's last one.

        Broker polls can return the same closed bars repeatedly; this keeps the
        scanner strictly forward-moving and avoids re-processing duplicates.
        """
        last = self.engine.stream.last_m1()
        new = [c for c in candles
               if last is None or c.t_utc > last.t_utc]
        return self.step(new)

    # ------------------------------------------------------------------ #
    # Pipeline
    # ------------------------------------------------------------------ #
    def _on_signal(self, signal: Signal) -> bool:
        """Route one *approved* signal through the pipeline. Returns True if new."""
        if signal.status != "APPROVED":
            if self._trace_execution:
                self.repo.start_execution_trace(signal, block_reason="signal_not_approved")
            return False
        if not model_enabled(self.settings, getattr(signal, "model", "MODEL_1"), self.asset):
            if self._trace_execution:
                self.repo.start_execution_trace(signal, block_reason="model_disabled")
            return False
        if self.dedupe.is_duplicate(signal):
            return False

        trace = None
        if self._trace_execution:
            admission = self.repo.start_execution_trace(signal, reject_duplicate=True)
            if admission is None:
                return False
            row, trace = admission
        else:
            row = self.repo.save_signal(signal)      # idempotent on fingerprint

        phase = "before_execution"
        trace_args = {"trace": trace} if trace is not None else {}
        try:
            # ALERT ONLY broadcast. No legacy ai_* fields are populated here:
            # the Task 5 analysis runs later, on the intelligence worker.
            # Task 8 (A+B): when intelligence is enabled the alert carries the
            # deterministic bulletin + pending line (in-memory cache only —
            # no DB query on this path); the worker edits this same message
            # when the analysis completes. Disabled intelligence renders the
            # exact legacy layout.
            intel_on = bool(getattr(self.settings, "intelligence_enabled", False))
            bulletin = None
            if intel_on:
                try:
                    from market_intelligence.bulletin import bulletin_cache
                    bulletin = bulletin_cache.bulletin_for(
                        getattr(signal, "asset", "") or "")
                except Exception:
                    bulletin = None
                signal._intel_bulletin = bulletin
                signal._intel_pending = True
            send_result = self.notifier.send_signal(signal)

            # Telegram message-id durability (Task 8): capture ids, append
            # the journal line, then enqueue — all BEFORE the executor, all
            # non-blocking and exception-isolated (architecture §4.2). The
            # journal is the backstop if this process dies before the
            # worker claims the job; the payload carries the same refs.
            telegram_refs = {}
            if intel_on:
                try:
                    message_id = getattr(send_result, "message_id", None)
                    mirror_id = getattr(send_result, "mirror_message_id", None)
                    if message_id is not None:
                        telegram_refs["chat"] = int(message_id)
                    if mirror_id is not None:
                        telegram_refs["channel"] = int(mirror_id)
                except Exception:
                    telegram_refs = {}
                if telegram_refs:
                    try:
                        from market_intelligence.journal import (
                            append_record, journal_path, make_record)
                        fingerprint = getattr(row, "fingerprint", None) \
                            or signal.fingerprint()
                        appended = append_record(journal_path(self.settings),
                                                 make_record(
                                                     fingerprint,
                                                     getattr(row, "id", None),
                                                     telegram_refs))
                        if not appended:
                            self._emit("[scan] intelligence journal append failed "
                                       "(payload path still active)")
                    except Exception:
                        pass  # payload path remains; never block execution

            # Async intelligence enqueue: bounded, non-blocking, and placed
            # BEFORE the executor so an executor failure can never lose the
            # job (architecture §4.2). Any failure here is swallowed — the
            # deterministic/execution path must never wait on intelligence.
            self._enqueue_analysis(row, signal, telegram_refs=telegram_refs,
                                   bulletin=bulletin)

            equity = self.equity_provider() if self.equity_provider is not None else None
            phase = "executor"
            result = self.executor.execute(signal, symbol=self.symbol, equity=equity, **trace_args)
        except Exception as exc:
            if trace is not None:
                try:
                    with self.repo.risk_transaction():
                        self.repo.append_execution_event(trace,
                            "EXECUTION_FAILED" if phase == "before_execution" else "EXECUTOR_ERROR",
                            reason=f"{phase}:{type(exc).__name__}")
                except Exception:
                    self._emit("[scan] Could not persist the execution pipeline error")
            raise

        self.repo.save_trade(result, signal_id=row.id if row is not None else None, **trace_args)

        self.dedupe.mark(signal)
        self.processed += 1
        return True

    def _enqueue_analysis(self, row, signal, *, telegram_refs=None,
                          bulletin=None) -> None:
        """Hand one persisted signal to the intelligence worker. Never blocks,
        never raises, never touches the DB (architecture §4.2): the payload is
        plain in-memory data, including a candle snapshot copied out of the
        scanner-owned stream for later volatility evidence. The worker owns
        every subsequent database write."""
        if self.analysis_enqueue is None:
            return
        try:
            candles = {}
            try:
                from market_intelligence.volatility import snapshot_from_stream
                candles = snapshot_from_stream(self.engine.stream)
            except Exception:
                candles = {}
            fingerprint = getattr(row, "fingerprint", None) or signal.fingerprint()
            self.analysis_enqueue({
                "signal_id": getattr(row, "id", None),
                "fingerprint": fingerprint,
                "asset": getattr(signal, "asset", "") or getattr(row, "asset", ""),
                "model": getattr(signal, "model", "") or getattr(row, "model", ""),
                "direction": getattr(signal, "direction", ""),
                "entry_time_utc": getattr(signal, "entry_time_utc", None),
                "candles": candles,
                # Task 8: refs + the exact bulletin text used in the sent
                # alert, so the worker's edit preserves both destinations.
                "telegram_message_ids": dict(telegram_refs or {}),
                "bulletin": bulletin,
            })
        except Exception:
            pass  # intelligence is advisory; the trade path proceeds regardless

    # ------------------------------------------------------------------ #
    # Strategy visibility (read-only)
    # ------------------------------------------------------------------ #
    def setup_states(self) -> dict[str, str]:
        """The per-direction setup state machine for this asset.

        Returns e.g. ``{"buy": "WAITING_FOR_FVG_RETRACE", "sell": "NO_SETUP"}``.
        Read-only: it reports what the engine decided, and gives the dashboard
        the same view the log lines describe.
        """
        try:
            return self.engine.states()
        except Exception:  # a fake or half-built engine must not break a poll
            return {}

    def _strategy_log(self, message: str) -> None:
        """One engine decision line, to the console and the event log.

        The engine already prefixes the symbol (``[US100] ...``); the console
        gets the scanner's own ``[scan]`` tag so a decision line is attributable
        to the session that produced it.
        """
        self._emit(f"[scan] {message}")
        self._log_event("INFO", "strategy", message)

    def _emit(self, message: str) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(message)
        except Exception:  # a broken console must not stop a session
            pass

    def _log_event(self, level: str, source: str, message: str) -> None:
        try:
            self.repo.log_event(level, source, message)
        except Exception:  # logging must never take down a session
            pass

    # ------------------------------------------------------------------ #
    def last_candle_time_utc(self):
        last = self.engine.stream.last_m1()
        return last.t_utc if last is not None else None
