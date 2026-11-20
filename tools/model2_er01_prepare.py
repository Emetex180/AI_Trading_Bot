"""Inspect ER01 Stage 4 preparation; never acquire data or run a backtest.

Usage: python -I -B tools/model2_er01_prepare.py [--write-snapshot PATH]
Exit 0: inspection completed (historical readiness can still be blocked).
Exit 2: malformed or unsafe inputs. No execute/authorize/MT5 option exists.
"""
from pathlib import Path
import argparse
import json
import os
import socket
import sys
import types

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = (
    "research/model_2_reconstruction/stage4_er01_historical_preparation/"
    "offline_backtest_config.json"
)


def forbidden(*args, **kwargs):
    raise AssertionError("Network / MT5 access forbidden during historical preparation")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help="Repository-relative PREP_ONLY JSON configuration")
    parser.add_argument("--write-snapshot", metavar="PATH",
                        help="Create a new JSON snapshot in the preparation directory; never overwrite")
    args = parser.parse_args(argv)
    # Child-process-only guards, before importing any project package. No .env,
    # broker, server, scanner, database or production setting is changed.
    os.environ.update(
        PYTHON_DOTENV_DISABLED="1", AUTO_TRADING="false", MODEL_2_ENABLED="false",
        AI_ENABLED="false", TELEGRAM_ENABLED="false", EMAIL_ENABLED="false",
        ENGINE_AUTOSTART="false", PYTHONDONTWRITEBYTECODE="1",
    )
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))
    terminal = types.ModuleType("MetaTrader5")
    terminal.__getattr__ = lambda name: forbidden
    sys.modules["MetaTrader5"] = terminal
    socket.socket.connect = forbidden
    socket.socket.connect_ex = forbidden
    socket.create_connection = forbidden
    from backtesting.model2_stage4.historical_preparation import (
        PACKAGE_DIRECTORY, inspect_preparation, repository_path,
    )
    try:
        report = inspect_preparation(ROOT, args.config)
        if args.write_snapshot:
            path = repository_path(ROOT, args.write_snapshot)
            parent = (ROOT / PACKAGE_DIRECTORY).resolve()
            if path.parent != parent or path.suffix != ".json":
                raise ValueError("Snapshots must be JSON files in the preparation directory")
            # Exclusive creation protects existing evidence and avoids overwrites.
            with path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n")
            print(json.dumps({
                "snapshot": args.write_snapshot,
                "preparation_fingerprint": report["preparation_fingerprint"],
                "historical_ready": False, "performance_computed": False,
                "blocker_count": len(report["blockers"]),
            }, indent=2))
        else:
            print(json.dumps(report, sort_keys=True, indent=2, allow_nan=False))
        return 0
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"Preparation refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
