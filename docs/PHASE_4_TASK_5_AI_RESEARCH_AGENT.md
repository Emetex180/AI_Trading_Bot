# Phase 4 — Task 5: AI Research Agent

Status: implemented on branch `phase-1-reliability`, **not committed, not
pushed, not deployed**. Read-only, deterministic, offline and advisory only.
No schema migration, no change to order submission/execution, MT5 behaviour,
entry/SL/TP, lot sizing, risk settings, model enablement, sessions, assets,
strategy rules, outcome capture, the Q03/Q11 holds, or Tasks 1–4. The
production `.env` and `data/trading.db` were not modified.

## What changed

| File | Change |
| --- | --- |
| `market_intelligence/research/__init__.py` | **new**: package marker. |
| `market_intelligence/research/contracts.py` | **prepared frozen contracts** (finding classes, categories, confidence levels, `Finding`, `Contradiction`, `EvidenceSource`, `DataGap`, `ModelSample`, `SliceOutcome`, `MetricGroup`, `DateRange`, `ConfidenceAndLimitations`, `RegimeAssetContext`, `ModelResearch`, `ResearchReport`). |
| `market_intelligence/research/engine.py` | **new**: deterministic read-only research engine (`build_research_report`, `report_to_dict`, bounded TTL cache). |
| `app/research_api.py` | **new**: admin-only read-only `GET /api/research` (Flask conventions, `Cache-Control: no-store`, 400/503). |
| `app/api.py` | **+5 lines** in `register_api`: registers the research route. |
| `tests/test_phase4_task5_research_agent.py` | **new**: 39 focused offline tests. |
| `docs/PHASE_4_TASK_5_AI_RESEARCH_AGENT.md` | this document. |

No existing trading, scanner, executor, risk, reconciliation, outcome-capture,
monitor, regime or Phase 3 module was modified.

## Architecture

```
trading.intelligence normalizers ──┐  closed verified records per environment
  (paper / broker / backtest)      │  (Task 1 outcomes preferred, legacy fallback)
trading.monitor.build_monitor_report┤  health, breakdowns, completeness, gates (Task 2)
market_intelligence.regime.service  │  causal per-bar regime history (Task 3)
trading.execution_intelligence      │  broker execution diagnostics (Task 4)
                                    ▼
            market_intelligence.research.engine.build_research_report
              ├── _Collector: deterministic finding IDs + classification vocabulary
              ├── environment-wide data-quality findings
              ├── per environment x model findings (outcome, health, slices, regime)
              ├── cross-model comparison findings (within one environment only)
              ├── execution findings (broker only, separate from strategy)
              └── confidence, limitations, further investigation
                                    ▼
            ResearchReport (13 sections) ──report_to_dict──► GET /api/research
```

* **Pure read layer.** Only repository read methods are reached through the
  reused Task 2/3/4 builders; no ORM writes, no commits, no MT5, no network.
* **Reuse, never re-derive.** Outcome inclusion, dedupe, environment
  separation, the evidence gate, health status, breakdown strength and loss
  concentration come from `trading.monitor`; regime labels from the Task 3
  service; execution metrics/quality from the Task 4 builder.
* **Nothing in the trading path imports this package** (pinned by AST tests).

## Research capabilities

| Capability | What the engine does |
| --- | --- |
| **A. Trade outcome research** | Closed verified outcomes per environment x model: win/loss/breakeven distribution, win rate, realised R-multiples (`total_r`, `expectancy_r`, `avg_win_r`, `avg_loss_r`, `payoff_ratio`, `max_drawdown_r`), longest/current loss streaks, outcome completeness and sample size. Open, skipped, rejected, unverified, duplicate and unattributed attempts are never counted as closed outcomes and are disclosed instead. |
| **B. Model performance investigation** | Models 1, 2 and 3 are researched independently. Per model: performance by instrument, by session, long vs short, recent (last 20) vs earlier closed trades, loss concentration, and repeated-loss patterns. Samples below the 10-trade breakdown floor get no stronger/weaker label; below the 30-trade gate no performance verdict is drawn. |
| **C. Market regime research** | Reuses Task 3's no-lookahead regime history for the selected timeframe (`M5`/`M15`/`H1`/`H4`, default `M15`). Each closed trade's entry time is matched to the latest classified bar whose **close is at or before** the entry time; a match older than 3 bar durations is refused as **stale**. Stale, missing and insufficient regime data are reported, never used as reliable evidence. Results are associations only — no causal claim. |
| **D. Execution quality investigation** | Reuses Task 4's broker execution report: submission/response/fill latency, adverse/favourable slippage, rejections, partial fills, unconfirmed evidence, per model and per instrument/session/direction. Execution findings are broker-only, classified separately, and never conclude a strategy is poor. Paper and backtest carry no execution facts and stay excluded. |
| **E. Recurring pattern detection** | Stronger/weaker instrument and session slices, extended loss streaks, recent deterioration, loss concentration, regime-specific differences and execution failures — each with its supporting sample size, strength label and data-quality limitations. No pattern is manufactured below the sample floor. |

## Evidence sources

| Source | Module | Status rule |
| --- | --- | --- |
| Paper / broker / backtest closed records | `trading.intelligence` normalizers | `used` when records exist, `not_used` otherwise |
| Task 1 outcome rows | `trading.outcomes` / `repo.trade_outcomes` | `used` when any outcome row exists, `unavailable` otherwise |
| Task 2 monitor | `trading.monitor.build_monitor_report` | `used` |
| Task 3 regime | `market_intelligence.regime.service.build_regime_report` | `partial` when analysed, `unavailable` otherwise |
| Task 4 execution | `trading.execution_intelligence.build_execution_intelligence_report` | `used` when broker attempts exist, `not_used` otherwise, `unavailable` when not requested |

Every report lists its sources in section 5 (`evidence_sources`) with
read-only status and record counts.

## Finding classifications

| Classification | Meaning |
| --- | --- |
| `VERIFIED_OBSERVATION` | A direct fact from stored evidence (e.g. the exact outcome distribution of a slice). |
| `STATISTICAL_OBSERVATION` | A descriptive statistic or association (health status, slice strength, recent vs earlier, regime association, execution quality). |
| `HYPOTHESIS` | A possible explanation offered for further investigation; never presented as verified and always carries limitations. |
| `INSUFFICIENT_EVIDENCE` | A question that cannot be answered because the sample, completeness or data is below the documented floor. |
| `DATA_QUALITY_WARNING` | Excluded attempts, incomplete outcomes, missing attribution, stale regime bars or execution-evidence gaps. |

Every finding is stored once in `findings` and in exactly one classification
bucket. Each carries `finding_id`, `category`, `statement`, `environment`,
`model`, `instruments`, `sample_size`, `evidence_refs` and `metrics`.
`evidence_refs` are locators into the report's own sections
(`supporting_metrics:<name>`, `sample_sizes:<env>:<model>`,
`models_research:<env>:<model>`, `evidence_sources:<name>`, `regime_research`).
Contradictions reference the finding IDs they qualify.

## Statistical limitations

* Sample-size labels are the approved Phase 2 tiers (No data, Insufficient
  data 1–9, Limited sample 10–29, Developing evidence 30–49, Stronger
  historical evidence ≥ 50).
* Performance conclusions require ≥ 30 closed verified trades **and** ≥ 80%
  environment completeness (the Task 2 evidence gate).
* Breakdown stronger/weaker labels require ≥ 10 trades in the slice.
* No significance test is applied; all findings are descriptive.
* Confidence is descriptive only (`not_assessable`, `low`, `moderate`), never a
  numeric score; `moderate` is the ceiling because the evidence is observational.
* Thresholds are engineering defaults, not optimised parameters.

## API endpoints and authentication

`GET /api/research` — registered from `app.api.register_api` via
`app.research_api.register_research_api`, protected by `@admin_required`
(anonymous → 401, client → 403), read-only (other verbs → 405),
`Cache-Control: no-store`.

| Parameter | Meaning |
| --- | --- |
| `date_from` / `date_to` | NY-date bounds (same parsing as the Phase 2 / monitor endpoints), half-open UTC entry-time range |
| `model` | `MODEL_1` \| `MODEL_2` \| `MODEL_3` |
| `environment` | `paper` \| `broker` \| `backtest` |
| `timeframe` | `M5` \| `M15` \| `H1` \| `H4` (default `M15`) |
| `as_of` | ISO-8601 UTC instant for the regime evaluation "now" (default real now) |
| `include_execution` | `1`/`true` (default) adds the broker execution evidence; `0`/`false` omits it |
| `refresh` | `1`/`true` bypasses the TTL cache for this request and stores the freshly built report for later requests |

Responses: `{"available": true, "report": {...}, "filters": {...},
"confidence_levels": [...]}`; 400 with an explicit reason for invalid
parameters; 503 `{"available": false, "reason": "research_unavailable"}` on a
database read failure or `research_data_unavailable` on a file error.

## Resource usage, caching and bounded processing

* Lightweight local Python only; no language model, no paid API, no new key,
  no network call, no new dependency.
* In-process TTL cache (`CACHE_TTL_SECONDS = 60`, `CACHE_MAX_ENTRIES = 8`,
  thread-safe `OrderedDict`) keyed by engine identity, filters (including
  `include_execution`), timeframe, `as_of` and data root. When `as_of` is
  omitted the key is bucketed to the current minute so repeated polls share
  one report. `refresh=1` bypasses the cache and replaces the cached entry.
* Regime analysis is bounded to at most `MAX_REGIME_ASSETS = 12` instruments
  per report (the most-traded instruments in scope); instruments beyond the
  limit are reported as `regime_asset_limit_reached` and excluded from regime
  matching rather than guessed.
* `M1` is excluded from the research timeframe list; `H4` is allowed and
  reports `insufficient_data` on the September exports.
* Typical build on the real local exports with one instrument: < 1 s; cached
  repeat: instant.

## Optional provider behaviour

**No optional AI provider is used.** Every research operation is deterministic
local Python over stored evidence. The engine does not import the Phase 3 LLM
provider, reads no API key and makes no external request; the report states
`ai_or_llm_used: false`, `optional_provider_used: false`,
`network_calls: false`. The research remains fully useful with no external AI
provider configured. No provider is enabled, required or wired into the
critical path.

## What the agent can and cannot conclude

**Can:** report exact closed-outcome distributions and R-multiples; apply the
Task 2 health classification; identify stronger/weaker instrument, session,
direction and regime slices with their sample sizes; report broker execution
quality separately; surface recurring patterns supported by sufficient samples;
classify every statement and cite its evidence.

**Cannot:** establish causation from correlation; declare a model profitable or
unprofitable below the evidence gate; treat open/skipped/rejected/unverified
attempts as outcomes; merge paper, broker and backtest evidence; use stale or
missing regime data as reliable evidence; attribute P/L to execution; or change
any strategy, risk, execution, setting or model.

## Known limitations

* Local regime exports cover 1–4 September 2026 only and carry provisional
  timestamps; current-condition context at the real present time is honestly
  `stale`.
* Regime matching is at bar close; sub-bar regime transitions are not detected.
* Execution evidence is broker-only; per-trade execution-to-outcome linkage is
  not performed here (flagged for further investigation).
* Where the optional stored Phase 3 snapshot table cannot be read, regime
  analysis falls back to the local exports only and says so.
* The research layer is diagnostic only; it never implements or applies
  recommendations.

## Safety confirmation

The research agent **cannot modify trading behaviour**: it performs no
database writes, no MT5 interaction, no order placement/modification/closure,
no strategy/risk/lot/session/asset change, no automatic optimisation or
application of recommendations, and preserves the Q03 and Q11 holds
(`model2_q03_q11_holds_preserved: true`). Tasks 1–4 remain intact.

## Testing

Focused offline validation (temporary SQLite, synthetic candles/exports, no
live terminal, no network):

```
python -I -B tools/model2_safe_tests.py tests/test_phase4_task5_research_agent.py -q
```

Task 5 focused file: **39 passed**. Coverage: model research isolation;
paper/broker/backtest separation; correct closed-outcome use (open/skipped/
rejected/unverified excluded); insufficient-sample handling; causal and
stale-refused regime matching; missing/insufficient regime data; regime asset
limit; execution evidence integration and separation; the five finding
classifications; evidence traceability; contradictory evidence; invalid/
incomplete data; API authentication, read-only behaviour, validation and
no-store; caching (hit, refresh, bounded size, TTL expiry); no strategy or
execution side effects; no trading module imports the research package; no
network/MT5/AI-provider imports.

Full regression: see the final report for the run compared against the
established baseline (2,982 passed / 42 failed / 80 errors / 1 skipped; the 122
failures/errors are the known pre-existing Model 2 research nodes in
`test_model2_historical_preparation`, `test_model2_mt5_export` and
`test_model2_stage2`, unrelated to Task 5).
