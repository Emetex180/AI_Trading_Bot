"""Telegram notifications (ALERT ONLY).

Every message is explicitly labelled an *alert*. Telegram is a one-way
broadcast channel used to inform — it never carries a trade instruction, never
confirms execution, and the notifier has no knowledge of the executor. Marking
is done both in the message body ("ALERT ONLY — not an execution request") and,
when enabled, with the dedicated ``send_message`` transport kept injectable so
tests never call the network.

The strategy may emit signals whose AI overlay is unavailable
(``ai_status == AI_UNAVAILABLE``); those are still alertable but flagged so a
reader never mistakes them for fully vetted trades.

Destination
-----------
One alert, posted twice when a channel is configured. ``TELEGRAM_CHAT_ID`` is
the primary destination and is what :meth:`TelegramNotifier.send_signal`
reports on; ``TELEGRAM_CHANNEL_ID`` — normally a broadcast channel — receives
the *identical* body, built once and handed to both transports, so the two
destinations cannot drift apart. With no channel id set nothing changes: the
message goes to the primary chat and nowhere else.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable

import requests  # type: ignore

from config import Settings, get_settings
from trading.liquidity import LEVEL_LABELS
from trading.model2 import is_model_2, model_label, model_meta
from trading.model2_sessions import MODEL_2_SESSION_INDEX
from trading.risk_manager import risk_reward_points
from trading.sessions import SESSION_INDEX
from trading.signal_engine import Signal
from trading.time_utils import (FMT_CLOCK_12H, FMT_DATETIME_12H, strftime_12h)

log = logging.getLogger(__name__)

# Hard-coded safety suffix appended to every alert body.
ALERT_ONLY_TAG = "⚠️ ALERT ONLY — not an execution request. AUTO_TRADING gating applies."


@dataclass(frozen=True)
class SendResult:
    ok: bool
    http_status: int | None = None
    error: str = ""


def _transport_telegram(bot_token: str, chat_id: str, text: str,
                        timeout: float) -> SendResult:
    """POST to the Telegram Bot API sendMessage endpoint."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    try:
        resp = requests.post(url, json=payload, timeout=timeout)
    except Exception as exc:
        return SendResult(ok=False, error=f"transport_error:{exc}")
    if resp.status_code != 200:
        return SendResult(ok=False, http_status=resp.status_code,
                          error=f"telegram_http_{resp.status_code}")
    body = resp.json()
    if not body.get("ok"):
        return SendResult(ok=False, http_status=resp.status_code,
                          error=f"telegram_api:{body.get('description', 'unknown')}")
    return SendResult(ok=True, http_status=resp.status_code)


def _price(value: float | None, digits: int) -> str:
    """Format a price at the instrument's own precision.

    Falls back to 2 decimals when the signal carries no precision (a hand-built
    signal, or an asset the registry has no digits for) rather than printing a
    raw float.
    """
    if value is None:
        return "-"
    places = digits if digits and digits > 0 else 2
    return f"{value:.{places}f}"


def _points(value: float | None, digits: int) -> str:
    """Risk/reward expressed in price points, at the instrument's precision."""
    if value is None:
        return "-"
    return f"{_price(value, digits)} pts"


def _ny(ts) -> str:
    """A New York datetime on the operator's clock (``2026-10-14 1:45 PM``).

    These are the stored ``*_ny`` wall clocks, so they are formatted directly
    rather than converted — and by the shared formatter, so an alert states a
    session time the same way the dashboard and the engine log do.
    """
    return strftime_12h(ts, FMT_DATETIME_12H) if ts else "-"


def _hm(ts) -> str:
    """The time of day of a New York datetime (``1:45 PM``)."""
    return strftime_12h(ts, FMT_CLOCK_12H) if ts else "-"


def _session_label(key: str) -> str:
    """Session key -> the name a trader reads ("ny_am" → "NY AM").

    Both models' tables are consulted because a signal's session key comes from
    whichever engine produced it. The lookup order is harmless: the two key
    namespaces are disjoint (Model 2's are all ``m2_``-prefixed), so a Model 1 key
    always resolves in the first table and its label is unchanged.
    """
    window = SESSION_INDEX.get(key) or MODEL_2_SESSION_INDEX.get(key)
    return window.label if window else (key or "-")


def _session_with_hours(key: str) -> str:
    """Session key -> ``NY AM (7:00 AM – 10:59 AM NY)``.

    The label alone does not say *when* the session ran, and a trader checking an
    alert against the clock needs that. The bounds come from the same window
    table that classified the setup, in the operator's 12-hour form, so the alert
    cannot quote hours the engine was not using.
    """
    window = SESSION_INDEX.get(key) or MODEL_2_SESSION_INDEX.get(key)
    if window is None:
        return _session_label(key)
    return f"{window.label} ({window.range_12h} NY)"


def _level_label(kind: str) -> str:
    """Liquidity kind -> its display name ("PDL" → "Previous Day Low")."""
    return LEVEL_LABELS.get(kind, kind.replace("_", " ").title()) if kind else "-"


def _model2_sequence(signal: Signal) -> list[str]:
    """A Model 2 alert's purge → confirmation lineage, in place of Model 1's.

    Reads the model's own provenance out of ``model_meta`` — the level that was
    taken, which session and day it came from, and the purge candle's extremes —
    so the alert says exactly what the engine decided on rather than making the
    reader infer it from the entry and stop.
    """
    meta = model_meta(signal)
    d = signal.digits

    def _seq(label: str, value: str) -> str:
        return f"  {label:<19}{value}"

    side = meta.get("liquidity_side")
    source = meta.get("liquidity_source_session_label") or "-"
    source_date = meta.get("liquidity_source_date") or "-"
    level = meta.get("liquidity_level")
    high = meta.get("purge_candle_high")
    low = meta.get("purge_candle_low")
    timeframe = meta.get("timeframe") or "M15"

    if meta.get("ruleset") == "model2-v0.3-observation":
        # Versioned diagnostic rendering only. The Model 2 scanner does not
        # broadcast these as approved entry signals while Q03/Q11 are open.
        return ["", "Sequence (Model 2 — observation only):",
                _seq("Purge (M5):", f"{source} ({source_date})"),
                _seq("Purge opening:", _price(meta.get("purge_candle_open"), d)),
                _seq("CISD close:", str(meta.get("cisd_confirmed_at_ny") or "not observed")),
                _seq("Gap clearance:", str(meta.get("gap_cleared_at_ny") or "not observed")),
                _seq("Entry route:", "DISABLED — Q03 / Q11 unresolved"),
                _seq("Stop policy:", "UNRESOLVED — no execution stop selected")]

    # Retain the truthful description when formatting legacy stored signals.
    if signal.direction == "sell":
        trigger = f"trades below {_price(low, d)}"
        anchor = f"purge candle high {_price(high, d)}"
    else:
        trigger = f"trades above {_price(high, d)}"
        anchor = f"purge candle low {_price(low, d)}"
    if meta.get("cisd_timeframe") == "M5":
        trigger = f"{'bullish' if signal.direction == 'buy' else 'bearish'} M5 CISD"
        confirmed_at = meta.get("cisd_confirmed_at_ny")
        if confirmed_at:
            from datetime import datetime
            trigger += f" (closed {_hm(datetime.fromisoformat(confirmed_at))} NY)"

    return [
        "",
        "Sequence (Model 2):",
        _seq(f"Purge ({timeframe}):",
             f"{source} {'High' if side == 'BUYSIDE' else 'Low'} @ "
             f"{_price(level, d)}  ({source_date})"),
        _seq("Purge candle:",
             f"H {_price(high, d)} / L {_price(low, d)}  "
             f"({_hm(signal.purge_time_ny)} NY)"),
        _seq("Entry trigger:", trigger),
        _seq("Stop anchor:", anchor),
    ]


def format_signal_alert(signal: Signal) -> str:
    """Human-readable alert text for a signal (alert-only, no execution wording).

    Carries everything needed to judge the setup without opening the dashboard:
    symbol and direction, the session, the full purge → CISD → FVG lineage with
    its timeframes, the entry/stop/target levels, the risk and reward in price
    points, the reward:risk ratio, the liquidity target and the strength of the
    liquidity the setup was built on, and the efficiency score.
    """
    emoji = "🟢 BUY" if signal.direction == "buy" else "🔴 SELL"
    d = signal.digits

    # Risk/reward in price units: the signal's own numbers when it has them,
    # otherwise derived from the same geometry the RR is computed from.
    risk_pts, reward_pts = signal.risk_points, signal.reward_points
    if not risk_pts or not reward_pts:
        try:
            risk_pts, reward_pts = risk_reward_points(
                signal.entry, signal.sl, signal.tp, signal.direction)
        except ValueError:
            risk_pts = reward_pts = 0.0

    target_grade = f"  [{signal.target_grade}]" if signal.target_grade else ""
    purge_grade = f"  [{signal.purge_grade}]" if signal.purge_grade else ""

    lines = [
        f"{emoji} — {signal.asset}",
        f"Model:               {model_label(signal).replace('_', ' ')}",
        f"Symbol:              {signal.asset}",
        f"Direction:           {signal.direction.upper()}",
        f"Session:             {_session_with_hours(signal.session_primary) if signal.session_primary else ', '.join(_session_with_hours(k) for k in signal.session_keys) or '-'}",
        f"Time (NY):           {_ny(signal.entry_time_ny)}",
        "",
        f"Entry:               {_price(signal.entry, d)}",
        f"Stop loss:           {_price(signal.sl, d)}",
        f"Take profit:         {_price(signal.tp, d)}",
        f"Risk:                {_points(risk_pts, d)}",
        f"Reward:              {_points(reward_pts, d)}",
        f"RR:                  {signal.rr:.2f}",
        "",
        f"Liquidity target:    {_level_label(signal.target_kind)}"
        f"{f' @ {_price(signal.target_price, d)}' if signal.target_price else ''}"
        f"{target_grade}",
        f"Liquidity strength:  {signal.purge_grade or '-'}"
        f"{f' — {_level_label(signal.liquidity_type)} @ {_price(signal.liquidity_price, d)} purged' if signal.liquidity_type else ''}",
    ]
    if signal.efficiency_score:
        lines.append(f"Efficiency:          {signal.efficiency_score:.0f}%")

    # The purge → CISD → FVG sequence, each step on its own timeframe.
    def _seq(label: str, value: str) -> str:
        return f"  {label:<19}{value}"

    if is_model_2(signal):
        # Model 2 has an M15 purge and M5 CISD, but no FVG step.
        lines += _model2_sequence(signal)
    else:
        lines += [
            "",
            "Sequence:",
            _seq("Purge (1H):",
                 f"{_level_label(signal.liquidity_type)} @ "
                 f"{_price(signal.liquidity_price, d)}"
                 f"{purge_grade}  ({_hm(signal.purge_time_ny)} NY)"),
            _seq(f"CISD ({signal.cisd_tf or '-'}):",
                 f"confirmed {_hm(signal.cisd_confirm_time_ny)} NY"),
            _seq("FVG (1M):",
                 f"{signal.fvg_direction or '-'} "
                 f"[{_price(signal.fvg_lower, d)}, {_price(signal.fvg_upper, d)}]"
                 f"  ({_hm(signal.fvg_formation_time_ny)} NY)"),
        ]

    if signal.silver_bullet:
        lines.append("")
        lines.append(f"Silver Bullet window: {signal.silver_bullet}")
    if signal.macro:
        lines.append(f"Macro window:        {signal.macro}")

    # AI overlay is advisory; show it when present, flag it when missing.
    if signal.ai_status == "ANALYZED" and signal.ai_decision:
        lines.append("")
        conf = f", conf {signal.ai_confidence:.0f}" if signal.ai_confidence is not None else ""
        lines.append(f"AI read: {signal.ai_decision} (score {signal.ai_score:.0f}{conf})")
        if signal.ai_reasoning:
            lines.append(f"AI reasoning: {signal.ai_reasoning}")
    elif signal.ai_status == "AI_UNAVAILABLE":
        lines.append("")
        lines.append("AI analysis unavailable — deterministic signal only.")
    elif signal.ai_status == "DISABLED":
        lines.append("")
        lines.append("AI analysis disabled — deterministic signal only.")

    lines.append("")
    lines.append(ALERT_ONLY_TAG)
    return "\n".join(lines)


class TelegramNotifier:
    """Send ALERT-ONLY signals to a Telegram chat, and to a channel.

    The configured chat is the primary destination. When
    ``TELEGRAM_CHANNEL_ID`` is set, the identical message is also posted there.
    """

    def __init__(self, settings: Settings | None = None,
                 transport: Callable[..., SendResult] | None = None,
                 channel_transport: Callable[..., SendResult] | None = None):
        cfg = settings or get_settings()
        self.settings = cfg
        self.transport = transport or (
            lambda text: _transport_telegram(cfg.telegram_bot_token,
                                             cfg.telegram_chat_id, text,
                                             cfg.telegram_timeout_seconds))
        # A channel id that names the primary chat would only double-post into
        # the same place, so it is not treated as a second destination.
        channel_id = (getattr(cfg, "telegram_channel_id", "") or "").strip()
        self.channel_id = "" if channel_id == cfg.telegram_chat_id else channel_id
        # An injected transport means "deliver this yourself" — the guarantee the
        # module docstring makes to tests. The mirror inherits that transport so
        # a caller who injects one cannot reach the network through the channel.
        self.channel_transport = channel_transport or transport or (
            lambda text: _transport_telegram(cfg.telegram_bot_token,
                                             self.channel_id, text,
                                             cfg.telegram_timeout_seconds))

    @property
    def enabled(self) -> bool:
        return self.settings.telegram_enabled and bool(self.settings.telegram_bot_token)

    def send_signal(self, signal: Signal) -> SendResult:
        """Send one ALERT-ONLY message for a signal. No-op when disabled."""
        if not self.enabled:
            return SendResult(ok=False, error="telegram_disabled")
        text = format_signal_alert(signal)
        return self._deliver(text)

    def send_text(self, text: str) -> SendResult:
        """Send a generic ALERT-ONLY status message."""
        if not self.enabled:
            return SendResult(ok=False, error="telegram_disabled")
        return self._deliver(text + f"\n\n{ALERT_ONLY_TAG}")

    def send_operator_alert(self, text: str) -> SendResult:
        """Operational alerts go only to the configured chat, never the mirror."""
        if not self.enabled or not self.settings.telegram_chat_id:
            return SendResult(ok=False, error="telegram_disabled")
        return self.transport(text + f"\n\n{ALERT_ONLY_TAG}")

    def _deliver(self, text: str) -> SendResult:
        """Post ``text`` to the primary chat, then mirror it to the channel.

        Both destinations receive the same string — built once by the caller, so
        they cannot disagree. The two sends are independent: a failing mirror is
        logged rather than returned, because the alert did reach the chat it was
        addressed to, and a failing chat does not suppress the channel.
        """
        result = self.transport(text)
        if self.channel_id:
            mirror = self.channel_transport(text)
            if not mirror.ok:
                log.warning("Telegram channel %s did not receive the alert: %s",
                            self.channel_id, mirror.error or mirror.http_status)
        return result
