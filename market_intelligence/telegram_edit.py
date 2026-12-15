"""Original-message Telegram edit service (Phase 3 Task 8, §4.2 lifecycle).

Runs only on the intelligence worker thread. When a signal analysis
reaches a terminal state, this service edits the *original* alert
message(s) in place — primary chat and channel mirror — replacing the
pending line with the completed verdict presentation (or an honest
unavailable line). Architecture §4.2 item 6 governs reliability:

- exactly one attempt per destination;
- HTTP 429 honours Telegram's `retry_after` (capped) and retries that
  destination exactly once;
- "message is not modified" is idempotent success;
- any other failure is terminal for that message (`failed`, redacted
  reason in `provider_runs(kind="telegram_edit")`) — no retry loop and
  **never a replacement/second message**.

The edited text re-renders the original alert from the persisted signal
row with the same bulletin used at send time, so only the intelligence
block changes. Evidence lines are dropped first if the 4096-char cap
binds; the signal block, verdict and summary are never truncated away.
All provider/LLM text is flattened to single lines (plain-text send, no
parse_mode) and carries no keys or diagnostics.
"""
from __future__ import annotations

import logging
import time
from dataclasses import MISSING
from dataclasses import fields as dc_fields
from types import SimpleNamespace

from trading import time_utils as tu
from trading.signal_engine import Signal as DomainSignal

from .redaction import redact

log = logging.getLogger(__name__)

TELEGRAM_MAX_CHARS = 4096
PENDING_LINE = "AI analysis: Pending"


def _one_line(value) -> str:
    return " ".join(str(value or "").split())


def render_intel_block(analysis, *, max_items: int = 6) -> str:
    """Completed/unavailable presentation replacing the pending line."""
    verdict = (getattr(analysis, "verdict", None) or "").upper()
    status = getattr(analysis, "status", "") or ""
    lines: list[str] = []
    if verdict == "UNAVAILABLE" or status != "completed":
        lines.append(f"AI analysis: Unavailable ({status or 'unknown'}) — "
                     "no verdict could be produced.")
        for unknown in (getattr(analysis, "unknowns", None) or [])[:2]:
            lines.append(f"Unknown: {_one_line(unknown)[:200]}")
        return "\n".join(lines)

    lines.append(f"AI analysis: {verdict}")
    summary = _one_line(getattr(analysis, "summary", ""))
    if summary:
        lines.append(summary[:600])

    def fact_block(title, items):
        shown = 0
        for entry in items or []:
            if shown >= max_items:
                break
            if isinstance(entry, dict):
                text = _one_line(entry.get("text"))[:280]
                stance = _one_line(entry.get("stance")) or "neutral"
                evidence = _one_line(entry.get("evidence"))
                if text:
                    lines.append(f"{title}: {text} [{stance} · {evidence}]")
                    shown += 1
            elif isinstance(entry, str) and entry.strip():
                lines.append(f"{title}: {_one_line(entry)[:280]}")
                shown += 1

    fact_block("Fact", getattr(analysis, "facts", None))
    fact_block("Reading", getattr(analysis, "interpretation", None))
    for title, values in (("Supporting", getattr(analysis, "bullish_factors", None)),
                          ("Conflicting", getattr(analysis, "bearish_factors", None)),
                          ("Risk", getattr(analysis, "risks", None))):
        fact_block(title, values)

    shown = 0
    for ref in getattr(analysis, "evidence_refs", None) or []:
        if shown >= max_items:
            break
        if isinstance(ref, dict) and ref.get("label"):
            lines.append(
                f"Evidence: {_one_line(ref.get('label'))[:200]} "
                f"({ _one_line(ref.get('kind')) or '—'})")
            shown += 1
    return "\n".join(lines)


def _namespace_from_signal_row(row):
    """Domain-Signal-shaped namespace for the alert formatter."""
    values = {}
    for f in dc_fields(DomainSignal):
        if hasattr(row, f.name):
            values[f.name] = getattr(row, f.name)
        elif f.default is not MISSING:
            values[f.name] = f.default
        elif f.default_factory is not MISSING:  # type: ignore[misc]
            values[f.name] = f.default_factory()  # type: ignore[misc]
        else:
            values[f.name] = None
    return SimpleNamespace(**values)


def render_edited_text(analysis, signal_row, *, bulletin: str | None) -> str:
    """Original alert + bulletin + completed block, within Telegram's cap."""
    from notifications.telegram import format_signal_alert

    namespace = _namespace_from_signal_row(signal_row)
    # Shrink evidence first (never the verdict/summary): fewer items per pass.
    for max_items in (6, 4, 2, 1, 0):
        block = render_intel_block(analysis, max_items=max_items)
        text = format_signal_alert(namespace, bulletin=bulletin,
                                   intel_block=block)
        if len(text) <= TELEGRAM_MAX_CHARS:
            return text
    # Last resort: keep the deterministic signal block + verdict header.
    block = render_intel_block(analysis, max_items=0)
    text = format_signal_alert(namespace, bulletin=None, intel_block=block)
    return text[:TELEGRAM_MAX_CHARS]


class TelegramEditService:
    """Edit-on-terminal for one analysis fingerprint (worker thread only)."""

    def __init__(self, repo, notifier, *, sleep_fn=time.sleep,
                 now_fn=tu.now_utc, max_retry_after: float = 60.0):
        self.repo = repo
        self.notifier = notifier
        self._sleep = sleep_fn
        self._now = now_fn
        self.max_retry_after = max(0.0, float(max_retry_after))
        token = getattr(getattr(notifier, "settings", None),
                        "telegram_bot_token", "")
        self._secrets = (token,) if token else ()

    # ------------------------------------------------------------------ #
    def _destinations(self, refs: dict) -> list[tuple[str, object, int]]:
        settings = getattr(self.notifier, "settings", None)
        chat_id = getattr(settings, "telegram_chat_id", "") or ""
        channel_id = getattr(self.notifier, "channel_id", "") or ""
        by_key = {"chat": chat_id, "channel": channel_id}
        out = []
        for key, message_id in (refs or {}).items():
            dest_chat = by_key.get(str(key))
            try:
                mid = int(message_id)
            except (TypeError, ValueError):
                continue
            if dest_chat and mid:
                out.append((str(key), dest_chat, mid))
        out.sort(key=lambda item: item[0] != "chat")
        return out

    def _record_run(self, *, ok: bool, error: str = "") -> None:
        try:
            now = self._now()
            self.repo.record_provider_run(
                provider="telegram", kind="telegram_edit",
                started_at_utc=now, finished_at_utc=now, ok=ok,
                items_count=1, error_reason=redact(error, self._secrets)[:512] if error else None,
                detail={})
        except Exception as exc:  # diagnostics must never break the edit path
            log.warning("telegram_edit diagnostic failed: %s", exc)

    def _set_status(self, fingerprint: str, status: str, *, edited: bool) -> None:
        fields = {"telegram_edit_status": status}
        if edited:
            fields["telegram_edited_at_utc"] = self._now()
        self.repo.finish_analysis(fingerprint, fields)

    # ------------------------------------------------------------------ #
    def edit_for_fingerprint(self, fingerprint: str, *, refs: dict | None = None,
                             bulletin: str | None = None) -> str:
        """Attempt the in-place edit(s); returns the recorded edit status."""
        analysis = self.repo.get_analysis_by_fingerprint(fingerprint)
        if analysis is None:
            return "failed"
        existing = getattr(analysis, "telegram_edit_status", None)
        if existing in ("edited", "failed"):
            return existing  # once-only: duplicates never re-edit
        refs = dict(refs or {})
        stored = getattr(analysis, "telegram_message_ids", None) or {}
        for key, value in stored.items():
            refs.setdefault(key, value)
        destinations = self._destinations(refs)
        if not destinations:
            self._set_status(fingerprint, "skipped_no_message_id", edited=False)
            return "skipped_no_message_id"

        signal_row = None
        if getattr(analysis, "signal_id", None) is not None:
            signal_row = self.repo.get_signal(analysis.signal_id)
        if signal_row is None:
            self._set_status(fingerprint, "failed", edited=False)
            self._record_run(ok=False, error="signal_row_missing")
            return "failed"

        text = render_edited_text(analysis, signal_row, bulletin=bulletin)
        all_ok = True
        for _key, chat_id, message_id in destinations:
            result = self.notifier.edit_message(chat_id, message_id, text)
            if not result.ok and result.retry_after is not None:
                # Architecture §4.2 item 6: honour retry_after (capped),
                # retry that destination exactly once.
                self._sleep(min(float(result.retry_after), self.max_retry_after))
                result = self.notifier.edit_message(chat_id, message_id, text)
            if result.ok:
                self._record_run(ok=True)
            else:
                all_ok = False
                self._record_run(ok=False, error=result.error or "edit_failed")
        status = "edited" if all_ok else "failed"
        self._set_status(fingerprint, status, edited=all_ok)
        return status
