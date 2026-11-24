"""Flask dashboard tests (test client + in-memory SQLite; no MT5/network).

The console is no longer the public surface of the app: every route behind
``/console`` and ``/api/*`` now requires the ``admin`` role, and ``/`` is a
role-aware redirect. The helpers below sign a test client in as an admin so each
test can stay about the thing it actually tests, rather than restating the auth
setup. Role *rejection* is tested explicitly in ``test_auth.py``.
"""
import json
from dataclasses import asdict, replace
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.plans import spec_rows
from app.web import create_app
from config import get_settings
from database.models import ROLE_ADMIN, ROLE_CLIENT, Base
from database.repository import Repository
from runner import (AccountState, BacktestState, BrokerState, LiveState,
                    ProbeState)
from trading import time_utils as tu
from trading.executor import ExecutionResult

from test_database import _signal

#: Long enough for the default MIN_PASSWORD_LENGTH, so no helper has to
#: special-case the policy check.
_PASSWORD = "test-password-long-enough"

#: The session CSRF token the helpers plant. Sent in the login form body; a
#: console or API POST does not need it (those rely on the origin check), so
#: only the admin-console tests thread it through explicitly.
_CSRF = "test-csrf"


def _repo():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    return Repository(session=maker())


def _sign_in(client, repo, *, role=ROLE_ADMIN, username="tester", plan="vip"):
    """Create an account, sign the client in, and return the user row.

    A fresh account per test, inside that test's own in-memory database, so no
    test depends on the order another ran in.

    ``plan`` defaults to VIP for a **client**, because every client page is now
    gated by subscription tier and a helper that produced an unsubscribed
    account would make every page test assert a 403. The default is "the highest
    tier" rather than a specific plan so the page tests keep testing the pages
    they are named for; access control itself is tested directly in
    ``test_plans_access`` and by passing ``plan=None`` here.
    """
    user = repo.create_user(username=username, password_hash_or_plain=_PASSWORD,
                            role=role, display_name=username,
                            subscribe=(role == ROLE_CLIENT))
    if role == ROLE_CLIENT:
        _grant(repo, user, plan)
    client.get("/login")
    with client.session_transaction() as sess:
        sess["csrf"] = _CSRF
    resp = client.post("/login", data={"username": username,
                                       "password": _PASSWORD,
                                       "_csrf": _CSRF})
    assert resp.status_code == 302, f"sign-in returned {resp.status_code}"
    return user


def _grant(repo, user, plan_key):
    """Give ``user`` an active subscription through the real purchase path."""
    repo.sync_plans(spec_rows())
    if not plan_key:
        return None
    plan = repo.get_plan_by_key(plan_key)
    ref = f"test-{plan_key}-{user.id}"
    repo.create_payment(user_id=user.id, plan=plan, reference=ref,
                        amount_minor=plan.price_minor, currency=plan.currency)
    payment, _ = repo.settle_payment(ref, provider_tx_id=f"flw-{ref}",
                                     amount_minor=plan.price_minor,
                                     currency=plan.currency,
                                     payload={"status": "successful"})
    return repo.activate_subscription(user_id=user.id, plan=plan,
                                      payment=payment, period_days=30)


def _client(repo, *, role=ROLE_ADMIN, settings=None):
    """An app test client already signed in as ``role``."""
    app = create_app(
        settings=settings or replace(get_settings(),
                                     flask_secret_key="test-secret"),
        repository=repo, setup_db=False)
    client = app.test_client()
    _sign_in(client, repo, role=role)
    return client


def _save_signal(repo, **kw):
    return repo.save_signal(_signal(**kw))


def _save_backtest(repo):
    return repo.save_backtest(
        name="daily", asset="TEST", symbol="TEST",
        start_utc=datetime(2026, 1, 1), end_utc=datetime(2026, 1, 2),
        params={"min_rr": 1.5, "max_hold_m1": 720},
        summary={
            "n_signals": 2, "n_trades": 1, "n_open": 1, "n_wins": 1,
            "n_losses": 0, "win_rate": 1.0, "profit_factor": float("inf"),
            "total_r": 2.0, "max_drawdown_r": 0.0,
            "equity_curve": [["2026-01-01T14:00:00", 2.0]],
            "n_bars": 1440,
            "first_entry_utc": "2026-01-01T13:10:00",
            "last_exit_utc": "2026-01-01T14:00:00",
            "by_month": {"2026-01": {"n_trades": 1, "n_wins": 1,
                                     "win_rate": 1.0, "total_r": 2.0,
                                     "expectancy": 2.0}},
        },
        trades=[dict(asset="TEST", direction="buy", entry=101.7, sl=99.5, tp=106.0,
                     exit_price=106.0, entry_time_utc=datetime(2026, 1, 1, 13, 10),
                     exit_time_utc=datetime(2026, 1, 1, 14, 0),
                     outcome="WIN", pnl=2.0, rr=2.0, bars_held=50, reason="tp")],
    )


def test_index_renders_auto_trading_off_and_seeded_signal():
    repo = _repo()
    row = _save_signal(repo)
    client = _client(repo)

    resp = client.get("/console")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    # The console now carries the shared 3rader wordmark rather than its own
    # product name; the qualifier is what still tells an operator which of the
    # two surfaces they are looking at.
    assert "image/3rader-logo.png" in body
    assert "brand-suffix" in body
    assert "AUTO-TRADING OFF" in body or "auto-trading-pill" in body
    assert "USTEC" in body          # seeded signal rendered
    assert "Approved" in body
    assert "1" in body  # signal count present


def test_signals_page_filters():
    repo = _repo()
    _save_signal(repo, status="APPROVED")
    _save_signal(repo, status="REJECTED", entry=99.0, liquidity_price=101.0,
                 direction="sell")
    client = _client(repo)

    all_body = client.get("/console/signals").get_data(as_text=True)
    assert "APPROVED" in all_body and "REJECTED" in all_body

    appr = client.get("/console/signals?status=APPROVED").get_data(as_text=True)
    # Prices render at the asset's registered precision (USTEC is 2 digits in the
    # registry), not a fixed 4 — see app.web._price.
    assert "101.70" in appr and "99.00" not in appr  # rejected row gone


def test_model3_dashboard_statistics_filter_and_paper_outcome():
    repo = _repo()
    signal = _signal(
        asset="M3TEST", model="MODEL_3", setup_id="model3-dashboard",
        cisd_tf="M5", fvg_direction="bullish")
    row = repo.save_signal(signal)
    repo.save_trade(ExecutionResult(
        asset=signal.asset, symbol=signal.asset, direction=signal.direction,
        signal_fingerprint=signal.fingerprint(), entry=signal.entry,
        sl=signal.sl, tp=signal.tp, lots=0.0, status="SKIPPED",
        reason="model3_paper_forward_test_no_broker_order",
        requested_at_utc=signal.entry_time_utc, outcome="WIN",
        exit_price=signal.tp, exit_time_utc=signal.entry_time_utc,
        pnl_r=signal.rr, bars_held=1), signal_id=row.id)
    client = _client(
        repo, settings=replace(get_settings(), model_3_enabled=True,
                               flask_secret_key="test-secret"))

    dashboard = client.get("/console").get_data(as_text=True)
    assert "Model 3 · H1 → M5 → M1" in dashboard
    assert "enabled · shared MT5 execution" in dashboard
    assert "Paper wins / losses" in dashboard
    assert "Paper total R" in dashboard

    listing = client.get("/console/signals?model=MODEL_3").get_data(as_text=True)
    assert "M3TEST" in listing
    assert "MODEL 3" in listing

    detail = client.get(f"/console/signals/{row.id}").get_data(as_text=True)
    assert "Paper outcome" in detail
    assert "WIN" in detail
    assert "P&amp;L (R)" in detail


def test_signal_detail_shows_ai_and_executions():
    repo = _repo()
    row = _save_signal(repo, ai_status="AI_ANALYZED", ai_decision="agree",
                       ai_score=72.0, ai_confidence=0.8, ai_reasoning="clean sweep",
                       ai_strengths=["PDL"], ai_risks=["news risk"])
    res = ExecutionResult(
        asset="TEST", symbol="TEST", direction="buy",
        signal_fingerprint=row.fingerprint, entry=101.7, sl=99.5, tp=106.0,
        lots=0.0, status="SKIPPED", reason="auto_trading_disabled",
        requested_at_utc=datetime(2026, 1, 6, 13, 10),
    )
    repo.save_trade(res, signal_id=row.id)
    client = _client(repo)

    body = client.get(f"/console/signals/{row.id}").get_data(as_text=True)
    assert "AI_ANALYZED" in body or "AI analysis" in body
    assert "agree" in body
    assert "auto_trading_disabled" in body


def test_unknown_signal_is_404():
    client = _client(_repo())
    assert client.get("/console/signals/999").status_code == 404


def test_backtests_list_and_detail_with_equity_chart():
    repo = _repo()
    _save_backtest(repo)
    client = _client(repo)

    # The list is a list of *batches*. A row written before batching existed
    # surfaces as a one-asset batch rather than disappearing from the page.
    body = client.get("/console/backtests").get_data(as_text=True)
    assert "TEST" in body
    assert "/backtests/batch/" in body

    bt = repo.recent_backtests()[0]
    resp = client.get(f"/console/backtests/{bt.id}")
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "Equity curve" in text
    assert "WIN" in text and "equityChart" in text


def test_backtest_detail_states_the_window_and_analyses_it_by_period():
    """The two things the result page has to answer: over what, and when.

    A win rate is meaningless until you know the window it was earned in, and
    which period carried the result is the follow-up question.
    """
    repo = _repo()
    _save_backtest(repo)
    bt = repo.recent_backtests()[0]

    text = _client(repo).get(f"/console/backtests/{bt.id}").get_data(as_text=True)

    # The window, in full: both ends, the duration and the bar count. The seeded
    # row spans 2026-01-01T00:00Z to 2026-01-02T00:00Z, i.e. 2025-12-31 7:00 PM to
    # 2026-01-01 7:00 PM on the NY clock (January is EST, UTC-5).
    assert "Replay window" in text
    assert "2025-12-31 7:00 PM" in text
    assert "2026-01-01 7:00 PM" in text
    assert "1 day, 0 h" in text
    assert "1,440" in text                     # n_bars, thousands-separated
    assert "2026-01-01 8:10 AM" in text        # first entry, NY clock (EST)

    # The analysis, with all four granularities present and the seeded bucket
    # rendered -- into the table *and* into the chart's data.
    assert "Performance by period" in text
    for key in ("month", "week", "day_of_week", "hour"):
        assert f'data-period="{key}"' in text
    assert '<td class="mono fw-semibold">2026-01</td>' in text
    assert '"bucket": "2026-01"' in text

    # The trades table is filterable, which needs a machine-readable entry time
    # on each row and the controls that read it. The filter reads the *date*
    # (``.slice(0, 10)``), which the 12-hour clock leaves at the front unchanged.
    assert 'data-entry="2026-01-01 8:10 AM"' in text
    assert 'data-pnl="2.0000"' in text
    assert 'id="trade-from"' in text and 'id="trade-to"' in text


def _save_batch_asset(repo, batch_id, asset, total_r, wins, losses):
    """One per-asset row of a batch, with only the legacy summary keys set.

    Deliberately omits the extended metrics so the comparison path is exercised
    against summaries written before those keys existed.
    """
    n_trades = wins + losses
    return repo.save_backtest(
        name=asset, asset=asset, symbol=asset, batch_id=batch_id,
        start_utc=datetime(2026, 1, 1), end_utc=datetime(2026, 1, 2),
        params={},
        summary={
            "asset": asset, "n_signals": n_trades, "n_trades": n_trades,
            "n_open": 0, "n_wins": wins, "n_losses": losses,
            "win_rate": (wins / n_trades) if n_trades else 0.0,
            "profit_factor": 1.0, "total_r": total_r,
            "max_drawdown_r": 0.0, "equity_curve": [],
        },
        trades=[],
    )


def test_backtest_batch_comparison_ranks_assets_by_expectancy():
    repo = _repo()
    batch = "batch-under-test"
    # Same total opportunity, opposite outcomes: GOOD earns 2R/trade, BAD loses 1R.
    _save_batch_asset(repo, batch, "GOOD", total_r=4.0, wins=2, losses=0)
    _save_batch_asset(repo, batch, "BAD", total_r=-2.0, wins=0, losses=2)
    client = _client(repo)

    body = client.get(f"/console/backtests/batch/{batch}").get_data(as_text=True)
    assert "Best asset by expectancy" in body
    # Ranked best-first: the profitable asset is rendered before the losing one.
    assert body.index("GOOD") < body.index("BAD")


def test_backtest_batch_with_no_trades_ranks_nothing_best():
    repo = _repo()
    batch = "empty-batch"
    _save_batch_asset(repo, batch, "QUIET", total_r=0.0, wins=0, losses=0)
    client = _client(repo)

    body = client.get(f"/console/backtests/batch/{batch}").get_data(as_text=True)
    # "Never traded" is no evidence, so it must not be presented as a pick.
    assert "No asset produced a closed trade" in body
    assert "Best asset by expectancy" not in body


def test_unknown_batch_is_404():
    client = _client(_repo())
    assert client.get("/console/backtests/batch/nope").status_code == 404


def test_health_endpoint():
    client = _client(_repo())
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"


def test_health_reports_a_scanner_running_in_another_process():
    """The scanner is normally not this process, so /health must read the lease.

    Answering from this process' ``JobManager`` reported a working engine as
    stopped — the probe said "nothing is running" while the engine scanned and
    alerted perfectly well in its own process, which is exactly the wrong thing
    for whatever is watching the service to conclude.
    """
    jobs = _FakeJobs()
    jobs.lease = _lease()

    payload = _api_client(_repo(), jobs).get("/health").get_json()

    assert payload["live_running"] is True


def test_health_reports_a_dead_engine_as_stopped():
    """An expired lease is not "running", however recently it said so."""
    jobs = _FakeJobs()
    jobs.lease = _lease(alive=False, state="running", age_seconds=900.0)

    payload = _api_client(_repo(), jobs).get("/health").get_json()

    assert payload["live_running"] is False


# --------------------------------------------------------------------------- #
# Control API (start/stop live, run backtest, poll status)
# --------------------------------------------------------------------------- #
class _FakeJobs:
    """Stand-in for runner.JobManager so no test can reach MT5.

    The three state dicts are built from the real dataclasses rather than
    restated: a stand-in that lists its keys by hand drifts the moment a field
    is added, and the drift shows up as a 500 in a template that reads the new
    key rather than as a failure here.
    """

    def __init__(self):
        self.live = asdict(LiveState())
        self.backtest = asdict(BacktestState())
        self.probe = asdict(ProbeState())
        self.broker = asdict(BrokerState())
        self.account = asdict(AccountState())
        self.symbols = []
        self.scan_result = {"ok": True, "message": "Reading the broker's symbol list…"}
        self.account_result = {"ok": True, "message": "Reading the account…"}
        self.start_result = {"ok": True, "message": "Live session starting."}
        self.start_forces = []
        #: What `engine_lease()` reports. Not alive by default: this stand-in
        #: owns no engine, and the whole point of the lease is that "the web
        #: server answered" is not evidence of one. Tests that need a scanner
        #: running *elsewhere* replace this with an alive lease.
        self.lease = {"alive": False, "readable": True, "row": None,
                      "mine": False, "age_seconds": None}
        self.requests = []
        self.probe_requests = []
        self.scan_requests = 0
        self.account_requests = 0

    def broker_state(self):
        return dict(self.broker)

    def broker_catalog(self):
        return [dict(s) for s in self.symbols]

    def request_account_refresh(self):
        self.account_requests += 1
        result = dict(self.account_result)
        result["account"] = self.account_state()
        if result["ok"]:
            self.account = {**self.account, "state": "done", "balance": 10_000.0,
                            "equity": 9_842.15, "margin_free": 9_842.15,
                            "currency": "USD", "login": 12345,
                            "server": "Broker-Demo"}
        return result

    def account_state(self):
        return dict(self.account)

    def request_broker_scan(self):
        self.scan_requests += 1
        result = dict(self.scan_result)
        result["broker"] = self.broker_state()
        if result["ok"]:
            self.broker["state"] = "done"
            self.broker["n_symbols"] = len(self.symbols)
        return result

    def start_live(self, *, force=False):
        self.start_forces.append(force)
        result = dict(self.start_result)
        if result["ok"]:
            self.live["state"] = "running"
        result["live"] = dict(self.live)
        return result

    def stop_live(self):
        self.live["state"] = "stopped"
        return {"ok": True, "message": "Live session stopped.",
                "live": dict(self.live)}

    def engine_lease(self):
        return dict(self.lease)

    def request_backtest(self, **kw):
        self.requests.append(kw)
        state = dict(self.backtest)
        state.update({k: v for k, v in kw.items() if v is not None})
        state["mode"] = "range" if kw.get("start_utc") else "bars"
        self.backtest = state
        return {"ok": True, "queued": False, "message": "Backtest starting.",
                "backtest": dict(state)}

    def request_data_probe(self, asset):
        self.probe_requests.append(asset)
        self.probe = {**self.probe, "state": "done", "asset": asset,
                      "symbol": asset, "n_bars": 1000}
        return {"ok": True, "message": "Checking available history…",
                "probe": dict(self.probe)}

    def status(self):
        return {"live": dict(self.live), "backtest": dict(self.backtest),
                "probe": dict(self.probe), "broker": self.broker_state(),
                "account": self.account_state(),
                "live_running": self.live["state"] == "running"}

    def is_live_running(self):
        return self.live["state"] == "running"

    def live_state(self):
        return dict(self.live)

    def backtest_state(self):
        return dict(self.backtest)

    def probe_state(self):
        return dict(self.probe)


def _lease(**over):
    """An engine-state lease as a scanner in *another* process publishes it.

    Lives here beside ``_FakeJobs`` because it is the fake's ``lease``
    attribute: the web process holds no engine of its own, so a test that needs
    one running has to describe it the way ``runner.JobManager`` writes it.

    Value types mirror ``JobManager.engine_lease()``, which mirrors the
    ``engine_state`` row: the ``DateTime`` columns come back as naive UTC
    datetimes, and only the ``JSON`` columns (``price_times``, each quote's
    ``time_utc``) hold ISO-8601 strings — they are text on both SQLite and
    Postgres. A fake that got this wrong would prove the page renders a value
    no real lease can produce.
    """
    lease = {
        "alive": True, "readable": True, "row": None, "mine": False,
        "age_seconds": 1.5, "state": "running", "active": True,
        "activity": "Scanning M5", "assets": ["USTEC"],
        "setups": {"USTEC": {"buy": "WAITING_FOR_FVG_RETRACE",
                             "sell": "NO_SETUP"}},
        "prices": {"USTEC": 101.75},
        "price_times": {"USTEC": "2026-01-06T18:32:00"},
        "quotes": {"USTEC": {"bid": 101.70, "ask": 101.74, "spread": 0.04,
                             "spread_points": 4,
                             "time_utc": "2026-01-06T18:33:00"}},
        "last_candle_utc": datetime(2026, 1, 6, 18, 32),
        "next_open_utc": None, "signals_session": 0,
        "last_error": "", "heartbeat_utc": datetime(2026, 1, 6, 18, 33),
        "lease_seconds": 5.0, "pid": 4242, "instance_id": "abc123",
    }
    lease.update(over)
    return lease


def _api_client(repo, jobs=None, cfg=None):
    """Signed-in admin client, Telegram off so UI warnings are deterministic."""
    settings = cfg or replace(get_settings(), telegram_enabled=False,
                              telegram_bot_token="", telegram_chat_id="",
                              flask_secret_key="test-secret")
    if not settings.flask_secret_key:
        settings = replace(settings, flask_secret_key="test-secret")
    app = create_app(settings=settings, repository=repo, setup_db=False,
                     jobs=jobs or _FakeJobs())
    client = app.test_client()
    _sign_in(client, repo)
    return client


def _same_origin():
    """Headers a browser sends for a same-origin POST from the dashboard."""
    return {"Origin": "http://localhost"}


def test_status_endpoint_shape():
    repo = _repo()
    payload = _api_client(repo).get("/api/status").get_json()
    assert payload["live"]["state"] == "idle"
    assert payload["backtest"]["state"] == "idle"
    assert payload["signals"]["last_id"] == 0
    assert "telegram" in payload and "configured" in payload["telegram"]
    assert "assets" in payload and "backtest_defaults" in payload


def test_status_timestamps_use_the_ny_key_the_ui_reads():
    """The dashboard JS reads ``*_ny``; keep the API contract pinned.

    Every New York time in this payload is written on the operator's 12-hour
    clock — the instants and the session time alike, so a page never quotes one
    instant two ways. The session time is the convention the engine's own
    wake-up log uses (``Mon 1:00 AM``); the instants carry the date as well.
    """
    jobs = _FakeJobs()
    jobs.live["started_at_utc"] = datetime(2026, 1, 5, 14, 30)
    jobs.live["last_candle_utc"] = datetime(2026, 1, 5, 14, 31)
    jobs.live["next_open_utc"] = datetime(2026, 9, 14, 5, 0)
    jobs.backtest["finished_at_utc"] = datetime(2026, 1, 5, 15, 0)

    payload = _api_client(_repo(), jobs).get("/api/status").get_json()

    assert payload["live"]["started_at_ny"] == "2026-01-05 9:30 AM"   # EST, UTC-5
    assert payload["live"]["last_candle_ny"] == "2026-01-05 9:31 AM"
    assert payload["backtest"]["finished_at_ny"] == "2026-01-05 10:00 AM"
    # Monday 1:00 AM New York (EDT, UTC-4) — a session time, on the 12-hour clock.
    assert payload["live"]["next_open_ny"] == "Mon 1:00 AM"
    assert "01:00" not in payload["live"]["next_open_ny"]
    # The dashboard only ever prints these; it never parses them back.
    assert "AM" in payload["live"]["started_at_ny"]


def test_status_reports_new_signals_after_id():
    repo = _repo()
    first = _save_signal(repo)
    second = _save_signal(repo, entry=99.0, direction="sell")

    payload = _api_client(repo).get(
        f"/api/status?after_signal_id={first.id}").get_json()
    ids = [s["id"] for s in payload["signals"]["new"]]
    assert ids == [second.id]
    assert payload["signals"]["last_id"] == second.id
    new = payload["signals"]["new"][0]
    assert new["direction"] == "sell" and new["url"].endswith(f"/console/signals/{second.id}")


def test_live_start_and_stop_endpoints():
    jobs = _FakeJobs()
    client = _api_client(_repo(), jobs)

    started = client.post("/api/live/start", headers=_same_origin())
    assert started.status_code == 200
    assert started.get_json()["ok"] is True
    assert jobs.live["state"] == "running"

    stopped = client.post("/api/live/stop", headers=_same_origin())
    assert stopped.status_code == 200
    assert jobs.live["state"] == "stopped"


def test_live_start_conflict_returns_409():
    jobs = _FakeJobs()
    jobs.start_result = {"ok": False, "reason": "already_running",
                         "message": "A live session is already running."}
    resp = _api_client(_repo(), jobs).post("/api/live/start",
                                           headers=_same_origin())
    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "already_running"


def test_live_start_passes_force_through_to_the_engine():
    """``force`` exists for a lease left behind by a hard crash, so the console
    has to be able to send it — and must not send it by default."""
    jobs = _FakeJobs()
    client = _api_client(_repo(), jobs)

    client.post("/api/live/start", headers=_same_origin())
    assert jobs.start_forces == [False]

    client.post("/api/live/start", headers=_same_origin(), data={"force": "true"})
    assert jobs.start_forces == [False, True]


def test_a_start_refused_for_another_engine_is_409_not_500():
    jobs = _FakeJobs()
    jobs.start_result = {"ok": False, "reason": "engine_elsewhere",
                         "message": "Another process is already running the scanner."}
    resp = _api_client(_repo(), jobs).post("/api/live/start",
                                           headers=_same_origin())
    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "engine_elsewhere"


def test_backtest_run_passes_validated_parameters():
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post(
        "/api/backtest/run",
        headers=_same_origin(),
        data={"asset": "USTEC", "bars": "1500", "max_hold_m1": "60"},
    )
    assert resp.status_code == 200
    assert jobs.requests == [{"asset": "USTEC", "bars": 1500,
                              "start_utc": None, "end_utc": None,
                              "max_hold_m1": 60}]


def test_backtest_run_rejects_unknown_asset():
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post("/api/backtest/run",
                                           headers=_same_origin(),
                                           data={"asset": "NOT_A_SYMBOL"})
    assert resp.status_code == 400
    assert resp.get_json()["reason"] == "unknown_asset"
    assert jobs.requests == []


def test_backtest_run_rejects_out_of_range_bars():
    jobs = _FakeJobs()
    client = _api_client(_repo(), jobs)

    too_small = client.post("/api/backtest/run", headers=_same_origin(),
                            data={"bars": "5"})
    assert too_small.status_code == 400
    assert too_small.get_json()["reason"] == "bad_bars"

    not_a_number = client.post("/api/backtest/run", headers=_same_origin(),
                               data={"bars": "many"})
    assert not_a_number.status_code == 400
    assert jobs.requests == []


def test_cross_origin_post_is_refused():
    """A malicious page must not be able to start a session via localhost."""
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post(
        "/api/live/start", headers={"Origin": "http://evil.example.com"})
    assert resp.status_code == 403
    assert jobs.live["state"] == "idle"


def test_cross_origin_backtest_post_is_refused():
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post(
        "/api/backtest/run", headers={"Origin": "http://evil.example.com"},
        data={"bars": "1000"})
    assert resp.status_code == 403
    assert jobs.requests == []


def test_dashboard_renders_live_controls():
    body = _api_client(_repo()).get("/console").get_data(as_text=True)
    assert "Live session" in body
    assert 'id="live-start"' in body and 'id="live-stop"' in body
    assert "dashboard.js" in body


def test_dashboard_warns_when_telegram_unconfigured():
    """Signals would be detected but silently go nowhere; the UI must say so."""
    body = _api_client(_repo()).get("/console").get_data(as_text=True)
    assert "Telegram is not configured" in body


def test_dashboard_lists_every_asset_not_only_the_enabled_ones(registry_cfg):
    """A disabled asset must read as switched off, not as absent.

    The card used to render the enabled slice alone, so the dashboard showed a
    fraction of the registry with nothing to say the rest existed.
    """
    body = _registry_client(_repo(), _FakeJobs(), registry_cfg).get(
        "/console").get_data(as_text=True)

    assert ">USTEC</span>" in body      # enabled
    assert ">GOLD</span>" in body       # disabled, and still listed
    assert "1 / 2" in body              # enabled / total
    assert "disabled" in body


def test_dashboard_renders_the_account_tile_and_its_refresh_control():
    body = _api_client(_repo()).get("/console").get_data(as_text=True)
    assert 'id="account-card"' in body
    assert 'id="account-refresh"' in body
    assert 'id="account-balance"' in body
    assert 'id="account-equity"' in body
    assert 'id="account-margin-free"' in body


def test_the_account_tile_says_so_when_nothing_has_been_read_yet():
    """An em dash, never a fabricated 0.00 — the account may be funded."""
    body = _api_client(_repo()).get("/console").get_data(as_text=True)
    assert "not read yet" in body
    assert ">0.00<" not in body


def test_the_account_tile_paints_the_snapshot_it_was_given(registry_cfg):
    jobs = _FakeJobs()
    jobs.account = {**jobs.account, "state": "done", "balance": 10_000.0,
                    "equity": 9_842.15, "margin_free": 9_842.15,
                    "currency": "USD", "login": 12345, "name": "Test Account",
                    "server": "Broker-Demo",
                    "fetched_at_utc": datetime(2026, 1, 6, 18, 32)}

    body = _registry_client(_repo(), jobs, registry_cfg).get("/console").get_data(
        as_text=True)

    assert "10,000.00" in body          # thousands-separated, not 10000.0
    assert "9,842.15" in body
    assert "USD" in body
    assert "12345" in body
    assert "as of 2026-01-06 1:32 PM" in body    # project NY clock, as elsewhere


def test_backtests_page_renders_run_form():
    body = _api_client(_repo()).get("/console/backtests").get_data(as_text=True)
    assert "Run a backtest" in body
    assert 'id="backtest-form"' in body
    assert "USTEC" in body            # asset dropdown populated from the registry
    assert "Use the form above" in body


# --------------------------------------------------------------------------- #
# Backtest date range
# --------------------------------------------------------------------------- #
def test_backtest_accepts_an_explicit_date_range():
    """The core fix: a start/end window instead of only 'the last N bars'."""
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post(
        "/api/backtest/run", headers=_same_origin(),
        data={"asset": "USTEC", "start": "2024-01-01", "end": "2024-06-30"},
    )
    assert resp.status_code == 200

    sent = jobs.requests[0]
    assert sent["bars"] is None          # the range wins over the bar count
    # A bare NY date covers the whole NY day, both ends.
    assert sent["start_utc"] == tu.ny_to_utc(datetime(2024, 1, 1, 0, 0))
    assert sent["end_utc"] == tu.ny_to_utc(datetime(2024, 6, 30, 23, 59))


def test_backtest_accepts_a_precise_start_time():
    jobs = _FakeJobs()
    _api_client(_repo(), jobs).post(
        "/api/backtest/run", headers=_same_origin(),
        data={"asset": "USTEC", "start": "2024-01-01T09:30", "end": "2024-01-02"},
    )
    assert jobs.requests[0]["start_utc"] == tu.ny_to_utc(datetime(2024, 1, 1, 9, 30))


@pytest.mark.parametrize("payload", [
    {"start": "2024-01-01"},                                      # one-sided
    {"end": "2024-01-01"},                                        # one-sided
    {"start": "2024-06-30", "end": "2024-01-01"},                 # reversed
    {"start": "2024-01-01", "end": "2024-01-01"},                 # same day
    {"start": "not-a-date", "end": "2024-01-02"},
    {"start": "2024-01-01", "end": "2099-01-01"},                 # absurd span
])
def test_backtest_rejects_a_bad_date_range(payload):
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post("/api/backtest/run",
                                           headers=_same_origin(), data=payload)
    assert resp.status_code == 400
    assert resp.get_json()["reason"] == "bad_range"
    assert jobs.requests == []          # nothing was queued


def test_backtest_still_accepts_the_bar_count():
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post(
        "/api/backtest/run", headers=_same_origin(),
        data={"asset": "USTEC", "bars": "1500"},
    )
    assert resp.status_code == 200
    assert jobs.requests[0]["bars"] == 1500
    assert jobs.requests[0]["start_utc"] is None


def test_range_error_is_a_sentence_a_user_can_act_on():
    resp = _api_client(_repo(), _FakeJobs()).post(
        "/api/backtest/run", headers=_same_origin(),
        data={"start": "2024-06-30", "end": "2024-01-01"})
    assert "after the start" in resp.get_json()["message"]


# --------------------------------------------------------------------------- #
# History probe
# --------------------------------------------------------------------------- #
def test_probe_reports_available_history():
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post("/api/data/probe",
                                           headers=_same_origin(),
                                           data={"asset": "USTEC"})
    assert resp.status_code == 200
    assert jobs.probe_requests == ["USTEC"]
    assert resp.get_json()["probe"]["n_bars"] == 1000


def test_probe_requires_an_asset():
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post("/api/data/probe",
                                           headers=_same_origin(), data={})
    assert resp.status_code == 400
    assert jobs.probe_requests == []


def test_probe_rejects_an_unknown_asset():
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post("/api/data/probe",
                                           headers=_same_origin(),
                                           data={"asset": "NOPE"})
    assert resp.status_code == 400
    assert resp.get_json()["reason"] == "unknown_asset"
    assert jobs.probe_requests == []


def test_probe_is_refused_cross_origin():
    jobs = _FakeJobs()
    resp = _api_client(_repo(), jobs).post(
        "/api/data/probe", headers={"Origin": "http://evil.example.com"},
        data={"asset": "USTEC"})
    assert resp.status_code == 403
    assert jobs.probe_requests == []


def test_status_publishes_probe_and_ai_state():
    payload = _api_client(_repo()).get("/api/status").get_json()
    assert "probe" in payload
    assert set(payload["ai"]) == {"enabled", "model", "provider_host"}
    # The credential must never leave the server.
    assert "llm_api_key" not in json.dumps(payload)


# --------------------------------------------------------------------------- #
# Asset registry management
# --------------------------------------------------------------------------- #
@pytest.fixture
def registry_cfg(tmp_path):
    """Settings pointing at a throwaway registry file."""
    path = tmp_path / "assets.json"
    path.write_text(json.dumps({"assets": [
        {"name": "USTEC", "broker_symbol": "USTEC", "enabled": True, "digits": 2},
        {"name": "GOLD", "broker_symbol": "XAUUSDm", "enabled": False, "digits": 2},
    ]}), encoding="utf-8")
    return replace(get_settings(), assets_file=path,
                   telegram_enabled=False, telegram_bot_token="",
                   telegram_chat_id="", flask_secret_key="test-secret")


def _registry_client(repo, jobs, cfg):
    """Signed-in admin client against a throwaway asset registry."""
    app = create_app(settings=cfg, repository=repo, setup_db=False, jobs=jobs)
    client = app.test_client()
    _sign_in(client, repo)
    return client


def _read_registry(cfg) -> dict:
    raw = json.loads(cfg.assets_file.read_text(encoding="utf-8"))
    return {a["name"]: a for a in raw["assets"]}


def test_assets_add_writes_to_the_registry(registry_cfg):
    resp = _registry_client(_repo(), _FakeJobs(), registry_cfg).post(
        "/api/assets/add", headers=_same_origin(),
        data={"name": "eurusd", "broker_symbol": "EURUSDm", "digits": "5",
              "enabled": "on"})

    assert resp.status_code == 200
    stored = _read_registry(registry_cfg)["EURUSD"]   # name is upper-cased
    assert stored["broker_symbol"] == "EURUSDm"
    assert stored["enabled"] is True
    assert stored["digits"] == 5


def test_assets_add_rejects_a_duplicate(registry_cfg):
    resp = _registry_client(_repo(), _FakeJobs(), registry_cfg).post(
        "/api/assets/add", headers=_same_origin(),
        data={"name": "USTEC", "broker_symbol": "USTEC"})
    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "already_exists"


@pytest.mark.parametrize("payload", [
    {"name": "", "broker_symbol": "XAUUSDm"},
    {"name": "GOLD", "broker_symbol": ""},
    {},
])
def test_assets_add_requires_a_name_and_symbol(registry_cfg, payload):
    resp = _registry_client(_repo(), _FakeJobs(), registry_cfg).post(
        "/api/assets/add", headers=_same_origin(), data=payload)
    assert resp.status_code == 400
    assert resp.get_json()["reason"] == "missing_fields"


def test_assets_toggle_enables_a_disabled_asset(registry_cfg):
    resp = _registry_client(_repo(), _FakeJobs(), registry_cfg).post(
        "/api/assets/toggle", headers=_same_origin(),
        data={"name": "GOLD", "enabled": "true"})

    assert resp.status_code == 200
    assert _read_registry(registry_cfg)["GOLD"]["enabled"] is True


def test_assets_toggle_rejects_an_unknown_asset(registry_cfg):
    resp = _registry_client(_repo(), _FakeJobs(), registry_cfg).post(
        "/api/assets/toggle", headers=_same_origin(),
        data={"name": "NOPE", "enabled": "true"})
    assert resp.status_code == 404


def test_assets_remove_deletes_a_disabled_asset(registry_cfg):
    resp = _registry_client(_repo(), _FakeJobs(), registry_cfg).post(
        "/api/assets/remove", headers=_same_origin(), data={"name": "GOLD"})

    assert resp.status_code == 200
    assert "GOLD" not in _read_registry(registry_cfg)


def test_assets_remove_refuses_the_last_enabled_asset(registry_cfg):
    """Removing it would leave the scanner with nothing to scan."""
    resp = _registry_client(_repo(), _FakeJobs(), registry_cfg).post(
        "/api/assets/remove", headers=_same_origin(), data={"name": "USTEC"})

    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "last_enabled"
    assert "USTEC" in _read_registry(registry_cfg)


def test_assets_remove_is_refused_cross_origin(registry_cfg):
    resp = _registry_client(_repo(), _FakeJobs(), registry_cfg).post(
        "/api/assets/remove", headers={"Origin": "http://evil.example.com"},
        data={"name": "GOLD"})
    assert resp.status_code == 403
    assert "GOLD" in _read_registry(registry_cfg)


def test_dropdowns_read_the_registry_not_a_stale_db_row(registry_cfg):
    """A DB row the registry does not know about must not be offered.

    The registry is what the engine actually trades, so offering anything else
    would let the UI request an asset the scanner refuses to run.
    """
    repo = _repo()
    repo.upsert_asset("GHOST", "GHOSTX", enabled=True)
    body = _registry_client(repo, _FakeJobs(), registry_cfg) \
        .get("/console/backtests").get_data(as_text=True)

    assert "USTEC" in body
    assert "GHOST" not in body


# --------------------------------------------------------------------------- #
# Broker symbol catalogue
# --------------------------------------------------------------------------- #
def _scanned_jobs(symbols=None):
    """A job manager whose last broker scan is already complete."""
    jobs = _FakeJobs()
    jobs.symbols = symbols if symbols is not None else [
        {"name": "EURUSD.pro", "digits": 5, "trade_contract_size": 100000.0,
         "volume_min": 0.01, "volume_step": 0.01, "volume_max": 100.0},
        {"name": "XAUUSDm", "digits": 2, "trade_contract_size": 100.0,
         "volume_min": 0.01, "volume_step": 0.01, "volume_max": 50.0},
    ]
    jobs.broker = {"state": "done", "n_symbols": len(jobs.symbols),
                   "last_error": "", "finished_at_utc": None}
    return jobs


def test_broker_catalog_marks_what_is_already_in_the_registry(registry_cfg):
    """The browser filters on this, so the server resolves it once."""
    payload = _registry_client(_repo(), _scanned_jobs(), registry_cfg) \
        .get("/api/assets/broker").get_json()

    assert payload["ok"] is True
    by_name = {s["name"]: s for s in payload["symbols"]}
    assert by_name["XAUUSDm"]["in_registry"] is True     # GOLD maps to it
    assert by_name["EURUSD.pro"]["in_registry"] is False


def test_adding_a_broker_symbol_keeps_its_case_and_stays_disabled(registry_cfg):
    """The name is the broker symbol verbatim, so resolution hits its exact tier.

    Upper-casing it (what ``/api/assets/add`` does for a typed label) would send
    ``EURUSD.PRO`` to the resolver instead of the name the broker actually uses.
    """
    resp = _registry_client(_repo(), _scanned_jobs(), registry_cfg).post(
        "/api/assets/add-broker", headers=_same_origin(),
        data={"symbol": "EURUSD.pro"})

    assert resp.status_code == 200
    stored = _read_registry(registry_cfg)["EURUSD.pro"]
    assert stored["broker_symbol"] == "EURUSD.pro"    # case preserved
    assert stored["enabled"] is False                 # opt-in, never automatic
    assert stored["digits"] == 5                      # the broker's own precision
    assert stored["contract_size"] == 100000.0        # offline sizing fallback
    assert stored["volume_min"] == 0.01


def test_adding_a_broker_symbol_mirrors_it_into_the_database(registry_cfg):
    repo = _repo()
    _registry_client(repo, _scanned_jobs(), registry_cfg).post(
        "/api/assets/add-broker", headers=_same_origin(),
        data={"symbol": "EURUSD.pro"})

    assert {a.name for a in repo.list_assets()} == {"EURUSD.pro"}


def test_adding_a_symbol_the_broker_never_listed_is_refused(registry_cfg):
    """A browser page left open must not inject a symbol the scan never saw."""
    resp = _registry_client(_repo(), _scanned_jobs(), registry_cfg).post(
        "/api/assets/add-broker", headers=_same_origin(), data={"symbol": "NOPE"})

    assert resp.status_code == 404
    assert resp.get_json()["reason"] == "unknown_symbol"
    assert "NOPE" not in _read_registry(registry_cfg)


def test_adding_a_symbol_already_covered_by_another_entry_is_refused(registry_cfg):
    """``GOLD`` already points at ``XAUUSDm``.

    Adding that broker symbol as its own entry would put two registry rows on one
    instrument, and the scanner would trade it twice.
    """
    resp = _registry_client(_repo(), _scanned_jobs(), registry_cfg).post(
        "/api/assets/add-broker", headers=_same_origin(),
        data={"symbol": "XAUUSDm"})

    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "already_exists"
    assert "GOLD" in resp.get_json()["message"]


def test_bulk_toggle_flips_the_whole_registry(registry_cfg):
    resp = _registry_client(_repo(), _scanned_jobs(), registry_cfg).post(
        "/api/assets/set-all", headers=_same_origin(), data={"enabled": "true"})

    assert resp.status_code == 200
    assert all(a["enabled"] for a in _read_registry(registry_cfg).values())


def test_bulk_toggle_mirrors_every_asset_not_just_one(registry_cfg):
    """The home page counts the DB mirror; a partial sync is what made it lie."""
    repo = _repo()
    _registry_client(repo, _scanned_jobs(), registry_cfg).post(
        "/api/assets/set-all", headers=_same_origin(), data={"enabled": "true"})

    assert {a.name for a in repo.list_assets()} == {"USTEC", "GOLD"}
    assert all(a.enabled for a in repo.list_assets())


def test_the_broker_scan_endpoint_starts_a_scan(registry_cfg):
    jobs = _FakeJobs()
    resp = _registry_client(_repo(), jobs, registry_cfg).post(
        "/api/assets/broker/scan", headers=_same_origin())

    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    assert jobs.scan_requests == 1


def test_the_broker_scan_reports_a_refusal_rather_than_queuing(registry_cfg):
    jobs = _FakeJobs()
    jobs.scan_result = {"ok": False, "reason": "live_running",
                        "message": "A live session owns the MT5 terminal."}
    resp = _registry_client(_repo(), jobs, registry_cfg).post(
        "/api/assets/broker/scan", headers=_same_origin())

    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "live_running"


@pytest.mark.parametrize("path,payload", [
    ("/api/assets/add-broker", {"symbol": "XAUUSDm"}),
    ("/api/assets/set-all", {"enabled": "true"}),
    ("/api/assets/broker/scan", {}),
    ("/api/account/refresh", {}),
])
def test_the_new_asset_routes_are_refused_cross_origin(registry_cfg, path, payload):
    resp = _registry_client(_repo(), _scanned_jobs(), registry_cfg).post(
        path, headers={"Origin": "http://evil.example.com"}, data=payload)
    assert resp.status_code == 403


# --------------------------------------------------------------------------- #
# Account snapshot
# --------------------------------------------------------------------------- #
def test_the_account_refresh_endpoint_reads_the_account(registry_cfg):
    jobs = _FakeJobs()
    resp = _registry_client(_repo(), jobs, registry_cfg).post(
        "/api/account/refresh", headers=_same_origin())

    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    assert jobs.account_requests == 1


def test_the_account_refresh_reports_a_refusal_rather_than_queuing(registry_cfg):
    """While a live session runs the terminal is its to own, so this says so."""
    jobs = _FakeJobs()
    jobs.account_result = {
        "ok": False, "reason": "live_running",
        "message": "A live session owns the terminal — showing the account it reports."}
    resp = _registry_client(_repo(), jobs, registry_cfg).post(
        "/api/account/refresh", headers=_same_origin())

    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "live_running"


def test_status_carries_the_account_and_its_ny_read_time(registry_cfg):
    """The tile is only meaningful with the time it was taken, on the NY clock."""
    jobs = _FakeJobs()
    jobs.account = {**jobs.account, "state": "done", "balance": 10_000.0,
                    "equity": 9_842.15, "margin_free": 9_842.15,
                    "currency": "USD", "login": 12345, "server": "Broker-Demo",
                    "fetched_at_utc": datetime(2026, 1, 6, 18, 32)}

    payload = _registry_client(_repo(), jobs, registry_cfg).get(
        "/api/status").get_json()

    assert payload["account"]["balance"] == 10_000.0
    assert payload["account"]["currency"] == "USD"
    # 18:32 UTC is 1:32 PM on the project's NY clock in January (EST), which the
    # tile displays.
    assert payload["account"]["fetched_at_ny"] == "2026-01-06 1:32 PM"


def test_an_unread_account_reports_none_rather_than_a_zero_balance(registry_cfg):
    """Zero is a real balance; ``None`` is "we have never asked the terminal"."""
    payload = _registry_client(_repo(), _FakeJobs(), registry_cfg).get(
        "/api/status").get_json()

    assert payload["account"]["balance"] is None
    assert payload["account"]["state"] == "idle"


def test_signal_detail_surfaces_the_ict_lineage():
    """Every field the model computes must be readable on the detail page."""
    repo = _repo()
    row = _save_signal(repo, purge_grade="VERY_HIGH", target_kind="PDH",
                       target_price=106.0, target_grade="VERY_HIGH",
                       risk_points=2.2, reward_points=4.3, efficiency_score=82.0,
                       setup_id="USTEC-buy-202601060800", state="TRADE_CONFIRMED",
                       digits=2,
                       structure_extreme_price=99.5,
                       structure_time_ny=datetime(2026, 1, 6, 8, 30))
    body = _client(repo).get(f"/console/signals/{row.id}").get_data(as_text=True)

    for expected in ("VERY_HIGH",        # purge strength and target strength
                     "PDH",              # the take-profit target
                     "106.00",           # its price, at the asset's precision
                     "2.20",             # risk in points
                     "4.30",             # reward in points
                     "82%",              # the efficiency score
                     "USTEC-buy-202601060800",   # the deterministic setup id
                     "TRADE_CONFIRMED"):         # the state it settled in
        assert expected in body, expected


def test_signal_detail_renders_a_signal_with_no_ict_metadata():
    """A row written before the model existed must still render."""
    repo = _repo()
    row = _save_signal(repo, purge_grade="", target_kind="", target_price=0.0,
                       target_grade="", efficiency_score=0.0, setup_id="",
                       state="", structure_time_ny=None)
    resp = _client(repo).get(f"/console/signals/{row.id}")
    assert resp.status_code == 200


def test_a_request_returns_its_connection_before_the_next_one(tmp_path):
    """Polling must not depend on the garbage collector to get connections back.

    The request path builds ``g.repo`` around an injected session, and
    ``Repository.close`` only closes a session it created itself — so the
    connection used to come back whenever the collector next ran. A burst of
    polls outran it, the fifteen-connection pool ran dry, and every later
    request stalled for the full thirty-second pool timeout while ``/health``,
    which opens no repository, went on answering normally. Measured: the market
    endpoint stopped completing after roughly ninety requests.
    """
    from app.web import create_app

    cfg = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'pool.db'}",
                  flask_secret_key="test-secret", bootstrap_admin_username="",
                  bootstrap_admin_password="")
    app = create_app(settings=cfg)
    pool = app.config["SESSION_FACTORY"].kw["bind"].pool

    client = app.test_client()
    for _ in range(40):
        client.get("/login")
        assert pool.checkedout() == 0
