/* Phase 2 Task 7: Performance Intelligence page.
 *
 * Data comes exclusively from the Task 6 read-only API
 * (/api/performance, /api/performance/assets, /api/performance/sessions).
 * This script formats and presents those figures - it performs NO metric
 * calculations of its own. Nulls render as an em dash (unavailable is never
 * shown as zero), and source labels come from the API payload verbatim, so
 * paper/backtest simulations can never be mistaken for broker performance.
 */
(function () {
  "use strict";

  var controls = {
    dateFrom: document.getElementById("f-date-from"),
    dateTo: document.getElementById("f-date-to"),
    model: document.getElementById("f-model"),
    environment: document.getElementById("f-environment"),
    asset: document.getElementById("f-asset"),
    session: document.getElementById("f-session"),
  };
  var statusEl = document.getElementById("perf-status");
  var activeEl = document.getElementById("perf-active");
  var errorBox = document.getElementById("perf-error");
  var errorText = document.getElementById("perf-error-text");
  var updatedEl = document.getElementById("perf-updated");
  var applyBtn = document.getElementById("perf-apply");
  var sessionLabels = {};
  try {
    JSON.parse(document.getElementById("perf-sessions").textContent).forEach(function (s) {
      sessionLabels[s.key] = s.label;
    });
  } catch (e) { /* fall back to raw keys */ }

  var SAMPLE_TONES = {
    "Stronger historical evidence": "success",
    "Developing evidence": "info",
    "Limited sample": "warning",
    "Insufficient data": "warning",
    "No data": "secondary",
  };

  // Readable explanations for Task 2 exclusion codes. The raw codes stay
  // visible beside each line so the underlying API data is never hidden.
  var EXCLUSION_TEXT = {
    paper_not_settled: "Paper trades recorded without a settled outcome (no WIN/LOSS was ever written for them).",
    paper_still_open: "Paper trades still open - neither take-profit nor stop-loss has been reached yet.",
    paper_outcome_incomplete: "Paper outcomes missing their exit evidence.",
    paper_missing_signal: "Paper attempts whose originating signal could not be found.",
    duplicate_paper_record: "Duplicate paper records for one setup (the earliest was kept).",
    position_not_closed: "Broker positions not proven closed - still open, or closure could not be verified from broker history.",
    position_has_issues: "Broker positions with outstanding reconciliation issues (incomplete or ambiguous broker evidence).",
    position_not_linked: "Broker positions that could not be linked to any app trade.",
    position_multiple_links: "Broker positions linked to several trades (netting) - profit cannot be allocated to one trade, so they are excluded.",
    linked_trade_missing: "Broker positions whose linked app trade no longer exists.",
    linked_signal_missing: "Broker trades whose originating signal is missing, so model/session attribution is unavailable.",
    invalid_risk_geometry: "Broker trades with unusable entry/stop geometry for an R calculation.",
    opening_deals_missing: "Broker positions without opening deal evidence.",
    netting_deal_evidence: "Positions involving netting deals - not attributable to a single trade.",
    partial_close_evidence_incomplete: "Positions closed in part, where the full deal history was not persisted - excluded rather than guessed.",
    deal_evidence_inconsistent: "Positions whose broker deal evidence disagrees with the app trade record.",
    duplicate_broker_record: "Broker positions claimed by duplicate evidence for the same trade - all claimants excluded.",
    backtest_still_open: "Backtest trades still open at the end of their replay window.",
    backtest_outcome_incomplete: "Backtest outcomes missing exit evidence.",
    backtest_outcome_inconsistent: "Backtest outcomes whose result disagrees with their recorded R.",
    backtest_legacy_model_unattributed: "Legacy backtest runs with no recorded model - shown as unattributed and excluded from per-model figures.",
  };

  var charts = [];
  var controller = null;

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
  function fixed(value, digits) {
    return value === null || value === undefined ? "—" : Number(value).toFixed(digits);
  }
  function signed(value, digits) {
    if (value === null || value === undefined) return "—";
    var text = Number(value).toFixed(digits);
    return Number(value) > 0 ? "+" + text : text;
  }
  function signedClass(value) {
    if (value === null || value === undefined || Number(value) === 0) return "";
    return Number(value) > 0 ? "text-pos" : "text-neg";
  }
  function pct(rate) {
    return rate === null || rate === undefined ? "—" : (Number(rate) * 100).toFixed(1) + "%";
  }

  /* Format epoch ms as a New York wall-clock string "YYYY-MM-DD HH:MM", matching
   * the convention used elsewhere in the console (e.g. dashboard.js nyLabel).
   * Uses window.ictUtc if available (set up by dashboard.js), otherwise falls
   * back to UTC formatting. */
  function formatNY(ms) {
    var utc = window.ictUtc || {};
    if (utc.label) return utc.label(ms);
    return new Date(ms).toISOString().slice(0, 16).replace("T", " ");
  }

  function sampleCell(row, metrics) {
    var td = cell(row, null);
    var tone = SAMPLE_TONES[metrics.sample_label] || "secondary";
    td.appendChild(el("span", metrics.sample_label, "badge tone-" + tone));
    return td;
  }

  function emptyRow(tbody, colspan, message) {
    var tr = el("tr");
    cell(tr, message, "empty-state").colSpan = colspan;
    tbody.appendChild(tr);
  }

  function clearTable(id) {
    var tbody = document.querySelector("#" + id + " tbody");
    tbody.textContent = "";
    return tbody;
  }

  // -------------------------------------------------------------- filters --
  function readFilters() {
    return {
      date_from: controls.dateFrom.value || null,
      date_to: controls.dateTo.value || null,
      model: controls.model.value || null,
      environment: controls.environment.value || null,
      asset: controls.asset.value || null,
      session: controls.session.value || null,
    };
  }

  function queryString(filters, extraName, extraValue) {
    var params = new URLSearchParams();
    ["date_from", "date_to", "model", "environment"].forEach(function (k) {
      if (filters[k]) params.set(k, filters[k]);
    });
    if (extraValue) params.set(extraName, extraValue);
    var text = params.toString();
    return text ? "?" + text : "";
  }

  function describeActive(filters) {
    var parts = [];
    if (filters.date_from || filters.date_to) {
      parts.push("dates " + (filters.date_from || "…") + " → " + (filters.date_to || "…"));
    }
    if (filters.model) parts.push(filters.model.replace("_", " "));
    if (filters.environment) {
      parts.push({ paper: "Paper", broker: "Broker", backtest: "Backtest" }[filters.environment]);
    }
    if (filters.asset) parts.push(filters.asset);
    if (filters.session) parts.push(sessionLabels[filters.session] || filters.session);
    activeEl.textContent = parts.length
      ? "Active filters: " + parts.join(" · ") + "."
      : "Showing all records.";
  }

  // --------------------------------------------------------------- render --
  function metricCells(row, m, withDrawdown) {
    cell(row, m.n_trades + " (" + m.wins + "W / " + m.losses + "L / " + m.breakevens + "BE)");
    cell(row, pct(m.win_rate));
    cell(row, signed(m.total_r, 2), signedClass(m.total_r));
    cell(row, fixed(m.profit_factor, 2));
    cell(row, signed(m.expectancy_r, 2), signedClass(m.expectancy_r));
  }

  function addCurveChart(row, metrics) {
    var td = cell(row, null);
    var curve = metrics.equity_curve || [];
    if (!window.Chart || curve.length < 2) { td.textContent = "—"; return; }
    var wrap = el("div", null, "perf-chart");
    var canvas = el("canvas");
    wrap.appendChild(canvas);
    td.appendChild(wrap);
    var utc = window.ictUtc || {};
    var theme = window.ictChartTheme || {};
    var accent = theme.accent || "#818cf8";
    var marks = curve.map(function (p) {
      return { x: utc.parse ? utc.parse(p[0]) : Date.parse(p[0]), y: p[1] };
    });
    charts.push(new Chart(canvas, {
      type: "line",
      data: { datasets: [{
        label: "Cumulative R",
        data: marks,
        borderColor: accent,
        backgroundColor: theme.accentFill || "rgba(129, 140, 248, .12)",
        fill: true, tension: 0, pointRadius: 0, pointHoverRadius: 3, borderWidth: 2,
      }] },
      options: {
        responsive: true, maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: { callbacks: { title: function (items) {
            return utc.label ? utc.label(items[0].parsed.x) : String(items[0].parsed.x);
          } } },
        },
        scales: {
          x: { type: "linear", display: false },
          y: { display: false },
        },
        animation: false,
      },
    }));
  }

  function renderModel(payload) {
    var tbody = clearTable("perf-model-table");
    if (!payload.groups.length) {
      emptyRow(tbody, 11, "No performance groups match the current filters.");
      return;
    }
    payload.groups.forEach(function (g) {
      var row = el("tr");
      cell(row, g.model ? g.model.replace("_", " ") : "Unattributed (legacy)");
      cell(row, g.source_label || g.environment);
      metricCells(row, g.metrics, true);
      cell(row, signed(g.metrics.avg_achieved_r, 2), signedClass(g.metrics.avg_achieved_r));
      cell(row, fixed(g.metrics.max_drawdown_r, 2));
      addCurveChart(row, g.metrics);
      sampleCell(row, g.metrics);
      tbody.appendChild(row);
    });
  }

  function renderAssets(payload) {
    var tbody = clearTable("perf-asset-table");
    if (!payload.groups.length) {
      emptyRow(tbody, 9, "No asset groups match the current filters.");
      return;
    }
    payload.groups.forEach(function (g) {
      var row = el("tr");
      cell(row, g.model ? g.model.replace("_", " ") : "Unattributed (legacy)");
      cell(row, g.asset || "—");
      cell(row, g.source_label || g.environment);
      metricCells(row, g.metrics, false);
      sampleCell(row, g.metrics);
      tbody.appendChild(row);
    });
  }

  function renderSessions(payload) {
    var tbody = clearTable("perf-session-table");
    if (!payload.groups.length) {
      emptyRow(tbody, 9, "No session groups match the current filters.");
      return;
    }
    payload.groups.forEach(function (g) {
      var row = el("tr");
      cell(row, g.model ? g.model.replace("_", " ") : "Unattributed (legacy)");
      cell(row, sessionLabels[g.session_key] || g.session_key || "—");
      cell(row, g.source_label || g.environment);
      cell(row, g.metrics.n_trades);
      cell(row, pct(g.metrics.win_rate));
      cell(row, signed(g.metrics.total_r, 2), signedClass(g.metrics.total_r));
      cell(row, fixed(g.metrics.profit_factor, 2));
      cell(row, fixed(g.metrics.max_drawdown_r, 2));
      sampleCell(row, g.metrics);
      tbody.appendChild(row);
    });
  }

  function renderMoney(payload) {
    var tbody = clearTable("perf-money-table");
    var brokerGroups = payload.groups.filter(function (g) { return g.environment === "broker"; });
    if (!brokerGroups.length) {
      emptyRow(tbody, 8, "No broker-confirmed positions in the current filters.");
      return;
    }
    brokerGroups.forEach(function (g) {
      var money = g.money;
      var row = el("tr");
      cell(row, (g.model || "Unattributed") + " · " + (g.source_label || "Broker"));
      cell(row, money ? money.n_positions + " of " + money.n_positions_total : "—");
      cell(row, money ? signed(money.gross_profit, 2) : "—", money ? signedClass(money.gross_profit) : "");
      cell(row, money ? signed(money.commission, 2) : "—");
      cell(row, money ? signed(money.swap, 2) : "—");
      cell(row, money ? signed(money.fee, 2) : "—");
      cell(row, money ? signed(money.net, 2) : "—", money ? signedClass(money.net) : "");
      cell(row, money && money.unavailable_reason ? money.unavailable_reason : "Complete");
      tbody.appendChild(row);
    });
  }

  function exclusionLine(reason, count) {
    var li = el("li");
    var text = EXCLUSION_TEXT[reason] ||
      reason.replace(/_/g, " ").replace(/^\w/, function (c) { return c.toUpperCase(); }) + ".";
    li.textContent = text + " ";
    li.appendChild(el("span", "(" + count + " excluded)", "badge tone-secondary"));
    li.appendChild(document.createTextNode(" "));
    li.appendChild(el("span", "[" + reason + "]", "perf-code"));
    return li;
  }

  function renderDiagnostics(payload) {
    var list = document.getElementById("perf-diagnostics");
    list.textContent = "";
    var d = payload.diagnostics || {};
    var lines = 0;

    var insufficient = payload.groups.filter(function (g) {
      return g.metrics.sample_label === "Insufficient data" ||
             g.metrics.sample_label === "No data" ||
             g.metrics.sample_label === "Limited sample";
    }).length;
    if (insufficient) {
      var li = el("li");
      li.textContent = insufficient + " result(s) rest on limited evidence - " +
        "treat their figures as indicative, not conclusive (see the Sample column).";
      list.appendChild(li); lines++;
    }
    if (d.broker_money_incomplete) {
      var moneyLi = el("li");
      moneyLi.textContent = d.broker_money_incomplete +
        " broker position(s) have incomplete monetary evidence and contribute no money figures.";
      list.appendChild(moneyLi); lines++;
    }
    if (d.legacy_backtest_records) {
      var legacyLi = el("li");
      legacyLi.textContent = d.legacy_backtest_records +
        " legacy backtest record(s) have no recorded model - shown as unattributed above and excluded from per-model figures.";
      list.appendChild(legacyLi); lines++;
    }
    if (d.missing_asset_attribution || d.missing_session_attribution || d.missing_model_attribution) {
      var gapLi = el("li");
      var gaps = [];
      if (d.missing_asset_attribution) gaps.push(d.missing_asset_attribution + " missing asset");
      if (d.missing_session_attribution) gaps.push(d.missing_session_attribution + " missing session");
      if (d.missing_model_attribution) gaps.push(d.missing_model_attribution + " missing model");
      gapLi.textContent = "Records with incomplete attribution (" + gaps.join(", ") +
        ") still count in model totals but appear in no asset/session group.";
      list.appendChild(gapLi); lines++;
    }
    if (d.date_filtered_out) {
      var dateLi = el("li");
      dateLi.textContent = d.date_filtered_out +
        " normalized record(s) fall outside the selected date range.";
      list.appendChild(dateLi); lines++;
    }

    var byEnv = d.exclusions_by_environment || {};
    Object.keys(byEnv).forEach(function (env) {
      byEnv[env].forEach(function (item) {
        if (!item.count) return;
        list.appendChild(exclusionLine(item.reason, item.count));
        lines++;
      });
    });

    if (!lines) {
      list.appendChild(el("li", "No exclusions or data-quality warnings for the current filters."));
    }
  }

  // ----------------------------------------------------------------- load --
  function fetchJson(url, signal) {
    return fetch(url, { headers: { Accept: "application/json" },
                        cache: "no-store", signal: signal })
      .then(function (r) {
        return r.json().then(function (body) {
          if (!r.ok || !body || body.available === false) {
            throw new Error((body && (body.reason || body.error)) || ("HTTP " + r.status));
          }
          return body;
        });
      });
  }

  function destroyCharts() {
    charts.forEach(function (c) { c.destroy(); });
    charts = [];
  }

  function load() {
    if (controller) controller.abort();
    controller = new AbortController();
    var signal = controller.signal;
    var filters = readFilters();
    describeActive(filters);
    statusEl.textContent = "Loading performance…";
    errorBox.classList.add("d-none");
    if (applyBtn) { applyBtn.disabled = true; applyBtn.textContent = "Applying…"; }

    Promise.all([
      fetchJson("/api/performance" + queryString(filters, null, null), signal),
      fetchJson("/api/performance/assets" + queryString(filters, "asset", filters.asset), signal),
      fetchJson("/api/performance/sessions" + queryString(filters, "session", filters.session), signal),
    ]).then(function (payloads) {
      destroyCharts();
      renderModel(payloads[0]);
      renderAssets(payloads[1]);
      renderSessions(payloads[2]);
      renderMoney(payloads[0]);
      renderDiagnostics(payloads[0]);
      statusEl.textContent = "";
      if (updatedEl) {
        var now = new Date();
        updatedEl.textContent = "Last updated: " + formatNY(now.getTime());
      }
      if (applyBtn) { applyBtn.disabled = false; applyBtn.textContent = "Apply Filters"; }
    }).catch(function (err) {
      if (err && err.name === "AbortError") return;  // superseded by a newer load
      statusEl.textContent = "";
      errorText.textContent = "Performance data could not be loaded (" + err.message + ").";
      errorBox.classList.remove("d-none");
      if (applyBtn) { applyBtn.disabled = false; applyBtn.textContent = "Apply Filters"; }
    });
  }

  document.getElementById("perf-reset").addEventListener("click", function () {
    Object.keys(controls).forEach(function (k) { controls[k].value = ""; });
    load();
  });
  document.getElementById("perf-retry").addEventListener("click", load);
  document.getElementById("perf-apply").addEventListener("click", load);

  load();
})();
