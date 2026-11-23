"""Historical harness for the active simplified Model 2.

This reuses the existing BacktestRunner, Signal schema and performance reporting.
It adds no second accounting framework. Bar-only results are research scenarios;
a caller must separately establish timestamp, calendar and execution admission
before representing them as authoritative performance.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta

from config import get_settings
from trading.asset_manager import Asset
from trading.model2_simple import MODEL2_SIMPLE_VERSION, SimplifiedModel2Strategy
from trading.signal_engine import Signal

from .engine import BacktestRunner


@dataclass(frozen=True)
class SimplifiedDetectionResult:
    asset: str
    bars_replayed: int
    signals: tuple[Signal, ...]
    quotes_replayed: int = 0
    mode: str = "MODEL2_SIMPLE_SIGNAL_DETECTION_ONLY"
    performance_computed: bool = False

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "strategy_version": MODEL2_SIMPLE_VERSION,
            "asset": self.asset,
            "bars_replayed": self.bars_replayed,
            "quotes_replayed": self.quotes_replayed,
            "signals_detected": len(self.signals),
            "buy_signals": sum(v.direction == "buy" for v in self.signals),
            "sell_signals": sum(v.direction == "sell" for v in self.signals),
            "signals": [{
                "setup_id": v.setup_id, "direction": v.direction,
                "entry": v.entry, "sl": v.sl, "tp": v.tp,
                "entry_time_utc": v.entry_time_utc.isoformat(),
                "entry_time_ny": v.entry_time_ny.isoformat(),
                "rr": v.rr, "model_meta": v.model_meta,
            } for v in self.signals],
            "performance_computed": False,
        }


class SimplifiedModel2BacktestRunner(BacktestRunner):
    """Existing bar simulator with the simplified strategy injected explicitly."""

    def __init__(self, asset: Asset, **kwargs):
        cfg = replace(get_settings(), model_2_enabled=True)
        super().__init__(
            asset, strategy_factory=lambda value: SimplifiedModel2Strategy(
                value, settings=cfg), model="MODEL_2", **kwargs)

    def run(self, m1_candles, name=""):
        summary, trades = super().run(m1_candles, name)
        summary.params["model"] = "MODEL_2_SIMPLE"
        summary.params["strategy_version"] = MODEL2_SIMPLE_VERSION
        summary.params["execution_evidence"] = "BAR_ONLY_RESEARCH_SCENARIO"
        return summary, trades


def run_signal_detection(asset: Asset, m1_candles) -> SimplifiedDetectionResult:
    cfg = replace(get_settings(), model_2_enabled=True, auto_trading=False)
    strategy = SimplifiedModel2Strategy(asset, settings=cfg)
    signals = []
    rows = sorted(m1_candles, key=lambda value: value.t_utc)
    for candle in rows:
        signals.extend(strategy.feed(candle))
    return SimplifiedDetectionResult(asset.name, len(rows), tuple(signals))


def run_native_quote_detection(asset: Asset, m1_candles, quotes) -> SimplifiedDetectionResult:
    """Causally merge closed M1 availability with ordered native bid/ask quotes."""
    cfg = replace(get_settings(), model_2_enabled=True, auto_trading=False)
    strategy = SimplifiedModel2Strategy(asset, settings=cfg, quote_entries=True)
    bars = sorted(m1_candles, key=lambda value: value.t_utc)
    bar_index = quote_count = 0
    signals = []
    previous = None
    for quote in quotes:
        key = (quote.at_utc, quote.sequence)
        if previous is not None and key <= previous:
            raise ValueError("Native quote chronology must strictly increase")
        previous = key
        while (bar_index < len(bars)
               and bars[bar_index].t_utc + timedelta(minutes=1) <= quote.at_utc):
            strategy.feed(bars[bar_index])
            bar_index += 1
        signals.extend(strategy.feed_quote(
            t_utc=quote.at_utc, bid=float(quote.bid), ask=float(quote.ask)))
        quote_count += 1
    while bar_index < len(bars):
        strategy.feed(bars[bar_index])
        bar_index += 1
    return SimplifiedDetectionResult(
        asset.name, len(bars), tuple(signals), quotes_replayed=quote_count,
        mode="MODEL2_SIMPLE_NATIVE_BID_ASK_DETECTION_ONLY")


__all__ = [
    "SimplifiedDetectionResult", "SimplifiedModel2BacktestRunner",
    "run_signal_detection", "run_native_quote_detection",
]
