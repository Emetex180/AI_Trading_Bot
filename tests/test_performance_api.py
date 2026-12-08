"""Task 6 (Phase 2): read-only performance API endpoints.

Admin-gated like the other operator endpoints; payloads are Task 5 groups
serialized verbatim (no recomputation). Temp SQLite only, no MT5.
"""
from dataclasses import replace
from datetime import datetime

from app.web import create_app
from config import get_settings
from database.models import ROLE_CLIENT
from trading import intelligence as intel  # noqa: F401  (seeders import below)
from test_intelligence import deal, make_backtest, make_paper_trade, make_signal, seed_broker
from test_aggregation import _seed_money_position
from test_web import _FakeJobs, _api_client, _sign_in

JAN5 = datetime(2026, 1, 5, 14, 0)


def settled_paper(repo, *, model="MODEL_3", session="ny_am", asset="EURUSD",
                  outcome="WIN", pnl_r=2.0, fingerprint, entry_time=JAN5):
    sig = make_signal(repo, model=model, asset=asset, session=session,
                      fingerprint=fingerprint, entry_time=entry_time)
    make_paper_trade(repo, sig, outcome=outcome, pnl_r=pnl_r, asset=asset)
    repo.session.commit()


def anon_client(repo):
    settings = replace(get_settings(), telegram_enabled=False,
                       telegram_bot_token="", telegram_chat_id="",
                       flask_secret_key="test-secret")
    app = create_app(settings=settings, repository=repo, setup_db=False,
                     jobs=_FakeJobs())
    return app.test_client()


def groups_by_env(payload):
    return {g["environment"]: g for g in payload["groups"]}


# --------------------------------------------------------------------------- #
# Overall performance endpoint
# --------------------------------------------------------------------------- #

def test_overall_endpoint_shape_and_environment_separation(risk_store):
    settled_paper(risk_store, outcome="WIN", pnl_r=2.0, fingerprint="p1")
    settled_paper(risk_store, outcome="LOSS", pnl_r=-1.0, fingerprint="p2")
    seed_broker(risk_store, model="MODEL_3",
                in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "sell", 1, 0.10, 1.1210))
    make_backtest(risk_store, model="MODEL_3", trades=[
        {"outcome": "WIN", "pnl": 2.5}, {"outcome": "LOSS", "pnl": -1.0}])

    client = _api_client(risk_store)
    response = client.get("/api/performance")
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    payload = response.get_json()
    assert payload["available"] is True

    groups = {(g["environment"], g["model"]): g for g in payload["groups"]}
    assert set(groups) == {("paper", "MODEL_3"), ("broker", "MODEL_3"),
                           ("backtest", "MODEL_3")}
    paper = groups[("paper", "MODEL_3")]["metrics"]
    assert paper["n_trades"] == 2 and paper["wins"] == 1 and paper["losses"] == 1
    assert paper["win_rate"] == 0.5 and paper["total_r"] == 1.0
    assert paper["profit_factor"] == 2.0
    assert paper["sample_label"] == "Insufficient data"
    assert paper["equity_curve"]  # serialized [ts, value] pairs
    assert groups[("paper", "MODEL_3")]["money"] is None
    assert groups[("backtest", "MODEL_3")]["money"] is None
    # Broker group exists with money evidence honestly unavailable (legacy path).
    broker_money = groups[("broker", "MODEL_3")]["money"]
    assert broker_money["n_positions"] == 0
    assert broker_money["gross_profit"] is None
    assert broker_money["unavailable_reason"]

    diagnostics = payload["diagnostics"]
    assert diagnostics["considered_by_environment"]["paper"] == 2
    assert diagnostics["records_by_environment"]["backtest"] == 2
    assert payload["filters"]["date_from"] is None


def test_broker_money_serialized(risk_store):
    _seed_money_position(risk_store)
    payload = _api_client(risk_store).get("/api/performance").get_json()
    broker = groups_by_env(payload)["broker"]
    assert broker["money"]["gross_profit"] == 50.25
    assert broker["money"]["net"] == 47.55
    assert broker["money"]["unavailable_reason"] is None
    assert payload["diagnostics"]["broker_money_complete"] == 1


# --------------------------------------------------------------------------- #
# Asset / session endpoints + filters
# --------------------------------------------------------------------------- #

def test_asset_endpoint_and_filters(risk_store):
    settled_paper(risk_store, model="MODEL_2", asset="EURUSD", fingerprint="a1")
    settled_paper(risk_store, model="MODEL_2", asset="GBPUSD", outcome="LOSS",
                  pnl_r=-1.0, fingerprint="a2")
    client = _api_client(risk_store)

    payload = client.get("/api/performance/assets").get_json()
    assert {(g["model"], g["asset"]) for g in payload["groups"]} == {
        ("MODEL_2", "EURUSD"), ("MODEL_2", "GBPUSD")}

    only_eur = client.get("/api/performance/assets?asset=EURUSD").get_json()
    assert [g["asset"] for g in only_eur["groups"]] == ["EURUSD"]
    assert only_eur["filters"]["asset"] == "EURUSD"

    wrong_model = client.get("/api/performance/assets?model=MODEL_1").get_json()
    assert wrong_model["groups"] == []
    wrong_env = client.get("/api/performance/assets?environment=broker").get_json()
    assert wrong_env["groups"] == []


def test_session_endpoint_uses_stored_attribution(risk_store):
    settled_paper(risk_store, session="ny_pm", fingerprint="s1")
    client = _api_client(risk_store)
    payload = client.get("/api/performance/sessions?session=ny_pm").get_json()
    # Entry 14:00Z in January derives ny_am; the stored ny_pm must win.
    assert [g["session_key"] for g in payload["groups"]] == ["ny_pm"]
    assert payload["filters"]["session"] == "ny_pm"


def test_date_params_filter_and_validate(risk_store):
    settled_paper(risk_store, fingerprint="d1", entry_time=datetime(2026, 1, 1, 14, 0))
    settled_paper(risk_store, fingerprint="d2", entry_time=datetime(2026, 1, 5, 14, 0))
    settled_paper(risk_store, fingerprint="d3", entry_time=datetime(2026, 1, 10, 14, 0))
    client = _api_client(risk_store)

    payload = client.get(
        "/api/performance?date_from=2026-01-05&date_to=2026-01-10").get_json()
    assert payload["groups"][0]["metrics"]["n_trades"] == 2
    assert payload["diagnostics"]["date_filtered_out"] == 1
    assert payload["filters"]["date_from"].endswith("Z")

    bad_from = client.get("/api/performance?date_from=garbage")
    assert bad_from.status_code == 400
    assert bad_from.get_json()["reason"] == "invalid_date_from"
    bad_to = client.get("/api/performance?date_to=2026-13-40")
    assert bad_to.status_code == 400
    assert bad_to.get_json()["reason"] == "invalid_date_to"
    inverted = client.get("/api/performance?date_from=2026-01-10&date_to=2026-01-05")
    assert inverted.status_code == 400
    assert inverted.get_json()["reason"] == "invalid_range"


# --------------------------------------------------------------------------- #
# Access control + empty database
# --------------------------------------------------------------------------- #

def test_requires_admin(risk_store):
    anon = anon_client(risk_store)
    assert anon.get("/api/performance").status_code in {302, 401}
    assert anon.get("/api/performance/assets").status_code in {302, 401}

    client = _api_client(risk_store)
    _sign_in(client, risk_store, role=ROLE_CLIENT, username="client-user")
    assert client.get("/api/performance").status_code == 403


def test_empty_database(risk_store):
    payload = _api_client(risk_store).get("/api/performance").get_json()
    assert payload["available"] is True
    assert payload["groups"] == []
    assert payload["diagnostics"]["considered_by_environment"] == {
        "paper": 0, "broker": 0, "backtest": 0}


# --------------------------------------------------------------------------- #
# Task 7 §3A/§3B: filter validation + response integrity regression tests
# --------------------------------------------------------------------------- #

def test_unsupported_model_and_environment_are_400(risk_store):
    settled_paper(risk_store, fingerprint="v1")
    client = _api_client(risk_store)

    bad_model = client.get("/api/performance?model=MODEL_9")
    assert bad_model.status_code == 400
    assert bad_model.get_json()["reason"] == "invalid_model"
    bad_model_assets = client.get("/api/performance/assets?model=model_1")
    assert bad_model_assets.status_code == 400

    # "live"/"demo" are deliberately NOT environments: broker account type is
    # unrecorded, so those words must never silently match broker groups.
    for bogus in ("live", "demo", "real"):
        resp = client.get(f"/api/performance/sessions?environment={bogus}")
        assert resp.status_code == 400, bogus
        assert resp.get_json()["reason"] == "invalid_environment"


def test_valid_filters_without_matches_return_empty_groups(risk_store):
    settled_paper(risk_store, fingerprint="v2")
    client = _api_client(risk_store)

    assert client.get("/api/performance?model=MODEL_1").get_json()["groups"] == []
    assert client.get("/api/performance?environment=broker").get_json()["groups"] == []
    assert client.get("/api/performance/assets?asset=NOPE").get_json()["groups"] == []
    assert client.get("/api/performance/sessions?session=nope").get_json()["groups"] == []


def test_source_labels_identify_simulations(risk_store):
    settled_paper(risk_store, fingerprint="v3")
    seed_broker(risk_store, model="MODEL_3",
                in_deals=[deal(201, 101, 9001, "buy", 0, 0.10, 1.1010)],
                closing=deal(301, 401, 9001, "sell", 1, 0.10, 1.1210))
    make_backtest(risk_store, model="MODEL_3",
                  trades=[{"outcome": "WIN", "pnl": 1.0}])
    payload = _api_client(risk_store).get("/api/performance").get_json()
    labels = {g["environment"]: g["source_label"] for g in payload["groups"]}
    assert labels["paper"] == "Paper trading — simulated fills"
    assert labels["broker"] == "Broker — broker-observed closed positions"
    assert labels["backtest"] == "Backtest — historical strategy simulation"
    # No payload text may claim a demo/live classification for broker data.
    assert "demo" not in str(payload).lower()


def test_diagnostics_survive_presentation_filters(risk_store):
    settled_paper(risk_store, fingerprint="v4")
    payload = _api_client(risk_store).get("/api/performance?model=MODEL_1").get_json()
    assert payload["groups"] == []
    assert payload["diagnostics"]["considered_by_environment"]["paper"] == 1
    assert payload["diagnostics"]["records_by_environment"]["paper"] == 1
