"""Live paper-forward scanner for the active simplified Model 2.

It reuses the shared scanner, repository, AI advisory, notifications, market-data
poll and dashboard contracts. Its executor is structurally unable to reach MT5
``order_send`` even if the global auto-trading switch is enabled.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta

from config import Settings, get_settings
from scanner import AssetScanner
from trading import time_utils as tu
from trading.asset_manager import Asset
from trading.executor import Executor
from trading.model2_simple import SimplifiedModel2Strategy


class Model2PaperExecutor(Executor):
    """Record a skipped paper intent; never invoke the broker funnel."""

    REASON = "model2_paper_forward_test_no_broker_order"

    def execute(self, signal, *, symbol=None, equity=None):
        return self._skipped(signal, symbol, 0.0, self.REASON, tu.now_utc())

    def _send(self, signal, symbol, lots, now):
        return self._skipped(signal, symbol, 0.0, self.REASON, now)

    def _order_send(self, symbol, signal, lots):  # pragma: no cover - safety sentinel
        raise AssertionError("Model 2 paper executor cannot call broker order_send")


class Model2PaperScanner(AssetScanner):
    """Simplified Model 2 on the shared live feed with independent paper state."""

    MODEL = "MODEL_2"

    def __init__(self, asset: Asset, *, settings: Settings | None = None,
                 engine: SimplifiedModel2Strategy | None = None,
                 executor: Model2PaperExecutor | None = None,
                 live_quotes: bool = True, **kwargs):
        cfg = settings or get_settings()
        if executor is not None and not isinstance(executor, Model2PaperExecutor):
            raise ValueError("Model 2 paper scanner requires the non-broker executor")
        paper_executor = executor or Model2PaperExecutor(
            settings=cfg, spec=getattr(asset, "spec", None), asset=asset)
        strategy = engine or SimplifiedModel2Strategy(
            asset, settings=cfg, quote_entries=live_quotes)
        super().__init__(asset, settings=cfg, engine=strategy,
                         executor=paper_executor, **kwargs)
        self.live_quotes = live_quotes
        identity = f"{asset.name}|{self.symbol}|MODEL2_SIMPLE_PAPER"
        self._state_source = "m2_simple_paper_state:" + hashlib.sha256(
            identity.encode()).hexdigest()[:24]
        self._state_signature = ""
        rows = self.repo.recent_events_by_source(self._state_source, limit=1)
        if rows:
            snapshot = json.loads(rows[0].message)
            self.engine.restore_consumption(snapshot)
            self._state_signature = self._semantic_signature(snapshot)

    @staticmethod
    def _semantic_signature(snapshot: dict) -> str:
        return json.dumps(
            {key: value for key, value in snapshot.items() if key != "as_of_utc"},
            sort_keys=True, allow_nan=False)

    def _persist_paper_state(self) -> None:
        snapshot = self.engine.consumption_state()
        signature = self._semantic_signature(snapshot)
        if signature == self._state_signature:
            return
        self.repo.log_event(
            "INFO", self._state_source,
            json.dumps(snapshot, sort_keys=True, allow_nan=False))
        self._state_signature = signature

    def warm(self, candles) -> None:
        super().warm(candles)
        self._persist_paper_state()

    def step(self, candles) -> int:
        handled = super().step(candles)
        self._persist_paper_state()
        return handled

    def feed_quote(self, quote: dict, *, now_utc: datetime | None = None) -> int:
        if not self.live_quotes:
            return 0
        now = now_utc or tu.now_utc()
        stamp = quote.get("time_utc")
        last = self.engine.stream.last_m1()
        max_age = max(5.0, 2 * self.settings.scanner_poll_interval_ms / 1000.0)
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
        handled = sum(bool(self._on_signal(signal)) for signal in signals)
        self._persist_paper_state()
        return handled

    @property
    def model(self) -> str:
        return self.MODEL


__all__ = ["Model2PaperExecutor", "Model2PaperScanner"]
