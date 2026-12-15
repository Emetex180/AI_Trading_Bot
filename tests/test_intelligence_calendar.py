"""Phase 3 Task 3: economic calendar intelligence — offline, mocked only.

No network, no MT5, no real credentials: fake TE transports against
temporary SQLite databases, fixed clocks for DST/window assertions.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta

import pytest

from config import reload_settings
from database.repository import Repository, ensure_schema, get_engine
from market_intelligence.asset_mapping import assets_for_currency
from market_intelligence.calendar_service import (
    CalendarService, event_status, relevant_currencies)
from market_intelligence.contracts import ProviderUnavailable
from market_intelligence.providers import (
    NoneCalendarProvider, TradingEconomicsCalendarProvider)
from market_intelligence.service import CircuitBreaker
from market_intelligence.worker import CalendarPollWorker, build_calendar_service

NOW = datetime(2026, 12, 9, 15, 0, 0)  # naive UTC fixed clock


@pytest.fixture()
def repo(tmp_path):
    from dataclasses import replace

    from config import get_settings

    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'cal.db'}")
    engine = get_engine(settings)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as r:
            yield r
    finally:
        engine.dispose()


def _event(**overrides):
    base = {
        "CalendarID": 12345,
        "Date": "2026-12-09T13:30:00Z",
        "Country": "United States",
        "Category": "Jobs",
        "Event": "Nonfarm Payrolls",
        "Previous": "142K",
        "Forecast": "175K",
        "Actual": "",
        "Importance": 3,
        "Currency": "USD",
        "Unit": "K",
        "URL": "https://example.com/nfp",
    }
    base.update(overrides)
    return base


_DEFAULT_BODY = object()


def _transport(body=_DEFAULT_BODY, *, calls=None, fail_first=0):
    def _call(url, params, timeout):
        if calls is not None:
            calls.append((url, params))
        if fail_first and len(calls) <= fail_first:
            raise RuntimeError("connection reset")
        return [_event()] if body is _DEFAULT_BODY else body

    return _call


def _service(repo, provider, **kwargs):
    kwargs.setdefault("now_fn", lambda: NOW)
    kwargs.setdefault("sleep_fn", lambda _s: None)
    return CalendarService(repo, provider, **kwargs)


# --------------------------------------------------------------------------- #
# Disabled provider / licensing gate / factory resolution
# --------------------------------------------------------------------------- #
def test_none_calendar_provider_records_unavailable(repo):
    stats = _service(repo, NoneCalendarProvider()).collect_once(["EURUSD"])
    assert stats.ok is False and stats.error == "disabled"
    assert repo.all_economic_events() == []
    runs = repo.recent_provider_runs(provider="none")
    assert runs and runs[0].kind == "calendar" and runs[0].ok is False


def test_te_without_key_never_calls_transport(repo):
    calls = []
    provider = TradingEconomicsCalendarProvider("", transport=_transport(calls=calls))
    with pytest.raises(ProviderUnavailable) as exc:
        provider.fetch_events(date_from=NOW, date_to=NOW + timedelta(days=1))
    assert exc.value.reason == "missing_credentials"
    assert calls == []


def test_fmp_name_resolves_to_safe_none_not_activation(repo):
    from dataclasses import replace

    from config import get_settings

    settings = replace(get_settings(), calendar_provider="fmp",
                       calendar_api_key="WHATEVER")
    svc = build_calendar_service(settings, repo)
    assert svc.provider.name == "none"  # fallback candidate only, never auto-wired


def test_te_name_resolves_to_adapter(repo):
    from dataclasses import replace

    from config import get_settings

    settings = replace(get_settings(), calendar_provider="tradingeconomics",
                       calendar_api_key="KEY")
    svc = build_calendar_service(settings, repo)
    assert svc.provider.name == "tradingeconomics"


# --------------------------------------------------------------------------- #
# Adapter: parsing, value preservation, importance, timestamps/DST
# --------------------------------------------------------------------------- #
def test_adapter_parses_event_preserving_values_exactly():
    provider = TradingEconomicsCalendarProvider("KEY", transport=_transport())
    events = provider.fetch_events(date_from=NOW, date_to=NOW + timedelta(days=1))
    assert len(events) == 1
    ev = events[0]
    assert ev.name == "Nonfarm Payrolls" and ev.currency == "USD"
    assert ev.country == "United States"
    assert ev.scheduled_at_utc == datetime(2026, 12, 9, 13, 30)
    assert ev.actual_value is None            # "" in payload -> NULL, never 0/""
    assert ev.forecast_value == "175K" and ev.previous_value == "142K"
    assert ev.revised_value is None
    assert ev.importance == "high" and ev.provider_importance == "3"
    assert ev.provider_event_id == "12345"
    assert ev.source_url == "https://example.com/nfp"


def test_adapter_preserves_textual_and_numeric_values():
    body = [_event(Previous="2.5%", Forecast=1.5, Actual=178, Revised="140K")]
    provider = TradingEconomicsCalendarProvider("KEY", transport=_transport(body))
    ev = provider.fetch_events(date_from=NOW, date_to=NOW)[0]
    assert ev.previous_value == "2.5%"
    assert ev.forecast_value == "1.5"
    assert ev.actual_value == "178"
    assert ev.revised_value == "140K"


@pytest.mark.parametrize("raw,label", [(1, "low"), (2, "medium"), (3, "high"),
                                       (7, None), ("", None), (None, None)])
def test_importance_raw_preserved_unknown_not_reinterpreted(raw, label):
    body = [_event(Importance=raw)]
    provider = TradingEconomicsCalendarProvider("KEY", transport=_transport(body))
    ev = provider.fetch_events(date_from=NOW, date_to=NOW)[0]
    assert ev.importance == label
    expected_raw = None if raw in (None, "") else str(raw)
    assert ev.provider_importance == expected_raw


def test_offset_timestamps_convert_to_correct_utc_across_dst():
    # US DST 2026: spring forward Mar 8 (UTC-5→-4), fall back Nov 1 (-4→-5).
    # Offsets are carried by the timestamps themselves; conversion must keep
    # the true instant in both regimes (no wall-clock guessing).
    spring = [_event(Date="2026-03-08T08:30:00-05:00")]   # EST morning
    fall = [_event(Date="2026-11-01T08:30:00-04:00")]     # EDT morning
    p1 = TradingEconomicsCalendarProvider("K", transport=_transport(spring))
    p2 = TradingEconomicsCalendarProvider("K", transport=_transport(fall))
    assert p1.fetch_events(date_from=NOW, date_to=NOW)[0].scheduled_at_utc \
        == datetime(2026, 3, 8, 13, 30)
    assert p2.fetch_events(date_from=NOW, date_to=NOW)[0].scheduled_at_utc \
        == datetime(2026, 11, 1, 12, 30)


@pytest.mark.parametrize("body", [None, {}, {"error": "bad key"}])
def test_malformed_bodies_raise_unavailable(body):
    provider = TradingEconomicsCalendarProvider("KEY", transport=_transport(body))
    with pytest.raises(ProviderUnavailable) as exc:
        provider.fetch_events(date_from=NOW, date_to=NOW)
    assert exc.value.reason == "malformed_response"


def test_adapter_skips_items_missing_name_or_date():
    body = [_event(), _event(Event=""), _event(Date="not-a-date"), "junk"]
    provider = TradingEconomicsCalendarProvider("KEY", transport=_transport(body))
    events = provider.fetch_events(date_from=NOW, date_to=NOW)
    assert len(events) == 1 and provider.last_skipped == 3


def test_adapter_error_redacts_api_key():
    def boom(url, params, timeout):
        raise RuntimeError(f"GET {url}?c=TOPSECRET&f=json failed")

    provider = TradingEconomicsCalendarProvider("TOPSECRET", transport=boom)
    with pytest.raises(ProviderUnavailable) as exc:
        provider.fetch_events(date_from=NOW, date_to=NOW)
    assert "TOPSECRET" not in exc.value.reason


# --------------------------------------------------------------------------- #
# Service: storage, association, dedup/revision, window params
# --------------------------------------------------------------------------- #
def test_service_stores_relevant_event(repo):
    provider = TradingEconomicsCalendarProvider("KEY", transport=_transport())
    stats = _service(repo, provider).collect_once(["EURUSD", "XAUUSD"])
    assert stats.ok and stats.stored_new == 1
    rows = repo.all_economic_events()
    assert len(rows) == 1
    row = rows[0]
    assert row.currency == "USD" and row.actual_value is None
    assert row.fetched_at_utc == NOW and row.updated_at_utc == NOW


def test_irrelevant_currency_is_skipped(repo):
    body = [_event(Currency="SEK", Event="Swedish CPI")]
    provider = TradingEconomicsCalendarProvider("KEY", transport=_transport(body))
    stats = _service(repo, provider).collect_once(["EURUSD"])
    assert stats.stored_new == 0 and stats.skipped_irrelevant == 1
    assert repo.all_economic_events() == []


def test_missing_currency_stored_explicitly_unattributed(repo):
    body = [_event(Currency="", Country="")]
    provider = TradingEconomicsCalendarProvider("KEY", transport=_transport(body))
    stats = _service(repo, provider).collect_once(["EURUSD"])
    assert stats.stored_new == 1
    row = repo.all_economic_events()[0]
    assert row.currency is None and row.country is None
    assert assets_for_currency(row.currency) == ()


def test_currency_association():
    assert "XAUUSD" in assets_for_currency("USD")
    assert "EURUSD" in assets_for_currency("EUR")
    assert "EURJPY" in assets_for_currency("EUR")
    assert "GER40" in assets_for_currency("EUR")
    assert "JP225" in assets_for_currency("JPY")
    assert assets_for_currency("SEK") == ()
    assert assets_for_currency(None) == ()
    assert relevant_currencies(["EURUSD", "USDJPY"]) == {"EUR", "USD", "JPY"}


def test_revision_fills_actual_then_null_never_erases(repo):
    provider = TradingEconomicsCalendarProvider("KEY", transport=_transport())
    svc = _service(repo, provider)
    first = svc.collect_once(["EURUSD"])
    assert first.stored_new == 1

    provider.transport = _transport([_event(Actual="178K", Previous="145K")])
    second = svc.collect_once(["EURUSD"])
    assert second.stored_new == 0 and second.revised == 1
    row = repo.all_economic_events()[0]
    assert row.actual_value == "178K" and row.previous_value == "145K"

    provider.transport = _transport([_event(Actual="", Previous="")])
    third = svc.collect_once(["EURUSD"])
    assert third.stored_new == 0
    row = repo.all_economic_events()[0]
    assert row.actual_value == "178K"      # NULL re-fetch never erases
    assert len(repo.all_economic_events()) == 1


def test_fetch_window_parameters(repo):
    calls = []
    provider = TradingEconomicsCalendarProvider(
        "KEY", transport=_transport(calls=calls))
    _service(repo, provider).collect_once(["EURUSD"])
    assert len(calls) == 1
    _, params = calls[0]
    assert params["c"] == "KEY" and params["f"] == "json"
    # Window [now-26h, now+52h] by calendar date.
    assert params["d1"] == (NOW - timedelta(hours=26)).strftime("%Y-%m-%d")
    assert params["d2"] == (NOW + timedelta(hours=52)).strftime("%Y-%m-%d")


def test_event_status_boundary():
    assert event_status(NOW + timedelta(seconds=1), NOW) == "upcoming"
    assert event_status(NOW, NOW) == "occurred"
    assert event_status(NOW - timedelta(seconds=1), NOW) == "occurred"


# --------------------------------------------------------------------------- #
# Retry, circuit breaker, diagnostics, redaction in DB
# --------------------------------------------------------------------------- #
def test_get_retry_recovers_once(repo):
    calls = []
    provider = TradingEconomicsCalendarProvider(
        "KEY", transport=_transport(calls=calls, fail_first=1))
    stats = _service(repo, provider).collect_once(["EURUSD"])
    assert stats.ok is True and stats.stored_new == 1 and len(calls) == 2


def test_circuit_opens_and_recovers(repo):
    clock = {"now": NOW}

    def always_fail(url, params, timeout):
        raise RuntimeError("provider down")

    provider = TradingEconomicsCalendarProvider("KEY", transport=always_fail)
    svc = _service(repo, provider, now_fn=lambda: clock["now"],
                   breaker=CircuitBreaker(now_fn=lambda: clock["now"]))
    for _ in range(5):
        assert svc.collect_once(["EURUSD"]).ok is False
    stats = svc.collect_once(["EURUSD"])
    assert stats.circuit_open is True and stats.error == "circuit_open"

    clock["now"] = NOW + timedelta(minutes=6)
    provider.transport = _transport()
    assert svc.collect_once(["EURUSD"]).ok is True


def test_run_diagnostics_and_redaction_in_db(repo):
    def boom(url, params, timeout):
        raise RuntimeError("failed c=TOPSECRET")

    provider = TradingEconomicsCalendarProvider("TOPSECRET", transport=boom)
    _service(repo, provider).collect_once(["EURUSD"])
    run = repo.recent_provider_runs(provider="tradingeconomics")[0]
    assert run.kind == "calendar" and run.ok is False
    assert "TOPSECRET" not in (run.error_reason or "")
    assert run.detail["window_from"] and "USD" in run.detail["currencies"]


# --------------------------------------------------------------------------- #
# Config defaults, worker loop
# --------------------------------------------------------------------------- #
def test_config_defaults_are_safe(monkeypatch):
    for var in ("CALENDAR_PROVIDER", "CALENDAR_API_KEY",
                "CALENDAR_POLL_SECONDS", "CALENDAR_TIMEOUT_SECONDS"):
        monkeypatch.delenv(var, raising=False)
    cfg = reload_settings()
    try:
        assert cfg.calendar_provider == "none"
        assert cfg.calendar_api_key == ""
        assert cfg.calendar_poll_seconds == 600
        assert cfg.calendar_timeout_seconds == 10.0
    finally:
        reload_settings()


def test_calendar_worker_loop_collects_and_stops():
    stop = threading.Event()
    calls = []

    class FakeService:
        def collect_once(self, assets):
            calls.append(list(assets))
            stop.set()
            from market_intelligence.calendar_service import CalendarCollectStats
            return CalendarCollectStats(ok=True)

    worker = CalendarPollWorker(lambda: FakeService(), lambda: ["EURUSD"],
                                poll_seconds=600, stop_event=stop)
    thread = worker.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert calls == [["EURUSD"]]


def test_window_query_roundtrip(repo):
    provider = TradingEconomicsCalendarProvider("KEY", transport=_transport())
    _service(repo, provider).collect_once(["EURUSD"])
    rows = repo.economic_events_in_window(
        start_utc=NOW - timedelta(hours=2), end_utc=NOW + timedelta(hours=8))
    assert len(rows) == 1
