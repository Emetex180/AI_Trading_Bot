"""Task 7 (Phase 2): Performance Intelligence page shell + API wiring.

The page renders no figures server-side; it loads them from the Task 6
endpoints. These tests pin the shell contract: admin-only access, the
filter controls and sections, and that the client script drives the three
API endpoints with cancellable requests driven explicitly by the Apply /
Reset filters controls (filters stay pending until Applied).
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
                     "perf-reset", "perf-error", "perf-apply", "perf-updated"):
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
    # A newer explicit load supersedes an in-flight one, never piles up.
    assert "AbortController" in source
    # Simulated sources are labelled from the payload, never presented as
    # broker performance; missing money is never rendered as zero.
    assert "source_label" in source
    assert '"—"' in source
    # Diagnostics stay readable but keep the raw API reason codes.
    assert "perf-code" in source


# --------------------------------------------------------------------------- #
# New behavior: explicit Apply / Reset filters controls (Phase 2 UI improvement)
# --------------------------------------------------------------------------- #

def test_apply_filters_button_wires_to_load():
    """The Apply Filters button must trigger a load with the current control values."""
    source = (STATIC / "js" / "performance.js").read_text(encoding="utf-8")
    # Click handler on the Apply button calls load()
    assert 'document.getElementById("perf-apply").addEventListener("click", load);' in source


def test_filters_remain_pending_until_applied():
    """Changing a filter control must NOT auto-fetch; filters stay pending until Apply is clicked."""
    source = (STATIC / "js" / "performance.js").read_text(encoding="utf-8")
    # No input/change listeners on the filter controls that would auto-refresh
    assert 'addEventListener("input"' not in source
    assert 'addEventListener("change"' not in source
    # And no debounce machinery remains behind them: loads are explicit only.
    assert "DEBOUNCE_MS" not in source
    assert "function schedule" not in source


def test_reset_filters_restores_defaults_and_reloads():
    """Reset Filters clears all controls to defaults and reloads data with those defaults."""
    source = (STATIC / "js" / "performance.js").read_text(encoding="utf-8")
    # Reset click handler clears all controls to "" (the default "All" options)
    assert 'controls[k].value = "";' in source
    # Then calls load()
    assert 'document.getElementById("perf-reset").addEventListener("click",' in source


def test_apply_button_shows_loading_state():
    """While a request is in progress, the Apply button shows a loading state (disabled + text)."""
    source = (STATIC / "js" / "performance.js").read_text(encoding="utf-8")
    # Button disabled and text changed at load start
    assert 'applyBtn.disabled = true' in source
    assert 'applyBtn.textContent = "Applying…"' in source
    # Button re-enabled and text restored on success
    assert 'applyBtn.disabled = false' in source
    assert 'applyBtn.textContent = "Apply Filters"' in source


def test_last_updated_updates_only_on_success():
    """The Last Updated timestamp is set only on successful loads, not on errors."""
    source = (STATIC / "js" / "performance.js").read_text(encoding="utf-8")
    # The assignment must live inside the success .then() handler
    then_start = source.index(".then(function (payloads) {")
    ts = source.index('updatedEl.textContent = "Last updated: "')
    assert ts > then_start
    # It must not appear in the catch handler
    catch_start = source.index(".catch(function (err) {")
    assert ts < catch_start  # .then comes before .catch in source order
    # Verify the error path does NOT update updatedEl
    catch_end = source.index("});", catch_start)
    error_block = source[catch_start:catch_end]
    assert "updatedEl" not in error_block


def test_all_sections_use_same_filter_parameters():
    """All three API endpoints are called with the same base filters (model, environment, dates)."""
    source = (STATIC / "js" / "performance.js").read_text(encoding="utf-8")
    # All three fetchJson calls use the same `filters` object built once per load
    # (the 4th match is the queryString function definition itself)
    assert source.count("queryString(filters") == 4
    # The per-endpoint extras (asset / session) are appended on top of the same base
    assert 'queryString(filters, "asset", filters.asset)' in source
    assert 'queryString(filters, "session", filters.session)' in source
    assert 'queryString(filters, null, null)' in source  # base endpoint has no extra
