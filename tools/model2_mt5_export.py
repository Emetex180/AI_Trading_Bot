"""Read-only MetaQuotes-Demo history acquisition for Model 2 Stage 4.

This command is deliberately separate from every strategy/backtest path. It can
inspect terminal metadata or export M1 rates and bid/ask information ticks after
normalizing the terminal's broker-server wall-clock epochs through an explicit,
dated UTC-offset calendar. Raw server epochs and API ordering remain preserved;
it cannot place, modify, or close an order or authorize a performance run.

Importing this module performs no MT5, process, database, or filesystem I/O.
The CLI requires an explicit maintenance acknowledgement before it will attach
to the one already-running terminal.  Unit tests call the connected-client
helpers with fakes and never invoke ``main``.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import DATA_DIR, get_settings
from trading.mt5_client import MT5Client, MT5Error

UTC = timezone.utc
SIDECAR_VERSION = "model2-mt5-acquisition-v1"
ENGINE_LEASE_SLACK_SECONDS = 20.0
MAX_M1_SYNC_SECONDS = 30.0
M1_SYNC_RETRY_SECONDS = 1.0


class OwnershipError(RuntimeError):
    """The exporter cannot prove that it is safe to own MT5."""


class HistorySynchronizationError(RuntimeError):
    """An M1 history request failed before synchronization could complete."""

    def __init__(self, message: str, attempts: list[dict[str, Any]]):
        super().__init__(message)
        self.attempts = attempts


def _utc_now_text() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_utc_argument(value: str) -> datetime:
    """Parse a CLI instant as timezone-aware, zero-offset UTC."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an ISO-8601 UTC timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise argparse.ArgumentTypeError("timestamp must carry a zero UTC offset")
    return parsed.astimezone(UTC)


def parse_market_closure(value: str) -> tuple[datetime, datetime]:
    """Parse one explicit closed interval as FROM_UTC/TO_UTC."""
    try:
        start_raw, end_raw = str(value).split("/", 1)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "market closure must be FROM_UTC/TO_UTC") from exc
    start = parse_utc_argument(start_raw)
    end = parse_utc_argument(end_raw)
    if end <= start:
        raise argparse.ArgumentTypeError("market closure end must follow its start")
    return start, end


def parse_server_offset(value: str) -> tuple[datetime, datetime, float]:
    """Parse FROM_UTC/TO_UTC=OFFSET_HOURS for one verified server era."""
    try:
        interval, offset_raw = str(value).rsplit("=", 1)
        start_raw, end_raw = interval.split("/", 1)
        offset = float(offset_raw)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            "server offset must be FROM_UTC/TO_UTC=OFFSET_HOURS") from exc
    start = parse_utc_argument(start_raw)
    end = parse_utc_argument(end_raw)
    if end <= start:
        raise argparse.ArgumentTypeError("server offset end must follow its start")
    if not -12 <= offset <= 14 or offset * 4 != int(offset * 4):
        raise argparse.ArgumentTypeError(
            "server offset must be a quarter-hour value from -12 to +14")
    return start, end, offset


def _json_safe(value: Any) -> Any:
    item = getattr(value, "item", None)
    if callable(item):
        try:
            value = item()
        except Exception:
            pass
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _process_inventory() -> list[dict[str, Any]]:
    """Read process names/commands without importing or touching MT5."""
    script = (
        "Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,Name,ExecutablePath,CommandLine | "
        "ConvertTo-Json -Compress"
    )
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        check=False, capture_output=True, text=True, timeout=20,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or f"exit {completed.returncode}"
        raise OwnershipError(f"could not inspect running processes: {detail}")
    raw = completed.stdout.strip()
    if not raw:
        raise OwnershipError("process inventory was empty")
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OwnershipError("process inventory was not valid JSON") from exc
    rows = decoded if isinstance(decoded, list) else [decoded]
    return [dict(row) for row in rows]


def _read_engine_lease(db_path: Path) -> dict[str, Any]:
    """Read the scanner lease through SQLite's read-only URI."""
    path = Path(db_path).resolve()
    if not path.is_file():
        raise OwnershipError(f"engine database does not exist: {path}")
    uri = f"file:{path.as_posix()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
        try:
            row = connection.execute(
                "select pid,state,heartbeat_utc,lease_seconds "
                "from engine_state where id=1"
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise OwnershipError(f"could not read engine ownership state: {exc}") from exc
    if row is None:
        return {"alive": False, "pid": None, "state": "missing", "age_seconds": None}
    pid, state, heartbeat_raw, lease_raw = row
    try:
        heartbeat = datetime.fromisoformat(str(heartbeat_raw))
        if heartbeat.tzinfo is not None:
            heartbeat = heartbeat.astimezone(UTC).replace(tzinfo=None)
        age = (datetime.now(UTC).replace(tzinfo=None) - heartbeat).total_seconds()
        lease = float(lease_raw or 0.0) + ENGINE_LEASE_SLACK_SECONDS
    except (TypeError, ValueError):
        raise OwnershipError("engine lease contains an unreadable timestamp or duration")
    alive = state in {"starting", "running", "stopping"} and age <= lease
    return {
        "alive": alive,
        "pid": int(pid) if pid is not None else None,
        "state": str(state),
        "age_seconds": age,
        "lease_seconds_with_slack": lease,
    }


def assert_safe_mt5_ownership(
        *, db_path: Path, terminal_path: str,
        inventory: list[dict[str, Any]] | None = None,
        lease: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fail closed unless one terminal exists and no scanner owns it."""
    rows = list(inventory) if inventory is not None else _process_inventory()
    state = dict(lease) if lease is not None else _read_engine_lease(db_path)
    if state.get("alive"):
        raise OwnershipError(
            f"scanner engine lease is alive (pid={state.get('pid')}, "
            f"state={state.get('state')}); stop it before MT5 inspection")
    lease_pid = state.get("pid")
    if state.get("state") in {"starting", "running", "stopping"} and any(
            int(row.get("ProcessId") or -1) == lease_pid for row in rows):
        raise OwnershipError(
            f"engine lease pid {lease_pid} is still running even though its "
            "heartbeat is stale; refusing MT5 ownership")

    scanner_rows = []
    for row in rows:
        command = str(row.get("CommandLine") or "")
        if re.search(r"(?:^|[\\/\s])run\.py\s+scan(?:\s|$)", command, re.IGNORECASE):
            scanner_rows.append(row)
    if scanner_rows:
        pids = ", ".join(str(row.get("ProcessId")) for row in scanner_rows)
        raise OwnershipError(f"scanner process is running (pid={pids})")

    terminals = [
        row for row in rows
        if str(row.get("Name") or "").lower() == "terminal64.exe"
    ]
    if len(terminals) != 1:
        raise OwnershipError(
            f"expected exactly one running terminal64.exe, found {len(terminals)}")
    terminal = terminals[0]
    expected = os.path.normcase(os.path.abspath(terminal_path))
    actual_raw = str(terminal.get("ExecutablePath") or "")
    if not actual_raw:
        raise OwnershipError("terminal executable path is unreadable")
    actual = os.path.normcase(os.path.abspath(actual_raw))
    if actual != expected:
        raise OwnershipError(
            f"running terminal path {actual_raw!r} does not match {terminal_path!r}")
    return {
        "terminal_pid": int(terminal["ProcessId"]),
        "terminal_path": actual_raw,
        "engine_lease": state,
    }


def _chunk_ranges(start: datetime, end: datetime, days: int,
                  resolution: timedelta) -> Iterable[tuple[datetime, datetime]]:
    """Yield inclusive API ranges covering the requested half-open interval."""
    if days <= 0:
        raise ValueError("chunk days must be positive")
    cursor = start
    while cursor < end:
        boundary = min(cursor + timedelta(days=days), end)
        inclusive_end = boundary - resolution
        if inclusive_end >= cursor:
            yield cursor, inclusive_end
        cursor = boundary


def _server_epoch_to_utc(epoch: Any, offset_hours: float) -> datetime:
    """Convert one server-wall-clock epoch to its verified true-UTC instant."""
    return datetime.fromtimestamp(int(epoch), UTC) - timedelta(hours=offset_hours)


def _bar_time(epoch: Any, offset_hours: float) -> str:
    return _server_epoch_to_utc(epoch, offset_hours).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def _server_time(epoch: Any, *, milliseconds: bool = False) -> str:
    divisor = 1000 if milliseconds else 1
    timespec = "milliseconds" if milliseconds else "seconds"
    return datetime.fromtimestamp(int(epoch) / divisor, UTC).replace(
        tzinfo=None).isoformat(timespec=timespec)


def _tick_time(row: dict[str, Any], offset_hours: float) -> str:
    milliseconds = row.get("time_msc")
    if milliseconds is None:
        milliseconds = int(row["time"]) * 1000
    return (datetime.fromtimestamp(int(milliseconds) / 1000, UTC)
            - timedelta(hours=offset_hours)).isoformat(
                timespec="milliseconds").replace("+00:00", "Z")


def _utc_to_server_argument(value: datetime, offset_hours: float) -> datetime:
    """Encode a true-UTC instant in the server-wall-clock API domain."""
    return value.astimezone(UTC) + timedelta(hours=offset_hours)


def _file_digest(path: Path, *, label: str | None = None) -> dict[str, Any]:
    digest = sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return {"path": label or path.name, "bytes": size, "sha256": digest.hexdigest()}


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", delete=False,
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp") as handle:
        handle.write(text)
        temporary = Path(handle.name)
    temporary.replace(path)


def _atomic_csv(path: Path, fieldnames: list[str], rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", delete=False,
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        temporary = Path(handle.name)
    temporary.replace(path)


def _write_digest_file(path: Path, digest: dict[str, Any]) -> Path:
    result = path.with_name(path.name + ".sha256")
    _atomic_text(result, f"{digest['sha256']}  {path.name}\n")
    return result


def inspect_connected(client: Any, symbol: str, expected_server: str) -> dict[str, Any]:
    """Collect read-only identity/specification metadata from an owned client."""
    terminal = client.terminal_metadata()
    server = str((terminal.get("account") or {}).get("server") or "")
    if server != expected_server:
        raise RuntimeError(
            f"connected server {server!r} does not match expected {expected_server!r}")
    names = client.symbol_names()
    if symbol not in names:
        raise RuntimeError(f"exact symbol {symbol!r} is not exposed by this account")
    return {
        "sidecar_version": SIDECAR_VERSION,
        "status": "INSPECTED_READ_ONLY",
        "created_at_utc": _utc_now_text(),
        "source": "MetaTrader5 Python API",
        "expected_server": expected_server,
        "exact_symbol": symbol,
        "terminal": terminal,
        "symbol_specification": client.symbol_spec_snapshot(symbol),
        "api_status": client.last_error_info(),
        "orders_or_strategy_accessed": False,
        "performance_backtest_authorized": False,
    }


def _synchronize_m1_history(
        client: Any, *, symbol: str, start_utc: datetime, end_utc: datetime,
        server_offset_hours: float = 0.0,
        max_wait_seconds: float = MAX_M1_SYNC_SECONDS,
        retry_delay_seconds: float = M1_SYNC_RETRY_SECONDS,
        monotonic: Any = time.monotonic, sleep: Any = time.sleep,
        ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch one M1 interval, retrying only an empty successful response.

    MT5 may use the first request to start building or downloading history.  The
    same interval is retried for at most 30 seconds; API failures remain failures
    and are never disguised as synchronization delay.
    """
    if not 0 <= max_wait_seconds <= MAX_M1_SYNC_SECONDS:
        raise ValueError(
            f"M1 synchronization window must be between 0 and "
            f"{int(MAX_M1_SYNC_SECONDS)} seconds")
    if retry_delay_seconds <= 0:
        raise ValueError("M1 synchronization retry delay must be positive")

    # MT5's range endpoint is inclusive. The probe contract is half-open, so a
    # five-minute request [22:40, 22:45) asks MT5 through 22:44:59 and returns
    # the five M1 opens at 22:40..22:44, never the 22:45 bar.
    inclusive_end_utc = end_utc - timedelta(seconds=1)
    if inclusive_end_utc < start_utc:
        raise ValueError("M1 probe interval must be at least one second")
    api_start = _utc_to_server_argument(start_utc, server_offset_hours)
    api_end = _utc_to_server_argument(inclusive_end_utc, server_offset_hours)

    started = monotonic()
    attempts: list[dict[str, Any]] = []
    while True:
        attempt_number = len(attempts) + 1
        try:
            rows = client.copy_rates_range_utc_raw(
                symbol, "M1", api_start, api_end)
        except MT5Error as exc:
            elapsed = max(0.0, monotonic() - started)
            attempts.append({
                "attempt": attempt_number,
                "rows": None,
                "api_status": client.last_error_info(),
                "elapsed_seconds": round(elapsed, 3),
                "error_type": type(exc).__name__,
                "error": str(exc),
            })
            raise HistorySynchronizationError(
                f"M1 history API failed on attempt {attempt_number}: {exc}",
                attempts,
            ) from exc

        elapsed = max(0.0, monotonic() - started)
        attempts.append({
            "attempt": attempt_number,
            "rows": len(rows),
            "api_status": client.last_error_info(),
            "elapsed_seconds": round(elapsed, 3),
        })
        if rows:
            return rows, {
                "status": "M1_HISTORY_AVAILABLE",
                "requested_from_utc": start_utc,
                "requested_to_utc_exclusive": end_utc,
                "server_utc_offset_hours": server_offset_hours,
                "api_from_server_time": api_start,
                "api_to_server_time_inclusive": api_end,
                "maximum_wait_seconds": max_wait_seconds,
                "retry_delay_seconds": retry_delay_seconds,
                "elapsed_seconds": round(elapsed, 3),
                "attempts": attempts,
            }

        remaining = max_wait_seconds - elapsed
        if remaining <= 0:
            return [], {
                "status": "HISTORY_UNAVAILABLE_OR_UNSYNCHRONIZED",
                "requested_from_utc": start_utc,
                "requested_to_utc_exclusive": end_utc,
                "server_utc_offset_hours": server_offset_hours,
                "api_from_server_time": api_start,
                "api_to_server_time_inclusive": api_end,
                "maximum_wait_seconds": max_wait_seconds,
                "retry_delay_seconds": retry_delay_seconds,
                "elapsed_seconds": round(elapsed, 3),
                "attempts": attempts,
            }
        sleep(min(retry_delay_seconds, remaining))


def probe_connected(
        client: Any, *, symbol: str, expected_server: str,
        start_utc: datetime, end_utc: datetime, server_offset_hours: float = 0.0,
        max_duration_minutes: int = 15,
        history_sync_window_seconds: float = MAX_M1_SYNC_SECONDS,
        history_retry_delay_seconds: float = M1_SYNC_RETRY_SECONDS,
        monotonic: Any = time.monotonic, sleep: Any = time.sleep) -> dict[str, Any]:
    """Read one bounded UTC window and return an in-memory quality summary.

    Nothing is sorted, deduplicated, or written. Tick sequence is the exact order
    returned by ``copy_ticks_range`` and same-millisecond updates remain distinct.
    """
    if end_utc <= start_utc:
        raise ValueError("to-utc must follow from-utc")
    duration = (end_utc - start_utc).total_seconds()
    if duration > max_duration_minutes * 60:
        raise ValueError(
            f"probe interval exceeds the {max_duration_minutes}-minute safety limit")
    if end_utc > datetime.now(UTC) - timedelta(minutes=1):
        raise ValueError("probe interval must end at least one minute in the past")

    if (not -12 <= server_offset_hours <= 14
            or server_offset_hours * 4 != int(server_offset_hours * 4)):
        raise ValueError(
            "server offset hours must be a quarter-hour value from -12 to +14")

    identity = inspect_connected(client, symbol, expected_server)
    bars, bar_synchronization = _synchronize_m1_history(
        client, symbol=symbol, start_utc=start_utc, end_utc=end_utc,
        server_offset_hours=server_offset_hours,
        max_wait_seconds=history_sync_window_seconds,
        retry_delay_seconds=history_retry_delay_seconds,
        monotonic=monotonic, sleep=sleep)
    bars_status = (bar_synchronization["attempts"][-1]["api_status"]
                   if bar_synchronization["attempts"] else client.last_error_info())
    tick_api_start = _utc_to_server_argument(start_utc, server_offset_hours)
    tick_api_end = _utc_to_server_argument(
        end_utc - timedelta(milliseconds=1), server_offset_hours)
    ticks = client.copy_ticks_range_utc_raw(
        symbol, tick_api_start, tick_api_end, flags="INFO")
    ticks_status = client.last_error_info()

    offset_seconds = int(server_offset_hours * 3600)
    bar_server_epochs = [int(row["time"]) for row in bars]
    bar_epochs = [epoch - offset_seconds for epoch in bar_server_epochs]
    tick_server_milliseconds = [int(row["time_msc"]) for row in ticks]
    tick_milliseconds = [stamp - offset_seconds * 1000
                         for stamp in tick_server_milliseconds]
    tick_sequences = [int(row["api_sequence"]) for row in ticks]
    point = float(identity["symbol_specification"].get("point") or 0.0)
    tick_spreads = [
        float(row["ask"]) - float(row["bid"])
        for row in ticks
        if row.get("bid") is not None and row.get("ask") is not None
        and float(row["ask"]) >= float(row["bid"])
    ]
    bar_spreads = [
        int(row["spread"]) for row in bars if row.get("spread") is not None
    ]

    def instant(epoch: int | None, *, milliseconds: bool = False) -> str | None:
        if epoch is None:
            return None
        divisor = 1000 if milliseconds else 1
        timespec = "milliseconds" if milliseconds else "seconds"
        return datetime.fromtimestamp(epoch / divisor, UTC).isoformat(
            timespec=timespec).replace("+00:00", "Z")

    bar_preview = [{
        "api_sequence": index,
        "time_utc": instant(bar_epochs[index - 1]),
        "time_server": _server_time(row["time"]),
        "time_epoch_server": int(row["time"]),
        "server_utc_offset_hours": server_offset_hours,
        "open": row["open"], "high": row["high"], "low": row["low"],
        "close": row["close"], "tick_volume": row["tick_volume"],
        "spread_points": row["spread"],
    } for index, row in enumerate(bars, start=1)]
    tick_preview_rows = ticks if len(ticks) <= 4 else ticks[:2] + ticks[-2:]
    tick_preview = [{
        "api_sequence": row["api_sequence"],
        "time_utc": instant(
            int(row["time_msc"]) - offset_seconds * 1000,
            milliseconds=True),
        "time_server": _server_time(row["time_msc"], milliseconds=True),
        "time_msc_server": int(row["time_msc"]),
        "server_utc_offset_hours": server_offset_hours,
        "bid": row["bid"], "ask": row["ask"],
        "spread_price": round(float(row["ask"]) - float(row["bid"]), 10),
        "flags": row["flags"],
    } for row in tick_preview_rows]

    bars_in_range = all(
        start_utc.timestamp() <= epoch < end_utc.timestamp()
        for epoch in bar_epochs)
    ticks_in_range = all(
        start_utc.timestamp() * 1000 <= stamp <= end_utc.timestamp() * 1000
        for stamp in tick_milliseconds)
    tick_second_consistency = all(
        int(row["time_msc"]) // 1000 == int(row["time"])
        for row in ticks)

    return {
        "sidecar_version": SIDECAR_VERSION,
        "status": ("PROBED_READ_ONLY_IN_MEMORY" if bars else
                   "HISTORY_UNAVAILABLE_OR_UNSYNCHRONIZED"),
        "created_at_utc": _utc_now_text(),
        "source": "MetaTrader5 Python API",
        "expected_server": expected_server,
        "exact_symbol": symbol,
        "requested_interval": {
            "from_utc": start_utc,
            "to_utc": end_utc,
            "semantics": "half-open [from_utc, to_utc)",
            "duration_seconds": int(duration),
            "maximum_duration_minutes": max_duration_minutes,
        },
        "timestamp_verification": {
            "interpretation": (
                "broker-server wall-clock epoch normalized to true UTC"),
            "interpretation_id": "BROKER_WALL_CLOCK_EPOCH",
            "verification_status": "PROVISIONAL_UNRESOLVED",
            "authority": "caller-supplied offset plus bounded probe; MT5 documented UTC semantics remain unreconciled",
            "broker_offset_applied": True,
            "server_utc_offset_hours": server_offset_hours,
            "tick_api_from_server_time": tick_api_start,
            "tick_api_to_server_time_inclusive": tick_api_end,
            "bar_epochs_roundtrip_to_utc": all(
                int(datetime.fromtimestamp(epoch, UTC).timestamp()) == epoch
                for epoch in bar_epochs),
            "tick_time_msc_matches_time_seconds": tick_second_consistency,
            "bar_timestamps_inside_requested_utc_window": bars_in_range,
            "tick_timestamps_inside_requested_utc_window": ticks_in_range,
        },
        "bars": {
            "api_status": bars_status,
            "history_status": bar_synchronization["status"],
            "synchronization": bar_synchronization,
            "rows": len(bars),
            "first_utc": instant(bar_epochs[0]) if bar_epochs else None,
            "last_utc": instant(bar_epochs[-1]) if bar_epochs else None,
            "timestamps_nondecreasing": all(
                earlier <= later for earlier, later in zip(bar_epochs, bar_epochs[1:])),
            "spread_points": {
                "observations": len(bar_spreads),
                "minimum": min(bar_spreads) if bar_spreads else None,
                "maximum": max(bar_spreads) if bar_spreads else None,
            },
            "sample": bar_preview,
        },
        "ticks": {
            "api_status": ticks_status,
            "historical_data_available": bool(ticks),
            "rows": len(ticks),
            "first_utc": (instant(tick_milliseconds[0], milliseconds=True)
                          if tick_milliseconds else None),
            "last_utc": (instant(tick_milliseconds[-1], milliseconds=True)
                         if tick_milliseconds else None),
            "original_api_order_preserved": True,
            "sequence_contiguous": tick_sequences == list(range(1, len(ticks) + 1)),
            "timestamps_nondecreasing": all(
                earlier <= later
                for earlier, later in zip(tick_milliseconds, tick_milliseconds[1:])),
            "same_millisecond_transitions": sum(
                earlier == later
                for earlier, later in zip(tick_milliseconds, tick_milliseconds[1:])),
            "spread_price": {
                "observations": len(tick_spreads),
                "minimum": round(min(tick_spreads), 10) if tick_spreads else None,
                "maximum": round(max(tick_spreads), 10) if tick_spreads else None,
                "average": (round(sum(tick_spreads) / len(tick_spreads), 10)
                            if tick_spreads else None),
            },
            "spread_points": {
                "minimum": (round(min(tick_spreads) / point, 4)
                            if tick_spreads and point > 0 else None),
                "maximum": (round(max(tick_spreads) / point, 4)
                            if tick_spreads and point > 0 else None),
            },
            "sample": tick_preview,
        },
        "orders_or_strategy_accessed": False,
        "performance_backtest_authorized": False,
        "files_written": False,
    }


def _normalise_offset_calendar(
        rows: Iterable[tuple[datetime, datetime, float]], *,
        start: datetime, end: datetime,
        closures: tuple[tuple[datetime, datetime], ...],
        ) -> tuple[tuple[datetime, datetime, float], ...]:
    """Validate exact, contiguous true-UTC coverage by server-offset eras."""
    calendar = tuple(sorted(rows, key=lambda item: item[0]))
    if not calendar:
        raise ValueError("a verified broker-server offset calendar is required")
    cursor = start
    selected: list[tuple[datetime, datetime, float]] = []
    previous_offset: float | None = None
    for raw_from, raw_to, raw_offset in calendar:
        if (raw_from.tzinfo is None or raw_from.utcoffset() != timedelta(0)
                or raw_to.tzinfo is None or raw_to.utcoffset() != timedelta(0)):
            raise ValueError("server offset calendar must use aware UTC boundaries")
        era_from = raw_from.astimezone(UTC)
        era_to = raw_to.astimezone(UTC)
        offset = float(raw_offset)
        if (era_to <= era_from or not -12 <= offset <= 14
                or offset * 4 != int(offset * 4)):
            raise ValueError("invalid server offset calendar entry")
        overlap_from = max(start, era_from)
        overlap_to = min(end, era_to)
        if overlap_to <= overlap_from:
            continue
        if overlap_from != cursor:
            raise ValueError("server offset calendar must cover the export without gaps")
        if previous_offset is not None and offset != previous_offset:
            if not any(closed_from <= overlap_from <= closed_to
                       for closed_from, closed_to in closures):
                raise ValueError(
                    "server offset transitions must occur inside a verified market closure")
        selected.append((overlap_from, overlap_to, offset))
        cursor = overlap_to
        previous_offset = offset
        if cursor == end:
            break
    if cursor != end:
        raise ValueError("server offset calendar does not cover the full export interval")
    return tuple(selected)


def _offset_slices(
        start: datetime, end: datetime,
        calendar: tuple[tuple[datetime, datetime, float], ...],
        ) -> Iterable[tuple[datetime, datetime, float]]:
    """Yield half-open true-UTC slices that never cross an offset transition."""
    for era_from, era_to, offset in calendar:
        overlap_from = max(start, era_from)
        overlap_to = min(end, era_to)
        if overlap_to > overlap_from:
            yield overlap_from, overlap_to, offset


def _covered_by_closure(
        start: datetime, end: datetime,
        closures: Iterable[tuple[datetime, datetime]]) -> bool:
    return any(closed_from <= start and closed_to >= end
               for closed_from, closed_to in closures)


def _history_chunk(
        client: Any, operation: Any, *, label: str, expected_empty: bool,
        max_wait_seconds: float, retry_delay_seconds: float,
        monotonic: Any, sleep: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read one chunk with bounded synchronization and a complete attempt audit."""
    if not 0 <= max_wait_seconds <= MAX_M1_SYNC_SECONDS:
        raise ValueError(
            f"history synchronization window must be between 0 and "
            f"{int(MAX_M1_SYNC_SECONDS)} seconds")
    if retry_delay_seconds <= 0:
        raise ValueError("history synchronization retry delay must be positive")

    started = monotonic()
    attempts: list[dict[str, Any]] = []
    while True:
        rows: list[dict[str, Any]] = []
        error: Exception | None = None
        try:
            rows = operation()
        except MT5Error as exc:
            error = exc
        elapsed = max(0.0, monotonic() - started)
        attempt = {
            "attempt": len(attempts) + 1,
            "rows": None if error is not None else len(rows),
            "api_status": client.last_error_info(),
            "elapsed_seconds": round(elapsed, 3),
        }
        if error is not None:
            attempt.update(error_type=type(error).__name__, error=str(error))
        attempts.append(attempt)

        if rows:
            return rows, attempts
        if expected_empty and error is None:
            attempt["expected_market_closure"] = True
            return [], attempts
        remaining = max_wait_seconds - elapsed
        if remaining <= 0:
            reason = str(error) if error is not None else "empty response"
            raise HistorySynchronizationError(
                f"{label} remained unavailable after {max_wait_seconds:g}s: {reason}",
                attempts,
            ) from error
        sleep(min(retry_delay_seconds, remaining))


def _ensure_free_space(path: Path, minimum_free_bytes: int) -> None:
    if minimum_free_bytes < 0:
        raise ValueError("minimum free bytes cannot be negative")
    if shutil.disk_usage(path).free < minimum_free_bytes:
        raise RuntimeError(
            f"insufficient free space in {path}; require at least "
            f"{minimum_free_bytes} free bytes")


def _new_temporary_path(directory: Path, label: str) -> Path:
    with tempfile.NamedTemporaryFile(
            mode="wb", delete=False, dir=directory,
            prefix=f".{label}.", suffix=".part") as handle:
        return Path(handle.name)


def _stream_bars_to_path(
        client: Any, *, symbol: str, start: datetime, end: datetime,
        path: Path, chunk_days: int, audit: list[dict[str, Any]],
        closures: tuple[tuple[datetime, datetime], ...],
        offset_calendar: tuple[tuple[datetime, datetime, float], ...],
        max_wait_seconds: float, retry_delay_seconds: float,
        minimum_free_bytes: int, ownership_check: Any,
        monotonic: Any, sleep: Any) -> int:
    total = 0
    api_chunk = 0
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=[
            "time", "time_server", "time_epoch_server",
            "server_utc_offset_hours", "open", "high", "low", "close",
            "volume", "spread_points", "real_volume",
        ])
        writer.writeheader()
        for logical_chunk, (chunk_start, chunk_end_inclusive) in enumerate(
                _chunk_ranges(start, end, chunk_days, timedelta(seconds=1)), start=1):
            chunk_end = chunk_end_inclusive + timedelta(seconds=1)
            for slice_start, slice_end, offset in _offset_slices(
                    chunk_start, chunk_end, offset_calendar):
                api_chunk += 1
                api_start = _utc_to_server_argument(slice_start, offset)
                api_end = _utc_to_server_argument(
                    slice_end - timedelta(seconds=1), offset)
                ownership_check()
                _ensure_free_space(path.parent, minimum_free_bytes)
                expected_empty = _covered_by_closure(
                    slice_start, slice_end, closures)
                rows, attempts = _history_chunk(
                    client,
                    lambda: client.copy_rates_range_utc_raw(
                        symbol, "M1", api_start, api_end),
                    label=f"M1 API chunk {api_chunk}",
                    expected_empty=expected_empty,
                    max_wait_seconds=max_wait_seconds,
                    retry_delay_seconds=retry_delay_seconds,
                    monotonic=monotonic, sleep=sleep,
                )
                writer.writerows({
                    "time": _bar_time(row["time"], offset),
                    "time_server": _server_time(row["time"]),
                    "time_epoch_server": row["time"],
                    "server_utc_offset_hours": offset,
                    "open": row["open"], "high": row["high"],
                    "low": row["low"], "close": row["close"],
                    "volume": row["tick_volume"],
                    "spread_points": row["spread"],
                    "real_volume": row["real_volume"],
                } for row in rows)
                total += len(rows)
                audit.append({
                    "operation": "copy_rates_range_server_time",
                    "logical_chunk": logical_chunk, "api_chunk": api_chunk,
                    "from_utc": slice_start,
                    "to_utc_exclusive": slice_end,
                    "server_utc_offset_hours": offset,
                    "api_from_server_time": api_start,
                    "api_to_server_time_inclusive": api_end,
                    "rows": len(rows),
                    "expected_market_closure": expected_empty,
                    "first_epoch_server": (
                        int(rows[0]["time"]) if rows else None),
                    "last_epoch_server": (
                        int(rows[-1]["time"]) if rows else None),
                    "first_utc": (
                        _bar_time(rows[0]["time"], offset) if rows else None),
                    "last_utc": (
                        _bar_time(rows[-1]["time"], offset) if rows else None),
                    "attempts": attempts,
                })
                handle.flush()
                ownership_check()
        os.fsync(handle.fileno())
    return total


def _stream_ticks_to_path(
        client: Any, *, symbol: str, start: datetime, end: datetime,
        path: Path, chunk_days: int, audit: list[dict[str, Any]],
        closures: tuple[tuple[datetime, datetime], ...],
        offset_calendar: tuple[tuple[datetime, datetime, float], ...],
        max_wait_seconds: float, retry_delay_seconds: float,
        minimum_free_bytes: int, ownership_check: Any,
        monotonic: Any, sleep: Any) -> int:
    total = 0
    dataset_sequence = 0
    api_chunk = 0
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=[
            "time", "time_server", "time_epoch_server", "time_msc_server",
            "time_msc_utc", "server_utc_offset_hours", "bid", "ask", "last",
            "volume", "flags", "volume_real", "sequence", "api_chunk",
            "api_sequence",
        ])
        writer.writeheader()
        for logical_chunk, (chunk_start, chunk_end_inclusive) in enumerate(
                _chunk_ranges(
                    start, end, chunk_days, timedelta(milliseconds=1)), start=1):
            chunk_end = chunk_end_inclusive + timedelta(milliseconds=1)
            for slice_start, slice_end, offset in _offset_slices(
                    chunk_start, chunk_end, offset_calendar):
                api_chunk += 1
                api_start = _utc_to_server_argument(slice_start, offset)
                api_end = _utc_to_server_argument(
                    slice_end - timedelta(milliseconds=1), offset)
                ownership_check()
                _ensure_free_space(path.parent, minimum_free_bytes)
                expected_empty = _covered_by_closure(
                    slice_start, slice_end, closures)
                rows, attempts = _history_chunk(
                    client,
                    lambda: client.copy_ticks_range_utc_raw(
                        symbol, api_start, api_end, flags="INFO"),
                    label=f"tick API chunk {api_chunk}",
                    expected_empty=expected_empty,
                    max_wait_seconds=max_wait_seconds,
                    retry_delay_seconds=retry_delay_seconds,
                    monotonic=monotonic, sleep=sleep,
                )
                offset_milliseconds = int(offset * 3_600_000)
                for row in rows:  # API order is authoritative; never sort or deduplicate.
                    dataset_sequence += 1
                    writer.writerow({
                        "time": _tick_time(row, offset),
                        "time_server": _server_time(
                            row["time_msc"], milliseconds=True),
                        "time_epoch_server": row["time"],
                        "time_msc_server": row["time_msc"],
                        "time_msc_utc": int(row["time_msc"]) - offset_milliseconds,
                        "server_utc_offset_hours": offset,
                        "bid": row["bid"], "ask": row["ask"],
                        "last": row["last"], "volume": row["volume"],
                        "flags": row["flags"],
                        "volume_real": row["volume_real"],
                        "sequence": dataset_sequence, "api_chunk": api_chunk,
                        "api_sequence": row["api_sequence"],
                    })
                total += len(rows)
                audit.append({
                    "operation": "copy_ticks_range_server_time",
                    "logical_chunk": logical_chunk, "api_chunk": api_chunk,
                    "from_utc": slice_start,
                    "to_utc_exclusive": slice_end,
                    "server_utc_offset_hours": offset,
                    "api_from_server_time": api_start,
                    "api_to_server_time_inclusive": api_end,
                    "rows": len(rows),
                    "expected_market_closure": expected_empty,
                    "first_time_msc_server": (
                        int(rows[0]["time_msc"]) if rows else None),
                    "last_time_msc_server": (
                        int(rows[-1]["time_msc"]) if rows else None),
                    "first_utc": (
                        _tick_time(rows[0], offset) if rows else None),
                    "last_utc": (
                        _tick_time(rows[-1], offset) if rows else None),
                    "first_dataset_sequence": (
                        dataset_sequence - len(rows) + 1 if rows else None),
                    "last_dataset_sequence": dataset_sequence if rows else None,
                    "attempts": attempts,
                })
                handle.flush()
                ownership_check()
        os.fsync(handle.fileno())
    return total


def export_connected(
        client: Any, *, symbol: str, expected_server: str,
        start_utc: datetime, end_utc: datetime, output_dir: Path,
        provenance: str, license_name: str, calendar: str,
        bar_chunk_days: int = 30, tick_chunk_days: int = 1,
        market_closures: Iterable[tuple[datetime, datetime]] = (),
        server_offset_calendar: Iterable[tuple[datetime, datetime, float]] = (),
        offset_calendar_source: str = "",
        max_wait_seconds: float = MAX_M1_SYNC_SECONDS,
        retry_delay_seconds: float = M1_SYNC_RETRY_SECONDS,
        minimum_free_bytes: int = 5 * 1024 ** 3,
        ownership_check: Any = lambda: None,
        overwrite_existing: bool = False,
        monotonic: Any = time.monotonic, sleep: Any = time.sleep) -> dict[str, Any]:
    """Stream raw M1/ticks to atomic files without retaining the dataset in RAM."""
    if end_utc <= start_utc:
        raise ValueError("to-utc must follow from-utc")
    if not str(offset_calendar_source).strip():
        raise ValueError("verified server offset calendar source is required")
    if bar_chunk_days <= 0 or bar_chunk_days > 30:
        raise ValueError("bar chunk days must be between 1 and 30")
    if tick_chunk_days != 1:
        raise ValueError("tick chunk days must be exactly 1 for bounded memory use")

    closure_rows = tuple(market_closures)
    for closed_from, closed_to in closure_rows:
        if (closed_from.tzinfo is None or closed_from.utcoffset() != timedelta(0)
                or closed_to.tzinfo is None or closed_to.utcoffset() != timedelta(0)):
            raise ValueError("market closures must use timezone-aware UTC timestamps")
    closures = tuple((closed_from.astimezone(UTC), closed_to.astimezone(UTC))
                     for closed_from, closed_to in closure_rows)
    for closed_from, closed_to in closures:
        if closed_to <= closed_from:
            raise ValueError("market closure end must follow its start")
    offset_calendar = _normalise_offset_calendar(
        server_offset_calendar, start=start_utc, end=end_utc,
        closures=closures)

    identity = inspect_connected(client, symbol, expected_server)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    _ensure_free_space(output_dir, minimum_free_bytes)

    bars_path = output_dir / f"{symbol}_M1.csv"
    ticks_path = output_dir / f"{symbol}_ticks.csv"
    metadata_path = output_dir / f"{symbol}_metadata.json"
    final_paths = (
        bars_path, ticks_path, metadata_path,
        bars_path.with_name(bars_path.name + ".sha256"),
        ticks_path.with_name(ticks_path.name + ".sha256"),
        metadata_path.with_name(metadata_path.name + ".sha256"),
    )
    existing = [path for path in final_paths if path.exists()]
    if existing and not overwrite_existing:
        raise FileExistsError(
            "refusing to overwrite existing acquisition files: "
            + ", ".join(path.name for path in existing))

    audit: list[dict[str, Any]] = []
    bars_temp = _new_temporary_path(output_dir, bars_path.name)
    ticks_temp = _new_temporary_path(output_dir, ticks_path.name)
    metadata_temp = _new_temporary_path(output_dir, metadata_path.name)
    temporary_paths = (bars_temp, ticks_temp, metadata_temp)
    try:
        bars_count = _stream_bars_to_path(
            client, symbol=symbol, start=start_utc, end=end_utc,
            path=bars_temp, chunk_days=bar_chunk_days, audit=audit,
            closures=closures, offset_calendar=offset_calendar,
            max_wait_seconds=max_wait_seconds,
            retry_delay_seconds=retry_delay_seconds,
            minimum_free_bytes=minimum_free_bytes,
            ownership_check=ownership_check,
            monotonic=monotonic, sleep=sleep)
        ticks_count = _stream_ticks_to_path(
            client, symbol=symbol, start=start_utc, end=end_utc,
            path=ticks_temp, chunk_days=tick_chunk_days, audit=audit,
            closures=closures, offset_calendar=offset_calendar,
            max_wait_seconds=max_wait_seconds,
            retry_delay_seconds=retry_delay_seconds,
            minimum_free_bytes=minimum_free_bytes,
            ownership_check=ownership_check,
            monotonic=monotonic, sleep=sleep)
        if not bars_count:
            raise RuntimeError("MT5 returned no M1 bars for the requested interval")
        if not ticks_count:
            raise RuntimeError(
                "MT5 returned no bid/ask information ticks for the requested interval")

        bars_digest = _file_digest(bars_temp, label=bars_path.name)
        ticks_digest = _file_digest(ticks_temp, label=ticks_path.name)
        metadata = {
            **identity,
            "status": "EXPORTED_ACQUISITION_ONLY",
            "provenance": provenance,
            "license": license_name,
            "calendar": calendar,
            "timestamp_semantics": "utc_iso",
            "raw_timestamp_semantics": "broker_server_wall_clock_epoch",
            "timestamp_interpretation": "BROKER_WALL_CLOCK_EPOCH",
            "timestamp_verification_status": "PROVISIONAL_UNRESOLVED",
            "timestamp_authority": str(offset_calendar_source).strip(),
            "timestamp_normalization": {
                "method": "subtract dated server UTC offset from raw server epoch",
                "offset_calendar_source": str(offset_calendar_source).strip(),
                "server_offset_calendar": offset_calendar,
                "raw_server_epoch_columns_preserved": True,
            },
            "market_closures": closures,
            "requested_interval": {
                "from_utc_inclusive": start_utc,
                "to_utc_exclusive": end_utc,
            },
            "datasets": {
                "bars": {**bars_digest, "rows": bars_count, "timeframe": "M1",
                         "quote_basis": "bid", "volume_basis": "tick_volume"},
                "ticks": {**ticks_digest, "rows": ticks_count, "timeframe": "TICK",
                          "quote_basis": "bid_ask", "ordering": "MT5 API order",
                          "sequence": "one-based dataset sequence"},
            },
            "api_calls": audit,
            "performance_backtest_authorized": False,
        }
        with metadata_temp.open("w", encoding="utf-8", newline="") as handle:
            handle.write(json.dumps(
                _json_safe(metadata), sort_keys=True, indent=2,
                ensure_ascii=False, allow_nan=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        metadata_digest = _file_digest(metadata_temp, label=metadata_path.name)

        bars_temp.replace(bars_path)
        ticks_temp.replace(ticks_path)
        metadata_temp.replace(metadata_path)
        _write_digest_file(bars_path, bars_digest)
        _write_digest_file(ticks_path, ticks_digest)
        _write_digest_file(metadata_path, metadata_digest)
        metadata["metadata_sidecar"] = metadata_digest
        return _json_safe(metadata)
    finally:
        for path in temporary_paths:
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass



def _write_failure_sidecar(output_dir: Path, symbol: str, error: Exception) -> None:
    payload = {
        "sidecar_version": SIDECAR_VERSION,
        "status": "FAILED_ACQUISITION_PARTIAL_FILES_POSSIBLE",
        "created_at_utc": _utc_now_text(),
        "symbol": symbol,
        "error_type": type(error).__name__,
        "error": str(error),
        "performance_backtest_authorized": False,
    }
    path = Path(output_dir) / f"{symbol}_failed_metadata.json"
    _atomic_text(path, json.dumps(payload, sort_keys=True, indent=2) + "\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only MT5 Model 2 historical-data acquisition")
    parser.add_argument("--maintenance-authorized", action="store_true",
                        help="confirm the scanner is intentionally stopped")
    parser.add_argument("--terminal-path", default="",
                        help="path of the already-running terminal64.exe")
    parser.add_argument("--db-path", type=Path, default=DATA_DIR / "trading.db")
    parser.add_argument("--expected-server", default="MetaQuotes-Demo")
    parser.add_argument("--symbol", default="XAUUSD")
    commands = parser.add_subparsers(dest="command", required=True)

    inspect_parser = commands.add_parser("inspect", help="print identity/spec metadata only")
    inspect_parser.add_argument("--metadata-json", type=Path)

    probe_parser = commands.add_parser(
        "probe", help="read one bounded M1/tick window and print an in-memory summary")
    probe_parser.add_argument("--probe-authorized", action="store_true")
    probe_parser.add_argument("--server-offset-hours", type=float,
                              help="verified server minus UTC offset for this window")
    probe_parser.add_argument("--from-utc", required=True, type=parse_utc_argument)
    probe_parser.add_argument("--to-utc", required=True, type=parse_utc_argument)

    export_parser = commands.add_parser("export", help="write raw M1/tick datasets")
    export_parser.add_argument("--acknowledge-data-write", action="store_true")
    export_parser.add_argument("--from-utc", required=True, type=parse_utc_argument)
    export_parser.add_argument("--to-utc", required=True, type=parse_utc_argument)
    export_parser.add_argument("--output-dir", required=True, type=Path)
    export_parser.add_argument("--provenance", required=True)
    export_parser.add_argument("--license", dest="license_name", required=True)
    export_parser.add_argument("--calendar", required=True)
    export_parser.add_argument("--bar-chunk-days", type=int, default=30)
    export_parser.add_argument("--tick-chunk-days", type=int, default=1)
    export_parser.add_argument(
        "--market-closure", action="append", type=parse_market_closure, default=[],
        help="verified closed interval FROM_UTC/TO_UTC; repeat as needed")
    export_parser.add_argument(
        "--server-offset", action="append", type=parse_server_offset, default=[],
        help="verified era FROM_UTC/TO_UTC=OFFSET_HOURS; repeat as needed")
    export_parser.add_argument(
        "--offset-calendar-source", required=True,
        help="provenance/version for the historical server-offset calendar")
    export_parser.add_argument("--sync-wait-seconds", type=float,
                               default=MAX_M1_SYNC_SECONDS)
    export_parser.add_argument("--retry-delay-seconds", type=float,
                               default=M1_SYNC_RETRY_SECONDS)
    export_parser.add_argument("--minimum-free-gb", type=float, default=5.0)
    export_parser.add_argument("--overwrite-existing", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not args.maintenance_authorized:
        print("Refusing MT5 access: --maintenance-authorized is required.", file=sys.stderr)
        return 2
    if args.command == "probe" and not args.probe_authorized:
        print("Refusing probe: --probe-authorized is required.", file=sys.stderr)
        return 2
    if args.command == "probe" and args.server_offset_hours is None:
        print("Refusing probe: --server-offset-hours is required.", file=sys.stderr)
        return 2
    if args.command == "export" and not args.acknowledge_data_write:
        print("Refusing export: --acknowledge-data-write is required.", file=sys.stderr)
        return 2
    if args.command == "export" and not args.server_offset:
        print("Refusing export: at least one --server-offset is required.",
              file=sys.stderr)
        return 2
    if args.command == "export" and args.minimum_free_gb < 0:
        print("Refusing export: --minimum-free-gb cannot be negative.", file=sys.stderr)
        return 2

    settings = get_settings()
    terminal_path = args.terminal_path or settings.mt5_terminal_path
    if not terminal_path:
        print("Refusing MT5 access: --terminal-path is required.", file=sys.stderr)
        return 2

    client: MT5Client | None = None
    connected = False
    try:
        ownership = assert_safe_mt5_ownership(
            db_path=args.db_path, terminal_path=terminal_path)
        # Do not pass account credentials: this tool may attach only to the account
        # already open in the one terminal proven above; it must never log in or
        # change the terminal's account/server.
        safe_settings = replace(
            settings, mt5_terminal_path=terminal_path,
            mt5_login=None, mt5_password=None, mt5_server=None)
        client = MT5Client(safe_settings)
        client.connect()
        connected = True

        # Detect a terminal restart/race immediately after attach. A changed PID
        # means initialize did not attach to the terminal inspected above.
        after = assert_safe_mt5_ownership(
            db_path=args.db_path, terminal_path=terminal_path)
        if after["terminal_pid"] != ownership["terminal_pid"]:
            raise OwnershipError("terminal PID changed during attach; refusing to continue")

        if args.command == "inspect":
            result = inspect_connected(client, args.symbol, args.expected_server)
            text = json.dumps(_json_safe(result), sort_keys=True, indent=2,
                              ensure_ascii=False, allow_nan=False) + "\n"
            if args.metadata_json:
                _atomic_text(args.metadata_json, text)
                digest = _file_digest(args.metadata_json)
                _write_digest_file(args.metadata_json, digest)
            else:
                print(text, end="")
        elif args.command == "probe":
            result = probe_connected(
                client, symbol=args.symbol, expected_server=args.expected_server,
                start_utc=args.from_utc, end_utc=args.to_utc,
                server_offset_hours=args.server_offset_hours)
            print(json.dumps(_json_safe(result), sort_keys=True, indent=2,
                             ensure_ascii=False, allow_nan=False))
            if result["status"] == "HISTORY_UNAVAILABLE_OR_UNSYNCHRONIZED":
                return 2
        else:
            def verify_ownership() -> None:
                current = assert_safe_mt5_ownership(
                    db_path=args.db_path, terminal_path=terminal_path)
                if current["terminal_pid"] != ownership["terminal_pid"]:
                    raise OwnershipError(
                        "terminal PID changed during export; refusing to continue")

            result = export_connected(
                client, symbol=args.symbol, expected_server=args.expected_server,
                start_utc=args.from_utc, end_utc=args.to_utc,
                output_dir=args.output_dir, provenance=args.provenance,
                license_name=args.license_name, calendar=args.calendar,
                bar_chunk_days=args.bar_chunk_days,
                tick_chunk_days=args.tick_chunk_days,
                market_closures=args.market_closure,
                server_offset_calendar=args.server_offset,
                offset_calendar_source=args.offset_calendar_source,
                max_wait_seconds=args.sync_wait_seconds,
                retry_delay_seconds=args.retry_delay_seconds,
                minimum_free_bytes=int(args.minimum_free_gb * 1024 ** 3),
                ownership_check=verify_ownership,
                overwrite_existing=args.overwrite_existing)
            print(json.dumps(result["datasets"], sort_keys=True, indent=2))
        return 0
    except HistorySynchronizationError as exc:
        print(json.dumps(_json_safe({
            "status": "HISTORY_ACQUISITION_ERROR",
            "error_type": type(exc.__cause__).__name__ if exc.__cause__ else type(exc).__name__,
            "error": str(exc.__cause__ or exc),
            "attempts": exc.attempts,
            "files_written": False,
            "orders_or_strategy_accessed": False,
            "performance_backtest_authorized": False,
        }), sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False),
              file=sys.stderr)
        return 2
    except (OwnershipError, MT5Error, RuntimeError, ValueError) as exc:
        if args.command == "export":
            try:
                _write_failure_sidecar(args.output_dir, args.symbol, exc)
            except Exception:
                pass
        print(f"Refusing/failed safely: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        if client is not None and connected:
            client.disconnect()


if __name__ == "__main__":  # pragma: no cover - exercised only by an operator
    raise SystemExit(main())
