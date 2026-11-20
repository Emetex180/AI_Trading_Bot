"""Model 2 observation scanner; the existing shared pipeline is unchanged.

Q03/Q11 hard-block all entry routes at the engine, pipeline and executor
boundaries. V2 SystemEvent snapshots retain consumption and observation locks,
not executable pending orders. No historic signal, quote or master override can
turn unresolved observations into live execution. No schema change is needed.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta

from config import Settings, get_settings
from trading import time_utils as tu
from trading.asset_manager import Asset
from trading import model2_sessions as m2
from trading.executor import Executor
from trading.model2 import MODEL_2, Model2Strategy, model_meta
from trading.model2_policy import execution_blockers

from scanner import AssetScanner


class _Model2Executor(Executor):
    """Keep the shared hard switch/order funnel; guard delayed Model 2 sends."""

    def _send(self, signal, symbol, lots, now):
        # Analysis/notification may have delayed the pipeline after the trigger.
        # Never submit a historical entry or carry it across the session close.
        now = tu.now_utc()
        ny = tu.utc_to_ny(now)
        max_age = max(5.0, 2 * self.settings.scanner_poll_interval_ms / 1000.0)
        if model_meta(signal).get("entry_basis") != "live_quote":
            return self._skipped(signal, symbol, lots, "model2_requires_live_quote", now)
        if (ny.date() != signal.entry_time_ny.date()
                or not signal.session_primary
                or m2.session_key_at(ny) != signal.session_primary):
            return self._skipped(signal, symbol, lots, "model2_session_expired", now)
        if not 0 <= (now - signal.entry_time_utc).total_seconds() <= max_age:
            return self._skipped(signal, symbol, lots, "model2_quote_expired", now)
        if execution_blockers():
            return self._skipped(signal, symbol, lots, "model2_unresolved_Q03_Q11", now)
        return super()._send(signal, symbol, lots, now)


class Model2Scanner(AssetScanner):
    """Run one asset through the Model 2 engine and the shared pipeline."""

    #: The model this scanner speaks for. Read by the live loop and the
    #: dashboard so a published setup table can say which engine produced it.
    MODEL = MODEL_2

    def __init__(self, asset: Asset, *, settings: Settings | None = None,
                 engine: Model2Strategy | None = None,
                 live_quotes: bool = False, **kwargs):
        cfg = settings or get_settings()
        default_executor = kwargs.get("executor") is None
        if default_executor:
            kwargs["executor"] = _Model2Executor(settings=cfg, spec=getattr(asset, "spec", None),
                                                 asset=asset)
        # ``log=self._strategy_log`` is only needed when this class builds the
        # engine itself: it routes the engine's decision lines to the console and
        # the event log, exactly as the parent does for Model 1. A caller who
        # injects an engine owns how that engine was built, so nothing is
        # overridden here.
        super().__init__(
            asset,
            settings=cfg,
            engine=engine or Model2Strategy(asset, settings=cfg,
                                            log=self._strategy_log),
            **kwargs,
        )
        self.live_quotes = live_quotes
        self.engine.quote_entries = live_quotes
        if default_executor and hasattr(self.engine, "risk"):
            # Same per-asset policy/normalization at signal and execution gates.
            self.executor.risk = self.engine.risk
        identity = f"{asset.name}|{self.symbol}"
        self._state_source = "m2_consumed:" + hashlib.sha256(identity.encode()).hexdigest()[:24]
        self._saved_state = ""
        self._state_signature = ""
        self._held = False
        if hasattr(self.engine, "restore_consumption"):
            rows = self.repo.recent_events_by_source(self._state_source, limit=1)
            if rows:
                snapshot = json.loads(rows[0].message)
                self.engine.restore_consumption(snapshot)
                self._saved_state = rows[0].message
                self._state_signature = json.dumps(
                    {key: value for key, value in snapshot.items() if key != "as_of_utc"},
                    sort_keys=True, allow_nan=False)

    def _persist_consumption(self) -> None:
        if not hasattr(self.engine, "consumption_state"):
            return
        snapshot = self.engine.consumption_state()
        semantic = {key: value for key, value in snapshot.items() if key != "as_of_utc"}
        signature = json.dumps(semantic, sort_keys=True, allow_nan=False)
        if signature != self._state_signature:
            state = json.dumps(snapshot, sort_keys=True, allow_nan=False)
            # Persist semantic transitions, not every wall-clock/quote tick.
            # On failure the model remains locally held even for standalone use.
            try:
                self.repo.log_event("INFO", self._state_source, state)
            except Exception:
                self._held = True
                raise
            self._saved_state = state
            self._state_signature = signature

    def warm(self, candles: list) -> None:
        self.engine.warm(candles)
        self._persist_consumption()

    def step(self, candles: list) -> int:
        if self._held:
            return 0
        handled = 0
        for candle in sorted(candles, key=lambda c: c.t_utc):
            signals = self.engine.feed(candle)
            self._persist_consumption()
            # Closed-bar replay keeps state causal, but is not a market order
            # at an invented historical fill. Live orders require a live quote.
            if not self.live_quotes:
                handled += sum(bool(self._on_signal(sig)) for sig in signals)
        return handled

    def expire_at(self, t_utc: datetime) -> None:
        if self._held:
            return
        try:
            self.engine.expire_at(t_utc)
        except Exception:
            # The runner calls this outside its per-model catch. Never let a
            # Model 2 callback failure terminate Model 1 or the shared worker.
            self._held = True
            self._emit("[M2] held: clock callback failed")

    def feed_quote(self, quote: dict, *, now_utc: datetime | None = None) -> int:
        if not self.live_quotes or self._held:
            return 0
        now = now_utc or tu.now_utc()
        self.expire_at(now)
        if self._held:
            return 0
        stamp = quote.get("time_utc")
        last = self.engine.stream.last_m1()
        max_age = max(5.0, 2 * self.settings.scanner_poll_interval_ms / 1000.0)
        # Missing, stale, future or unsynchronised quotes cannot authorize an
        # entry. The runner has already converted broker timestamps to real UTC.
        if (not isinstance(stamp, datetime) or last is None
                or not 0 <= (now - stamp).total_seconds() <= max_age
                or not last.t_utc + timedelta(minutes=1) <= stamp
                or (stamp - last.t_utc).total_seconds() > 90):
            return 0
        try:
            bid, ask = float(quote["bid"]), float(quote["ask"])
        except (KeyError, TypeError, ValueError):
            return 0
        signals = self.engine.feed_quote(t_utc=stamp, bid=bid, ask=ask)
        self._persist_consumption()
        return sum(bool(self._on_signal(sig)) for sig in signals)

    def _on_signal(self, signal) -> bool:
        # Independent of engine/config/metadata and injected executors: no
        # unresolved Model 2 route reaches persistence, alerts, or order sizing.
        if self._held or execution_blockers():
            return False
        # The parent's insert is idempotent, but it still sends alerts/orders
        # for an existing row. Close that restart gap for Model 2 only.
        if self.repo.fingerprint_exists(signal.fingerprint()):
            return False
        return super()._on_signal(signal)

    @property
    def model(self) -> str:
        """``"MODEL_2"`` — this scanner's engine, not the parent's."""
        return self.MODEL

    def liquidity_log(self) -> list[str]:
        """The session levels currently driving this asset, for diagnostics.

        Read-only, and never consulted by a decision — it exists so an operator
        can see *what* the engine is watching without reading the database.
        Returns ``"<label> <price>"`` lines, newest session first.
        """
        try:
            return [f"{lvl.label} {lvl.price}"
                    for lvl in self.engine.session_levels()]
        except Exception:  # a half-built engine must not break a poll
            return []
