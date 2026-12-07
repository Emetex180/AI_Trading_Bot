"""Run selected regression tests in an isolated, non-trading process.

Usage: python -I -B tools/model2_safe_tests.py [pytest arguments]
Does not edit .env, connect to a terminal, or use the production database.
"""
from pathlib import Path
import os
import socket
import sys
import tempfile
import types

ROOT = Path(__file__).resolve().parents[1]


def forbidden(*args, **kwargs):
    raise AssertionError("External network / MT5 access forbidden in regression tests")


def main():
    with tempfile.TemporaryDirectory(prefix="model2-regression-") as folder:
        os.environ.update(
            AUTO_TRADING="false", MODEL_1_ENABLED="true", MODEL_2_ENABLED="false",
            AI_ENABLED="false", TELEGRAM_ENABLED="false", EMAIL_ENABLED="false",
            ENGINE_AUTOSTART="false", RUN_LIVE_MT5_DIAGNOSTIC="0",
            DATABASE_URL=f"sqlite:///{Path(folder) / 'tests.db'}",
            PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        )
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(ROOT))
        sys.path.insert(0, str(ROOT / "tests"))
        terminal = types.ModuleType("MetaTrader5")
        for name in ("initialize", "login", "shutdown", "order_send", "symbol_info_tick",
                     "copy_rates_from_pos", "copy_rates_range", "account_info", "positions_get"):
            setattr(terminal, name, forbidden)
        sys.modules["MetaTrader5"] = terminal
        socket.socket.connect = forbidden
        socket.socket.connect_ex = forbidden
        socket.create_connection = forbidden
        import pytest
        return pytest.main(["-p", "no:cacheprovider", *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
