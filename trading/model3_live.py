"""Live Model 3 scanner using the shared MT5 execution funnel.

Model 3 keeps its independent H1 purge -> M5 CISD -> M1 FVG strategy and state.
Only approved Model 3 signals reach the shared :class:`trading.executor.Executor`,
where AUTO_TRADING and MODEL_3_ENABLED remain mandatory broker-order gates.
"""
from __future__ import annotations

from config import Settings, get_settings
from scanner import AssetScanner
from trading.asset_manager import Asset
from trading.executor import Executor
from trading.model3 import Model3Strategy


class Model3LiveScanner(AssetScanner):
    """Model 3 on the shared candle feed with independent execution records."""

    MODEL = "MODEL_3"

    def __init__(self, asset: Asset, *, settings: Settings | None = None,
                 engine: Model3Strategy | None = None,
                 executor: Executor | None = None, **kwargs):
        cfg = settings or get_settings()
        strategy = engine or Model3Strategy(asset, settings=cfg,
                                            log=self._strategy_log)
        shared_executor = executor or Executor(
            settings=cfg, spec=getattr(asset, "spec", None), asset=asset)
        super().__init__(asset, settings=cfg, engine=strategy,
                         executor=shared_executor, **kwargs)

    def _on_signal(self, signal) -> bool:
        """Close the restart gap before alerts or broker submission."""
        if self.repo.fingerprint_exists(signal.fingerprint()):
            return False
        return super()._on_signal(signal)

    @property
    def model(self) -> str:
        return self.MODEL


__all__ = ["Model3LiveScanner"]
