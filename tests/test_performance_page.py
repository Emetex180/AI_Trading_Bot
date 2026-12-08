"""Task 7 (Phase 2): Performance Intelligence page shell + API wiring.

The page renders no figures server-side; it loads them from the Task 6
endpoints. These tests pin the shell contract: admin-only access, the
filter controls and sections, and that the client script actually drives
the three API endpoints with debounced, cancellable requests.
"""
from pathlib import Path

from database.models import ROLE_CLIENT
from test_performance_api import anon_client
from test_web import _api_client, _sign_in

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def test_page_requires_admin(risk_store):
    anon = anon_client(risk_store)
    assert anon.get("/console/performance").status_code in {302, 401}

    client = _api_client(risk_store)
    _sign_in(client, risk_store, role=ROLE_CLIENT, username="page-client")
    assert client.get("/console/performance").status_code == 403


def test_page_shell_sections_filters_and_script(risk_store):
    client = _api_client(risk_store)
    response = client.get("/console/performance")
    assert response.status_code == 200
    html = response.get_data(as_text=True)

    assert "Performance Intelligence" in html
    for section in ("Overall performance by model and source",
                    "Asset intelligence",
                    "Session intelligence",
                    "Broker monetary results",
                    "Data quality"):
        assert section in html
    for table_id in ("perf-model-table", "perf-asset-table", "perf-session-table",
                     "perf-money-table", "perf-diagnostics", "perf-filters",
                     "perf-reset", "perf-error"):
        assert f'id="{table_id}"' in html
    assert "js/performance.js" in html
    # Nav entry point from the console home.
    home = client.get("/console").get_data(as_text=True)
    assert "/console/performance" in home


def test_performance_js_drives_api_without_recalculation():
    source = (STATIC / "js" / "performance.js").read_text(encoding="utf-8")
    for endpoint in ('"/api/performance"', '"/api/performance/assets"',
                     '"/api/performance/sessions"'):
        assert endpoint in source
    # Rapid filter changes coalesce and supersede, never pile up.
    assert "AbortController" in source
    assert "DEBOUNCE_MS = 250" in source
    # Simulated sources are labelled from the payload, never presented as
    # broker performance; missing money is never rendered as zero.
    assert "source_label" in source
    assert '"—"' in source
    # Diagnostics stay readable but keep the raw API reason codes.
    assert "perf-code" in source
