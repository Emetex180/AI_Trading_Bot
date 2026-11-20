"""Model 2 historical observation/backtest replay — fail-closed.

Replays a hash-pinned HistoricalDataset through the shared Model2Strategy
detector exactly as the live scanner does, and records the actual observation
funnel plus the Stage 4 route-execution gates.

No entry, stop, target, fill, trade, win/loss, R multiple or drawdown is
produced or inferred. Every route stays fail-closed.
"""
from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any

from backtesting.model2_stage4.data import (
    BarRecord, DataSourceManifest, load_bar_csv, parse_utc,
)
from backtesting.model2_stage4.manifest import BacktestManifest, FileDigest
from backtesting.model2_stage4.simulation import PreparedHistoricalRun
from trading.model2 import Model2Strategy
from trading.asset_manager import Asset
from trading.bars import make_candle
from trading.model2_sessions import session_at as m2_session_at
from trading.model2_policy import execution_blockers
from trading.model2_stage3 import route_contract
from config import get_settings
import trading.time_utils as tu
from dataclasses import dataclass, replace as dc_replace


# --------------------------------------------------------------------------- #
# Constants — pinned to the 2026-11-13 acquisition
# --------------------------------------------------------------------------- #

DATASET_DIR = Path("data/history/metaquotes-demo-xauusd-2026-09-01_2026-09-05")
M1_CSV = "XAUUSD_M1.csv"
M1_SHA256 = "2b2dab00c77354a91ed794c196f5d033d4fab1b77c43204f6f2ebd276868da90"
TICKS_CSV = "XAUUSD_ticks.csv"
TICKS_SHA256 = "bec57f00814559c81030a74ff72784a94cc3dc7fb8dc76e397ae1afa59ac8ca9"

COMMON_ROUTE_BLOCKERS = list(execution_blockers())
ROUTE_SPECIFIC_BLOCKERS = {
    route_id: [*route_contract(route_id).blockers,
               f"route_contract_non_executable:{route_id}"]
    for route_id in ("ER01", "ER02", "ER03")
}


# --------------------------------------------------------------------------- #
# Replay engine
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class _HypothesisDataset:
    """Read-only in-memory bars for timestamp comparison, never run readiness."""
    bars: tuple[BarRecord, ...]
    ready: bool = True


class HistoricalReplay:
    """Fail-closed historical observation replay over a pinned dataset."""

    def __init__(self, dataset, *, asset: Asset | None = None, settings=None,
                 readiness_checks: bool = True):
        if not dataset.ready:
            raise ValueError("Dataset quality check failed — not ready for replay")
        self.dataset = dataset
        self.readiness_checks = bool(readiness_checks)
        self.asset = asset or Asset(name="GOLD", broker_symbol="XAUUSD", enabled=True, digits=2)
        # Same settings overrides as tools/model2_diagnostic_demo.py: enable Model 2
        # observation while keeping every execution hold active.
        base = settings or get_settings()
        cfg = dc_replace(
            base,
            model_2_enabled=True,
            model_2_rules_approved=False,
            model_2_entry_routes=[],
            auto_trading=False,
            auto_trading_override=None,
            ai_enabled=False,
            telegram_enabled=False,
            telegram_bot_token="",
            telegram_chat_id="",
            telegram_channel_id="",
        )
        self._log_lines: list[tuple[datetime, str]] = []
        self.strategy = Model2Strategy(self.asset, settings=cfg, log=self._capture_log)
        self._setups: dict[str, dict] = {}
        self._cisd: dict[str, dict] = {}
        self._rejections: list[tuple[datetime, str]] = []
        self._holds: list[str] = []
        self._current_observed: datetime | None = None

    def _capture_log(self, message: str) -> None:
        """Capture strategy log lines with the current candle's observed time.

        The strategy prefixes messages with ``[asset] [M2] ``; rejections are
        logged as ``setup rejected: <reason>``.  ``_as_of_utc`` lags by one bar
        during ``_confirm_m5``, so we use the current candle's observed time.
        """
        as_of = getattr(self, "_current_observed", None) or self.strategy._as_of_utc
        self._log_lines.append((as_of, message))
        marker = "setup rejected:"
        idx = message.find(marker)
        if idx != -1:
            reason = message[idx + len(marker):].strip()
            self._rejections.append((as_of, reason))

    def run(self) -> dict[str, Any]:
        """Feed all bars chronologically and assemble the report."""
        for b in self.dataset.bars:
            c = make_candle(b.open_time_utc, float(b.open), float(b.high),
                            float(b.low), float(b.close), float(b.volume))
            # Track the current candle's observed time for log capture;
            # strategy._as_of_utc lags by one bar during _confirm_m5.
            self._current_observed = c.t_utc + timedelta(minutes=1)
            self.strategy.feed(c)
            self._track_setups(c)

        return self._build_report()

    def _track_setups(self, candle) -> None:
        """Record setup lifecycle state after each bar."""
        for direction, setup in self.strategy._setups.items():
            if direction not in self._setups:
                self._setups[direction] = {
                    "direction": direction,
                    "detected_at_utc": candle.t_utc,
                    "level": setup.level.label,
                    "level_price": setup.level.price,
                    "source_session": setup.level.source_session,
                    "source_date": setup.level.source_date,
                    "purge_open": setup.purge_open,
                    "purge_high": setup.purge_high,
                    "purge_low": setup.purge_low,
                    "purge_time_utc": setup.purge_time_utc,
                    "purge_time_ny": setup.purge_time_ny,
                    "purge_close_utc": setup.purge_close_utc,
                    "purge_session_key": setup.session_key,
                    "confirmation": None,
                    "cisd_confirmed_at_utc": None,
                    "final_state": setup.state,
                    "blocked_by": list(self.strategy.entry_blockers(direction)),
                    "rejection_reasons": [list(self.strategy.entry_blockers(direction))],
                }
            else:
                s = self._setups[direction]
                s["final_state"] = setup.state
                s["blocked_by"] = sorted(set(s["blocked_by"] + list(self.strategy.entry_blockers(direction))))
                s["rejection_reasons"].append(list(self.strategy.entry_blockers(direction)))
            if setup.confirmation is not None and direction not in self._cisd:
                self._cisd[direction] = {
                    "candle_close": setup.confirmation.close,
                    "confirm_time_utc": setup.confirmation.t_utc,
                    "confirm_time_ny": setup.confirmation.t_ny,
                }

    def _build_report(self) -> dict[str, Any]:
        """Assemble the complete report dict matching the 2026-11-13 format."""
        final_states = {d: self.strategy.state(d) for d in ("buy", "sell")}
        qualifying = sum(
            1 for d in ("buy", "sell")
            if self._setups.get(d, {}).get("final_state") not in (None, "WAITING")
        )

        # Rejection events with session resolution
        reason_counts: dict[str, int] = {}
        session_dist: dict[str, int] = {}
        rejection_events = []
        for ts, reason in self._rejections:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
            if ts is not None:
                ny = tu.utc_to_ny(ts)
                w = m2_session_at(ny)
                session_key = w.key if w else "outside_session"
            else:
                session_key = "unknown"
            session_dist[session_key] = session_dist.get(session_key, 0) + 1
            rejection_events.append({
                "available_utc": ts.isoformat() + "Z" if ts else None,
                "session": session_key,
                "reason": reason,
            })

        # Setup detail
        setup_detail = None
        if "sell" in self._setups:
            s = self._setups["sell"]
            cisd = self._cisd.get("sell")
            setup_detail = {
                "direction": "sell",
                "purged_level": s["level"],
                "purged_level_price": s["level_price"],
                "purge_m5_open_utc": s["purge_time_utc"].isoformat() + "Z",
                "purge_m5_available_utc": s["purge_close_utc"].isoformat() + "Z",
                "purge_session": s["purge_session_key"],
                "purge_ohlc": [float(s["purge_open"]), float(s["purge_high"]),
                               float(s["purge_low"]), None],
                "cisd_m5_open_utc": cisd["confirm_time_utc"].isoformat() + "Z" if cisd else None,
                "cisd_available_utc": (cisd["confirm_time_utc"] + timedelta(minutes=5)).isoformat() + "Z" if cisd else None,
                "cisd_session": m2_session_at(cisd["confirm_time_ny"]).key if cisd else None,
                "cisd_ohlc": None,
                "entry": None,
                "stop_loss": None,
                "take_profit": None,
                "outcome": None,
            }

        # Stage 4 readiness gates
        manifest = BacktestManifest(
            run_id="historical-replay-2026-11-14",
            created_at_utc=datetime(2026, 11, 14, 12, 0, 0),
            route_ids=("ER01", "ER02", "ER03"),
            specification="consolidated_specification_v0.6.md",
            policy="ER01 restricted policy approved; implementation not released",
            authorization="no-historical-run-authority-D21c", mode="PREP_ONLY",
            datasets=(FileDigest.from_path(
                DATASET_DIR / M1_CSV, label="data/bars/XAUUSD_M1.csv", role="bars"),),
            code=(FileDigest.from_path(
                "trading/model2.py", label="trading/model2.py", role="code"),),
            cost_model={"source": "unverified"},
            protocol={"ambiguity": "retain", "performance": "not_computed"},
            seed=0,
        )
        stage4_results = {}
        if self.readiness_checks:
            prepared = PreparedHistoricalRun(manifest, [self.dataset])
            for rid in ("ER01", "ER02", "ER03"):
                prepared.readiness(rid)
                stage4_results[rid] = "BLOCKED"
        else:
            stage4_results = {
                rid: "NOT_EVALUATED_TIMESTAMP_HYPOTHESIS"
                for rid in ("ER01", "ER02", "ER03")
            }

        return {
            "report_id": "model2-stage4-historical-execution-2026-11-14",
            "mode": "PREP_ONLY_FAIL_CLOSED",
            "dataset": str(DATASET_DIR) + "/",
            "manifest_fingerprint": manifest.fingerprint,
            "dataset_readiness": {"bars": True, "ticks": False},
            "stage4_execution_attempt": stage4_results,
            "common_route_blockers": COMMON_ROUTE_BLOCKERS,
            "route_specific_blockers": ROUTE_SPECIFIC_BLOCKERS,
            "detector_replay": {
                "bars_fed": len(self.dataset.bars),
                "qualifying_setups": qualifying,
                "cisd_confirmations": len(self._cisd),
                "signals_emitted": 0,
                "final_states": final_states,
                "final_holds": sorted(self.strategy._holds),
            },
            "setup": setup_detail,
            "rejected_setups": {
                "count": len(self._rejections),
                "reason_counts": reason_counts,
                "session_distribution": session_dist,
                "events": rejection_events,
            },
            "holds": sorted(self.strategy._holds),
            "trade_metrics": {
                "simulated_entries": None,
                "simulated_trades": None,
                "wins": None,
                "losses": None,
                "win_rate": None,
                "net_r": None,
                "maximum_drawdown": None,
                "status": "UNDEFINED_NO_EXECUTABLE_ROUTE",
            },
            "representative_trade_examples": [],
            "representative_setup_examples": [
                "The sell purge/CISD lifecycle above is representative of the one qualifying "
                "historical setup; it cannot truthfully be converted into a trade example without "
                "selecting unresolved entry, stop and target rules."
            ],
            "implementation_result": "No authorized route evaluator exists to implement. Stage 4's "
                                     "explicit-event replay accepts caller-supplied events only; using it "
                                     "here would fabricate historical entries and fills.",
        }


def run_timestamp_hypothesis_comparison(
        dataset_dir: str | Path = DATASET_DIR) -> dict[str, Any]:
    """Compare the two retained timestamp interpretations without selecting one.

    This reads the immutable M1 CSV only. It produces observation funnels and NY
    session assignments, never entries, fills or performance. Raw MT5 epochs are
    interpreted directly as UTC for the documented-UTC hypothesis; the existing
    normalized ``time`` column supplies the offset-adjusted hypothesis.
    """
    dataset_dir = Path(dataset_dir)
    bars_path = dataset_dir / M1_CSV
    raw_bytes = bars_path.read_bytes()
    actual_sha = sha256(raw_bytes).hexdigest()
    if actual_sha != M1_SHA256:
        raise ValueError(
            f"SHA-256 mismatch for {M1_CSV}: expected {M1_SHA256}, got {actual_sha}")

    adjusted: list[BarRecord] = []
    documented: list[BarRecord] = []
    with bars_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"time", "time_epoch_server", "open", "high", "low", "close", "volume"}
        if reader.fieldnames is None or not required.issubset(reader.fieldnames):
            raise ValueError("Pinned M1 CSV lacks timestamp-hypothesis columns")
        for source_row, row in enumerate(reader, start=2):
            normalized = parse_utc(row["time"], "utc_iso")
            raw_utc = datetime.fromtimestamp(
                int(row["time_epoch_server"]), timezone.utc).replace(tzinfo=None)
            values = (row["open"], row["high"], row["low"], row["close"],
                      row["volume"], source_row)
            adjusted.append(BarRecord(
                normalized, normalized + timedelta(minutes=1), *values))
            documented.append(BarRecord(
                raw_utc, raw_utc + timedelta(minutes=1), *values))

    def summary(bars: list[BarRecord]) -> dict[str, Any]:
        report = HistoricalReplay(
            _HypothesisDataset(tuple(bars)), readiness_checks=False).run()
        return {
            "first_bar_utc": bars[0].open_time_utc.isoformat() + "Z" if bars else None,
            "last_bar_utc": bars[-1].open_time_utc.isoformat() + "Z" if bars else None,
            "detector_replay": report["detector_replay"],
            "setup": report["setup"],
            "rejected_setups": report["rejected_setups"],
            "holds": report["holds"],
            "performance_computed": False,
        }

    return {
        "mode": "TIMESTAMP_HYPOTHESIS_COMPARISON_OBSERVATION_ONLY",
        "source_sha256": actual_sha,
        "selected_hypothesis": None,
        "hypotheses": {
            "OFFSET_ADJUSTED_PROVISIONAL": summary(adjusted),
            "MT5_DOCUMENTED_UTC_RAW_EPOCH": summary(documented),
        },
        "warning": (
            "This comparison exposes classification differences; it does not "
            "establish which timestamp interpretation is historically correct."),
    }


def run_historical_replay(dataset_dir: str | Path = DATASET_DIR) -> dict[str, Any]:
    """Run the complete historical replay pipeline against the pinned September dataset."""
    dataset_dir = Path(dataset_dir)
    bars_path = dataset_dir / M1_CSV
    if not bars_path.exists():
        raise FileNotFoundError(f"Dataset M1 bars not found: {bars_path}")

    actual_sha = sha256(bars_path.read_bytes()).hexdigest()
    if actual_sha != M1_SHA256:
        raise ValueError(f"SHA-256 mismatch for {M1_CSV}: expected {M1_SHA256}, got {actual_sha}")

    ds_manifest = DataSourceManifest(
        dataset_id="metaquotes-demo-xauusd-2026-09-01_2026-09-05-v1",
        asset="XAUUSD",
        contract="XAUUSD-MetaQuotes-Demo",
        source="MetaTrader5 Python API through tools/model2_mt5_export.py",
        provenance="Account-authorized MetaQuotes-Demo terminal, exact XAUUSD contract, terminal build 6316",
        timeframe="M1",
        timestamp_semantics="utc_iso",
        quote_basis="bid",
        calendar="MetaQuotes-Demo XAUUSD feed as delivered; no dated closure authority",
        gap_policy="report",
        expected_sha256=M1_SHA256,
        license="Internal research use from account-authorized MetaQuotes-Demo terminal; redistribution rights not asserted",
        timestamp_interpretation="BROKER_WALL_CLOCK_EPOCH",
        timestamp_verification_status="PROVISIONAL_UNRESOLVED",
        timestamp_authority="2026-11-13 offset evidence; conflicts with documented MT5 UTC semantics",
        observed_no_quote_intervals=(
            ("2026-09-01T20:00:00Z", "2026-09-01T22:00:00Z"),
            ("2026-09-02T20:00:00Z", "2026-09-02T22:00:00Z"),
            ("2026-09-03T20:00:00Z", "2026-09-03T22:00:00Z"),
        ),
    )
    dataset = load_bar_csv(bars_path, ds_manifest)
    if not dataset.ready:
        raise ValueError("Dataset quality check failed")

    replay = HistoricalReplay(dataset)
    return replay.run()


if __name__ == "__main__":
    report = run_historical_replay()
    print(json.dumps(report, sort_keys=True, indent=2, default=str))