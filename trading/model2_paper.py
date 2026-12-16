"""Live paper-forward scanner for the active simplified Model 2.

It reuses the shared scanner, repository, AI advisory, notifications, market-data
poll and dashboard contracts. Its executor is structurally unable to reach MT5
``order_send`` even if the global auto-trading switch is enabled.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta
from math import isfinite

from config import Settings, get_settings
from scanner import AssetScanner
from trading import time_utils as tu
from trading.asset_manager import Asset
from trading.executor import Executor
from trading.model2_simple import SimplifiedModel2Strategy
from trading.outcomes import OutcomeCapture


class Model2PaperExecutor(Executor):
    """Record a skipped paper intent; never invoke the broker funnel.

    Mirrors ``Model3PaperExecutor``: the attempt enters the paper lifecycle
    as OPEN so the scanner can settle it later against closed candles.
    (Rows recorded before this lifecycle existed keep ``outcome=''`` and are
    never retroactively settled - no fabricated outcomes.)
    """

    REASON = "model2_paper_forward_test_no_broker_order"

    def execute(self, signal, *, symbol=None, equity=None):
        result = self._skipped(signal, symbol, 0.0, self.REASON, tu.now_utc())
        return replace(result, outcome="OPEN")

    def _send(self, signal, symbol, lots, now):
        result = self._skipped(signal, symbol, 0.0, self.REASON, now)
        return replace(result, outcome="OPEN")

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
        # Persisted OPEN paper positions are restored with the scanner (the
        # Model 3 paper pattern). Warm-up candles then settle anything that
        # reached SL/TP while this process was offline. Rows recorded before
        # the paper lifecycle existed (outcome='') are not restored and are
        # never retroactively settled.
        self._paper_positions = self.repo.open_paper_trades(
            model=self.MODEL, asset=self.asset.name)
        # Phase 4 A2: passive outcome capture (no-op unless enabled).
        self._outcomes = OutcomeCapture(self.repo, cfg)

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
        """Settle restored positions, then rebuild strategy state per candle."""
        self._outcomes.sync_paper(asset=self.asset.name, model=self.MODEL)
        for candle in sorted(candles, key=lambda c: c.t_utc):
            self._outcomes.observe_one(self.asset.name, candle)
            self._settle_paper_positions(candle)
            self.engine.feed(candle)  # historical signals remain discarded
        self._persist_paper_state()

    def step(self, candles) -> int:
        """Settle prior positions, then process each newly closed M1 candle."""
        self._outcomes.sync_paper(asset=self.asset.name, model=self.MODEL)
        handled = 0
        for candle in sorted(candles, key=lambda c: c.t_utc):
            self._outcomes.observe_one(self.asset.name, candle)
            self._settle_paper_positions(candle)
            for signal in self.engine.feed(candle):
                if self._on_signal(signal):
                    handled += 1
        self._persist_paper_state()
        return handled

    def _on_signal(self, signal) -> bool:
        handled = super()._on_signal(signal)
        if handled:
            # ``AssetScanner`` has persisted both the signal and its OPEN paper
            # attempt by this point. Refresh only on a new entry, not every M1.
            self._paper_positions = self.repo.open_paper_trades(
                model=self.MODEL, asset=self.asset.name)
            # Create the outcome immediately so its path starts at entry.
            self._outcomes.sync_paper(asset=self.asset.name, model=self.MODEL)
        return handled

    def _settle_paper_positions(self, candle) -> None:
        """Apply the existing conservative closed-candle SL/TP fill rule.

        Identical to Model 3 paper settlement: entry is a candle/quote event,
        so only a later closed M1 candle is eligible; if one candle touches
        both boundaries, SL wins. A candle without finite high/low is invalid
        price evidence - nothing settles and nothing is fabricated. Settled
        rows leave the open set here and ``close_paper_trade`` additionally
        refuses to settle anything already closed, so a trade can never be
        settled twice.
        """
        if not (isfinite(candle.high) and isfinite(candle.low)):
            return
        remaining = []
        for trade, signal in self._paper_positions:
            if candle.t_utc <= signal.entry_time_utc:
                remaining.append((trade, signal))
                continue

            if trade.direction == "buy":
                sl_hit = candle.low <= trade.sl
                tp_hit = candle.high >= trade.tp
            else:
                sl_hit = candle.high >= trade.sl
                tp_hit = candle.low <= trade.tp

            if not sl_hit and not tp_hit:
                remaining.append((trade, signal))
                continue

            outcome = "LOSS" if sl_hit else "WIN"
            exit_price = trade.sl if sl_hit else trade.tp
            pnl_r = -1.0 if sl_hit else float(signal.rr)
            bars_held = max(
                1, int((candle.t_utc - signal.entry_time_utc).total_seconds() // 60))
            closed = self.repo.close_paper_trade(
                trade.id, outcome=outcome, exit_price=exit_price,
                exit_time_utc=candle.t_utc, pnl_r=pnl_r,
                bars_held=bars_held)
            if closed is not None:
                self._outcomes.finalize_paper(closed)
                self._strategy_log(
                    f"[{self.asset.name}] Model 2 paper trade {outcome} "
                    f"at {exit_price:g} after {bars_held} M1 bar(s)")
        self._paper_positions = remaining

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
