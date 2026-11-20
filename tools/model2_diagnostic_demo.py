"""Additive-only exploratory diagnostic: run Model 2 detection over closed bars.

This file does NOT change Model 1, production settings, scanner behavior, or
any existing module. It is a read-only demonstration harness that exercises
trading.model2.Model2Strategy exactly as the live scanner does (closed-bar
replay only, quote_entries=False), so no signal can ever cross execution_blockers().

Usage (run by the user from the repo root):
    python tools/model2_diagnostic_demo.py

It prints an exploratory report: period tested, detected setups, blocker
reasons, what prevents each entry route, and limitations. It never fills an
order, sends an alert, or writes state.

If you have historical XAUUSD M1 bars, pass them with --csv to see actual
signals. Otherwise, this demo generates synthetic M1 bars that are
deliberately not historical (clearly marked) so you can see purge/CISD
detection without needing live MT5 history.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from trading.asset_manager import Asset  # noqa: E402
from trading import model2_sessions as m2  # noqa: E402
from trading import time_utils as tu  # noqa: E402
from trading.bars import make_candle  # noqa: E402
from config import Settings, get_settings  # noqa: E402
from trading.model2 import Model2Strategy  # noqa: E402
from trading.model2_policy import execution_blockers  # noqa: E402


# --- Synthetic M1 bar generators (derived from tests/test_model2.py patterns) ---
# These produce deterministic M1 candles that trigger one purge + CISD.
# They are NOT historical data. They are fixtures to demonstrate the engine.

def _session(ny_date: datetime, start_hm: str, end_hm: str,
             base: float, high: float, low: float, spread: float = 1.0) -> list:
    """Generate M1 candles across one session window [start, end) on a given NY date."""
    sh, sm = int(start_hm[:2]), int(start_hm[3:])
    eh, em = int(end_hm[:2]), int(end_hm[3:])
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    n = end_min - start_min
    out = []
    for i in range(n):
        t_ny = ny_date + timedelta(minutes=start_min + i)
        o = base
        h = high if i == n // 3 else base + spread
        l = low if i == 2 * n // 3 else base - spread
        out.append(make_candle(tu.ny_to_utc(t_ny), o, h, l, base))
    return out


def _bucket(ny_date: datetime, hh: int, mm: int,
            o: float, h: float, l: float, cl: float,
            base: float, spread: float = 1.0, minutes: int = 15) -> list:
    """Generate one 15-M1-candle bucket starting at hh:mm on the given NY date.

    First M1 carries the purge/cisd OHLC; remaining 14 are base +/- spread.
    """
    start = ny_date + timedelta(hours=hh, minutes=mm)
    out = [make_candle(tu.ny_to_utc(start), o, h, l, cl)]
    for i in range(1, minutes):
        out.append(make_candle(tu.ny_to_utc(start + timedelta(minutes=i)),
                               base, base + spread, base - spread, base))
    return out


def _confirmation_bucket(ny_date: datetime, hh: int, mm: int,
                         o: float, h: float, l: float, cl: float, base: float) -> list:
    """Generate 5 M1 candles forming one M5 confirmation candle at hh:mm.

    Last M1 closes at cl; prior four close at o. This matches the test suite.
    """
    start = ny_date + timedelta(hours=hh, minutes=mm)
    out = []
    for i in range(5):
        t = start + timedelta(minutes=i)
        close_val = cl if i == 4 else o
        out.append(make_candle(tu.ny_to_utc(t), o, h, l, close_val))
    return out


def generate_synthetic_m1(mon_ny_date: datetime, price_offset: float = 2400.0) -> list:
    """Deterministic synthetic M1 series covering Mon prior-day sessions + Tue purge + CISD.

    Pattern (from test_model2.py::history + confirmation):
      Mon London 01:00-06:00  high=120 low=50
      Mon NY PM  13:00-17:00  high=99  low=55  (destination)
      Mon Asia   20:00-24:00  high=90  low=60
      Tue purge  07:00 bucket (15 M1) sweeps London Low=60 (with offset)
      Tue CISD   07:15 bucket (5 M1)  closes above purge open (65)

    All prices shifted by price_offset (2400) to resemble XAUUSD ~2400-2500.
    """
    tue = mon_ny_date + timedelta(days=1)

    # Prior-day sessions (Mon) with offset
    bars = []
    bars += _session(mon_ny_date, "01:00", "06:00", 85+price_offset, 120+price_offset, 50+price_offset)
    bars += _session(mon_ny_date, "13:00", "17:00", 80+price_offset, 99+price_offset, 55+price_offset)
    bars += _session(mon_ny_date, "20:00", "24:00", 80+price_offset, 90+price_offset, 60+price_offset)

    # Tue purge bucket at 07:00 (sweeps London Low=60+offset)
    bars += _bucket(tue, 7, 0,
                    65+price_offset, 80+price_offset, 59.02+price_offset, 65+price_offset,
                    63+price_offset)

    # Tue CISD at 07:15 (5 M1; last closes above purge open)
    bars += _confirmation_bucket(tue, 7, 15,
                                 59.8+price_offset, 75+price_offset, 59.5+price_offset, 75+price_offset,
                                 65+price_offset)
    return bars


# --------------------------------------------------------------------------- #
def run_observation(bars: list, settings: Settings | None = None,
                    asset: Asset | None = None) -> dict:
    """Feed closed M1 bars through Model 2 and record detections + blockers."""

    asset = asset or Asset(name="GOLD", broker_symbol="XAUUSD", enabled=True, digits=2)
    base_settings = settings or get_settings()
    from dataclasses import replace as dc_replace
    settings = dc_replace(
        base_settings,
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

    log_lines: list[str] = []

    def log(message: str) -> None:
        log_lines.append(message)

    strategy = Model2Strategy(asset, settings=settings, log=log)

    setups: dict[str, dict] = {}
    detection_events: list[dict] = []

    for candle in bars:
        strategy.feed(candle)
        for direction, setup in strategy._setups.items():
            entry = setups.setdefault(direction, {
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
                "confirmation": None,
                "cisd_confirmed_at_utc": None,
                "final_state": setup.state,
                "blocked_by": [],
                "rejection_reasons": [],
                "signal_emitted": False,
            })
            if setup.confirmation is not None and entry["confirmation"] is None:
                entry["confirmation"] = {
                    "candle_close": setup.confirmation.close,
                    "confirm_time_utc": setup.confirmation.t_utc,
                    "confirm_time_ny": setup.confirmation.t_ny,
                }
                entry["cisd_confirmed_at_utc"] = setup.confirmation.t_utc + timedelta(minutes=5)
                detection_events.append({
                    "kind": "CISD_CONFIRMED",
                    "direction": direction,
                    "at_utc": setup.confirmation.t_utc,
                    "level": setup.level.label,
                })
                log(f"[{setup.confirmation.t_ny.strftime('%Y-%m-%d %H:%M')}] {direction.upper()} R15 CISD confirmed at {setup.confirmation.t_ny} against original opening {setup.purge_open:.2f}; entry blocked by Q03/Q11")
        for direction, setup in strategy._setups.items():
            blockers = list(strategy.entry_blockers(direction))
            entry = setups.get(direction)
            if entry is None:
                continue
            entry["blocked_by"] = sorted(set(blockers))
            entry["rejection_reasons"].append(list(blockers))
            entry["final_state"] = setup.state

    signals_emitted = [ln for ln in log_lines if "ENTRY —" in ln]
    readiness_blockers = list(execution_blockers())
    report = {
        "mode": "exploratory_observation_only",
        "asset": asset.name,
        "symbol": asset.broker_symbol,
        "bars_fed": len(bars),
        "period_tested_utc": (
            bars[0].t_utc.isoformat() if bars else None,
            bars[-1].t_utc.isoformat() if bars else None),
        "period_tested_ny": (
            bars[0].t_ny.strftime('%Y-%m-%d %H:%M') if bars else None,
            bars[-1].t_ny.strftime('%Y-%m-%d %H:%M') if bars else None),
        "ny_sessions_reused": {
            w.key: [w.start, w.end] for w in m2.MODEL_2_SESSIONS
        },
        "execution_blockers": readiness_blockers,
        "detections": detection_events,
        "setups": setups,
        "signals_emitted": signals_emitted,
        "notes": [],
    }
    notes = report["notes"]
    notes.append("Model 2 routes ER01/ER02/ER03 are all non-executable: execution_blockers() returns (" + ", ".join(f'"{b}"' for b in readiness_blockers) + ").")
    notes.append("Every detected purge/CISD stops at ENTRY_BLOCKED: no stop price, no target, no fill, no Signal - Q03/Q11 + trade_management_not_integrated remain unresolved.")
    notes.append("Timestamps: all bars treated as naive true UTC as configured by America/New_York session conversion; no broker server offset applied (MT5_SERVER_UTC_OFFSET is None and the observed UTC+02:00 remains provisional).")
    notes.append("This demonstration uses synthetic M1 bars (reproduced from test suite helpers) because no historical XAUUSD candle store exists in the repo.")
    notes.append("No bar->fill price modelling, no spread/slippage, no RR floor test can authorize an entry because execution_blockers() returns before geometry is consulted.")
    notes.append("No strategy rules were invented: detection uses trading.model2 only, with the supplied session calendar (trading_days Mon–Fri) reused unchanged.")
    return report


def print_report(report: dict) -> None:
    print("=" * 72)
    print("MODEL 2 EXPLORATORY OBSERVATION — ADDITIVE DEMO (SYNTHETIC BARS)")
    print("=" * 72)
    print()
    print(f"Asset : {report['asset']} ({report['symbol']})")
    print(f"Mode  : {report['mode']}")
    print(f"Bars fed : {report['bars_fed']}")
    print(f"Period tested (UTC) : {report['period_tested_utc'][0]} -> {report['period_tested_utc'][1]}")
    print(f"Period tested (NY)  : {report['period_tested_ny'][0]} -> {report['period_tested_ny'][1]}")
    print(f"Broker offset applied : NONE (UTC+02:00 provisional, not verified)")
    print(f"Session config        : America/New_York via trading.model2_sessions / trading.sessions (reused unchanged)")
    print(f"Reused NY session windows (end-exclusive minutes):")
    for key, (start, end) in report["ny_sessions_reused"].items():
        print(f"  {key:10s} {start:4d}-{end:4d} min")
    print()
    print("EXECUTION BLOCKERS (hard, not configurable):")
    for blocker in report["execution_blockers"]:
        print(f"  - {blocker}")
    print()
    print(f"Setups detected : {len(report['setups'])}")
    print(f"Signals emitted : {len(report['signals_emitted'])} (all suppressed)")
    print()
    if not report["setups"]:
        print("No setups were detected over the synthetic period.")
        print()
        print("Rejection reasons: none — nothing was detected to reject.")
    else:
        for direction, entry in sorted(report["setups"].items()):
            print(f"- Setup [{direction.upper()}]")
            print(f"  Detected at   : {entry['detected_at_utc'].isoformat()}Z")
            print(f"  Liquidity     : {entry['level']} @ {entry['level_price']:.2f} ({entry['source_session']}, NY date {entry['source_date']})")
            print(f"  Purge candle  : {entry['purge_time_utc'].isoformat()}Z NY {entry['purge_time_ny'].strftime('%Y-%m-%d %H:%M')}")
            print(f"  Purge OHLC    : O {entry['purge_open']:.2f} H {entry['purge_high']:.2f} L {entry['purge_low']:.2f} at close {entry['purge_close_utc'].isoformat()}Z")
            print(f"  CISD confirmed: {'YES' if entry['confirmation'] else 'NO'}")
            if entry["confirmation"]:
                c = entry["confirmation"]
                print(f"  Confirmation  : close {c['candle_close']:.2f} at {c['confirm_time_utc'].isoformat()}Z NY {c['confirm_time_ny'].strftime('%Y-%m-%d %H:%M')}")
                print(f"  Cleared at    : {entry['cisd_confirmed_at_utc'].isoformat()}Z")
            print(f"  Final state   : {entry['final_state']}")
            print(f"  Entry route   : BLOCKED by execution blockers")
            print(f"  Why no trade  : execution_blockers() = {report['execution_blockers']}; Q03/Q11 unresolved, no stop policy, no trade management, no route contract released.")
            unique_reasons = sorted({r for reasons in entry["rejection_reasons"] for r in reasons})
            if unique_reasons:
                print(f"  Per-candle blockers observed : {unique_reasons}")
            print()
    print("LIMITATIONS AFFECTING RESULTS")
    print("-" * 72)
    print("1. No historical XAUUSD candle store exists in this repository (data/ holds only the")
    print("   runtime SQLite DB with no candle table). No M1/M5/M15 bars were available to feed.")
    print("   This demo uses deterministic synthetic M1 bars (copied from test helpers) only to")
    print("   demonstrate purge/CISD detection without needing live MT5 history.")
    print("2. All Model 2 entry routes (ER01 purge_open, ER02 directional_fvg, ER03 inversion_fvg, ...)")
    print("   are non-executable: RouteContract.executable is False for ER01/ER02/ER03 and")
    print("   execution_blockers() always blocks. This is by design, not a bug.")
    print("3. MT5_SERVER_UTC_OFFSET is None and the UTC+02:00 broker observation is provisional;")
    print("   UTC normalization is fail-closed. No broker-time conversion is applied to any bar.")
    print("4. Unverified timestamp periods are never treated as verified: bars are taken as naive true UTC")
    print("   exactly as supplied; no retroactive offset is applied.")
    print("5. No stop price, take profit, RR floor, or fill modelling can pass execution_blockers(),")
    print("   so wins/losses/win rate/net R/drawdown are undefined — they cannot be computed for trades")
    print("   that never exist.")
    print("6. No strategy rules were invented: detection uses trading.model2 only, with the supplied")
    print("   session calendar (trading_days Mon–Fri) reused unchanged.")
    print()
    print("SHORTEST WAY TO OBTAIN MISSING HISTORICAL DATA")
    print("-" * 72)
    print("The repo ships tools/model2_mt5_export.py (offline-only export of connected MT5 history):")
    print("  python tools/model2_mt5_export.py --maintenance-authorized --terminal-path \"<MT5 terminal>\" export")
    print("    --acknowledge-data-write --from-utc \"<FROM_UTC>\" --to-utc \"<TO_UTC>\"")
    print("    --output-dir data/history --provenance \"<source>\" --license \"<license>\" --calendar \"<calendar>\"")
    print("    --server-offset \"<FROM_UTC>/<TO_UTC>=<VERIFIED_OFFSET_HOURS>\"")
    print("    --offset-calendar-source \"<verified-source>\"")
    print("Requirements before export: intentionally stop the scanner, verify a dated historical server-offset")
    print("calendar independently, and use only that verified calendar. The provisional UTC+02:00 observation")
    print("must not be substituted. Attaching a second MT5 process while the scanner runs can stop the engine.")
    print()
    print("DETECTION EVENTS (synthetic):")
    for event in report["detections"]:
        print(f"  [{event['at_utc'].isoformat()}Z] {event['kind']} {event['direction']} at {event['level']}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Exploratory Model 2 closed-bar observation report (synthetic demo).")
    parser.add_argument("--csv", type=Path, help="Optional XAUUSD M1 CSV (naive true UTC): time,open,high,low,close[,volume]")
    args = parser.parse_args(argv)

    settings = get_settings()
    bars: list = []
    if args.csv:
        with args.csv.open(newline="", encoding="utf-8-sig") as handle:
            for row_number, row in enumerate(csv.DictReader(handle), start=2):
                stamp = datetime.fromisoformat(row["time"].strip())
                if stamp.tzinfo is not None:
                    raise ValueError(f"row {row_number}: CSV timestamps must be naive true UTC, found offset {stamp}")
                bars.append(make_candle(stamp, float(row["open"]), float(row["high"]),
                                        float(row["low"]), float(row["close"]),
                                        int(row.get("volume") or 0)))
    else:
        # Synthetic M1 bars: Mon prior-day sessions + Tue purge + CISD
        mon = datetime(2026, 11, 2)  # a Monday in 2026
        bars = generate_synthetic_m1(mon)
    report = run_observation(bars, settings=settings)
    print_report(report)
    out_path = REPO_ROOT / "model2_exploratory_report.json"
    out_path.write_text(json.dumps(report, default=str, indent=2, sort_keys=True), encoding="utf-8")
    print(f"\nMachine-readable report written to: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())