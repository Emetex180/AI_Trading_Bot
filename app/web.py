"""Flask application factory: the operator console, the client platform and
the admin area, all built on one app.

Three surfaces, one process:

* **Client platform** (:mod:`app.client`, ``/dashboard`` and friends) — the
  product. Read-only views of what the engine produced. Any authenticated user.
* **Admin area** (:mod:`app.admin`, ``/admin``) — clients, activity, broker
  accounts. Platform admins only.
* **Operator console** (this module, ``/console``) — the original dashboard:
  signals, trades, backtests, the asset registry, and the control routes in
  :mod:`app.api` that start/stop a live session. Platform admins only.

What the console still cannot do: reach past the master switch. ``AUTO_TRADING``
in ``.env`` is the baseline, and the console can set a session-only override on
top of it (:func:`app.api.api_auto_trading`) — deliberately never persisted, so
a restart returns the bot to the ``.env`` value. No route here can touch any
other gate in :mod:`trading.executor`.

Authentication is wired in :func:`create_app`. The ordering constraint that
matters: :func:`app.auth.register_auth` **must** run after the ``before_request``
hook that opens ``g.repo``, because the session loader reads the user row
through that repository. Registering it earlier leaves ``g.repo`` unset on the
very first request and every logged-in session silently fails to load.

``/`` is role-aware — it sends a client to their dashboard and an admin to the
console — so the domain root is the product rather than an operator tool.

Routes that render pages touch no MT5, AI or Telegram, so they keep working when
the terminal is closed; the control routes start work on a background thread
rather than blocking a request.

:func:`create_app` accepts injected :class:`database.repository.Repository` and
:class:`runner.JobManager` instances so tests can drive the full UI against an
in-memory database with no terminal.
"""
from __future__ import annotations

import logging

from flask import (Flask, abort, current_app, g, jsonify, redirect,
                   render_template, request, send_from_directory, url_for)
from sqlalchemy.orm import sessionmaker
from werkzeug.middleware.proxy_fix import ProxyFix

from backtesting.compare import batch_totals, rank_assets
from backtesting.compare import tidy as tidy_summary
from config import Settings, bare_host, get_settings
from database.repository import Repository, ensure_schema, get_engine
from trading import time_utils as tu

from .admin import register_admin
from .api import asset_choices, register_api
from .auth import (admin_required, bootstrap_admin, current_user,
                   register_auth)
from .client import live_view, register_client
from .operations import operator_snapshot
from .plans import format_minor as _format_minor, price_of as _price_of, spec_rows
from .public import home_context, register_public
from .profile import register_profile
from .subscription import register_subscription
# Shared presentation helpers. These used to live here; they moved to
# ``app/display.py`` when the client platform needed the same price precision
# and New York rendering, so both surfaces format a value identically. Aliased
# to their old private names because the template filters below and a handful of
# call sites still read better that way.
from .display import digits_for as _digits_for
from .display import iso_dt as _iso_dt
from .display import money as _money
from .display import num as _num
from .display import ny_date as _ny_date
from .display import ny_datetime_s as _ny_datetime_s
from .display import ny_str as _ny_str
from .display import ny_time as _ny_time
from .display import ny_time_s as _ny_time_s
from .display import price as _price
from .display import profit_factor as _profit_factor
from .display import span as _span
from .display import status_label as _status_label

#: Console routes are admin-only. Kept as a name so the intent is greppable and
#: a future role (say, a read-only analyst) can be swapped in one place.
_console_only = admin_required

_TEMPLATES = "templates"

#: Human labels for breakdown bucket keys (sessions / Silver Bullet windows).
_WINDOW_LABELS: dict[str, str] = {}


class _TrustedProxyFix(ProxyFix):
    """``ProxyFix`` that only believes ``X-Forwarded-Host`` for hosts we serve.

    IIS terminates TLS and proxies to Waitress on ``127.0.0.1:5000``, so the
    request Flask sees names the loopback address and the ``http`` scheme. Every
    absolute URL built from it — the Flutterwave ``redirect_url`` a customer's
    browser is sent to after checkout, and any redirect — would name the address
    only the proxy can reach. ``ProxyFix`` is what corrects that, from the two
    headers the IIS rewrite rule in ``deploy/iis-arr-notes.md`` sets.

    Its host handling trusts the header outright, though, and that header is not
    the proxy's alone to write. An allowlisted host is what stops a forged
    ``X-Forwarded-Host`` from choosing the domain every absolute URL — and the
    same-origin check in :mod:`app.api`, which compares that same host against
    the browser's ``Origin`` — is built from. A value we do not serve is dropped
    whole, and the request keeps the ``Host`` the proxy actually sent.

    The check is applied to the value ``ProxyFix`` would *select*, so the guard
    and the rewrite can never disagree: with one trusted proxy that is the last
    element of the comma-separated list, which is also the only element a client
    cannot forge.

    ``x_for`` is left at zero. Client addresses feed the login throttle, and
    whether ARR appends the real address to a client-supplied
    ``X-Forwarded-For`` is a question about the proxy's configuration rather
    than this app's; left untrusted, the throttle keeps behaving exactly as it
    does today.
    """

    def __init__(self, app, allowed_hosts, **kwargs):
        super().__init__(app, x_for=0, **kwargs)
        self.allowed_hosts = frozenset(allowed_hosts)

    def __call__(self, environ, start_response):
        forwarded = environ.get("HTTP_X_FORWARDED_HOST")
        if forwarded:
            candidate = bare_host(forwarded.split(",")[-1])
            if candidate not in self.allowed_hosts:
                # Not a name we answer on. Dropping it leaves ``HTTP_HOST`` as
                # the proxy sent it, which is still an address this app serves.
                environ.pop("HTTP_X_FORWARDED_HOST", None)
        return super().__call__(environ, start_response)


def _window_label(key: str) -> str:
    """Display label for a session or Silver Bullet bucket key."""
    if not _WINDOW_LABELS:
        from trading.sessions import CORE_SESSIONS, SILVER_BULLET_WINDOWS

        for w in (*CORE_SESSIONS, *SILVER_BULLET_WINDOWS):
            _WINDOW_LABELS[w.key] = w.label
        _WINDOW_LABELS["outside"] = "Outside any window"
    return _WINDOW_LABELS.get(key, key)


def _asset_summaries(rows) -> list[dict]:
    """Per-asset summary dicts, with the row's own identity overlaid.

    ``summary_json`` is written by the backtester and normally carries ``asset``
    as well, but the row is the authoritative record of which instrument it is,
    so the comparison never depends on the JSON blob being complete.
    """
    return [{**(r.summary_json or {}), "asset": r.asset, "symbol": r.symbol,
             "backtest_id": r.id} for r in rows]


def _breakdown_matrix(ranked: list[dict], field: str) -> list[dict]:
    """Per-asset cells for one breakdown dimension, pooled and best-first.

    Rows are the bucket keys present anywhere in the batch (so a session that
    only one asset traded still appears); ``cells`` is aligned to ``ranked``,
    with ``None`` where that asset had no trades in the bucket.
    """
    keys = sorted({k for row in ranked for k in (row.get(field) or {})})
    matrix = []
    for key in keys:
        cells = [(row.get(field) or {}).get(key) for row in ranked]
        present = [c for c in cells if c]
        n_trades = sum(c["n_trades"] for c in present)
        total_r = sum(c["total_r"] for c in present)
        matrix.append({
            "key": key,
            "label": _window_label(key),
            "cells": cells,
            "n_trades": n_trades,
            "total_r": round(total_r, 4),
            "expectancy": round(total_r / n_trades, 4) if n_trades else 0.0,
        })
    matrix.sort(key=lambda r: r["expectancy"], reverse=True)
    return matrix


# --------------------------------------------------------------------------- #
# Template helpers
#
# The number, money, price, status, profit-factor, NY-time and span helpers that
# used to sit here now live in ``app/display.py`` — shared with the client and
# admin surfaces so all three format a value the same way. They are imported at
# the top of this module under their original private names.
# --------------------------------------------------------------------------- #


#: The period breakdowns the detail page offers, as
#: ``(toggle key, label, summary attribute, note)``. Ordered coarse to fine, and
#: the first is the default view.
_PERIODS: tuple[tuple[str, str, str, str], ...] = (
    ("month", "Month", "by_month",
     "Calendar months on the NY clock. The bucket is the month the setup "
     "triggered in, not the month it closed in."),
    ("week", "Week", "by_week",
     "ISO weeks (Monday-based). A week belongs to the year holding its "
     "Thursday, so a January date can sit in the previous year's final week."),
    ("day_of_week", "Day of week", "by_day_of_week",
     "Weekday of the entry. A strategy that only pays on two days of the week "
     "is a different proposition from one that pays every day."),
    ("hour", "Hour of day", "by_hour",
     "NY-clock hour the setup triggered in — the same time base as the session "
     "and Silver Bullet breakdowns."),
)


def _period_rows(breakdown: dict) -> list[dict]:
    """One table row per bucket, already ordered by the engine.

    The engine owns the ordering (chronological for months and weeks, calendar
    for weekdays) because it is a statement about the data, not about the
    markup; this only shapes it for the template.
    """
    return [{"bucket": key, **stats} for key, stats in (breakdown or {}).items()]


# --------------------------------------------------------------------------- #
# App factory
# --------------------------------------------------------------------------- #
def create_app(settings: Settings | None = None,
               repository: Repository | None = None,
               setup_db: bool = True,
               jobs=None) -> Flask:
    """Build the dashboard app.

    ``repository`` injects a pre-built Repository (e.g. in-memory for tests);
    when omitted the app opens a fresh SQLite-backed engine per configuration.

    ``jobs`` injects the background job manager. When omitted a real
    :class:`runner.JobManager` is built from the configuration — pass a fake in
    tests so no test can ever reach MT5.
    """
    cfg = settings or get_settings()
    engine = None

    if repository is None:
        engine = get_engine(cfg)
        if setup_db:
            # Full schema setup, not just ``create_all`` — an existing database
            # needs its added columns back-filled too, and the dashboard may be
            # the first thing a user starts. See ``ensure_schema``.
            ensure_schema(engine)
        factory: sessionmaker | None = sessionmaker(bind=engine,
                                                    expire_on_commit=False,
                                                    future=True)
    else:
        factory = None

    if jobs is None:
        from runner import JobManager

        # The manager's engine-state reads share the one engine this process
        # already opened for requests, rather than letting JobManager's default
        # ``Repository(settings=...)`` reach ``get_engine`` — which builds a
        # *new* engine and a new connection pool on every call, and disposes of
        # neither. With ``engine=`` the session is still owned, so ``close()``
        # returns its connection to the shared pool immediately. Passing
        # ``session=`` here instead would look equivalent and is not: it makes
        # ``close()`` a no-op, and the leaked checkouts exhaust that pool.
        #
        # ``on_event=print`` because this process may now own the engine: the
        # web app starts it at launch (see ``run.py``), and its narrative —
        # terminal connected, broker clock verified, each asset warmed, the
        # session line — is the operator's evidence that the startup actually
        # completed. ``JobManager._emit`` drops every line when no sink is
        # attached, so leaving it unset would mean a dashboard that owns a
        # scanner and never says a word about it on its own console.
        if factory is None:
            jobs = JobManager(settings=cfg, on_event=print,
                              repo_factory=lambda: repository)
        else:
            jobs = JobManager(settings=cfg, on_event=print,
                              repo_factory=lambda: Repository(
                                  settings=cfg, engine=engine))

    app = Flask(__name__, template_folder=_TEMPLATES,
                static_folder="static", static_url_path="/static")

    # Behind IIS/ARR the app is only ever reached through the proxy, so without
    # this every ``_external=True`` URL names ``127.0.0.1:5000`` — the address
    # the customer or their bank is not on. Opt-in, because the same headers are
    # forgeable the moment the app can be reached without a proxy in front.
    if cfg.trust_proxy:
        # A blank allowlist is not an error but it is almost certainly an
        # oversight: ``TRUST_PROXY`` was set expecting the public host to be
        # picked up, and the scheme alone will be. Said out loud for the same
        # reason a blank ``FLASK_SECRET_KEY`` is.
        if not cfg.public_hosts:
            logging.getLogger(__name__).warning(
                "TRUST_PROXY is on but PUBLIC_HOST is blank, so "
                "X-Forwarded-Host is ignored and absolute URLs will keep "
                "whatever host arrived. Set PUBLIC_HOST to the public "
                "hostname, e.g. PUBLIC_HOST=3rader.com")
        app.wsgi_app = _TrustedProxyFix(app.wsgi_app,
                                        allowed_hosts=cfg.public_hosts,
                                        x_proto=1, x_host=1)

    app.config["CFG"] = cfg
    app.config["SESSION_FACTORY"] = factory
    #: ``None`` when the caller injected its own repository, which is exactly
    #: when ``_repo_scope`` will use the injected one and need no engine.
    app.config["ENGINE"] = engine
    app.config["FIXED_REPO"] = repository
    app.config["JOBS"] = jobs

    app.jinja_env.filters["ny"] = _ny_str
    # Date-only counterpart of ``ny``. Subscription and payment pages show
    # calendar dates, where the minute is noise; both come from the same NY
    # conversion, so a date can never disagree with the timestamp beside it.
    app.jinja_env.filters["ny_date"] = _ny_date
    # Clock-only counterparts, for tables where the date is implied — a feed or
    # an audit trail. Registered rather than left to a literal format string in
    # the template: ``| ny('%H:%M')`` is how a 24-hour clock gets back onto a
    # page, and a template cannot reach the 12-hour formatter by accident if the
    # named filter is what it uses.
    app.jinja_env.filters["ny_time"] = _ny_time
    app.jinja_env.filters["ny_time_s"] = _ny_time_s
    app.jinja_env.filters["ny_datetime_s"] = _ny_datetime_s
    app.jinja_env.filters["num"] = _num
    app.jinja_env.filters["money"] = _money
    app.jinja_env.filters["price"] = _price
    app.jinja_env.filters["status"] = _status_label
    app.jinja_env.filters["pf"] = _profit_factor

    # Money formatting, as a global rather than a filter. A price is an integer
    # count of minor units plus its currency — ``format_minor(1000, "USD")`` —
    # and a filter would put the amount first and the currency somewhere it is
    # easy to forget. Making it global also means every shell (console, client,
    # admin, public) formats an amount the same way without each view having to
    # remember to pass it: a page that formatted money differently from the page
    # the customer paid on is a bug nobody would notice until it mattered.
    app.jinja_env.globals["format_minor"] = _format_minor
    app.jinja_env.globals["price_of"] = _price_of

    @app.context_processor
    def _inject_settings():
        """Expose the configuration to every template.

        The auto-trading badge in ``base.html`` is a safety affordance: whether
        the bot may place orders must be visible on *every* page, not only on the
        routes that happen to pass ``cfg`` through explicitly.

        ``ny_zone`` / ``ny_offset_hours`` travel for the same reason: the charts
        label their axes in the browser, and the browser must resolve the *same*
        NY clock the server's ``ny`` filter does
        (``trading.time_utils`` → America/New_York). The zone is what the
        browser actually needs; ``ny_offset_hours`` is the current DST-aware
        offset, kept as the fallback for engines without a timezone database.
        """
        control = (jobs.auto_trading_state() if hasattr(jobs, "auto_trading_state") else {
            "auto_trading": cfg.effective_auto_trading,
            "auto_trading_controllable": True, "auto_trading_reason": ""})
        return {"cfg": cfg, "trading_control": control, "ny_zone": tu.NY_TZ_NAME,
                "ny_offset_hours": tu.ny_offset_hours(),
                # The product name. Injected rather than passed by each template
                # so the existing ``platform_name | default(...)`` calls pick up
                # the brand without any of them being edited.
                "platform_name": getattr(cfg, "brand_name", "") or "3rader"}

    # ------------------------------------------------------------------ #
    # Repository per request
    # ------------------------------------------------------------------ #
    @app.before_request
    def _open_repo():
        if app.config["FIXED_REPO"] is not None:
            g.repo = app.config["FIXED_REPO"]
            g.owns_repo = False
        else:
            g.repo = Repository(settings=cfg, session=app.config["SESSION_FACTORY"]())
            g.owns_repo = True

    @app.teardown_request
    def _close_repo(exc=None):
        """Release the request's connection *now*, not at the next GC.

        ``Repository.close`` only closes a session this object created, and the
        request path hands one in — so this used to leave the connection to the
        garbage collector. That is normally invisible, because ``g`` is dropped
        as soon as the request ends. Under a burst it is not fast enough: the
        pool holds fifteen connections, checkouts outrun collection, and every
        later request stalls for the full thirty-second pool timeout while
        ``/health``, which opens no repository, keeps answering. Closing the
        session here is what makes the return prompt.

        ``owns_repo`` is the existing statement of exactly this: false when the
        repository was injected (tests) and its lifetime is not ours to end.
        """
        repo = getattr(g, "repo", None)
        if repo is not None and getattr(g, "owns_repo", False):
            try:
                repo.session.close()
            finally:
                repo.close()

    # ------------------------------------------------------------------ #
    # Authentication
    #
    # Strictly *after* ``_open_repo`` above: the session loader reads the user
    # row through ``g.repo``, so registering this first would leave every
    # logged-in session unable to resolve its user.
    # ------------------------------------------------------------------ #
    register_auth(app)

    # ------------------------------------------------------------------ #
    # Root
    # ------------------------------------------------------------------ #
    @app.get("/")
    def root():
        """The domain root, resolved by who is asking.

        A visitor who is not signed in gets the public homepage — that is the
        whole point of having one, and it is the page a stranger arriving from a
        search result should land on.

        A signed-in user is redirected rather than served a rendered page, so
        there is exactly one canonical URL per surface: a client can bookmark
        ``/dashboard`` and never see a second copy of it at ``/``.
        """
        user = current_user()
        if user is None:
            return render_template("public/home.html",
                                   **home_context(g.repo, cfg))
        if user.is_admin:
            return redirect(url_for("admin.index"))
        # A client goes where their plan actually reaches. Sending a
        # brand-new account to /dashboard would answer every sign-up with a 403
        # upgrade page, which reads as a fault rather than as "choose a plan".
        from .access import FEATURE_DASHBOARD, has_feature

        if has_feature(user, FEATURE_DASHBOARD, g.repo):
            return redirect(url_for("client.overview"))
        return redirect(url_for("subscription.index"))

    # ------------------------------------------------------------------ #
    # Operator console
    #
    # These routes keep the endpoint *names* they have always had, so every
    # ``url_for()`` in the existing templates keeps working; only the URLs move
    # under ``/console`` and gain the admin guard. The console can start and
    # stop a live trading session, so it is not client-facing.
    # ------------------------------------------------------------------ #
    @app.get("/console")
    @_console_only
    def index():
        repo = g.repo
        # The registry, not the DB mirror. ``assets.json`` is what the scanner and
        # the backtester actually read, so these counts must describe that list —
        # otherwise the dashboard reports assets the engine will never run.
        assets = asset_choices(cfg, repo)
        stats = {
            "signals_total": repo.count_signals(),
            "signals_approved": repo.count_signals("APPROVED"),
            "signals_rejected": repo.count_signals("REJECTED"),
            "trades_total": repo.count_trades(),
            "trades_sent": repo.count_trades("SENT"),
            "trades_skipped": repo.count_trades("SKIPPED"),
            "backtests": repo.count_backtests(),
            "assets_enabled": sum(1 for a in assets if a["enabled"]),
            "assets_total": len(assets),
        }
        model3_stats = repo.model_performance("MODEL_3")
        # Rendered once so the page is useful before the first poll returns.
        job_state = jobs.status()
        return render_template(
            "index.html",
            stats=stats,
            model3_stats=model3_stats,
            model3_enabled=bool(getattr(cfg, "model_3_enabled", False)),
            job_state=job_state,
            operations=operator_snapshot(cfg, repo, jobs),
            recent_signals=repo.recent_signals(12),
            recent_events=repo.recent_events(8),
            # The whole registry, not just the enabled slice: the card marks each
            # entry on/off, so a disabled asset is visibly present rather than
            # silently missing. ``job_state`` already carries the last account
            # snapshot, so the balance tile paints on the first byte too.
            assets=assets,
            telegram_ready=(cfg.telegram_enabled and cfg.telegram_bot_token
                            and cfg.telegram_chat_id),
        ), 200, {"Cache-Control": "no-store"}

    @app.get("/console/operations")
    @_console_only
    def operations_panel():
        data = operator_snapshot(cfg, g.repo, jobs)
        return render_template("_operations.html", operations=data), 200, {
            "Cache-Control": "no-store", "X-Console-Fragment": "operations"}

    @app.get("/console/signals")
    @_console_only
    def signals_page():
        repo = g.repo
        asset = (request.args.get("asset") or "").strip() or None
        status = (request.args.get("status") or "").strip() or None
        model = (request.args.get("model") or "").strip() or None
        rows = repo.find_signals(status=status, asset=asset, model=model, limit=500)
        return render_template(
            "signals.html",
            rows=rows,
            assets=asset_choices(cfg, repo),
            filter_asset=asset,
            filter_status=status,
            filter_model=model,
        )

    @app.get("/console/signals/<int:signal_id>")
    @_console_only
    def signal_detail(signal_id: int):
        repo = g.repo
        row = repo.get_signal(signal_id)
        if row is None:
            abort(404)
        executions = repo.trades_for_fingerprint(row.fingerprint)
        return render_template("signal_detail.html", s=row, executions=executions)

    @app.get("/console/backtests")
    @_console_only
    def backtests_page():
        repo = g.repo
        batches = []
        for entry in repo.recent_batches(limit=20):
            summaries = _asset_summaries(entry["rows"])
            ranked = rank_assets(summaries)
            batches.append({
                **entry,
                "totals": batch_totals(summaries),
                "best": ranked[0] if ranked else None,
                "is_single": entry["batch_id"].startswith("single:"),
                "duration": _span(entry.get("start_utc"), entry.get("end_utc")),
            })
        return render_template(
            "backtests.html",
            batches=batches,
            assets=asset_choices(cfg, repo),
            job_state=jobs.status(),
            default_bars=cfg.backtest_m1_bars,
        )

    @app.get("/console/backtests/batch/<batch_id>")
    @_console_only
    def backtest_batch_page(batch_id: str):
        """Cross-asset comparison for one backtest campaign."""
        repo = g.repo
        if batch_id.startswith("single:"):
            # Legacy/pre-batching row, surfaced as a one-asset batch so old
            # history stays reachable through the same route.
            raw = batch_id.split(":", 1)[1]
            row = repo.get_backtest(int(raw)) if raw.isdigit() else None
            rows = [row] if row is not None else []
        else:
            rows = repo.backtest_batch(batch_id)
        if not rows:
            abort(404)

        summaries = _asset_summaries(rows)
        ranked = rank_assets(summaries)
        comparison = ranked
        start_utc = min((r.start_utc for r in rows if r.start_utc), default=None)
        end_utc = max((r.end_utc for r in rows if r.end_utc), default=None)

        return render_template(
            "backtests_batch.html",
            batch_id=batch_id,
            comparison=comparison,
            totals=batch_totals(summaries),
            best=comparison[0] if comparison else None,
            session_matrix=_breakdown_matrix(ranked, "by_session"),
            silver_bullet_matrix=_breakdown_matrix(ranked, "by_silver_bullet"),
            start_utc=start_utc,
            end_utc=end_utc,
            duration=_span(start_utc, end_utc),
        )

    @app.get("/console/backtests/<int:bt_id>")
    @_console_only
    def backtest_detail(bt_id: int):
        repo = g.repo
        bt = repo.get_backtest(bt_id)
        if bt is None:
            abort(404)
        trades = repo.backtest_trades(bt_id)
        sm = tidy_summary(bt.summary_json)
        curve = sm.get("equity_curve") or []

        # Stated explicitly rather than left for the reader to subtract: the
        # replayed window and the window actually traded in are different spans,
        # and a run whose first signal arrives three weeks in should say so.
        window = {
            "start_utc": bt.start_utc,
            "end_utc": bt.end_utc,
            "duration": _span(bt.start_utc, bt.end_utc),
            "n_bars": sm.get("n_bars") or 0,
            "first_entry_utc": _iso_dt(sm.get("first_entry_utc")),
            "last_exit_utc": _iso_dt(sm.get("last_exit_utc")),
        }
        return render_template(
            "backtest_detail.html",
            bt=bt,
            summary=sm,
            params=bt.params_json or {},
            trades=trades,
            curve=curve,
            window=window,
            periods=[{"key": key, "label": label, "note": note,
                      "rows": _period_rows(sm.get(attr))}
                     for key, label, attr, note in _PERIODS],
        )

    @app.get("/console/assets")
    @_console_only
    def assets_page():
        """Manage the registry, and browse what the broker actually offers.

        Renders ``assets.json`` (authoritative) plus whatever the last broker scan
        produced. No MT5 is touched here, so the page still loads with the
        terminal closed — the scan itself is kicked from the browser, and its
        result arrives through ``/api/assets/broker``.
        """
        registry = asset_choices(cfg, g.repo)
        # An entry claims its own name and its broker symbol, so a symbol already
        # covered by a differently-named entry is still shown as taken.
        known = ({a["name"] for a in registry}
                 | {a["broker_symbol"] for a in registry})
        catalog = [dict(row, in_registry=row.get("name") in known)
                   for row in jobs.broker_catalog()]
        return render_template(
            "assets.html",
            assets=registry,
            catalog=catalog,
            broker=jobs.broker_state(),
            assets_enabled=sum(1 for a in registry if a["enabled"]),
        )

    @app.get("/console/performance")
    @_console_only
    def performance_page():
        """Phase 2 performance intelligence shell.

        Renders no performance figures itself: the browser loads them from
        the read-only ``/api/performance*`` endpoints (Task 6), so the page
        and the API can never disagree about a number. Only the filter
        vocabularies (registry assets, core session labels) come from here.
        """
        from trading.sessions import CORE_SESSIONS

        return render_template(
            "performance.html",
            assets=asset_choices(cfg, g.repo),
            sessions=[{"key": w.key, "label": w.label} for w in CORE_SESSIONS],
        ), 200, {"Cache-Control": "no-store"}

    @app.get("/console/intelligence")
    @_console_only
    def intelligence_page():
        """Phase 3 market-intelligence shell (Task 7).

        Like the performance shell, this renders no figures itself: the
        browser loads them from the read-only ``/api/intelligence/*``
        endpoints (Task 6), including operator-only provider diagnostics
        that client serializers never receive. Only the asset vocabulary
        comes from here.
        """
        return render_template(
            "intelligence.html",
            assets=asset_choices(cfg, g.repo),
        ), 200, {"Cache-Control": "no-store"}

    @app.get("/health")
    def health():
        """Liveness probe. Deliberately public and deliberately thin.

        A health check is polled by whatever is watching the process — a reverse
        proxy, an uptime monitor, ``run.py smoke`` — none of which can hold a
        session. So it answers the one question that needs no identity: is this
        process serving? It reports no counts and no account state, because
        those are operator data and this route has no way to check who is
        asking.

        ``live_running`` is read through :func:`app.client.live_view`, not
        through this process' ``JobManager``: the scanner is normally a
        *different* process (``run.py scan``), and answering from local memory
        reported a working engine as stopped to whatever was watching. The view
        reads the persisted engine lease, which is the same answer the dashboard
        gives.

        That read is best-effort by construction — an unreachable database
        reports "no engine" rather than raising — so a database problem still
        leaves this probe answering, which is what makes it useful.
        """
        return jsonify({"status": "ok",
                        "live_running": bool(live_view(jobs).get("alive"))})

    @app.get("/favicon.ico")
    def favicon():
        """Answer the bare /favicon.ico a browser asks for on its own.

        Every shell links the icon set explicitly (see ``_brand.html``), so this
        is the fallback for the clients that probe the root path regardless —
        and for anything that cached a 404 from before the mark existed. Served
        from static with the right type, since the default guess for .ico is
        unreliable on some servers.
        """
        return send_from_directory(
            app.static_folder, "image/favicon.ico",
            mimetype="image/vnd.microsoft.icon")

    # Control endpoints (start/stop live, run backtest, poll status).
    register_api(app)
    # The public marketing site, the client-facing product, the account settings
    # page, subscriptions and the admin area. Subscription is registered
    # alongside the client product because the two navigate into each other.
    register_public(app)
    register_client(app)
    register_profile(app)
    register_subscription(app)
    register_admin(app)

    # One startup task: seed the plan catalogue and create the first admin. Both
    # run inside a single repository scope, and both are wrapped because an
    # unreachable database must not stop the app from starting — an operator can
    # still fix it and restart.
    try:
        with _repo_scope(app, cfg, repository) as repo:
            # Inserts only plan keys that have never been stored, so an
            # operator's price edit survives every restart and a new tier added
            # to app.plans lands here. Runs before bootstrap so a fresh install
            # has a catalogue by the time anyone can reach /pricing.
            added = repo.sync_plans(spec_rows())
            if added:
                logging.getLogger(__name__).info(
                    "Seeded %d plan(s) into an empty catalogue.", added)
            bootstrap_admin(repo, cfg)
    except Exception:  # pragma: no cover - startup best-effort
        logging.getLogger(__name__).exception(
            "Could not complete startup seeding; continuing without it.")

    return app


class _repo_scope:
    """A repository for one startup task, closed on exit.

    Only used by the bootstrap above, which runs outside any request and so
    cannot use the ``g.repo`` the request hooks provide.
    """

    def __init__(self, app, cfg, injected):
        self._injected = injected
        self._cfg = cfg
        self._engine = app.config["ENGINE"]

    def __enter__(self) -> Repository:
        # ``engine=`` rather than ``session=``, for the reason spelled out at the
        # JobManager wiring above: a session built from ``session=`` is *not*
        # owned, so ``close`` below would be a no-op and the startup task's
        # connection would stay checked out for the life of the process —
        # permanently shrinking the pool every request draws from.
        self._repo = (self._injected if self._injected is not None
                      else Repository(settings=self._cfg,
                                      engine=self._engine))
        return self._repo

    def __exit__(self, *exc):
        # An injected repo belongs to the caller, so it is never closed here.
        if self._injected is None:
            self._repo.close()
        return False
