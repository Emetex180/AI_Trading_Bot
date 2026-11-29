"""Live Model 2 scanner using the shared MT5 execution funnel.

The strategy remains the active M15 purge -> M5 CISD -> M1 FVG model. This
module only replaces the former paper-only executor boundary: approved signals
flow through :class:`trading.executor.Executor`, which still requires both the
global AUTO_TRADING switch and MODEL_2_ENABLED before it can call order_send.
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
from trading.model2 import Model2RiskManager
from trading.model2_simple import SimplifiedModel2Strategy


class Model2LiveScanner(AssetScanner):
    """Model 2 on the shared live feed with independent strategy state."""

    MODEL = "MODEL_2"

    def __init__(self, asset: Asset, *, settings: Settings | None = None,
                 engine: SimplifiedModel2Strategy | None = None,
                 executor: Executor | None = None,
                 live_quotes: bool = True, **kwargs):
        cfg = settings or get_settings()
        strategy = engine or SimplifiedModel2Strategy(
            asset, settings=cfg, quote_entries=live_quotes)
        shared_executor = executor or Executor(
            settings=cfg, spec=getattr(asset, "spec", None), asset=asset,
            risk_manager=Model2RiskManager(settings=cfg, spec=asset.spec))
        super().__init__(asset, settings=cfg, engine=strategy,
                         executor=shared_executor, **kwargs)
        self.live_quotes = live_quotes
        identity = f"{asset.name}|{self.symbol}|MODEL2_SIMPLE"
        self._state_source = "m2_simple_state:" + hashlib.sha256(
            identity.encode()).hexdigest()[:24]
        legacy_identity = f"{asset.name}|{self.symbol}|MODEL2_SIMPLE_PAPER"
        legacy_source = "m2_simple_paper_state:" + hashlib.sha256(
            legacy_identity.encode()).hexdigest()[:24]
        self._state_signature = ""
        rows = self.repo.recent_events_by_source(self._state_source, limit=1)
        restored_legacy = False
        if not rows:
            rows = self.repo.recent_events_by_source(legacy_source, limit=1)
            restored_legacy = bool(rows)
        if rows:
            snapshot = json.loads(rows[0].message)
            self.engine.restore_consumption(snapshot)
            # Force one write under the generic live-state key when upgrading from
            # the former paper scanner, preserving spent levels across deployment.
            if not restored_legacy:
                self._state_signature = self._semantic_signature(snapshot)

    @staticmethod
    def _semantic_signature(snapshot: dict) -> str:
        return json.dumps(
            {key: value for key, value in snapshot.items() if key != "as_of_utc"},
            sort_keys=True, allow_nan=False)

    def _persist_state(self) -> None:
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
        self._persist_state()

    def step(self, candles) -> int:
        handled = super().step(candles)
        self._persist_state()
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
        self._persist_state()
        return handled

    def _on_signal(self, signal) -> bool:
        """Close the restart gap before alerts or broker submission."""
        if self.repo.fingerprint_exists(signal.fingerprint()):
            return False
        return super()._on_signal(signal)

    @property
    def model(self) -> str:
        return self.MODEL


__all__ = ["Model2LiveScanner"]
