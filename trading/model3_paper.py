"""Live paper-forward scanner for Model 3.

It reuses the shared scanner, repository, AI advisory, notifications, market-data
poll and dashboard contracts. Its executor is structurally unable to reach MT5
``order_send`` even if the global auto-trading switch is enabled, so Model 3
forward-tests on paper only.
"""
from __future__ import annotations

from dataclasses import replace

from config import Settings, get_settings
from scanner import AssetScanner
from trading import time_utils as tu
from trading.asset_manager import Asset
from trading.executor import Executor
from trading.model3 import Model3Strategy
from trading.outcomes import OutcomeCapture


class Model3PaperExecutor(Executor):
    """Record a skipped paper intent; never invoke the broker funnel."""

    REASON = "model3_paper_forward_test_no_broker_order"

    def execute(self, signal, *, symbol=None, equity=None):
        result = self._skipped(signal, symbol, 0.0, self.REASON, tu.now_utc())
        return replace(result, outcome="OPEN")

    def _send(self, signal, symbol, lots, now):
        result = self._skipped(signal, symbol, 0.0, self.REASON, now)
        return replace(result, outcome="OPEN")

    def _order_send(self, symbol, signal, lots):  # pragma: no cover - safety sentinel
        raise AssertionError("Model 3 paper executor cannot call broker order_send")


class Model3PaperScanner(AssetScanner):
    """Model 3 paper-forward scanner on the shared live feed with its own engine."""

    MODEL = "MODEL_3"

    def __init__(self, asset: Asset, *, settings: Settings | None = None,
                 engine: Model3Strategy | None = None,
                 executor: Model3PaperExecutor | None = None, **kwargs):
        cfg = settings or get_settings()
        if executor is not None and not isinstance(executor, Model3PaperExecutor):
            raise ValueError("Model 3 paper scanner requires the non-broker executor")
        paper_executor = executor or Model3PaperExecutor(
            settings=cfg, spec=getattr(asset, "spec", None), asset=asset)
        strategy = engine or Model3Strategy(asset, settings=cfg,
                                            log=self._strategy_log)
        super().__init__(asset, settings=cfg, engine=strategy,
                         executor=paper_executor, **kwargs)
        # Persisted positions are restored with the scanner. Warm-up candles then
        # settle anything that reached SL/TP while this process was offline.
        self._paper_positions = self.repo.open_paper_trades(
            model=self.MODEL, asset=self.asset.name)
        # Phase 4 A2: passive outcome capture (no-op unless enabled).
        self._outcomes = OutcomeCapture(self.repo, cfg)

    def warm(self, candles) -> None:
        """Rebuild strategy state and settle persisted paper positions."""
        self._outcomes.sync_paper(asset=self.asset.name, model=self.MODEL)
        for candle in sorted(candles, key=lambda c: c.t_utc):
            self._outcomes.observe_one(self.asset.name, candle)
            self._settle_paper_positions(candle)
            self.engine.feed(candle)  # historical signals remain discarded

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

        Entry is a candle close, so only a later M1 candle is eligible. If one
        candle touches both boundaries, SL wins, matching the backtest engine.
        """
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
                    f"[{self.asset.name}] Model 3 paper trade {outcome} "
                    f"at {exit_price:g} after {bars_held} M1 bar(s)")
        self._paper_positions = remaining

    @property
    def model(self) -> str:
        return self.MODEL


__all__ = ["Model3PaperExecutor", "Model3PaperScanner"]