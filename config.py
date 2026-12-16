"""Central project configuration.

All settings are read from environment variables (`.env`) with safe defaults.
The module performs no I/O to MetaTrader / network; it only parses configuration,
so it is safe to import from unit tests.

Time convention
---------------
The project uses the **America/New_York** calendar clock, resolved DST-aware via
:mod:`zoneinfo` (EDT/EST switch automatically — never a hard-coded UTC-4). MT5
candle times arrive in the *broker server* clock; the offset
``MT5_SERVER_UTC_OFFSET`` is the number of hours the server is ahead of UTC.
All conversion between broker time and the NY clock lives in
:mod:`trading.time_utils` — nothing else may convert timezones.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

# Historical M1 candles replayed at attach so the engine's episode state is
# current before live signals are considered.
DEFAULT_WARMUP_M1_BARS = 5000

# Load `.env` from the project root (no-op if missing).
load_dotenv(BASE_DIR / ".env")


# --------------------------------------------------------------------------- #
# Small typed helpers
# --------------------------------------------------------------------------- #
def _env_str(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _env_str_or(key: str, default: str) -> str:
    """A string setting where a *blank* value means "use the default".

    Distinct from :func:`_env_str`, where blank is a legitimate value: an empty
    ``MT5_LOGIN`` genuinely means "use the account the terminal already has", and
    an empty ``FLASK_SECRET_KEY`` means "generate a temporary one". For a setting
    like ``DATABASE_URL`` blank is never a real choice — it is what an operator
    gets by uncommenting a line in a copied ``.env`` without filling it in — and
    letting that through would replace the working default with an empty string.
    """
    return (os.getenv(key) or "").strip() or default


def _env_bool(key: str, default: bool = False) -> bool:
    raw = os.getenv(key)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(key: str, default: float) -> float:
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_optional_float(key: str) -> float | None:
    """A float that may legitimately be absent.

    Distinct from :func:`_env_float`: there, a missing key means "use the
    default"; here it means "no value was configured at all", which is a
    different answer from any number. ``MT5_SERVER_UTC_OFFSET`` relies on that
    distinction — blank means "discover it from MT5", not "assume zero".
    """
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _env_int(key: str, default: int) -> int:
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_risk_limit(key: str, *, count: bool = False) -> float | int | None:
    """Only an absent or blank value disables a limit; a typo must not."""
    raw = _env_str(key)
    if not raw:
        return None
    try:
        value = int(raw) if count else float(raw)
        if value > 0 and (count or isfinite(value)):
            return value
    except ValueError:
        pass
    unit = "a positive integer" if count else "a finite positive number"
    raise ValueError(f"{key} must be blank or {unit}")


def _env_emergency_stop() -> bool:
    raw = _env_str("RISK_EMERGENCY_STOP").lower()
    if raw in {"", "0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    raise ValueError("RISK_EMERGENCY_STOP must be a boolean")


def _env_list(key: str, default: list[str]) -> list[str]:
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return list(default)
    return [item.strip().lower() for item in raw.split(",") if item.strip()]


def auto_trading_enabled(settings: Any) -> bool:
    """The effective auto-trading switch, honouring a runtime override.

    A dashboard override wins over the ``.env`` baseline when one is set;
    ``None`` means no override has been requested, so the baseline stands.

    Duck-typed rather than typed as :class:`Settings` on purpose: the executor
    tests build a ``SimpleNamespace`` stand-in, and a settings object with no
    ``auto_trading_override`` attribute must read as "no override" rather than
    raising ``AttributeError`` inside the execution gate.
    """
    override = getattr(settings, "auto_trading_override", None)
    if override is None:
        return bool(getattr(settings, "auto_trading", False))
    return bool(override)


def model_enabled(settings: Any, model: str = "MODEL_1", asset: Any = None) -> bool:
    """Independent model eligibility, never an override of the master gate.

    Models use the existing MODEL_<N>_ENABLED naming convention. Model 1
    preserves its historical default (on); unconfigured future models fail
    closed. A per-asset override may opt out, but cannot override global off.
    """
    def flag(value):
        return value.strip().lower() in {"1", "true", "yes", "on"} if isinstance(value, str) else bool(value)

    key = (model or "MODEL_1").lower() + "_enabled"
    enabled = flag(getattr(settings, key, key == "model_1_enabled"))
    if asset is not None:
        # Resolve only model enablement here: do not change Model 1's strategy
        # override semantics. Either the registry or an env opt-out wins.
        env_key = f"ASSET_{asset.name.upper()}_{key.upper()}"
        env_value = getattr(settings, "asset_env", {}).get(env_key, True)
        enabled = (enabled and asset.enabled and flag(env_value)
                   and flag(asset.settings_value(key, True, settings)))
    return enabled


def bare_host(value: str) -> str:
    """``host[:port]`` reduced to a lower-case hostname.

    A numeric port is dropped, so ``3rader.com`` and ``3rader.com:443`` name the
    same host. Anything that is *not* a port is left where it is, so a crafted
    ``3rader.com:evil`` never compares equal to a trusted name.
    """
    value = (value or "").strip().lower()
    if value.startswith("["):                        # IPv6 literal: [::1]:5000
        return value.partition("]")[0] + "]"
    head, sep, tail = value.rpartition(":")
    return head if sep and tail.isdigit() else value


# --------------------------------------------------------------------------- #
# Settings object
# --------------------------------------------------------------------------- #
@dataclass
class Settings:
    """Typed, read-only snapshot of runtime settings."""

    # --- MetaTrader 5 -------------------------------------------------------
    mt5_terminal_path: str
    mt5_login: str | None
    mt5_password: str | None
    mt5_server: str | None
    #: Broker clock offset ahead of UTC, in hours. ``None`` (the default) means
    #: *discover it from the live MT5 terminal* — see :mod:`trading.time_utils`.
    #: Only set this to pin a number, and only when you know the broker's clock.
    mt5_server_utc_offset: float | None

    # --- Assets --------------------------------------------------------------
    assets_file: Path
    symbol_auto_resolve: bool

    # --- Trading safety ------------------------------------------------------
    auto_trading: bool
    min_rr: float
    target_rr_range: tuple[float, float]
    risk_percent: float
    sl_buffer_atr: float
    valid_entry_sessions: list[str]
    cisd_threshold_hour_ny: int
    order_deviation: int

    # --- Scanner / backtest --------------------------------------------------
    scanner_poll_interval_ms: int
    backtest_m1_bars: int
    warmup_m1_bars: int

    # --- Telegram -------------------------------------------------------------
    telegram_enabled: bool
    telegram_bot_token: str
    telegram_chat_id: str
    #: A second destination for the *same* alert — a broadcast channel. Blank
    #: (the default) sends to ``telegram_chat_id`` alone, so leaving this unset
    #: reproduces the pre-channel behaviour exactly. Set it to the channel's
    #: numeric id (``-100...``), which survives a rename; ``@username`` also
    #: works for a public channel. The bot must be able to post there.
    telegram_channel_id: str

    # --- AI ------------------------------------------------------------------
    ai_enabled: bool
    llm_api_url: str
    llm_api_key: str
    llm_model: str

    # --- Market intelligence (Phase 3) ---------------------------------------
    # Advisory only: never read by signal generation, risk, or execution.
    # Master switch and provider default OFF — the licensed-provider gate
    # (docs/PHASE_3_TASK1_ARCHITECTURE.md §18) must pass before any real
    # provider/key is configured here.
    intelligence_enabled: bool
    news_provider: str
    news_api_key: str
    news_poll_seconds: int
    news_timeout_seconds: float
    calendar_provider: str
    calendar_api_key: str
    calendar_poll_seconds: int
    calendar_timeout_seconds: float
    # Retention (Task 6, architecture §8): days a row may age before the
    # retention worker may delete it. 0 means indefinite retention.
    # Analyses are indefinite by design (audit records); provider_runs has
    # no architecture-specified period, so it too defaults to indefinite
    # until an operator sets one.
    intelligence_news_retention_days: int
    intelligence_events_retention_days: int
    intelligence_snapshots_retention_days: int
    intelligence_analyses_retention_days: int
    intelligence_provider_runs_retention_days: int
    intelligence_retention_poll_seconds: int
    intelligence_retention_batch_size: int
    # Task 8 (architecture §15): edit the original Telegram alert in place
    # when its signal analysis reaches a terminal state. Default OFF until
    # the G4 live-edit spike is verified with the operator (Task 9 review);
    # the edit is worker-side only and can never delay or alter execution.
    intelligence_telegram_edit: bool

    # --- Flask ---------------------------------------------------------------
    flask_host: str
    flask_port: int
    flask_debug: bool

    # --- Derived -------------------------------------------------------------
    # Snapshotted like everything else, so `.env` is read exactly once per
    # Settings. Reading these lazily from ``os.environ`` would mean half the
    # configuration froze at startup while half changed under a running process.
    db_url: str
    llm_timeout_seconds: float
    telegram_timeout_seconds: float
    # Raw ``ASSET_<NAME>_<FIELD>`` entries, resolved by ``asset_overrides_for``.
    asset_env: dict[str, str] = field(default_factory=dict)
    #: Log the MT5 -> UTC -> New York -> session conversion chain. Temporary
    #: verification aid; falls back to ``flask_debug`` when unset.
    time_debug: bool = False

    # --- ICT model -----------------------------------------------------------
    # All optional (defaulted) so the dataclass still allows the non-default
    # fields above; every one is also overridable per asset via
    # ``ASSET_<NAME>_<UPPER_SNAKE>`` (see ``asset_overrides_for``).
    #
    # CISD is fixed to M5 by the model: the 5M candle is both the confirmation
    # candle and the liquidity-taking candle the stop is anchored to.
    cisd_timeframe: str = "M5"
    # Stop loss: the greater of an ATR buffer and a whole number of ticks beyond
    # the 5M liquidity-taking candle. Tick-based so the offset respects each
    # symbol's own point size instead of a fixed number of points.
    sl_min_offset_ticks: float = 2.0
    # Take profit: pulled this far *before* the liquidity level it targets.
    tp_liquidity_offset_atr: float = 0.1
    tp_liquidity_offset_ticks: float = 2.0
    # Grade a level must reach to be a valid TP target at all...
    min_tp_liquidity_grade: str = "MEDIUM"
    # ...and the stricter bar a CONDITIONAL session imposes.
    conditional_min_liquidity_grade: str = "HIGH"
    # Setup timeouts, in candles of the timeframe each step runs on.
    max_cisd_candles: int = 8
    fvg_wait_m1: int = 90
    retrace_wait_m1: int = 90
    # Minimum FVG depth as a fraction of 5M ATR. Defaults to 0.10: a gap thinner
    # than a tenth of the M5 true range is noise, not displacement, and without
    # a floor a single-tick gap qualifies as an FVG. 0 disables the filter.
    fvg_min_atr_frac: float = 0.10
    # Where the entry price must sit relative to the gap.
    #   "inside_fvg"     – (default) the entry candle must CLOSE within
    #                      [fvg.lower, fvg.upper]; the fill is the gap itself.
    #   "reaction_close" – the older, looser rule: any close back beyond the gap
    #                      that reclaims it counts, even if the close is outside
    #                      the zone. Opt in only deliberately; it permits a
    #                      signal whose entry price is not in the FVG at all.
    fvg_entry_model: str = "inside_fvg"
    # Liquidity lookbacks.
    swing_lookback: int = 3
    session_lookback_days: int = 3
    # Per-session cap on emitted signals; 0 = unlimited.
    max_signals_per_session: int = 0
    # Whether a pending setup is dropped when a NO-trade session begins.
    invalidate_on_no_trade_session: bool = True
    # Session enforcement: when False, the session windows are informational and
    # never block an entry.
    enforce_sessions: bool = True
    # Activity gate: when True the live loop is awake only inside a tradeable
    # session on a trading day, and sleeps otherwise. Deliberately independent of
    # ``enforce_sessions`` above — that one filters *entries*, this one decides
    # *when the process works at all*. Set False to restore always-on scanning.
    session_gate_enabled: bool = True
    # Weekday names the bot may run on. Anything outside this set is slept
    # through, so the default is the Mon-Fri week the operator asked for.
    trading_days: list[str] = field(
        default_factory=lambda: ["mon", "tue", "wed", "thu", "fri"])
    # Trade-efficiency score: RR saturation point, the ATR multiple of room a
    # full-distance target is worth, and the three component weights.
    efficiency_rr_target: float = 3.0
    efficiency_atr_target_multiple: float = 4.0
    efficiency_weight_rr: float = 0.5
    efficiency_weight_liquidity: float = 0.3
    efficiency_weight_distance: float = 0.2

    # Model enablement is separate from the master automatic-execution switch.
    # Model 1 stays enabled by default; disabling it does not change its rules.
    model_1_enabled: bool = True

    # --- Model 2: provisional five-minute reconstruction --------------------
    # Independent strategy and execution gate. It can submit only when this and
    # the global AUTO_TRADING gate are both enabled.
    model_2_enabled: bool = False
    # Legacy field retained for compatibility; R02 uses THREE prior trading
    # days plus current-day initiation levels, not a configurable calendar span.
    model_2_lookback_days: int = 3

    extra: dict[str, Any] = field(default_factory=dict)

    # --- Runtime overrides ----------------------------------------------------
    # Set from the dashboard, and deliberately NOT persisted: a restart drops
    # back to the ``auto_trading`` baseline read from ``.env``, so the bot can
    # never come back up armed. ``None`` means "follow the baseline".
    #
    # Declared last because a defaulted field cannot precede the non-default
    # ones above; every construction site uses keywords, so position is free.
    auto_trading_override: bool | None = None

    # --- Web platform: sessions and accounts ----------------------------------
    # Everything below is defaulted for the same reason as ``auto_trading_override``
    # above, and so that tests constructing a Settings via ``dataclasses.replace``
    # keep working without naming any of it.
    #
    #: Signs the Flask session cookie. **Required in production.** When blank the
    #: app generates a temporary key at startup and warns: sessions then reset on
    #: every restart, which is logged-out-but-not-insecure. Blank is never
    #: silently accepted in place of a real key on a client-facing deployment.
    flask_secret_key: str = ""
    #: Set ``SESSION_COOKIE_SECURE=true`` in production. Left False by default so
    #: a plain-HTTP localhost run can still log in — a Secure cookie is never sent
    #: over http, so a local run would be unable to authenticate at all.
    session_cookie_secure: bool = False
    session_lifetime_hours: int = 12
    #: Trust ``X-Forwarded-*`` from the reverse proxy (IIS/ARR). Must stay False
    #: when the app is reached directly, or a client could forge its own scheme
    #: and host through those headers.
    trust_proxy: bool = False
    #: The public hostname(s) this deployment answers on, comma separated
    #: (``3rader.com``, or ``3rader.com,www.3rader.com``). Read only when
    #: ``trust_proxy`` is on, where it is the allowlist ``X-Forwarded-Host`` is
    #: checked against — so a forged header can never decide the domain absolute
    #: URLs are built from. Blank means no forwarded host is trusted at all: the
    #: scheme is still corrected from ``X-Forwarded-Proto``, and the host stays
    #: whatever the request actually carried.
    public_host: str = ""
    #: First-run admin, created only while the users table is empty.
    bootstrap_admin_username: str = ""
    bootstrap_admin_password: str = ""
    bootstrap_admin_email: str = ""
    #: Login throttle: failed attempts per username+address before a cooldown.
    login_max_attempts: int = 5
    login_lockout_minutes: int = 15
    #: Enforced wherever a password is set (CLI, admin console).
    min_password_length: int = 12
    #: Waitress worker threads for ``run.py serve``.
    serve_threads: int = 8

    # --- 3rader: sign-up, payments, email and uploads -------------------------
    #: Public origin of the deployment, e.g. ``https://3rader.com``. Used to
    #: build absolute links in email (password resets, payment receipts). When
    #: blank those links fall back to ``Host``, which is request-controlled —
    #: acceptable on localhost, not on a public deployment. Set it in production.
    app_url: str = ""
    #: Registration / password-reset throttle. Its own budget, separate from the
    #: login limiter, because these routes send mail and insert rows.
    register_max_attempts: int = 5
    register_lockout_minutes: int = 60

    #: Flutterwave. The secret and encryption keys are **server-side only** and
    #: must never reach a template or a response body; only the public key is
    #: safe to hand a browser. When unconfigured the payment routes report
    #: themselves unavailable rather than pretending to take money.
    flutterwave_public_key: str = ""
    flutterwave_secret_key: str = ""
    flutterwave_encryption_key: str = ""
    #: Where Flutterwave sends the browser back to after payment, and where it
    #: posts the server-to-server webhook. Both are ours; neither is trusted for
    #: confirming a payment on its own.
    flutterwave_webhook_secret_hash: str = ""
    #: Charge currency and the number of days one payment buys.
    payment_currency: str = "USD"
    subscription_period_days: int = 30

    #: Resend. Server-side only. Blank disables outbound email: every send is
    #: logged and skipped, so the platform runs without it and says so.
    resend_api_key: str = ""
    resend_from_email: str = "3rader <no-reply@3rader.com>"
    #: Address shown in the footer and on the contact page.
    support_email: str = "support@3rader.com"

    #: Product name. Injected into every template as ``platform_name`` so the
    #: existing templates that fall back to a hard-coded default pick this up
    #: without any of them being edited.
    brand_name: str = "3rader"

    #: Profile-image limits. Enforced before a byte is written to disk.
    avatar_max_bytes: int = 2 * 1024 * 1024      # 2 MiB
    avatar_max_pixels: int = 4096                # per side, guards decompression bombs

    #: Whether starting the web application also starts the trading engine.
    #:
    #: True by default, because a dashboard whose scanner has to be started by a
    #: second command is the configuration that produces "Scanner: STOPPED" on a
    #: machine where nothing is actually wrong. ``run.py web`` and ``run.py
    #: serve`` both honour it; the engine runs on a background thread inside the
    #: web process, which is exactly what the console's Start button has always
    #: done.
    #:
    #: The start is never *forced*: ``runner.JobManager.start_live`` refuses when
    #: another process already holds the engine lease, so a deployment that runs
    #: the scanner as its own task (see ``deploy/install-service.ps1``) keeps
    #: exactly one engine and this quietly becomes a no-op.
    #:
    #: Set false for a dashboard that owns no engine — watching a scanner started
    #: elsewhere, or any process that must not touch MT5.
    engine_autostart: bool = True

    #: The requested Model 2 policy is never a bypass of unresolved Q03/Q11.
    model_2_rules_approved: bool = False
    model_2_entry_routes: list[str] = field(default_factory=list)

    # --- Model 3: hourly liquidity purge ------------------------------------
    # Independent strategy (H1 purge → M5 CISD → M1 FVG) and execution gate.
    # Disabled by default; broker submission also requires AUTO_TRADING.
    model_3_enabled: bool = False

    # --- Phase 1: portfolio limits (blank / None means unconfigured) -------
    # NY day/week net realized trading losses in account currency.
    risk_max_daily_loss: float | None = None
    risk_max_weekly_loss: float | None = None
    # Fall from the highest observed account equity, in account currency.
    risk_max_drawdown: float | None = None
    risk_max_open_positions: int | None = None
    # Gross estimated loss to protective stops, in account currency (not lots).
    risk_max_concurrent_exposure: float | None = None
    # A separate NY-day submission budget for each model in this database.
    risk_max_trades_per_model: int | None = None
    # Independent configuration hold; cannot clear the persisted emergency stop.
    risk_emergency_stop: bool = False
    risk_telegram_alerts: bool = False

    # Opt-in, read-only reconciliation in the existing live MT5 worker.
    broker_reconciliation_enabled: bool = False

    # Phase 4 A2: passive forward trade-outcome capture (paper/broker outcome
    # rows plus MFE/MAE over closed M1 bars). Default OFF; when off no capture
    # code runs at all. Enabling it never changes a signal, order, risk
    # decision or settlement — capture is advisory evidence only.
    trade_outcome_capture_enabled: bool = False

    @property
    def effective_auto_trading(self) -> bool:
        """The value every gate, log line and badge must read.

        Not ``auto_trading`` itself: the baseline is what ``.env`` said, and the
        override is what the operator asked for at runtime. Rendering the
        baseline on the dashboard would show a stale posture the moment the
        override is used.
        """
        return auto_trading_enabled(self)

    @property
    def public_hosts(self) -> frozenset[str]:
        """``public_host`` as the set of names a forwarded host may carry.

        A set rather than a single value because a deployment can legitimately
        answer on more than one name — the apex and ``www``, or an old domain
        kept alive beside a new one. Compared through :func:`bare_host`, so the
        match is case-insensitive and a default port is irrelevant.

        Empty when nothing is configured, which is the safe reading: no host is
        then trusted and ``X-Forwarded-Host`` cannot influence a URL at all.
        """
        return frozenset(bare_host(part)
                         for part in self.public_host.split(",")
                         if part.strip())

    def asset_overrides_for(self, asset_name: str) -> dict[str, Any]:
        """Per-asset strategy overrides read from ``ASSET_<NAME>_...`` env keys.

        Example: ``ASSET_USTEC_SL_BUFFER_ATR=0.5``.
        """
        prefix = f"ASSET_{asset_name.upper()}_"
        return {key[len(prefix):].lower(): value
                for key, value in self.asset_env.items()
                if key.startswith(prefix)}


def _default_entry_sessions() -> list[str]:
    """Every session the shared table permits an entry in.

    Imported inside the function rather than at module scope because the
    dependency runs the other way: :mod:`trading.time_utils` imports *this*
    module for :func:`get_settings`, and :mod:`trading.sessions` imports
    ``time_utils``. A module-level import of ``trading.sessions`` would close
    that loop and neither module would load.

    The point of reading it rather than restating it is that this is the value a
    deployment falls back to when ``VALID_ENTRY_SESSIONS`` is unset, and it must
    never be *narrower* than the bot's sessions. A hand-written default is
    exactly the kind of copy that lags a table change — this one did: it still
    named the retired ``power_hour`` and omitted the Asian and Lunch windows, so
    an operator with the line commented out was awake for three of the five.
    """
    from trading.sessions import DEFAULT_ENTRY_SESSIONS

    return list(DEFAULT_ENTRY_SESSIONS)


def _build_settings() -> Settings:
    default_rr_target = _env_list("TARGET_RR_RANGE", ["1.5", "2.5"])
    try:
        rr_low, rr_high = float(default_rr_target[0]), float(default_rr_target[1])
    except (IndexError, ValueError):
        rr_low, rr_high = 1.5, 2.5

    assets_file = _env_str("ASSETS_FILE", "assets.json")
    assets_path = Path(assets_file)
    if not assets_path.is_absolute():
        assets_path = BASE_DIR / assets_path

    return Settings(
        mt5_terminal_path=_env_str("MT5_TERMINAL_PATH"),
        mt5_login=_env_str("MT5_LOGIN") or None,
        mt5_password=_env_str("MT5_PASSWORD") or None,
        mt5_server=_env_str("MT5_SERVER") or None,
        mt5_server_utc_offset=_env_optional_float("MT5_SERVER_UTC_OFFSET"),
        assets_file=assets_path,
        symbol_auto_resolve=_env_bool("SYMBOL_AUTO_RESOLVE", default=True),
        auto_trading=_env_bool("AUTO_TRADING", default=False),
        min_rr=_env_float("MIN_RR", 1.5),
        target_rr_range=(rr_low, rr_high),
        risk_percent=_env_float("RISK_PERCENT", 1.0),
        sl_buffer_atr=_env_float("SL_BUFFER_ATR", 0.25),
        valid_entry_sessions=_env_list(
            "VALID_ENTRY_SESSIONS", _default_entry_sessions(),
        ),
        cisd_threshold_hour_ny=_env_int("CISD_THRESHOLD_HOUR_NY", 9),
        order_deviation=_env_int("ORDER_DEVIATION", 20),
        scanner_poll_interval_ms=_env_int("SCANNER_POLL_INTERVAL_MS", 5000),
        backtest_m1_bars=_env_int("BACKTEST_M1_BARS", 20000),
        warmup_m1_bars=_env_int("WARMUP_M1_BARS", DEFAULT_WARMUP_M1_BARS),
        telegram_enabled=_env_bool("TELEGRAM_ENABLED"),
        telegram_bot_token=_env_str("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_env_str("TELEGRAM_CHAT_ID"),
        telegram_channel_id=_env_str("TELEGRAM_CHANNEL_ID"),
        ai_enabled=_env_bool("AI_ENABLED"),
        llm_api_url=_env_str("LLM_API_URL", "https://api.openai.com/v1/chat/completions"),
        llm_api_key=_env_str("LLM_API_KEY"),
        llm_model=_env_str("LLM_MODEL", "gpt-4o-mini"),
        intelligence_enabled=_env_bool("INTELLIGENCE_ENABLED"),
        news_provider=_env_str("NEWS_PROVIDER", "none").lower(),
        news_api_key=_env_str("NEWS_API_KEY"),
        news_poll_seconds=_env_int("NEWS_POLL_SECONDS", 600),
        news_timeout_seconds=_env_float("NEWS_TIMEOUT_SECONDS", 10.0),
        calendar_provider=_env_str("CALENDAR_PROVIDER", "none").lower(),
        calendar_api_key=_env_str("CALENDAR_API_KEY"),
        calendar_poll_seconds=_env_int("CALENDAR_POLL_SECONDS", 600),
        calendar_timeout_seconds=_env_float("CALENDAR_TIMEOUT_SECONDS", 10.0),
        intelligence_news_retention_days=_env_int(
            "INTELLIGENCE_NEWS_RETENTION_DAYS", 90),
        intelligence_events_retention_days=_env_int(
            "INTELLIGENCE_EVENTS_RETENTION_DAYS", 365),
        intelligence_snapshots_retention_days=_env_int(
            "INTELLIGENCE_SNAPSHOTS_RETENTION_DAYS", 90),
        intelligence_analyses_retention_days=_env_int(
            "INTELLIGENCE_ANALYSES_RETENTION_DAYS", 0),
        intelligence_provider_runs_retention_days=_env_int(
            "INTELLIGENCE_PROVIDER_RUNS_RETENTION_DAYS", 0),
        intelligence_retention_poll_seconds=_env_int(
            "INTELLIGENCE_RETENTION_POLL_SECONDS", 86400),
        intelligence_retention_batch_size=_env_int(
            "INTELLIGENCE_RETENTION_BATCH_SIZE", 500),
        intelligence_telegram_edit=_env_bool("INTELLIGENCE_TELEGRAM_EDIT"),
        flask_host=_env_str("FLASK_HOST", "127.0.0.1"),
        flask_port=_env_int("FLASK_PORT", 5000),
        flask_debug=_env_bool("FLASK_DEBUG"),
        db_url=_env_str_or("DATABASE_URL", f"sqlite:///{DATA_DIR / 'trading.db'}"),
        llm_timeout_seconds=_env_float("LLM_TIMEOUT_SECONDS", 20.0),
        telegram_timeout_seconds=_env_float("TELEGRAM_TIMEOUT_SECONDS", 10.0),
        asset_env={k: v for k, v in os.environ.items() if k.startswith("ASSET_")},
        time_debug=_env_bool("TIME_DEBUG"),
        # --- ICT model ----------------------------------------------------- #
        cisd_timeframe=_env_str("CISD_TIMEFRAME", "M5"),
        sl_min_offset_ticks=_env_float("SL_MIN_OFFSET_TICKS", 2.0),
        tp_liquidity_offset_atr=_env_float("TP_LIQUIDITY_OFFSET_ATR", 0.1),
        tp_liquidity_offset_ticks=_env_float("TP_LIQUIDITY_OFFSET_TICKS", 2.0),
        min_tp_liquidity_grade=_env_str("MIN_TP_LIQUIDITY_GRADE", "MEDIUM").upper(),
        conditional_min_liquidity_grade=_env_str(
            "CONDITIONAL_MIN_LIQUIDITY_GRADE", "HIGH").upper(),
        max_cisd_candles=_env_int("MAX_CISD_CANDLES", 8),
        fvg_wait_m1=_env_int("FVG_WAIT_M1", 90),
        retrace_wait_m1=_env_int("RETRACE_WAIT_M1", 90),
        fvg_min_atr_frac=_env_float("FVG_MIN_ATR_FRAC", 0.10),
        fvg_entry_model=_env_str("FVG_ENTRY_MODEL", "inside_fvg").strip().lower(),
        swing_lookback=_env_int("SWING_LOOKBACK", 3),
        session_lookback_days=_env_int("SESSION_LOOKBACK_DAYS", 3),
        max_signals_per_session=_env_int("MAX_SIGNALS_PER_SESSION", 0),
        invalidate_on_no_trade_session=_env_bool("INVALIDATE_ON_NO_TRADE_SESSION", default=True),
        enforce_sessions=_env_bool("ENFORCE_SESSIONS", default=True),
        session_gate_enabled=_env_bool("SESSION_GATE_ENABLED", default=True),
        trading_days=_env_list("TRADING_DAYS",
                               ["mon", "tue", "wed", "thu", "fri"]),
        efficiency_rr_target=_env_float("EFFICIENCY_RR_TARGET", 3.0),
        efficiency_atr_target_multiple=_env_float("EFFICIENCY_ATR_TARGET_MULTIPLE", 4.0),
        efficiency_weight_rr=_env_float("EFFICIENCY_WEIGHT_RR", 0.5),
        efficiency_weight_liquidity=_env_float("EFFICIENCY_WEIGHT_LIQUIDITY", 0.3),
        efficiency_weight_distance=_env_float("EFFICIENCY_WEIGHT_DISTANCE", 0.2),
        # --- Model 2: session-liquidity purge ------------------------------ #
        model_1_enabled=_env_bool("MODEL_1_ENABLED", default=True),
        model_2_enabled=_env_bool("MODEL_2_ENABLED", default=False),
        model_2_lookback_days=_env_int("MODEL_2_LOOKBACK_DAYS", 3),
        model_2_rules_approved=_env_bool("MODEL_2_RULES_APPROVED", default=False),
        model_2_entry_routes=_env_list("MODEL_2_ENTRY_ROUTES", []),
        # --- Model 3: hourly liquidity purge --------------------------------- #
        model_3_enabled=_env_bool("MODEL_3_ENABLED", default=False),
        # --- Web platform -------------------------------------------------- #
        flask_secret_key=_env_str("FLASK_SECRET_KEY"),
        session_cookie_secure=_env_bool("SESSION_COOKIE_SECURE", default=False),
        session_lifetime_hours=_env_int("SESSION_LIFETIME_HOURS", 12),
        trust_proxy=_env_bool("TRUST_PROXY", default=False),
        public_host=_env_str("PUBLIC_HOST"),
        bootstrap_admin_username=_env_str("ADMIN_USERNAME"),
        bootstrap_admin_password=_env_str("ADMIN_PASSWORD"),
        bootstrap_admin_email=_env_str("ADMIN_EMAIL"),
        login_max_attempts=_env_int("LOGIN_MAX_ATTEMPTS", 5),
        login_lockout_minutes=_env_int("LOGIN_LOCKOUT_MINUTES", 15),
        min_password_length=_env_int("MIN_PASSWORD_LENGTH", 12),
        serve_threads=_env_int("SERVE_THREADS", 8),
        engine_autostart=_env_bool("ENGINE_AUTOSTART", default=True),
        # --- 3rader --------------------------------------------------------- #
        app_url=_env_str("APP_URL"),
        register_max_attempts=_env_int("REGISTER_MAX_ATTEMPTS", 5),
        register_lockout_minutes=_env_int("REGISTER_LOCKOUT_MINUTES", 60),
        flutterwave_public_key=_env_str("FLUTTERWAVE_PUBLIC_KEY"),
        flutterwave_secret_key=_env_str("FLUTTERWAVE_SECRET_KEY"),
        flutterwave_encryption_key=_env_str("FLUTTERWAVE_ENCRYPTION_KEY"),
        flutterwave_webhook_secret_hash=_env_str("FLUTTERWAVE_WEBHOOK_SECRET_HASH"),
        payment_currency=_env_str_or("PAYMENT_CURRENCY", "USD"),
        subscription_period_days=_env_int("SUBSCRIPTION_PERIOD_DAYS", 30),
        resend_api_key=_env_str("RESEND_API_KEY"),
        resend_from_email=_env_str_or("RESEND_FROM_EMAIL",
                                      "3rader <no-reply@3rader.com>"),
        support_email=_env_str_or("SUPPORT_EMAIL", "support@3rader.com"),
        avatar_max_bytes=_env_int("AVATAR_MAX_BYTES", 2 * 1024 * 1024),
        avatar_max_pixels=_env_int("AVATAR_MAX_PIXELS", 4096),
        # --- Phase 1 global risk management (TASK 1) ----------------------- #
        risk_max_daily_loss=_env_risk_limit("RISK_MAX_DAILY_LOSS"),
        risk_max_weekly_loss=_env_risk_limit("RISK_MAX_WEEKLY_LOSS"),
        risk_max_drawdown=_env_risk_limit("RISK_MAX_DRAWDOWN"),
        risk_max_open_positions=_env_risk_limit("RISK_MAX_OPEN_POSITIONS", count=True),
        risk_max_concurrent_exposure=_env_risk_limit("RISK_MAX_CONCURRENT_EXPOSURE"),
        risk_max_trades_per_model=_env_risk_limit("RISK_MAX_TRADES_PER_MODEL", count=True),
        risk_emergency_stop=_env_emergency_stop(),
        risk_telegram_alerts=_env_bool("RISK_TELEGRAM_ALERTS"),
        broker_reconciliation_enabled=_env_bool("BROKER_RECONCILIATION_ENABLED"),
        trade_outcome_capture_enabled=_env_bool("TRADE_OUTCOME_CAPTURE_ENABLED"),
    )


# A single lazily-built instance; tests may construct their own Settings too.
_settings_cache: Settings | None = None


def get_settings() -> Settings:
    """Return the process-wide :class:`Settings` (cached after first build)."""
    global _settings_cache
    if _settings_cache is None:
        _settings_cache = _build_settings()
    return _settings_cache


def reload_settings() -> Settings:
    """Rebuild settings (useful after editing .env in a long-lived process)."""
    global _settings_cache
    _settings_cache = _build_settings()
    return _settings_cache
