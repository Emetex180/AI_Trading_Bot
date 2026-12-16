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

  // ------------------------------------------------------- Task 2 monitor --
  // Read-only Model Performance & Health Monitor (/api/performance/monitor).
  // All figures arrive pre-computed; this section only formats them.
  var HEALTH_TONES = {
    healthy: "success",
    caution: "warning",
    unhealthy: "danger",
    insufficient_evidence: "secondary",
    simulation_not_assessed: "info",
  };
  var HEALTH_TEXT = {
    healthy: "Healthy",
    caution: "Caution",
    unhealthy: "Unhealthy",
    insufficient_evidence: "Insufficient evidence",
    simulation_not_assessed: "Simulation — not assessed",
  };
  var STRENGTH_TONES = {
    stronger: "success",
    weaker: "danger",
    neutral: "secondary",
    insufficient_evidence: "warning",
    no_data: "secondary",
  };
  var STRENGTH_TEXT = {
    stronger: "Stronger",
    weaker: "Weaker",
    neutral: "Neutral",
    insufficient_evidence: "Insufficient evidence",
    no_data: "No data",
  };

  function modelName(model) {
    return model ? model.replace("_", " ") : "Unattributed";
  }

  function monitorParams(filters) {
    var params = new URLSearchParams();
    ["date_from", "date_to", "model", "environment"].forEach(function (k) {
      if (filters[k]) params.set(k, filters[k]);
    });
    var text = params.toString();
    return text ? "?" + text : "";
  }

  function badge(text, tone) {
    return el("span", text, "badge tone-" + (tone || "secondary"));
  }

  function coverageText(coverage) {
    if (!coverage) return "—";
    var first = coverage.first_entry_utc;
    var last = coverage.last_entry_utc;
    if (!first && !last) return "No dated records";
    return (first ? formatNY(Date.parse(first)) : "…") + " → " +
           (last ? formatNY(Date.parse(last)) : "…");
  }

  function renderHealth(report) {
    var tbody = clearTable("perf-health-table");
    var rows = report.model_performance || [];
    if (!rows.length) {
      emptyRow(tbody, 7, "No models in the current filters.");
      return;
    }
    rows.forEach(function (p) {
      var h = p.health || {};
      var tr = el("tr");
      cell(tr, modelName(p.model));
      cell(tr, p.source_label || p.environment);
      var statusTd = cell(tr, null);
      statusTd.appendChild(badge(
        HEALTH_TEXT[h.status] || h.status || "—",
        HEALTH_TONES[h.status]));
      var sampleTd = cell(tr, null);
      sampleTd.appendChild(document.createTextNode(
        p.metrics.n_trades + " trades "));
      sampleTd.appendChild(badge(p.metrics.sample_label, "secondary"));
      cell(tr, signed(p.metrics.expectancy_r, 2), signedClass(p.metrics.expectancy_r));
      cell(tr, pct(h.evidence ? h.evidence.environment_completeness_ratio : null));
      var evidenceTd = cell(tr, null);
      var ul = el("ul", null, "mb-0 perf-note");
      (h.explanation || []).forEach(function (line) {
        ul.appendChild(el("li", line));
      });
      evidenceTd.appendChild(ul);
      tbody.appendChild(tr);
    });
  }

  function renderComparison(report) {
    var tbody = clearTable("perf-comparison-table");
    var notesList = document.getElementById("perf-comparison-notes");
    notesList.textContent = "";
    var comparisons = report.comparisons || [];
    if (!comparisons.length) {
      emptyRow(tbody, 11, "No comparison rows in the current filters.");
      return;
    }
    comparisons.forEach(function (cmp) {
      (cmp.notes || []).forEach(function (note) {
        notesList.appendChild(el("li", "[" + (cmp.source_label || cmp.environment) + "] " + note));
      });
    });
    var count = 0;
    comparisons.forEach(function (cmp) {
      var ranked = cmp.ranked_models || [];
      (cmp.rows || []).forEach(function (row) {
        count++;
        var tr = el("tr");
        cell(tr, modelName(row.model));
        cell(tr, cmp.source_label || cmp.environment);
        cell(tr, row.metrics.n_trades + " (" + row.metrics.wins + "W / " +
                  row.metrics.losses + "L / " + row.metrics.breakevens + "BE)");
        cell(tr, pct(row.metrics.win_rate));
        cell(tr, pct(row.loss_rate));
        cell(tr, signed(row.metrics.expectancy_r, 2), signedClass(row.metrics.expectancy_r));
        cell(tr, fixed(row.metrics.profit_factor, 2));
        cell(tr, fixed(row.metrics.max_drawdown_r, 2));
        cell(tr, pct(row.outcome_source_ratio));
        var compTd = cell(tr, null);
        compTd.appendChild(badge(row.evidence_sufficient ? "Yes" : "No",
                                 row.evidence_sufficient ? "success" : "warning"));
        var rankIndex = ranked.indexOf(row.model);
        var statusText = row.evidence_sufficient
          ? (rankIndex >= 0 ? "Rank " + (rankIndex + 1) + " (by expectancy R)" : "Meets evidence gate; no rank")
          : row.evidence_note;
        cell(tr, statusText);
        tbody.appendChild(tr);
      });
    });
    if (!count) {
      emptyRow(tbody, 11, "No comparison rows in the current filters.");
    }
  }

  function historyRows(periodLabel, buckets, p) {
    return (buckets || []).map(function (b) {
      return { period: periodLabel + " " + b.period, model: p.model,
               source: p.source_label || p.environment, bucket: b };
    });
  }

  function renderHistory(report, charts) {
    var tbody = clearTable("perf-history-table");
    var rows = [];
    (report.model_performance || []).forEach(function (p) {
      var h = p.history || {};
      rows = rows.concat(historyRows("Monthly", h.monthly, p));
      rows = rows.concat(historyRows("Weekly", h.weekly, p));
      var daily = h.daily || [];
      rows = rows.concat(historyRows("Daily", daily.slice(-14), p));
    });
    if (!rows.length) {
      emptyRow(tbody, 8, "No realized closed trades in the current filters.");
    } else {
      rows.forEach(function (item) {
        var b = item.bucket;
        var tr = el("tr");
        cell(tr, item.period);
        cell(tr, modelName(item.model));
        cell(tr, item.source);
        cell(tr, b.n_trades);
        cell(tr, b.wins + " / " + b.losses + " / " + b.breakevens);
        cell(tr, pct(b.win_rate));
        cell(tr, signed(b.total_r, 2), signedClass(b.total_r));
        cell(tr, signed(b.expectancy_r, 2), signedClass(b.expectancy_r));
        tbody.appendChild(tr);
      });
    }

    var host = document.getElementById("perf-rolling-chart");
    host.textContent = "";
    var datasets = [];
    var palette = ["#818cf8", "#34d399", "#fbbf24", "#f472b6", "#22d3ee", "#a78bfa",
                   "#fb7185", "#4ade80", "#60a5fa"];
    var colorIndex = 0;
    (report.model_performance || []).forEach(function (p) {
      var h = p.history || {};
      var rolling = h.rolling || [];
      if (rolling.length < 2) return;
      var marks = rolling.map(function (pt) {
        var x = pt.at_utc ? Date.parse(pt.at_utc) : null;
        return { x: x === null || isNaN(x) ? pt.index : x, y: pt.expectancy_r };
      });
      datasets.push({
        label: modelName(p.model) + " · " + (p.source_label || p.environment),
        data: marks,
        borderColor: palette[colorIndex % palette.length],
        backgroundColor: palette[colorIndex % palette.length],
        borderWidth: 2, pointRadius: 0, pointHoverRadius: 3, tension: 0, fill: false,
      });
      colorIndex++;
    });
    var historyNote = document.getElementById("perf-history-note");
    var notes = [];
    (report.model_performance || []).forEach(function (p) {
      if (p.history && p.history.undated_records) {
        notes.push(modelName(p.model) + " · " + (p.source_label || p.environment) +
                   ": " + p.history.undated_records + " undated record(s) left out of the buckets.");
      }
    });
    historyNote.textContent = notes.length ? notes.join(" ") :
      "Realized closed verified trades only; pending, incomplete and ambiguous outcomes are excluded.";
    if (!datasets.length) {
      host.appendChild(el("p", "No rolling window yet (needs more than 20 closed trades per source and model).", "perf-note mb-0"));
      return;
    }
    if (!window.Chart) {
      host.appendChild(el("p", "Chart library unavailable; rolling values are in the monitor API.", "perf-note mb-0"));
      return;
    }
    var wrap = el("div", null, "perf-chart");
    var canvas = el("canvas");
    wrap.appendChild(canvas);
    host.appendChild(wrap);
    charts.push(new Chart(canvas, {
      type: "line",
      data: { datasets: datasets },
      options: {
        responsive: true, maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: { legend: { display: true } },
        scales: { x: { display: false }, y: { display: true } },
        animation: false,
      },
    }));
  }

  function breakdownTable(rows, caption) {
    var wrap = el("div", null, "table-responsive table-scroll mb-2");
    var table = el("table", null, "table table-hover mb-0");
    var head = el("thead");
    var hr = el("tr");
    ["Key", "Trades", "Win rate", "Loss rate", "Total R", "Expectancy", "Strength"].forEach(function (h) {
      hr.appendChild(el("th", h));
    });
    head.appendChild(hr);
    table.appendChild(head);
    var tbody = el("tbody");
    if (!rows || !rows.length) {
      var empty = el("tr");
      cell(empty, "No trades for this source.", "empty-state").colSpan = 7;
      tbody.appendChild(empty);
    } else {
      rows.forEach(function (r) {
        var tr = el("tr");
        cell(tr, r.label || r.key || "—");
        cell(tr, r.metrics.n_trades);
        cell(tr, pct(r.metrics.win_rate));
        cell(tr, pct(r.loss_rate));
        cell(tr, signed(r.metrics.total_r, 2), signedClass(r.metrics.total_r));
        cell(tr, signed(r.metrics.expectancy_r, 2), signedClass(r.metrics.expectancy_r));
        var td = cell(tr, null);
        td.appendChild(badge(STRENGTH_TEXT[r.strength] || r.strength,
                             STRENGTH_TONES[r.strength]));
        tbody.appendChild(tr);
      });
    }
    table.appendChild(tbody);
    wrap.appendChild(table);
    var p = el("p", caption, "perf-note mb-0");
    return [p, wrap];
  }

  function renderModel2(report) {
    var holds = document.getElementById("perf-model2-holds");
    var host = document.getElementById("perf-model2-diagnostics");
    host.textContent = "";
    var diag = report.model2_diagnostics;
    if (!diag) {
      holds.textContent = "";
      host.appendChild(el("p", "Model 2 diagnostics unavailable.", "perf-note mb-0"));
      return;
    }
    holds.textContent = diag.holds_note || "";
    (diag.environments || []).forEach(function (env) {
      host.appendChild(el("h2", (env.source_label || env.environment) + " — " +
                                 env.n_trades + " closed trade(s), " + env.sample_label,
                          "h6 mt-3"));
      var ul = el("ul", null, "mb-2");
      (env.statements || []).forEach(function (line) {
        ul.appendChild(el("li", line, "perf-note"));
      });
      host.appendChild(ul);
      var parts = breakdownTable(env.sessions, "Sessions — stronger/weaker requires 10+ closed trades.");
      parts.forEach(function (n) { host.appendChild(n); });
      var assetParts = breakdownTable(env.assets, "Assets — stronger/weaker requires 10+ closed trades; no asset is automatically removed or disabled.");
      assetParts.forEach(function (n) { host.appendChild(n); });
    });
    host.appendChild(el("p", diag.causal_note || "", "perf-note mb-0 mt-2"));
  }

  function renderQuality(report) {
    var tbody = clearTable("perf-quality-table");
    var notesList = document.getElementById("perf-quality-notes");
    notesList.textContent = "";
    (report.data_quality || []).forEach(function (q) {
      var c = q.exclusion_categories || {};
      var tr = el("tr");
      cell(tr, q.source_label || q.environment);
      cell(tr, q.considered);
      cell(tr, q.eligible_closed);
      cell(tr, q.excluded_total);
      cell(tr, c.incomplete);
      cell(tr, c.ambiguous);
      cell(tr, c.still_open);
      cell(tr, c.not_settled);
      cell(tr, c.duplicate);
      cell(tr, q.missing_model_attribution);
      cell(tr, pct(q.completeness_ratio));
      cell(tr, coverageText(q.coverage));
      var suf = cell(tr, null);
      suf.appendChild(badge(q.sample_sufficient_for_performance_assessment ? "Yes" : "No",
                            q.sample_sufficient_for_performance_assessment ? "success" : "warning"));
      cell(tr, q.sufficiency_reason);
      tbody.appendChild(tr);
      (q.notes || []).forEach(function (note) {
        notesList.appendChild(el("li", "[" + (q.source_label || q.environment) + "] " + note, "perf-note"));
      });
      var inv = q.outcome_inventory;
      if (inv && inv.total_rows) {
        notesList.appendChild(el("li",
          "[" + (q.source_label || q.environment) + "] TradeOutcome rows: " +
          inv.total_rows + " total (" + inv.closed_rows + " closed, " + inv.open_rows +
          " open); closed paths COMPLETE " + inv.closed_path_complete + ", INCOMPLETE " +
          inv.closed_path_incomplete + "; open ambiguous-claim holds " + inv.open_ambiguous_claims +
          ", unverified-offset holds " + inv.open_unverified_offset +
          "; missing model attribution " + inv.missing_model_attribution + ".",
          "perf-note"));
      }
    });
    if (!(report.data_quality || []).length) {
      emptyRow(tbody, 14, "No data-quality rows in the current filters.");
    }
  }

  function renderMethodology(report) {
    var list = document.getElementById("perf-methodology");
    list.textContent = "";
    var m = report.methodology || {};
    if (!Object.keys(m).length) {
      list.appendChild(el("li", "No methodology metadata returned.", "perf-note"));
      return;
    }
    var lines = [
      "Minimum closed verified trades for a health label: " + m.min_closed_trades +
        " (" + m.min_closed_trades_basis + ").",
      "Minimum environment-wide outcome completeness: " +
        (m.min_completeness !== undefined ? (Number(m.min_completeness) * 100).toFixed(0) + "%" : "—") +
        " (" + m.min_completeness_basis + ").",
      "Recent window: last " + m.recent_window_trades + " closed trades.",
      "Extended losing streak flag: " + m.extended_loss_streak + " consecutive losses (" +
        m.extended_loss_streak_basis + ").",
      "Full giveback flag: " + m.full_giveback_basis + ".",
      "Recent negative expectancy flag: " + m.recent_negative_flag_basis + ".",
      "Session/asset stronger/weaker labels require " + m.strength_min_trades +
        " closed trades (" + m.strength_min_trades_basis + "); nothing is auto-disabled.",
      "Rolling history window: " + m.rolling_window_trades + " closed trades.",
      "Statuses: " + Object.keys(m.statuses || {}).map(function (k) {
        return k + " = " + m.statuses[k];
      }).join("; ") + ".",
      "Health applies to: " + (m.health_applies_to || []).join(", ") +
        ". Environments are never merged: " + (m.environments_never_merged ? "yes" : "no") + ".",
      "History includes: " + m.history_includes + ".",
    ];
    lines.forEach(function (line) {
      list.appendChild(el("li", line, "perf-note"));
    });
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

  function monitorUnavailable() {
    [["perf-health-table", 7], ["perf-comparison-table", 11],
     ["perf-history-table", 8], ["perf-quality-table", 14]].forEach(function (pair) {
      var tbody = clearTable(pair[0]);
      var tr = el("tr");
      cell(tr, "Health monitor data unavailable.", "empty-state").colSpan = pair[1];
      tbody.appendChild(tr);
    });
    document.getElementById("perf-model2-holds").textContent = "";
    var host = document.getElementById("perf-model2-diagnostics");
    host.textContent = "";
    host.appendChild(el("p", "Model 2 diagnostics unavailable.", "perf-note mb-0"));
    var list = document.getElementById("perf-methodology");
    list.textContent = "";
    list.appendChild(el("li", "Methodology unavailable.", "perf-note"));
  }

  function fetchMonitor(url, signal) {
    return fetchJson(url, signal).catch(function (monitorError) {
      if (monitorError && monitorError.name === "AbortError") throw monitorError;
      return null;  // the Phase 2 sections still render; monitor shows unavailable
    });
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
      fetchMonitor("/api/performance/monitor" + monitorParams(filters), signal),
    ]).then(function (payloads) {
      destroyCharts();
      renderModel(payloads[0]);
      renderAssets(payloads[1]);
      renderSessions(payloads[2]);
      renderMoney(payloads[0]);
      renderDiagnostics(payloads[0]);
      if (payloads[3] && payloads[3].report) {
        var report = payloads[3].report;
        renderHealth(report);
        renderComparison(report);
        renderHistory(report, charts);
        renderModel2(report);
        renderQuality(report);
        renderMethodology(report);
      } else {
        monitorUnavailable();
      }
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
