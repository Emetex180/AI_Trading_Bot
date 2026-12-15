"""Phase 3 Task 7: intelligence console + client portal page shells.

Mirrors the Phase 2 performance-page contract: shells render no figures
server-side, load them from the Task 6 APIs via intelligence.js with
explicit Apply/Reset filter controls, and enforce the §9 guards
(admin console; Premium/VIP client portal) server-side.
"""
from pathlib import Path

import pytest

from database.models import ROLE_ADMIN

from test_intelligence_api import _client_for, _seed_analysis, _seed_signal
from test_web import _repo

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


@pytest.fixture()
def repo():
    return _repo()


# --------------------------------------------------------------------------- #
# Operator console shell
# --------------------------------------------------------------------------- #
def test_console_intelligence_requires_admin(repo):
    from test_intelligence_api import _anon_client
    assert _anon_client(repo).get("/console/intelligence").status_code in {302, 401}

    client = _client_for(repo, plan="vip", username="vip-page")
    assert client.get("/console/intelligence").status_code == 403


def test_console_intelligence_shell_sections_and_script(repo):
    client = _client_for(repo, role=ROLE_ADMIN, plan=None, username="boss-page")
    resp = client.get("/console/intelligence")
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"
    html = resp.get_data(as_text=True)
    assert "Market Intelligence" in html
    for element_id in ("intel-status-body", "intel-analyses-table",
                       "intel-detail", "intel-news-list", "intel-events-list",
                       "intel-conditions-table", "intel-runs-table",
                       "intel-error", "ia-apply", "ia-reset",
                       "intel-signal-load"):
        assert f'id="{element_id}"' in html, element_id
    assert "js/intelligence.js" in html
    home = client.get("/console").get_data(as_text=True)
    assert "/console/intelligence" in home


# --------------------------------------------------------------------------- #
# Client portal shell + entitlement
# --------------------------------------------------------------------------- #
def test_client_intelligence_page_entitlement(repo):
    from test_intelligence_api import _anon_client
    assert _anon_client(repo).get("/dashboard/intelligence").status_code in {302, 401}

    basic = _client_for(repo, plan="basic", username="basic-page")
    resp = basic.get("/dashboard/intelligence")
    assert resp.status_code == 403
    assert 'id="intel-analyses-table"' not in resp.get_data(as_text=True)

    for plan, username in (("premium", "prem-page"), ("vip", "vip-page2")):
        client = _client_for(repo, plan=plan, username=username)
        resp = client.get("/dashboard/intelligence")
        assert resp.status_code == 200, plan
        html = resp.get_data(as_text=True)
        assert "Market intelligence" in html
        for element_id in ("intel-analyses-table", "intel-detail",
                           "intel-news-list", "intel-events-list",
                           "intel-conditions-table", "ia-apply"):
            assert f'id="{element_id}"' in html, (plan, element_id)
        # Diagnostics are never part of the client shell.
        assert 'id="intel-status-body"' not in html
        assert 'id="intel-runs-table"' not in html
        assert "/dashboard/intelligence" in html  # sidebar link


def test_client_intelligence_admin_also_allowed(repo):
    admin = _client_for(repo, role=ROLE_ADMIN, plan=None, username="boss-portal")
    assert admin.get("/dashboard/intelligence").status_code == 200


# --------------------------------------------------------------------------- #
# Setup-detail intelligence block
# --------------------------------------------------------------------------- #
def test_setup_detail_shows_intelligence_block_sanitized(repo):
    row = _seed_signal(repo)
    _seed_analysis(repo, row)
    client = _client_for(repo, plan="premium", username="prem-detail")
    resp = client.get(f"/setups/{row.id}")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Market intelligence" in html
    assert "SUPPORTS" in html
    assert "Gold advanced." in html            # cited fact text
    assert "news:1" in html                    # evidence provenance
    assert "Consistent context." in html       # summary
    # Client serializer: no provider diagnostics leak onto the page.
    assert "secret-model-9" not in html
    assert "internal-secret-error" not in html


def test_setup_detail_without_analysis_says_so(repo):
    row = _seed_signal(repo)
    client = _client_for(repo, plan="premium", username="prem-detail2")
    html = client.get(f"/setups/{row.id}").get_data(as_text=True)
    assert "No market-intelligence analysis is recorded" in html


# --------------------------------------------------------------------------- #
# Shared JS contract
# --------------------------------------------------------------------------- #
def test_intelligence_js_drives_task6_endpoints():
    source = (STATIC / "js" / "intelligence.js").read_text(encoding="utf-8")
    for endpoint in ("/api/intelligence/analyses", "/api/intelligence/news",
                     "/api/intelligence/events", "/api/intelligence/conditions",
                     "/api/intelligence/status", "/api/intelligence/provider-runs"):
        assert endpoint in source, endpoint
    assert "AbortController" in source
    assert '"—"' in source  # nulls are unavailable, never zero


def test_intelligence_js_filters_pending_until_applied():
    source = (STATIC / "js" / "intelligence.js").read_text(encoding="utf-8")
    assert 'getElementById("ia-apply")' in source
    assert 'addEventListener("click", loadAnalyses)' in source
    assert 'addEventListener("input"' not in source
    # Console-only loaders stay inert when their sections are absent.
    assert 'if (!host) return;' in source
