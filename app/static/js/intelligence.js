/* Phase 3 Task 7: Market Intelligence pages (console + client portal).
 *
 * Data comes exclusively from the read-only Task 6 endpoints
 * (/api/intelligence/*). This script only formats and presents those
 * payloads - it performs no analysis of its own. Nulls render as an em
 * dash (unavailable is never shown as zero), every figure carries its
 * as-of timestamp, and filters stay pending until Apply is clicked,
 * matching the Phase 2 performance page. Sections that exist only on
 * the operator console (provider status, provider runs) are loaded
 * only when their elements are present, so this one script serves
 * both shells without ever requesting diagnostics for a client.
 */
(function () {
  "use strict";

  var errorBox = document.getElementById("intel-error");
  var errorText = document.getElementById("intel-error-text");
  var controllers = {};

  var VERDICT_TONES = {
    SUPPORTS: "success", CONFLICTS: "danger",
    INCONCLUSIVE: "warning", UNAVAILABLE: "secondary",
  };

  // ------------------------------------------------------------------ fmt --
  function el(tag, text, className) {
    var node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function cell(row, text, className) {
    var td = el("td", text, className);
    row.appendChild(td);
    return td;
  }

  function dash(value) { return value === null || value === undefined ? "—" : value; }

  function fmtTs(iso) {
    if (!iso) return "—";
    return String(iso).slice(0, 16).replace("T", " ") + " UTC";
  }

  /* Provider/evidence URLs are untrusted: only http(s) may become an
   * anchor href (a javascript: URL would execute on click). */
  function safeUrl(raw) {
    if (!raw) return null;
    var text = String(raw).trim();
    return /^https?:\/\//i.test(text) ? text : null;
  }

  function linkOrText(url, label) {
    var safe = safeUrl(url);
    if (!safe) return el("span", label);
    var a = el("a", label);
    a.href = safe;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return a;
  }

  function headCount(tableId) {
    var head = document.querySelector("#" + tableId + " thead");
    return head ? head.querySelectorAll("th").length : 1;
  }

  function clearTable(id) {
    var tbody = document.querySelector("#" + id + " tbody");
    if (tbody) tbody.textContent = "";
    return tbody;
  }

  function emptyRow(tbody, tableId, message) {
    if (!tbody) return;
    var tr = el("tr");
    cell(tr, message, "empty-state").colSpan = headCount(tableId);
    tbody.appendChild(tr);
  }

  function showError(message) {
    if (!errorBox) return;
    errorText.textContent = message || "Intelligence data could not be loaded.";
    errorBox.classList.remove("d-none");
  }

  function hideError() {
    if (errorBox) errorBox.classList.add("d-none");
  }

  /* One cancellable fetch per section key: a newer explicit load
   * supersedes an in-flight one, never piles up. */
  function loadJson(key, url) {
    if (controllers[key]) controllers[key].abort();
    var controller = new AbortController();
    controllers[key] = controller;
    return fetch(url, { signal: controller.signal })
      .then(function (resp) {
        return resp.json().then(function (body) {
          if (!resp.ok || body.available === false) {
            throw new Error(body.reason || ("HTTP " + resp.status));
          }
          hideError();
          return body;
        });
      });
  }

  function valueOf(id) {
    var node = document.getElementById(id);
    return node ? node.value.trim() : "";
  }

  function qs(params) {
    var parts = [];
    Object.keys(params).forEach(function (k) {
      if (params[k] !== "" && params[k] != null) {
        parts.push(encodeURIComponent(k) + "=" + encodeURIComponent(params[k]));
      }
    });
    return parts.length ? "?" + parts.join("&") : "";
  }

  // ---------------------------------------------------------- analyses --
  function verdictBadge(verdict) {
    var tone = VERDICT_TONES[verdict] || "secondary";
    return el("span", dash(verdict), "badge tone-" + tone);
  }

  function renderAnalysisDetail(item) {
    var host = document.getElementById("intel-detail");
    if (!host) return;
    host.textContent = "";

    var head = el("div", null, "d-flex flex-wrap align-items-center gap-2 mb-2");
    head.appendChild(el("strong", "Signal " + dash(item.signal_id)));
    head.appendChild(verdictBadge(item.verdict));
    head.appendChild(el("span",
      "Status: " + dash(item.status) + " · Analysed " + fmtTs(item.analyzed_at_utc),
      "setup-meta"));
    host.appendChild(head);

    if (item.summary) host.appendChild(el("p", item.summary));
    host.appendChild(el("p",
      "Context as of " + fmtTs(item.context_as_of_utc) +
      " · Market data as of " + fmtTs(item.market_data_as_of_utc),
      "setup-meta"));

    function itemList(title, items, render) {
      if (!items || !items.length) return;
      host.appendChild(el("div", title, "section-label mt-2"));
      var ul = el("ul", null, "conditions");
      items.forEach(function (entry) { ul.appendChild(render(entry)); });
      host.appendChild(ul);
    }

    function factLine(entry) {
      var li = el("li");
      li.appendChild(el("span", entry.text));
      li.appendChild(el("span",
        " [" + dash(entry.stance) + " · " + dash(entry.evidence) + "]",
        "setup-meta"));
      return li;
    }

    itemList("Facts", item.facts, factLine);
    itemList("Interpretation", item.interpretation, factLine);
    itemList("Supporting factors", item.bullish_factors,
      function (t) { return el("li", t); });
    itemList("Conflicting factors", item.bearish_factors,
      function (t) { return el("li", t); });
    itemList("Risks", item.risks, function (t) { return el("li", t); });
    itemList("Unknowns", item.unknowns, function (t) { return el("li", t); });

    if (item.evidence_refs && item.evidence_refs.length) {
      host.appendChild(el("div", "Evidence", "section-label mt-2"));
      var ul = el("ul", null, "conditions");
      item.evidence_refs.forEach(function (ref) {
        var li = el("li");
        li.appendChild(linkOrText(ref.url, ref.label || ref.id));
        li.appendChild(el("span",
          " (" + dash(ref.kind) + " · " + fmtTs(ref.at_utc) + ")", "setup-meta"));
        ul.appendChild(li);
      });
      host.appendChild(ul);
    }
  }

  function loadAnalysisDetail(signalId) {
    if (!signalId) return;
    loadJson("detail", "/api/intelligence/analyses/" + encodeURIComponent(signalId))
      .then(function (body) { renderAnalysisDetail(body.item); })
      .catch(function (err) {
        if (err.name === "AbortError") return;
        var host = document.getElementById("intel-detail");
        if (host) host.textContent = "";
        showError("No analysis could be loaded for signal " + signalId +
                  " (" + err.message + ").");
        if (host) host.appendChild(el("p",
          "No analysis is recorded for this signal yet, or it could not be loaded.",
          "empty-state"));
      });
  }

  function loadAnalyses() {
    var url = "/api/intelligence/analyses" + qs({
      asset: valueOf("ia-asset"), model: valueOf("ia-model"),
      verdict: valueOf("ia-verdict"), status: valueOf("ia-status"),
      date_from: valueOf("ia-date-from"), date_to: valueOf("ia-date-to"),
      limit: 50,
    });
    var tbody = clearTable("intel-analyses-table");
    loadJson("analyses", url).then(function (body) {
      if (!tbody) return;
      var note = document.getElementById("intel-analyses-note");
      if (note) note.textContent = body.total + " analyses";
      if (!body.items.length) {
        emptyRow(tbody, "intel-analyses-table", "No analyses match these filters.");
        return;
      }
      body.items.forEach(function (item) {
        var tr = el("tr");
        tr.style.cursor = "pointer";
        tr.addEventListener("click", function () { loadAnalysisDetail(item.signal_id); });
        var c0 = cell(tr, null);
        c0.appendChild(el("span", "#" + dash(item.signal_id), "mono"));
        cell(tr, dash(item.asset));
        cell(tr, dash(item.model));
        var vc = cell(tr, null);
        vc.appendChild(verdictBadge(item.verdict));
        if (document.getElementById("ia-status")) cell(tr, dash(item.status));
        cell(tr, fmtTs(item.analyzed_at_utc));
        tbody.appendChild(tr);
      });
    }).catch(function (err) {
      if (err.name === "AbortError") return;
      emptyRow(tbody, "intel-analyses-table", "Analyses could not be loaded.");
      showError("Signal analyses could not be loaded (" + err.message + ").");
    });
  }

  // --------------------------------------------------------------- news --
  function loadNews() {
    var host = document.getElementById("intel-news-list");
    if (!host) return;
    var url = "/api/intelligence/news" + qs({
      asset: valueOf("in-asset"), since_hours: valueOf("in-since") || 24,
      limit: 20,
    });
    loadJson("news", url).then(function (body) {
      host.textContent = "";
      if (!body.items.length) {
        host.appendChild(el("p", "No news in this window.", "empty-state"));
        return;
      }
      var ul = el("ul", null, "conditions");
      body.items.forEach(function (n) {
        var li = el("li");
        li.appendChild(linkOrText(n.url, n.headline));
        li.appendChild(el("span",
          " · " + dash(n.source) + " · " + fmtTs(n.published_at_utc) +
          (n.assets && n.assets.length ? " · " + n.assets.join(", ") : ""),
          "setup-meta"));
        if (n.summary) li.appendChild(el("div", n.summary, "setup-meta"));
        ul.appendChild(li);
      });
      host.appendChild(ul);
    }).catch(function (err) {
      if (err.name === "AbortError") return;
      host.textContent = "";
      host.appendChild(el("p", "News could not be loaded.", "empty-state"));
      showError("News intelligence could not be loaded (" + err.message + ").");
    });
  }

  // ------------------------------------------------------------- events --
  function loadEvents() {
    var host = document.getElementById("intel-events-list");
    if (!host) return;
    var url = "/api/intelligence/events" + qs({
      asset: valueOf("ie-asset"), limit: 25,
    });
    loadJson("events", url).then(function (body) {
      host.textContent = "";
      if (!body.items.length) {
        host.appendChild(el("p", "No events in this window.", "empty-state"));
        return;
      }
      var ul = el("ul", null, "conditions");
      body.items.forEach(function (e) {
        var li = el("li");
        li.appendChild(el("strong", e.name));
        li.appendChild(el("span",
          " · " + dash(e.currency) + " · " + fmtTs(e.scheduled_at_utc) +
          " · " + dash(e.importance), "setup-meta"));
        var vals = "Previous " + dash(e.previous_value) +
          " · Forecast " + dash(e.forecast_value) +
          " · Actual " + dash(e.actual_value);
        li.appendChild(el("div", vals, "setup-meta"));
        ul.appendChild(li);
      });
      host.appendChild(ul);
    }).catch(function (err) {
      if (err.name === "AbortError") return;
      host.textContent = "";
      host.appendChild(el("p", "Calendar could not be loaded.", "empty-state"));
      showError("Economic calendar could not be loaded (" + err.message + ").");
    });
  }

  // ---------------------------------------------------------- conditions --
  function loadConditions() {
    var tbody = document.querySelector("#intel-conditions-table tbody");
    if (!tbody) return;
    var url = "/api/intelligence/conditions" + qs({ asset: valueOf("ic-asset") });
    loadJson("conditions", url).then(function (body) {
      tbody.textContent = "";
      if (!body.items.length) {
        emptyRow(tbody, "intel-conditions-table", "No volatility snapshots recorded yet.");
        return;
      }
      body.items.forEach(function (c) {
        var tr = el("tr");
        cell(tr, dash(c.asset));
        var lc = cell(tr, null);
        lc.appendChild(el("span", dash(c.volatility_label), "badge tone-secondary"));
        cell(tr, c.relative_atr_m5 == null ? "—" : Number(c.relative_atr_m5).toFixed(2), "mono");
        cell(tr, fmtTs(c.as_of_candle_utc));
        if (document.getElementById("intel-runs-table") === null) {
          // client table has no Computed column; freshness is next instead
        } else {
          cell(tr, fmtTs(c.computed_at_utc));
        }
        var fc = cell(tr, null);
        fc.appendChild(el("span", c.is_stale ? "Stale" : "Fresh",
          "badge tone-" + (c.is_stale ? "warning" : "success")));
        tbody.appendChild(tr);
      });
    }).catch(function (err) {
      if (err.name === "AbortError") return;
      tbody.textContent = "";
      emptyRow(tbody, "intel-conditions-table", "Conditions could not be loaded.");
      showError("Volatility conditions could not be loaded (" + err.message + ").");
    });
  }

  // ------------------------------------------------- status + runs (console) --
  function loadStatus() {
    var host = document.getElementById("intel-status-body");
    if (!host) return;
    loadJson("status", "/api/intelligence/status").then(function (body) {
      host.textContent = "";
      function line(label, value) {
        var p = el("p", null, "mb-1");
        p.appendChild(el("strong", label + ": "));
        p.appendChild(el("span", value));
        host.appendChild(p);
      }
      function runText(run) {
        if (!run) return "no run recorded yet";
        return (run.ok ? "ok" : "failed") + " · started " + fmtTs(run.started_at_utc) +
          " · items " + dash(run.items_count) +
          (run.error_reason ? " · error " + run.error_reason : "");
      }
      line("Intelligence enabled", body.intelligence_enabled ? "yes" : "no");
      line("News provider (" + dash(body.providers.news.name) + ")",
        runText(body.providers.news.last_run));
      line("Calendar provider (" + dash(body.providers.calendar.name) + ")",
        runText(body.providers.calendar.last_run));
      var llm = body.providers.llm;
      line("LLM analysis",
        (llm.enabled ? "enabled" : "disabled") + " · model " + dash(llm.model) +
        " · host " + dash(llm.provider_host) +
        " · key configured: " + (llm.configured ? "yes" : "no"));
      line("Analysis queue",
        dash(body.queue.depth) + " queued / " + dash(body.queue.capacity) +
        " capacity · dropped total " + dash(body.queue.dropped_total));
      var ret = body.retention;
      line("Retention worker", ret.worker_alive ? "running" : "not running");
      line("Last retention pass", runText(ret.last_run));
    }).catch(function (err) {
      if (err.name === "AbortError") return;
      host.textContent = "";
      host.appendChild(el("p", "Provider status could not be loaded.", "empty-state"));
      showError("Provider status could not be loaded (" + err.message + ").");
    });
  }

  function loadRuns() {
    var tbody = document.querySelector("#intel-runs-table tbody");
    if (!tbody) return;
    loadJson("runs", "/api/intelligence/provider-runs?limit=20").then(function (body) {
      tbody.textContent = "";
      if (!body.items.length) {
        emptyRow(tbody, "intel-runs-table", "No provider runs recorded yet.");
        return;
      }
      body.items.forEach(function (r) {
        var tr = el("tr");
        cell(tr, dash(r.provider));
        cell(tr, dash(r.kind));
        cell(tr, fmtTs(r.started_at_utc));
        cell(tr, r.ok ? "ok" : "failed");
        cell(tr, dash(r.latency_ms), "mono");
        cell(tr, dash(r.items_count), "mono");
        cell(tr, dash(r.error_reason));
        tbody.appendChild(tr);
      });
    }).catch(function (err) {
      if (err.name === "AbortError") return;
      tbody.textContent = "";
      emptyRow(tbody, "intel-runs-table", "Provider runs could not be loaded.");
      showError("Provider runs could not be loaded (" + err.message + ").");
    });
  }

  // ------------------------------------------------------------------ wire --
  function loadAll() {
    loadAnalyses();
    loadNews();
    loadEvents();
    loadConditions();
    loadStatus();
    loadRuns();
  }

  var applyBtn = document.getElementById("ia-apply");
  if (applyBtn) applyBtn.addEventListener("click", loadAnalyses);
  var resetBtn = document.getElementById("ia-reset");
  if (resetBtn) {
    resetBtn.addEventListener("click", function () {
      ["ia-asset", "ia-model", "ia-verdict", "ia-status",
       "ia-date-from", "ia-date-to"].forEach(function (id) {
        var n = document.getElementById(id);
        if (n) n.value = "";
      });
      loadAnalyses();
    });
  }
  var newsApply = document.getElementById("in-apply");
  if (newsApply) newsApply.addEventListener("click", loadNews);
  var eventsApply = document.getElementById("ie-apply");
  if (eventsApply) eventsApply.addEventListener("click", loadEvents);
  var condApply = document.getElementById("ic-apply");
  if (condApply) condApply.addEventListener("click", loadConditions);
  var signalBtn = document.getElementById("intel-signal-load");
  if (signalBtn) {
    signalBtn.addEventListener("click", function () {
      loadAnalysisDetail(valueOf("intel-signal-id"));
    });
  }
  var retryBtn = document.getElementById("intel-retry");
  if (retryBtn) retryBtn.addEventListener("click", loadAll);

  loadAll();
})();
