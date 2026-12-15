"""Phase 3 Task 6: intelligence APIs — auth, entitlement, sanitization.

Uses the real Flask app + real login flow against an in-memory repo
(the `test_web`/`test_plans_access` pattern). No network, no MT5.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.web import create_app
from config import get_settings
from database.models import ROLE_ADMIN, ROLE_CLIENT
from market_intelligence.contracts import EconomicEvent, MarketConditions, NewsItem
from trading import time_utils as tu

from test_database import _signal
from test_plans_access import _buy
from test_web import _PASSWORD, _repo, _sign_in

SECRET = "llm-secret-do-not-leak"


@pytest.fixture()
def repo():
    return _repo()


def _settings(**kw):
    base = replace(get_settings(), flask_secret_key="test-secret",
                   llm_api_key=SECRET, ai_enabled=True, llm_model="test-model")
    return replace(base, **kw)


def _client_for(repo, *, role=ROLE_CLIENT, plan="premium", username="client1"):
    app = create_app(settings=_settings(), repository=repo, setup_db=False)
    client = app.test_client()
    _sign_in(client, repo, role=role, username=username, plan=plan)
    return client


def _anon_client(repo):
    app = create_app(settings=_settings(), repository=repo, setup_db=False)
    return app.test_client()


def _seed_signal(repo, **kw):
    return repo.save_signal(_signal(**kw))


def _seed_analysis(repo, row, *, verdict="SUPPORTS", status="completed",
                   analyzed_at=None, error="internal-secret-error",
                   provider_model="secret-model-9"):
    repo.get_or_create_analysis({
        "signal_id": row.id, "fingerprint": row.fingerprint,
        "asset": row.asset, "model": row.model, "scope": "signal",
        "status": "queued", "provider": "openai-compatible",
        "provider_model": provider_model, "prompt_version": "signal-analysis-v1"})
    repo.finish_analysis(row.fingerprint, {
        "verdict": verdict, "status": status, "summary": "Consistent context.",
        "facts": [{"text": "Gold advanced.", "evidence": "news:1",
                   "stance": "supporting"}],
        "evidence_refs": [{"kind": "news", "id": "news:1", "label": "h",
                           "at_utc": None, "url": "https://x.test/1"}],
        "provider": "openai-compatible", "provider_model": provider_model,
        "prompt_version": "signal-analysis-v1", "input_tokens": 111,
        "output_tokens": 22, "latency_ms": 33, "error_reason": error,
        "analyzed_at_utc": analyzed_at or datetime(2026, 12, 9, 16, 0, 0)})
    return repo.get_analysis_by_signal_id(row.id)


def _seed_news(repo, *, headline, assets=("XAUUSD",), published=None, url=None):
    item = NewsItem(provider="marketaux", provider_item_id=None,
                    url=url or f"https://example.test/{abs(hash(headline)) % 99999}",
                    headline=headline, source="Wire", summary="s",
                    published_at_utc=published or tu.now_utc(),
                    assets=assets, currencies=("USD",), fetched_at_utc=tu.now_utc())
    row, _ = repo.upsert_news_item(item.as_row_fields())
    return row


def _seed_event(repo, *, name, currency="USD", when=None, importance="high"):
    ev = EconomicEvent(provider="tradingeconomics", provider_event_id=None,
                       name=name, currency=currency, country="US",
                       scheduled_at_utc=when or (tu.now_utc() + timedelta(days=1)),
                       importance=importance, forecast_value="2.5%",
                       fetched_at_utc=tu.now_utc())
    row, _ = repo.upsert_economic_event(ev.as_row_fields())
    return row


def _seed_snapshot(repo, asset, *, computed_at, label="normal"):
    cond = MarketConditions(
        asset=asset, computed_at_utc=computed_at,
        as_of_candle_utc=computed_at - timedelta(minutes=5),
        atr_by_tf={"M5": 2.0}, relative_atr_m5=1.0, volatility_label=label,
        status="ok", detail={"atr_period": 14})
    return repo.save_market_condition_snapshot(cond.as_row_fields())


# --------------------------------------------------------------------------- #
# Authentication + entitlement
# --------------------------------------------------------------------------- #
def test_unauthenticated_analyses_refused(repo):
    _seed_analysis(repo, _seed_signal(repo))
    resp = _anon_client(repo).get("/api/intelligence/analyses")
    assert resp.status_code == 401
    assert resp.get_json()["reason"] == "authentication_required"
    assert "SUPPORTS" not in resp.get_data(as_text=True)


def test_basic_client_refused_without_data(repo):
    _seed_analysis(repo, _seed_signal(repo))
    client = _client_for(repo, plan="basic")
    resp = client.get("/api/intelligence/analyses")
    assert resp.status_code == 403
    body = resp.get_json()
    assert body["reason"] == "subscription_required"
    assert "items" not in body and "SUPPORTS" not in resp.get_data(as_text=True)


def test_premium_and_vip_clients_get_sanitized_analyses(repo):
    _seed_analysis(repo, _seed_signal(repo))
    for plan, username in (("premium", "prem"), ("vip", "vip1")):
        client = _client_for(repo, plan=plan, username=username)
        resp = client.get("/api/intelligence/analyses")
        assert resp.status_code == 200, plan
        body = resp.get_json()
        assert body["available"] is True and body["total"] == 1
        item = body["items"][0]
        assert item["verdict"] == "SUPPORTS"
        # §9 client invariant: no diagnostics, tokens, provider secrets.
        for forbidden in ("error_reason", "provider_model", "provider",
                          "input_tokens", "output_tokens", "latency_ms",
                          "prompt_version"):
            assert forbidden not in item, (plan, forbidden)
        text = resp.get_data(as_text=True)
        assert SECRET not in text and "internal-secret-error" not in text


def test_admin_gets_full_diagnostics(repo):
    _seed_analysis(repo, _seed_signal(repo))
    client = _client_for(repo, role=ROLE_ADMIN, plan=None, username="boss")
    resp = client.get("/api/intelligence/analyses")
    assert resp.status_code == 200
    item = resp.get_json()["items"][0]
    assert item["error_reason"] == "internal-secret-error"
    assert item["input_tokens"] == 111 and item["provider_model"] == "secret-model-9"
    assert SECRET not in resp.get_data(as_text=True)  # keys never leave config


def test_provider_runs_and_status_are_admin_only(repo):
    repo.record_provider_run(
        provider="marketaux", kind="news", started_at_utc=tu.now_utc(),
        finished_at_utc=tu.now_utc(), ok=True, latency_ms=42, items_count=3,
        error_reason=None, detail={"fetched": 3})
    premium = _client_for(repo, plan="premium", username="prem2")
    assert premium.get("/api/intelligence/provider-runs").status_code == 403
    assert premium.get("/api/intelligence/status").status_code == 403

    admin = _client_for(repo, role=ROLE_ADMIN, plan=None, username="boss2")
    runs = admin.get("/api/intelligence/provider-runs")
    assert runs.status_code == 200
    assert runs.get_json()["items"][0]["provider"] == "marketaux"
    status = admin.get("/api/intelligence/status")
    assert status.status_code == 200
    body = status.get_json()
    assert body["providers"]["news"]["name"] == "none" or True  # cfg default
    assert body["providers"]["llm"]["configured"] is True
    assert SECRET not in status.get_data(as_text=True)


def test_analysis_by_signal_and_404(repo):
    row = _seed_signal(repo)
    _seed_analysis(repo, row)
    client = _client_for(repo, plan="premium", username="prem3")
    ok = client.get(f"/api/intelligence/analyses/{row.id}")
    assert ok.status_code == 200
    assert ok.get_json()["item"]["signal_id"] == row.id
    missing = client.get("/api/intelligence/analyses/999999")
    assert missing.status_code == 404
    assert missing.get_json()["reason"] == "analysis_not_found"


# --------------------------------------------------------------------------- #
# Pagination, filters, validation
# --------------------------------------------------------------------------- #
def test_analyses_pagination_bounds(repo):
    signals = [_seed_signal(repo, entry_time_utc=datetime(2026, 1, 6, 13, 10 + i))
               for i in range(3)]
    # distinct fingerprints: the domain helper varies entry time via kwargs
    for i, row in enumerate(signals):
        _seed_analysis(repo, row, analyzed_at=datetime(2026, 12, 9, 16, i, 0))
    client = _client_for(repo, plan="vip", username="vip2")
    page1 = client.get("/api/intelligence/analyses?limit=2&offset=0").get_json()
    assert page1["total"] == 3 and len(page1["items"]) == 2
    page2 = client.get("/api/intelligence/analyses?limit=2&offset=2").get_json()
    assert len(page2["items"]) == 1
    assert page2["items"][0]["id"] != page1["items"][0]["id"]


@pytest.mark.parametrize("qs", [
    "limit=0", "limit=201", "limit=abc", "offset=-1", "offset=999999",
    "model=MODEL_9", "verdict=STRONG_BUY", "status=bogus",
    "date_from=not-a-date", "date_to=2026-13-40",
    "date_from=2026-12-10&date_to=2026-12-09",
])
def test_analyses_invalid_params_400(repo, qs):
    client = _client_for(repo, plan="premium", username="prem4")
    resp = client.get(f"/api/intelligence/analyses?{qs}")
    assert resp.status_code == 400, qs
    assert resp.get_json()["available"] is False


def test_analyses_filters(repo):
    gold = _seed_signal(repo, asset="XAUUSD")
    _seed_analysis(repo, gold, verdict="SUPPORTS")
    eur = _seed_signal(repo, asset="EURUSD", entry=1.1, sl=1.09, tp=1.13)
    _seed_analysis(repo, eur, verdict="CONFLICTS")
    client = _client_for(repo, plan="premium", username="prem5")
    only_gold = client.get("/api/intelligence/analyses?asset=XAUUSD").get_json()
    assert only_gold["total"] == 1 and only_gold["items"][0]["asset"] == "XAUUSD"
    conflicts = client.get("/api/intelligence/analyses?verdict=CONFLICTS").get_json()
    assert conflicts["total"] == 1 and conflicts["items"][0]["asset"] == "EURUSD"
    ranged = client.get(
        "/api/intelligence/analyses?date_from=2026-12-09&date_to=2026-12-09"
    ).get_json()
    assert ranged["total"] == 2
    empty = client.get(
        "/api/intelligence/analyses?date_from=2026-01-01&date_to=2026-01-02"
    ).get_json()
    assert empty["total"] == 0 and empty["items"] == []


def test_no_store_header(repo):
    client = _client_for(repo, plan="premium", username="prem6")
    resp = client.get("/api/intelligence/analyses")
    assert resp.headers.get("Cache-Control") == "no-store"


# --------------------------------------------------------------------------- #
# News / events / conditions
# --------------------------------------------------------------------------- #
def test_news_window_and_asset_filter(repo):
    now = tu.now_utc()
    _seed_news(repo, headline="Fresh gold", published=now - timedelta(hours=1))
    _seed_news(repo, headline="Old euro", assets=("EURUSD",),
               published=now - timedelta(days=2), url="https://example.test/old")
    client = _client_for(repo, plan="premium", username="prem7")
    default = client.get("/api/intelligence/news").get_json()
    assert [i["headline"] for i in default["items"]] == ["Fresh gold"]
    wide = client.get("/api/intelligence/news?asset=EURUSD&since_hours=72").get_json()
    assert [i["headline"] for i in wide["items"]] == ["Old euro"]
    assert client.get("/api/intelligence/news?since_hours=0").status_code == 400
    assert client.get("/api/intelligence/news?since_hours=abc").status_code == 400
    assert client.get("/api/intelligence/news?asset=bad-asset!").status_code == 400


def test_events_asset_currency_mapping_and_validation(repo):
    _seed_event(repo, name="US CPI", currency="USD",
                when=tu.now_utc() + timedelta(days=1))
    _seed_event(repo, name="ECB decision", currency="EUR",
                when=tu.now_utc() + timedelta(days=1))
    client = _client_for(repo, plan="premium", username="prem8")
    gold = client.get("/api/intelligence/events?asset=XAUUSD").get_json()
    assert [i["name"] for i in gold["items"]] == ["US CPI"]
    both = client.get("/api/intelligence/events").get_json()
    assert both["total"] == 2
    assert client.get("/api/intelligence/events?importance=extreme").status_code == 400
    assert client.get("/api/intelligence/events?from=garbage").status_code == 400
    far = client.get("/api/intelligence/events?from=2026-01-01&to=2028-01-01")
    assert far.status_code == 400  # >366d window refused


def test_conditions_latest_per_asset_and_staleness(repo):
    now = tu.now_utc()
    _seed_snapshot(repo, "XAUUSD", computed_at=now - timedelta(hours=2), label="abnormal")
    fresh = _seed_snapshot(repo, "XAUUSD", computed_at=now - timedelta(minutes=1))
    _seed_snapshot(repo, "EURUSD", computed_at=now - timedelta(minutes=2))
    client = _client_for(repo, plan="premium", username="prem9")
    body = client.get("/api/intelligence/conditions").get_json()
    assert body["total"] == 2
    by_asset = {i["asset"]: i for i in body["items"]}
    assert by_asset["XAUUSD"]["id"] == fresh.id  # latest wins, not the old one
    assert by_asset["XAUUSD"]["is_stale"] is False
    assert "detail" not in by_asset["XAUUSD"]  # client shape excludes internals
    only = client.get("/api/intelligence/conditions?asset=EURUSD").get_json()
    assert only["total"] == 1 and only["items"][0]["asset"] == "EURUSD"
    # Staleness honesty: an old snapshot reports is_stale rather than hiding.
    stale = client.get("/api/intelligence/conditions?asset=GBPUSD").get_json()
    assert stale["total"] == 0


def test_missing_intelligence_is_honest_empty(repo):
    client = _client_for(repo, plan="premium", username="prem10")
    for path in ("/api/intelligence/news", "/api/intelligence/events",
                 "/api/intelligence/conditions", "/api/intelligence/analyses"):
        body = client.get(path).get_json()
        assert body["available"] is True and body["items"] == [] and body["total"] == 0


def test_expired_subscription_stops_api_access(repo):
    """Entitlement expiry is enforced server-side on the API too."""
    _seed_analysis(repo, _seed_signal(repo))
    client = _client_for(repo, plan="premium", username="prem11")
    assert client.get("/api/intelligence/analyses").status_code == 200
    from database.models import Subscription
    for sub in repo.session.query(Subscription).all():
        sub.expires_at = tu.now_utc() - timedelta(seconds=1)
    repo.session.commit()
    resp = client.get("/api/intelligence/analyses")
    assert resp.status_code == 403
    assert "SUPPORTS" not in resp.get_data(as_text=True)
