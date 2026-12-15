"""Append-only Telegram message-ID journal (Phase 3 Task 8, §4.2-B).

Durability backstop for the queue-payload path: immediately after
`send_signal` returns — before `Executor.execute` — the scanner appends
one JSON line `{fingerprint, signal_id, telegram_message_ids, ts}` to
`data/intelligence_outbox.jsonl`. One append-mode write per signal, no
fsync (the accepted residual window is documented in architecture §4.2:
power loss discarding the last un-fsynced line loses that id permanently,
recorded as `skipped_no_message_id`). Exceptions are swallowed by the
caller-side helper returning False (payload path still covers the signal
unless the process also dies in the residual window).

The intelligence worker is the only reader/DB writer: it ingests at
startup and each cycle, upserts ids into analysis rows (creating the
queued row when the queue job was lost), and archives the consumed file
by rename once fully persisted. A sharing violation during rotation
(Windows) simply defers to the next cycle. Duplicate lines are harmless:
attachment is idempotent and edits are attempted once per destination.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from config import DATA_DIR
from trading import time_utils as tu

log = logging.getLogger(__name__)

JOURNAL_NAME = "intelligence_outbox.jsonl"
ARCHIVE_NAME = "intelligence_outbox.archived.jsonl"


def journal_path(settings=None) -> Path:
    """Journal location under the configured data directory."""
    return DATA_DIR / JOURNAL_NAME


def archive_path(path: Path) -> Path:
    return path.with_name(ARCHIVE_NAME)


def append_record(path: Path, record: dict) -> bool:
    """Append one JSON line. Returns False (never raises) on any failure."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, separators=(",", ":"), sort_keys=True)
        # Open-per-append (signals are rare): keeps worker rotation free of
        # held-handle sharing violations, at negligible cost. No fsync.
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return True
    except Exception as exc:
        log.warning("intelligence journal append failed: %s", exc)
        return False


def make_record(fingerprint: str, signal_id, telegram_message_ids: dict) -> dict:
    return {
        "fingerprint": fingerprint,
        "signal_id": signal_id,
        "telegram_message_ids": dict(telegram_message_ids or {}),
        "ts": tu.now_utc().isoformat(),
    }


def read_records(path: Path):
    """(records, malformed_count). Missing file reads as empty."""
    if not path.exists():
        return [], 0
    records, malformed = [], 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        log.warning("intelligence journal unreadable: %s", exc)
        return [], 0
    for line in lines:
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
            if not isinstance(parsed, dict) or not parsed.get("fingerprint"):
                raise ValueError("bad record")
            records.append(parsed)
        except (ValueError, TypeError):
            malformed += 1
    return records, malformed


def rotate(path: Path) -> bool:
    """Archive the consumed journal by rename. False (defer) on any error,
    e.g. a Windows sharing violation while the scanner is appending."""
    try:
        if not path.exists() or path.stat().st_size == 0:
            return False
        os.replace(path, archive_path(path))
        return True
    except OSError as exc:
        log.warning("intelligence journal rotation deferred: %s", exc)
        return False
