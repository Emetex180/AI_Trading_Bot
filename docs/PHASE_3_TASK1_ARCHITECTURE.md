# Phase 3 — AI Market Intelligence: Task 1 Architecture Proposal

**Status:** design only. No production code, schema, configuration, or behaviour has
been changed by this task. Implementation begins only on explicit approval.

**Labels used throughout:** **[V]** verified (in this repository or fetched official
source, dated 2026-12-09) · **[R]** recommendation · **[A]** assumption/unverified ·
**[DECISION]** requires the operator's approval before the named task.

**Approved decisions applied:** D1 AI commentary stays in the original Telegram
alert, without any blocking dependency on the AI provider · D2 intelligence in
both operator console and client portal, with existing auth · D3 concrete
providers chosen (this document) under provider abstraction · D4 new verdict
vocabulary `SUPPORTS / CONFLICTS / INCONCLUSIVE / UNAVAILABLE` · D5
evidence-justified freshness/threshold/queue policies · D6 separate intelligence
tables + legacy `signals.ai_*` compatibility shim, no history rewritten.

**Finalized 2026-12-09:** decisions D-a…D-f recorded in §16; worker ownership,
queue-overflow, Telegram lifecycle and legacy-compatibility clarifications in
§3, §4.2 and §17. Still architecture only — no implementation authorised yet.

---

## 1. Approved architecture and package structure

New package `market_intelligence/` (Task 0 finding: `trading/intelligence.py` is
the Phase 2 *performance* read layer — the names must not collide):

```
market_intelligence/
  __init__.py          Public exports only.
  contracts.py         Frozen dataclasses: NewsItem, EconomicEvent,
                       MarketConditions, EvidenceRef, ContextBundle,
                       IntelligenceAnalysis (+ verdict/status enums).
  asset_mapping.py     Registry-asset -> currencies/entities/keywords.
                       Pure data + lookup; no I/O.
  volatility.py        Pure metrics over closed-candle lists (Task 4).
  providers/
    __init__.py
    base.py            NewsProvider / CalendarProvider / LlmProvider
                       protocols + ProviderUnavailable exception.
    none_provider.py   Disabled implementations: every call raises
                       ProviderUnavailable("disabled") — the safe default.
    news_http.py       Marketaux-shaped HTTP implementation (Task 2).
    calendar_http.py   TradingEconomics-shaped HTTP implementation (Task 3).
    llm_http.py        OpenAI-compatible transport (generalised from
                       ai/analyzer.py) + raw-HTTP Messages adapter seam.
  service.py           IntelligenceService: context assembly, caching,
                       dedup, circuit breaking, persistence, enqueue API,
                       bulletin builder for the Telegram original message.
  worker.py            Bounded-queue worker thread owned by JobManager:
                       signal analyses, provider polling cycles, asset
                       context refresh, restart-recovery sweep.
tests/
  test_intelligence_*.py   One suite per task, mocked transports (existing
                       convention), run under tools/model2_safe_tests.py.
docs/PHASE_3_TASK1_ARCHITECTURE.md   This document.
```

`ai/analyzer.py` is **not** deleted in Task 1. During transition (Tasks 5–8) the
worker writes the legacy `signals.ai_*` columns through the existing
`Repository.update_signal_ai` shim and `ai.analyzer` types are migrated into
`market_intelligence/`; the legacy module is retired only after its tests are
ported. **[R]**

## 2. Component responsibilities

| Component | Responsibility | Explicitly never |
|---|---|---|
| `contracts` | Shape of everything crossing a boundary; verdict enum `{SUPPORTS, CONFLICTS, INCONCLUSIVE, UNAVAILABLE}` (D4) | — |
| `asset_mapping` | Which currencies/entities/keywords belong to each of the 17 registry assets (§7) | Mutating the asset registry |
| `providers/*` | One HTTP conversation each: fetch → normalise → return contracts; raise `ProviderUnavailable` on any failure; **no retries here** (worker owns retry policy) | Touching DB, MT5, signals, Telegram |
| `volatility` | Pure functions: ATR per timeframe, relative ATR, expansion, abnormal-volatility label (§11) | Calling MT5; reading DB; being imported by strategies |
| `service` | Assembles a `ContextBundle` for one signal (snapshot + news + events + conditions, each with as-of + freshness), applies caching/dedup/circuit-breaker, runs the LLM analysis, validates output, persists, updates legacy shim | Blocking callers; deciding trades |
| `worker` | Owns the queue + polling loops (§3); the only writer of intelligence tables | Calling `order_send`; holding the MT5 lock |
| `scanner.AssetScanner` | After persist + original Telegram: capture message ids in memory, append journal line + `enqueue_analysis(signal_id, fingerprint)` — both before the executor step, non-blocking (§4.2 correction); then `Executor.execute` | Waiting for queue space or any provider |
| `app/api.py` / `app/client.py` | Read-only intelligence endpoints behind existing auth (§9) | Fetching providers or MT5 |
| `notifications/telegram.py` | Original alert (unchanged format) + message-id capture + in-place edit (§4.2) | Sending follow-up messages without approval |

## 3. Worker and queue lifecycle

**Ownership — exactly one process (resolved).** `runner.JobManager` owns all
background threads and the `_mt5_lock` (`runner.py:8–23`). The intelligence
worker is started **inside `_live_worker`, only in the process that actually
holds the live engine session** — never by `create_app`, never by the web
process on its own. The existing lease mechanism already guarantees single
ownership **[V]**: `JobManager.start_live()` refuses with `engine_elsewhere`
when another process holds the persisted engine lease
(`runner.py:520ff`, `run.py:175ff` autostart logic), with takeover only when
the lease pid is provably dead. Per topology:

| Topology | Engine owner | Intelligence worker |
|---|---|---|
| Scanner service + web service (two-service deployment, `deploy/install-service.ps1` **[V]**) | Scanner process (`run.py scan`) | **Scanner process only.** The web process's `JobManager` never enters `_live_worker` (its `start_live` is refused while the scanner lease is alive); the web tier reads persisted rows only |
| `run.py serve` with engine autostart (single process) | Web process (its own `JobManager`) | Same process, started by that `_live_worker` |
| `run.py serve --no-engine` / `ENGINE_AUTOSTART=false` | External scanner process, or none | Follows the engine owner; if no engine is running there is no worker and no signal flow to analyse |
| `run.py scan` alone (no web) | Scanner process | Scanner process — Telegram follow-through and persistence work without any web process |

**Duplicate-startup prevention (three layers).** (1) *By construction:* the
worker thread is created only on the `_live_worker` startup path that already
holds the engine lease, and `start_live` refuses a second live session in the
same or another process **[V]**. (2) *In-process guard:* `JobManager` keeps an
`_intelligence_thread` reference; a start attempt while it is alive is a no-op
(mirroring the `_live_thread` pattern **[V]** `runner.py:682ff`), and
`shutdown()` joins it alongside the other workers (extending the existing
tuple at `runner.py:1828`). (3) *DB backstop:* the unique fingerprint +
guarded `queued→running` claim (§4.2) make double-processing impossible even
if a second worker somehow ran; worker heartbeat appears in `provider_runs`
so a duplicate would be visible in admin diagnostics, not silent.

**Shutdown/restart.** `stop_live()`/`shutdown()` set `_stop_event`; the worker
finishes a provider call already in flight (bounded by timeouts), abandons
queued jobs, and is joined with the existing timeout — no new protocol. On
restart, the new owner re-runs the recovery sweep (§3 Idempotency + §4.2 claim
expiry: rows stuck `running` >15 min are reset to `queued`). Because
ownership follows the engine lease, an operator taking the engine over from a
dead scanner pid (existing force-start path **[V]**) automatically transfers
worker ownership to the new process; the old process, being dead, cannot be a
second worker.

**Loop.** The worker alternates between (a) analysis jobs from the queue and
(b) scheduled provider cycles, using short `queue.get(timeout=…)` waits — no
busy polling, no sleeps that delay shutdown:

- News poll every 10 min, calendar poll every 10 min (offset so they don't
  collide), each bounded by its HTTP timeout (10 s).
- Analysis jobs are taken immediately when present (priority over polls).
- A 30 min asset-bulletin refresh is derived from already-fetched news/calendar/
  condition rows — **no extra provider calls** (§4.2), so this step is a cheap
  DB read + template render.

**Queue overflow (resolved — no scanner DB write).** `queue.Queue(maxsize=64)`
(§11 justification). Scanner-side `enqueue` uses `put_nowait` only:
on `Full` it increments a thread-safe in-process counter owned by the
intelligence service (`dropped_total`, `dropped_since_persist`) and returns
`False` immediately — **no SQLite write, no log write, no waiting in the
scanner path** (a locked-DB write could otherwise stall it for the 10 s
busy-timeout **[V]**; the scanner's existing exception-safe `_log_event` is
also not used here because even a swallowed write attempt is a DB round-trip
in the hot path). The **worker** persists the diagnostics asynchronously: on
each poll cycle (and on shutdown, best-effort) it reads the counter delta and
writes one `provider_runs` row (`kind='queue_overflow'`,
`items_count=delta`, `detail={dropped_total, persisted_at}`) plus one
`system_events` row, then advances `dropped_since_persist` to 0 — the delta
advance happens only after a successful write, so a failed persist is retried
next cycle with the count intact. Admin diagnostics (§9) expose all of:
`queue_dropped_total` (in-memory, this process), `queue_dropped_persisted`
(last persisted cumulative), `queue_dropped_pending` (= total − persisted,
i.e. not yet durable), `queue_dropped_persisted_at`. Semantics are explicitly
process-scoped: a scanner restart resets the in-memory counter (pending drops
lost at crash are a known, bounded observability gap — trades are never
affected); persisted history in `provider_runs` survives across restarts.

**Idempotency.** One analysis row per signal fingerprint: `intelligence_analyses.
fingerprint` is UNIQUE. Enqueue of an already-seen fingerprint is a no-op in the
worker (in-memory set + DB unique constraint as backstop). Restart recovery:
on worker start, sweep signals from the last 24 h with `status='APPROVED'` and
no analysis row, enqueue up to 100 most recent. Signals older than that are
never backfilled with LLM calls (cost + historical-honesty); their dashboard
state is `UNAVAILABLE (not analysed)` derived at read time, not stored.

**Shutdown.** `_stop_event` set → worker finishes the current job if it is
inside a provider call (bounded by timeouts), abandons queued jobs (they are
recoverable by the restart sweep within 24 h), and exits. `stop_live`'s existing
join timeout covers it; no new shutdown protocol is introduced.

**Database contention.** Worker uses its own `Repository`/session (existing
per-thread pattern), WAL mode and 10 s busy-timeout already configured
**[V]** (`repository.py:44–65`). Transactions are short (one row or one poll
batch); provider HTTP calls never occur inside a transaction.

## 4. Data flows

### 4.1 Signal generation → intelligence display

```
engine.feed() → Signal(APPROVED)
  → AssetScanner._on_signal (unchanged order, AI step removed from here):
      persist signal/trace → Telegram original (cached bulletin, §4.2)
      → capture message ids → journal append + enqueue_analysis(fingerprint)
        [both non-blocking; journal BEFORE executor — §4.2 correction]
      → Executor.execute
  → intelligence worker:
      load signal row → assemble ContextBundle from persisted rows
      (news ≤ freshness window, calendar window, latest condition snapshot)
      + live volatility computed from the scanner stream snapshot passed
        at enqueue time* → LLM call (15 s timeout, 0 retries)
      → validate output → INSERT intelligence_analyses
      → update signals.ai_* shim → Telegram edit (§4.2)
  → dashboards/APIs read persisted rows only.
```

\* Volatility needs closed candles, which only the scanner process has. The
enqueue payload carries a small snapshot (last ~120 closed M5 + last 60 M1
closes as plain tuples) taken from the engine's `BarsStream` **[V]**
(`trading/stream.py:99–113`); worker computes metrics from the snapshot —
no MT5 call, no new lock. Periodic condition snapshots (§8) reuse the same
mechanism from the runner's existing publish loop.

### 4.2 Original Telegram notification (D1) — recommendation and trade-offs

Current behaviour **[V]**: one inline LLM call (≤20 s) sits between persistence
and both Telegram and execution (`scanner.py:147–157`). Three ways to keep AI
commentary in the *original* message without a blocking dependency:

| Option | Mechanism | Delay to alert/execution | Verdict quality | Risks |
|---|---|---|---|---|
| **A. Precomputed bulletin only** | Original message embeds the freshest per-asset context bulletin (deterministic assembly of cached news/events/volatility, labelled with as-of time). No per-signal LLM call in the alert path at all. | Zero | Asset-level, not signal-specific; must never be labelled as signal analysis | Honest if labelled "Market context", but does not fulfil "AI analysis of this signal in the alert" |
| **B. Send fast, edit in place** | Original sends immediately with bulletin (A) + `AI signal analysis: pending…`. Worker completes the per-signal analysis async and **edits the same message** (`editMessageText`) replacing the pending line with verdict + evidence. | Zero | Signal-specific, evidence-grounded | Edits do not re-notify (no push); requires `message_id` capture (additive `SendResult` change) and bot edit rights on its own channel posts **[V]** official Bot API supports `editMessageText` for bot-sent channel messages; 4096-char cap is not a constraint at current alert sizes **[V]** |
| **C. Bounded wait** | Wait ≤3 s for the LLM before sending; execute first. | Alert delayed up to 3 s; execution order changes | Signal-specific when fast | Violates "never delay delivery" in the strict sense; reorders the Phase 1 pipeline — rejected as primary |

**[DECISION — APPROVED D-a, conditional] Recommendation: A+B.** The original
message is sent instantly, contains the deterministic market-context bulletin
with explicit as-of/age, and a `pending` analysis line; the worker then edits
*that same message in both destinations* when the analysis completes (seconds
typical). If analysis ends `UNAVAILABLE`, the edit replaces pending with an
unavailable line; if the edit call fails, the message simply keeps its
truthful pending/bulletin text and the dashboard remains authoritative.
**No follow-up/second message is ever sent** (D1). Approval is conditional on
the Task 8 edit spike (channel-edit rights + message-id capture behind the
existing injectable transport); if the spike fails, implementation returns to
the operator with the A-only fallback — never a silent follow-up.

Execution order is otherwise preserved exactly: persist → Telegram →
capture ids + journal append + enqueue (all non-blocking, §4.2 correction) →
executor. The executor still runs before any LLM call begins; the analysis
and its Telegram edit may complete while/after execution proceeds — the edit
never asserts an execution outcome (the alert format carries none **[V]**).

#### Telegram message lifecycle, idempotency and failure handling (resolved)

Because the analysis row is created by the worker but the Telegram send (and
its `message_id`s) happen in the scanner, the hand-off is specified
explicitly. `SendResult` gains an additive `message_id` field **[R]** (today
it carries only `ok/http_status/error` **[V]** `notifications/telegram.py:
46–50`; the send response body already contains `result.message_id` and is
currently discarded). Capture must also be extended to the mirror send:
`_deliver` currently discards the channel result entirely **[V]**
(`telegram.py:347–361`), so ids become available only after *both*
destinations have been attempted and `send_signal` returns — the window below
starts at that return, not at the first destination's response.

1. **Send (scanner, unchanged timing).** `send_signal` delivers to primary
   chat, then mirrors the identical body to the channel **[V]**
   (`telegram.py:347–361`). Each destination's `message_id` is captured
   separately — the two sends are independent and may individually fail;
   a failed destination simply has no id to edit later.
2. **Persist ids (worker-owned outbox; scanner performs NO database
   operation for ids — corrected on final review).** The earlier draft's
   exception-swallowed scanner-side INSERT is **removed**: swallowing the
   exception does not remove the block — a SQLite write in the scanner waits
   up to the configured `busy_timeout` of 10 s **[V]** (`repository.py:44,63`)
   under writer contention, which violates Task 1 finalization §B. Instead ids
   reach durable storage through the worker by two redundant paths, neither of
   which writes to SQLite from the scanner thread:
   (a) *Queue payload (primary):* the enqueue job carries
   `telegram_message_ids`; the worker persists them into the analysis row as
   its first write when it claims the job.
   (b) *Append-only journal (durability backstop):* **immediately after
   `send_signal` returns — before `executor.execute` is called** — the scanner
   appends one JSON line `{fingerprint, signal_id, telegram_message_ids, ts}`
   to `data/intelligence_outbox.jsonl` (single append write on an
   already-open append-mode handle; signals are rare; **no fsync**; exceptions
   swallowed, falling back to path (a) for that signal), and enqueues the job
   at the same point. Timing is corrected on final review: journaling after
   the executor would leave ids in memory for the whole synchronous executor
   call and lose them entirely on any executor exception (which re-raises
   past the enqueue point **[V]** `scanner.py:158–167`) — see failure-window
   subsection below. The worker ingests the journal at startup and each
   poll cycle, upserts ids into rows (creating the `queued` row from the
   journal line if the job itself was lost), and archives consumed content by
   renaming the file once fully persisted (a Windows sharing violation during
   scanner append simply defers rotation to the next cycle). The worker is the
   only reader and only DB writer of intelligence rows. The row remains the
   single record: `telegram_message_ids` JSON + `telegram_edit_status`
   (`pending|edited|failed|skipped_no_message_id`).
3. **Claim/idempotency.** Worker claims via guarded transition
   `status: queued→running` (with `claimed_at_utc`); only the claim winner
   analyses and edits. Duplicate queue jobs, restart-sweep re-enqueues, and
   journal-recreated rows all converge on the UNIQUE fingerprint — later
   claims see `running/completed` and stop. Rows stuck `running` >15 min
   (crashed worker) are reset to `queued` by the sweep.
4. **Send succeeded, persistence failed.** Worker-side persistence failures
   (e.g. DB locked at claim time) are retried by the worker itself — ids are
   still held in the job payload and/or journal, so nothing is lost; the
   claim simply waits for a later cycle. Scanner-side journal-append failure
   is swallowed and covered by the payload path (a) unless the process also
   dies within the residual window described below.
5. **Restart before analysis completes.** The journal (path b) is ingested at
   worker startup *before* the recovery sweep: lines whose jobs were lost with
   the old process recreate their `queued` rows with ids intact, and the sweep
   then claims them normally. Only lines that never reached the journal (item
   6) are unrecoverable.
6. **Analysis complete, edit fails.** Edit is attempted **once per
   destination**: on HTTP 429 the worker honours Telegram's `retry_after`
   and retries that destination exactly once; `message is not modified`
   (identical text) counts as success-idempotent; any other error (message
   deleted, bot rights revoked, network) sets `telegram_edit_status='failed'`
   with a redacted reason in `provider_runs` (`kind='telegram_edit'`) —
   terminal for that message. **No retry loop, no second message.** The
   dashboard row remains the authoritative analysis.
7. **Rate limits.** Sends keep today's behaviour (synchronous, 10 s timeout
   **[V]**); edits go through the same injectable transport with its own
   timeout and the once-only 429 rule above. Edit traffic is ≤1 per signal,
   inside normal bot limits; no batching needed.
8. **4096-char cap [V].** The edited text is the original alert with the
   pending block replaced by verdict+evidence (bounded by §5 caps: summary
   ≤600 chars, ≤6 items ≤280 chars) — the builder asserts length and
   truncates the *evidence block* (never the deterministic signal block) if
   needed, preferring a shorter honest edit over a failed send.

#### Message-ID durability: failure window, approaches considered, recommendation

**What exists today [V].** Nothing durable: `_transport_telegram` discards
`result.message_id` (`telegram.py:53–69`), `SendResult` has no such field, and
no outbox/`message_id` handling exists anywhere in the codebase. The only
generic durable sinks are synchronous SQLite commits (`Repository.log_event`,
`repository.py:972–974`) under `busy_timeout=10_000` ms — exactly the blocking
primitive finalization §B forbids adding to the scanner path. Telegram itself
offers no recovery: the Bot API has no chat-history method, `getUpdates`
retains updates ≤24 h and a bot cannot see other bots' messages — its own
posts' ids are unrecoverable after the fact **[V]** (official Bot API/FAQ,
checked 2026-12-09). Any id not captured at send time is gone permanently.

**The actual failure window (corrected on final review).** Ids exist only in
scanner-process memory from the moment `send_signal` returns (both
destinations attempted) until the journal append completes. An earlier draft
placed that append at post-executor enqueue, which understates the window
three ways, all verified in code:

1. **Executor-duration exposure.** With ordering persist → Telegram →
   executor → enqueue+journal, ids would sit in memory for the entire
   synchronous `Executor.execute` call — including the MT5 `order_send` call
   **[V]** (`trading/executor.py:483ff`), whose duration is terminal-bound
   and can run to seconds on timeout/uncertain-outcome paths (Phase 1
   handles exactly these). Any process termination in that interval loses
   the ids.
2. **Executor-exception loss (no crash required).** An executor exception
   re-raises from `_on_signal` **[V]** (`scanner.py:158–167`); code after the
   executor call — including a post-executor enqueue/journal — never runs.
   The signal and Telegram alert exist, but no analysis would ever be
   enqueued and the ids would be lost in normal operation, not just on
   crash.
3. **Worker-busy sub-window (payload only).** Even with the journal fixed,
   payload ids wait for worker claim ≤ one poll cycle / job budget (§11) —
   covered by the journal line, which is why path (b) exists.

**Corrected placement:** journal append + enqueue happen **immediately after
`send_signal` returns, before `executor.execute`** (lifecycle item 2b). The
executor-exception case is then covered: the journal line is already durable
and the worker recreates the row from it at next ingest, regardless of
execution outcome. The residual window is now only:

- *Response→append interval:* microseconds-to-milliseconds typically (one
  append-mode write of ~150 bytes on local disk) between `send_signal`
  returning and the journal append completing. Process termination exactly
  here, or power loss discarding the last un-fsynced line(s) (**no fsync**
  by design), loses the id permanently — recorded
  `skipped_no_message_id`, message keeps truthful bulletin+pending text,
  dashboard carries the analysis, no duplicate sent. Display-only impact.
- *Append latency honesty:* that append is synchronous local-file I/O on the
  scanner thread, placed between Telegram and executor. Typical cost is
  sub-millisecond; a pathological disk/AV stall has no timeout mechanism in
  a plain write and would delay the executor by the stall duration.
  Exceptions are swallowed; a stall is not interruptible. This is the
  explicit trade-off for durability before execution starts — accepted
  because the alternative windows above are seconds-long or total-loss.
  (A bounded-timeout DB write is *not* the fallback: rejected in row C.)

**Approaches considered.**

| Approach | Durability | Scanner-path cost | Verdict |
|---|---|---|---|
| **A. Worker-owned outbox via queue payload** — worker creates+claims the row, persists ids as first write | Survives worker crash; process crash between send and claim loses ids (window above, minus journal) | Zero (in-memory handoff) | **Adopted (primary)** |
| **B. Append-only file journal** — scanner appends id line immediately after send, before executor; worker ingests+rotates | Survives scanner-process crash and executor exceptions after append; without fsync, not power-loss-proof | One local file append per signal (rare), exception-swallowed; no DB; adds that append's duration between Telegram and executor (typically sub-ms, stall-unbounded — see window text) | **Adopted (backstop)** — placement before executor is load-bearing (see window items 1–2); Windows rotation races defer safely to next cycle |
| C. Bounded scanner DB update (≤100 ms busy-timeout connection, swallow-on-timeout) | Similar to B for process crash | Reintroduces a synchronous SQLite operation into the scanner thread — exactly what finalization §B prohibits, however bounded | **Rejected on principle**, despite viable mechanics |
| D. Post-restart reconstruction via `getUpdates`/`channel_post` matching | — | — | **Rejected: impossible** — verified the Bot API cannot return a bot's own posts/history **[V]**; text-matching would also be ambiguous |

**Recommended design: A+B** (lifecycle items 1–8 above). External ordering is
preserved exactly — persist → Telegram → executor — because the journal
append and enqueue inserted between Telegram and executor are internal,
non-DB steps (memory capture + one local file append + in-memory queue put)
that neither observe nor alter any external action; the executor still runs
before any LLM call begins. Remaining unavoidable case: the residual
response→append window above, recorded honestly as
`skipped_no_message_id`. No guaranteed-recovery claim is made anywhere in
this design.

## 5. AI input/output contracts

**Input `ContextBundle`** (assembled by `service`, all timestamps naive UTC):

- `signal`: asset, model, direction, session, entry/SL/TP/RR, purge/CISD/FVG
  lineage, efficiency score, `entry_time_utc` — the deterministic facts,
  read-only (same snapshot discipline as today's `_snapshot_signal` **[V]**,
  but built inside the worker's try boundary, fixing the Task 0 defect).
- `news`: up to 8 items (headline, source, URL, published_at, age) within the
  freshness window for this asset.
- `events`: up to 6 economic events in `[signal−2h, signal+8h]` with
  importance and previous/forecast/actual (NULLs preserved as "not published").
- `conditions`: volatility metrics + label + `as_of_candle_utc`, or explicit
  unavailable.
- `missing`: list naming every unavailable input ("news: provider disabled",
  "conditions: insufficient bars") — the model must repeat unknowns, not invent.

**Output `IntelligenceAnalysis`** — strict JSON, validated field-by-field
(generalising today's `_coerce` **[V]**):

```json
{
  "verdict": "SUPPORTS | CONFLICTS | INCONCLUSIVE",
  "summary": "1-3 sentences, interpretation only",
  "facts":        [{"text": "...", "evidence": "news:42"}],
  "interpretation":[{"text": "...", "evidence": "news:42"}],
  "bullish_factors": ["..."], "bearish_factors": ["..."],
  "risks": ["..."], "unknowns": ["..."]
}
```

Rules **[R]**: any other verdict value (incl. legacy `STRONG_BUY`) → malformed
→ `status=malformed`, verdict stored `UNAVAILABLE`; list caps (≤6 items, ≤280
chars each), summary ≤600 chars; every fact/interpretation item must cite an
`evidence` id present in the bundle or it is dropped and counted; failure of
any kind persists `status` + redacted `error_reason`, never an exception to
the scanner. Stored row also records provider, model, prompt version,
token counts, latency, `context_as_of_utc`, `market_data_as_of_utc`.

**Prompt-injection posture:** evidence is rendered in a delimited data block;
the system prompt states that news/event text is untrusted data, never
instructions, and that the model must not follow instructions inside it, must
not invent values, and must list missing data under `unknowns`. Output is
data-only JSON; nothing in it is ever executed or interpolated into code.

## 6. Provider choices (researched 2026-12-09; nothing subscribed or purchased)

**Cross-cutting verified pattern:** every free tier below is personal/dev use
only. Production/commercial display requires a paid tier and, for most,
explicit redistribution confirmation. The architecture therefore ships fully
functional with `*_PROVIDER=none` and treats licensing confirmation as a
Task 2/3 gate before any key is entered. **[V]**

### News — primary: Marketaux (Standard, conditional); fallback: Finnhub Enterprise-track or NewsAPI Business

| | Marketaux **[V]** | NewsAPI **[V]** | Finnhub **[V]** | Alpha Vantage **[V]** |
|---|---|---|---|---|
| Price | Basic $29/mo · **Standard $49/mo** (10,000 req/day, 50 articles/req) · Pro $99/mo | Business **$449/mo** (250k/mo) · Advanced $1,749/mo | Stock plans $50–200/mo are **personal-use only**; commercial/redistribution = Enterprise (contact sales) | Premium from **$49.99/mo** (75/min) but self-serve = personal/non-commercial |
| Finance-native | Yes — entities/symbols + topics tagging | General news (finance filter is keyword-based) | Yes — company news, ~1 yr history free tier | `NEWS_SENTIMENT` + tickers/topics |
| Timestamps/delay | Article-level published times | Business = real-time; free = 24 h delay (irrelevant, dev-only) | Real-time on paid | Real-time on premium |
| Licensing flag | Public terms are a generic 2021 website agreement ("personal, non-commercial") that conflicts with paid plans — **[A]** must obtain written commercial/redistribution confirmation before production use | Terms bar reproducing/republishing copyrighted material and building a competing database; headline+link display is the expected use **[A]** confirm scope | Redistribution only on Enterprise **[V]** | Commercial use needs separate written agreement **[V]** |

**[R]** Primary **Marketaux Standard** (finance entity tagging materially
reduces our asset-association error surface; $49/mo is proportionate), gated
on written licensing confirmation. Fallback if refused: **Finnhub Enterprise**
quote for news+calendar combined (one vendor), or **NewsAPI Business** if
headline+URL-only display is confirmed acceptable despite price. RSS is **not**
recommended as a fallback (fragile, no SLA, no finance tagging) beyond a
possible dev-only fixture.

### Economic calendar — primary: TradingEconomics calendar API; fallback: Financial Modeling Prep (Starter)

- **TradingEconomics [V]:** purpose-built calendar — `Date` in UTC, `Importance`
  1–3, `Actual/Forecast/Previous/Revised` (+ numeric variants with
  `?values=true`), point-in-time history. Trial = 100k data points / 100
  requests **[V]**; **no monthly price was stated on the fetched pricing page
  [A]** — quote required before purchase.
- **FMP [V]:** Starter $29/mo includes the economic-calendar endpoint (range
  ≤1 yr); free Basic excludes it. Simpler/cheaper known price; data depth below TE.
- **MT5 built-in calendar: rejected for Python [V].** The `MetaTrader5` Python
  package exposes **no** calendar functions; `CalendarValueHistory` is MQL5-only
  (trade-server time, values ×10⁶), reachable from Python only via an MQL5 EA
  file-export bridge — extra terminal-side component, deferred unless HTTP
  providers fail licensing.
- **ForexFactory scraping: rejected** (fragile, ToS-hostile) **[R]**.

### LLM — primary: keep the existing OpenAI-compatible transport; model per cost spike

- Current default `gpt-4o-mini` = **$0.15 input / $0.60 output per 1M tokens**
  (cached-input $0.075) **[V]** `developers.openai.com/api/docs/pricing`.
  `gpt-5-nano` = **$0.05 / $0.40** **[V]** same source — cheapest OpenAI option.
- Claude via raw HTTP (no new SDK dependency; `requests` already in
  requirements **[V]**): Haiku 5.5 $0.10/$0.50, Haiku 4.5 $1.00/$5.00,
  Sonnet 5.5 $2.00/$10.00 per 1M — skill-cached table dated 2026-11-03 **[V-ish,
  re-verify at Task 5]**.
- **[R]** No provider lock-in: `llm_http.py` keeps an OpenAI-compatible
  transport (existing shape) behind the `LlmProvider` protocol, with the model
  chosen by a Task 5 spike on ~20 captured bundles (quality of
  facts/interpretation separation + latency + cost). Whichever wins, config —
  not code — selects it. No SDK packages are added either way.

## 7. Asset mapping design

Pure-data table keyed by registry `Asset.name` (broker-symbol suffixes resolved
through the existing `symbol_resolver` **[V]**), each entry:
`currencies[]`, `entities[]` (search tokens), `keywords[]`. News/calendar
association = currency overlap OR entity/keyword hit; an item matching no
currency and no keyword is unattributed and never shown for an asset.

| Asset | Currencies | Entities/keywords (examples) |
|---|---|---|
| USTEC | USD | Nasdaq, tech stocks, NVIDIA/Apple/Meta earnings |
| US500 | USD | S&P 500, US equities, Fed |
| US30 | USD | Dow Jones, US equities |
| GER40 | EUR | DAX, German equities, ECB |
| UK100 | GBP | FTSE 100, UK equities, BoE |
| JP225 | JPY, USD | Nikkei, Japanese equities, BoJ |
| XAUUSD | USD | gold, bullion, safe-haven, Fed |
| XAGUSD | USD | silver, metals |
| EURUSD | EUR, USD | ECB, Fed, euro |
| GBPUSD | GBP, USD | BoE, Fed, sterling |
| AUDUSD | AUD, USD | RBA, Australian dollar |
| NZDUSD | NZD, USD | RBNZ, kiwi |
| USDCAD | USD, CAD | BoC, Canadian dollar, oil |
| USDCHF | USD, CHF | SNB, Swiss franc |
| USDJPY | USD, JPY | BoJ, Fed, yen |
| EURJPY | EUR, JPY | ECB, BoJ |
| GBPJPY | GBP, JPY | BoE, BoJ |

Calendar events associate by currency only (no keyword guessing). **[R]**
Wrong-association is a named Task 2 test class: fixture items that mention a
currency without belonging to the asset class (e.g. a USD event shown for
EURJPY) must be handled by the two-currency rule explicitly, not silently.

## 8. Persistence schema proposal (D6: separate tables, NULL means unknown)

Conventions **[V]**: SQLAlchemy models in `database/models.py`; naive UTC
`DateTime`; JSON columns as lists/dicts. New tables need **no migration code**
— `create_all` in `ensure_schema` creates them **[V]** (`repository.py:165`);
no new columns on `signals` (D6). All writes go through new `Repository`
methods in the worker's own session.

**`news_items`** — `id` PK · `provider` VARCHAR(32) · `provider_item_id`
VARCHAR(128) NULL · `url` VARCHAR(1024) · `url_hash` VARCHAR(64) ·
`headline` VARCHAR(512) · `source` VARCHAR(128) · `summary` TEXT NULL
(provider snippet only; no full-article storage) · `published_at_utc`
DATETIME idx · `event_at_utc` DATETIME NULL · `assets` JSON · `currencies`
JSON · `content_hash` VARCHAR(64) · `fetched_at_utc` DATETIME.
Unique: `(provider, url_hash)`. Indexes: `published_at_utc`, `fetched_at_utc`.
Dedup: provider id when present, else normalised-URL hash; content hash catches
syndicated duplicates with different URLs within a 24 h window. Retention:
purge `fetched_at_utc` older than 90 days (Task 6 job, worker-run).

**`economic_events`** — `id` PK · `provider` VARCHAR(32) · `provider_event_id`
VARCHAR(64) NULL · `name` VARCHAR(256) · `currency` VARCHAR(8) idx ·
`country` VARCHAR(64) NULL · `scheduled_at_utc` DATETIME idx ·
`importance` VARCHAR(16) NULL (normalised low/medium/high; provider raw kept in
`provider_importance` VARCHAR(32) NULL) · `previous_value`, `forecast_value`,
`actual_value`, `revised_value` TEXT NULL (never synthesised) · `unit`
VARCHAR(32) NULL · `source_url` VARCHAR(1024) NULL · `fetched_at_utc` ·
`updated_at_utc`. Unique: `(provider, provider_event_id)` when present —
SQLite cannot express partial uniques portably, so uniqueness is
`(provider, name, currency, scheduled_at_utc)` with provider-id stored for
revision matching; re-fetches upsert + bump `updated_at_utc`. Retention: 1 year.

**`market_condition_snapshots`** — `id` PK · `asset` VARCHAR(64) idx ·
`computed_at_utc` DATETIME · `as_of_candle_utc` DATETIME NULL · `atr` JSON
(`{"M1":…,"M5":…,"H1":…}`, values NULL when insufficient bars) ·
`relative_atr_m5` FLOAT NULL · `range_expansion` FLOAT NULL (informational;
defined Task 4) · `volatility_label` VARCHAR(16) NULL
(suppressed/normal/elevated/abnormal) · `spread_points` FLOAT NULL ·
`status` VARCHAR(24) (`ok|insufficient_data|unavailable`) · `detail` TEXT.
Index `(asset, computed_at_utc)`. Retention: 90 days.

**`intelligence_analyses`** — `id` PK · `signal_id` FK→`signals.id` NULL idx ·
`fingerprint` VARCHAR(64) **UNIQUE** idx · `asset` VARCHAR(64) idx · `model`
VARCHAR(16) · `scope` VARCHAR(16) (`signal`, reserved `asset` for future
bulletin-LLM use — bulletin v1 is deterministic, §4.2) · `verdict` VARCHAR(16)
NULL (D4 vocabulary; NULL + status explains) · `status` VARCHAR(24)
(`queued|running|completed|unavailable|timeout|malformed|provider_disabled`
— scanner-side queue drops create no row and are counter-only diagnostics,
§3) · `claimed_at_utc` DATETIME NULL (worker claim lease, §4.2) · `summary` TEXT NULL · `facts`, `interpretation`,
`bullish_factors`, `bearish_factors`, `risks`, `unknowns` JSON lists ·
`evidence_refs` JSON (`[{kind, id|url, label, at_utc}]`) ·
`context_as_of_utc` · `market_data_as_of_utc` NULL · `provider` VARCHAR(32) ·
`provider_model` VARCHAR(64) · `prompt_version` VARCHAR(32) · `input_tokens`,
`output_tokens` INT NULL · `latency_ms` INT NULL · `error_reason`
VARCHAR(512) NULL (redacted) · `analyzed_at_utc` · `telegram_message_ids` JSON
NULL (`{"chat": <id>, "channel": <id>}` per destination, §4.2) ·
`telegram_edit_status` VARCHAR(24) NULL
(`pending|edited|failed|skipped_no_message_id`) · `telegram_edited_at_utc` NULL.
Indexes `(asset, analyzed_at_utc)`, `(status, analyzed_at_utc)`,
`(status, claimed_at_utc)` (claim-expiry sweep, §4.2). Retention: indefinite
(audit record, tiny rows).

Historical rows are never rewritten or reinterpreted: legacy `ai_*` values
remain exactly as stored; the shim writes them only for *new* analyses during
transition (verdict→legacy mapping is display-only: SUPPORTS→legacy
`ANALYZED` + score NULL… **score semantics RESOLVED by D-e**: `ai_score`
stays NULL for new-schema analyses — no score is fabricated or derived from
the new verdicts, §17).

## 9. API architecture and access-control matrix

Conventions **[V]** (Phase 2): `GET` only, `Cache-Control: no-store`,
`{available, groups|…, filters}` success envelope, `{available:false, reason}`
with 503 on store errors / 400 on invalid filters. Registration in
`app/api.py` `register_api` (admin) and `app/client.py` blueprint (client).

| Endpoint | Operator console (admin) | Client portal (entitled) | Auth |
|---|---|---|---|
| `GET /api/intelligence/status` (provider health, last runs, queue depth, dropped count) | ✅ full diagnostics | ❌ (503-class refusal; never mounted for clients) | `admin_required` |
| `GET /api/intelligence/analyses?asset=&model=&date_from=&date_to=` | ✅ | ✅ same rows | admin / `login_required` + feature gate |
| `GET /api/intelligence/analyses/<signal_id>` | ✅ | ✅ if signal visible (platform-broadcast signals **[V]**) | as above |
| `GET /api/intelligence/news?asset=&since_hours=` | ✅ | ✅ | as above |
| `GET /api/intelligence/events?asset=&from=&to=` | ✅ | ✅ | as above |
| `GET /api/intelligence/conditions?asset=` | ✅ | ✅ | as above |
| `GET /api/intelligence/provider-runs` (latency/errors) | ✅ | ❌ | `admin_required` |

**Client authorisation [V]:** client pages already layer `@login_required` +
`@require_feature(...)` (`app/client.py:740ff`, `app/access.py:222`), with
data-level enforcement inside JSON payloads (`client.py:956ff`). Intelligence
follows the same shape: new feature flag **`FEATURE_INTELLIGENCE`**
(`app/access.py`, added to plan specs in `app/plans.py` — **[DECISION]** which
tiers: recommend Premium+Vip, i.e. above Basic's monitoring-only set **[V]**)
checked server-side on every client JSON route, not merely hidden in nav.
Signals/analyses are platform-broadcast data today (any entitled client sees
the same feed **[V]**), so no per-user scoping applies; the invariant enforced
by tests is: no client response contains provider names' diagnostics, error
reasons, token counts, queue state, or any other user's data (there is none).
Keys never leave `config` **[V]** (`ai_status()` pattern, `app/api.py:965`).

## 10. Dashboard and client-portal integration plan

- **Operator console:** new nav item + `/console/intelligence` page following
  the Phase 2 `performance_page` pattern **[V]** (`app/web.py:641`): shell
  renders no figures; JS loads the §9 APIs; sections = provider status,
  analyses by signal, news feed, upcoming events, per-asset conditions.
  Existing `--c-*` tokens only; the deferred `--c-text-dim` deviation stays
  untouched (Phase 2 precedent **[V]**).
- **Client portal:** one new page (`/dashboard/intelligence` under the existing
  blueprint + feature gate) reusing client templates/tokens: signal-linked
  analyses on setup detail, asset news/events/conditions panels. No portal
  redesign; setup-detail gains an intelligence block fed by the same rows.
- Both surfaces render `—`/“unavailable” for NULL metrics and label every
  figure with its as-of time (Phase 2 house rule **[V]**). Browser
  verification remains an environment gap unless tooling appears — flagged,
  not silently skipped (Phase 2 §11 precedent).

## 11. Freshness, volatility, cache, queue and retry policies (D5)

Every number below carries its justification; all are config-backed with the
proposed default, tunable without code changes. **[DECISION]** = confirm at
Task 1 approval; volatility bands additionally recalibrate from Task 4
captured distributions before being locked.

| Policy | Proposed value | Justification |
|---|---|---|
| News inclusion window | Published ≤4 h before signal, per mapped asset, max 8 items ranked by recency+importance | Signals only occur inside defined NY sessions **[V]**; macro news impact concentrates in the first hours. 4 h ≈ one session length — older items belong in history views, not signal context |
| "Breaking" label | Published <60 min ago **and** first seen this poll cycle | Prevents old news reappearing as breaking on restart; matches 10 min poll granularity with margin |
| Calendar window | Events in `[signal−2h, signal+8h]`; verdict context uses importance ≥ medium only | −2 h captures just-released actuals; +8 h covers the remainder of any trading session **[V]** (`trading/sessions.py` windows ≤ ~4 h) plus overnight gap; low-importance noise excluded from AI context but still listed in UI |
| Calendar coverage honesty | If provider's last successful fetch >30 min old, events panel shows `stale` + fetch time | Mirrors `HistoricalNewsCalendar` known-at/fresh-until semantics **[V]** (`er01_policy.py:551`) without its fail-closed gating |
| News/calendar poll | Every 10 min each, offset 5 min | Calendar actuals matter most near release times; 10 min bounds staleness-vs-quota (Marketaux Standard 10k/day: ~2–6 calls/cycle ≈ 900/day max **[V]** pricing) |
| Market-data freshness | Condition snapshot usable only if `as_of_candle_utc` ≤15 min old at analysis time, else `unavailable` | M15 bucket cadence **[V]** (`stream.py`); a stale volatility reading presented as current is worse than none |
| Volatility bands | `relative_atr = ATR14(M5)/median(ATR14(M5) over trailing 100 bars)`: `<0.7 suppressed · 0.7–1.3 normal · 1.3–2.0 elevated · >2.0 abnormal` | Ratio-to-own-median is asset/session-relative — one absolute ATR threshold across gold, JPY crosses and indices would be meaningless across the 17-asset registry **[V]**; bands are starting points, recalibrated from captured distributions in Task 4 **[DECISION]** |
| Analysis cache | Per-signal: exactly one LLM call per fingerprint, ever. Context bundle: cached per (asset, 5-min bucket) for concurrent signals | Signals are fingerprint-deduped already **[V]**; 5-min bucket matches half the poll interval and prevents duplicate calls for same-asset bursts |
| Asset bulletin (Telegram) | Rebuilt when any input row changes; displayed with as-of; considered stale-displayed after 60 min | Deterministic assembly from rows already fetched — zero marginal provider cost; 60 min ≈ two poll cycles of grace |
| Queue | Bounded 64, `put_nowait`, drop-new on full with counter+event (§3) | Signal rates are session-gated and fingerprint-deduped **[V]** — sustained >64 backlogged analyses would mean days of provider outage; waiting is never acceptable (Task 1 rules) |
| Provider retries | News/calendar GETs: 1 retry after 2 s. LLM POST: **0 retries** | GETs are idempotent and cheap; LLM retries double cost and risk duplicate billed calls — a missed analysis degrades to `UNAVAILABLE`, which is acceptable by design |
| Circuit breaker | Per provider: opens after 5 consecutive failures, cools down 5 min, half-open single probe | Standard failure isolation; prevents a dead provider from consuming worker cycles every 10 min during an outage |
| Timeouts | News/calendar 10 s · LLM 15 s · worker wall-clock budget per job 45 s | Legacy inline LLM timeout was 20 s **[V]**; async path can be tighter — 15 s is >3× typical small-model latency and bounds worst-case edit delay |
| Telegram edit window | Edit attempted once, ≤10 min after send; failure is terminal for that message (dashboard authoritative) | Keeps edits temporally coupled to the alert traders are reading; avoids editing long-scrolled messages |

## 12. Cost and performance estimates

**LLM [R]:** one analysis ≈ 1,800 input + 450 output tokens (bundle-capped).
At `gpt-4o-mini` **[V]**: ≈ $0.00054/analysis → **$0.54 per 1,000 signals**.
At `gpt-5-nano` **[V]**: ≈ $0.00027 → $0.27/1,000. Even 100 signals/day =
≤$0.06/day. Asset bulletins cost no LLM calls (deterministic). Claude Haiku
5.5 at skill-cached $0.10/$0.50 **[V-ish]** ≈ $0.00040/analysis — same class.
Token counts persisted per row (§8) make actual spend observable.

**News/calendar [A pending quotes]:** Marketaux Standard $49/mo at planned
poll rates uses <10% of quota. TradingEconomics price unquoted **[A]** — Task 3
gate: obtain quote; FMP Starter $29/mo **[V]** is the priced fallback.

**Compute/DB:** polling cycles are seconds of HTTP per 10 min; worker is
otherwise idle-blocked on the queue. SQLite writes: ~1 row/analysis + batched
poll inserts — negligible against existing scanner write load on the BINTcloud
Windows host **[V]** (WAL already enabled). No Redis/Celery/external broker —
in-process `queue` + SQLite meet every requirement above (Task 1 §9 test).

## 13. Security model

- **Keys:** `.env` only (gitignored **[V]**); never in DB, logs, or APIs
  (`ai_status()` host-only pattern **[V]**). Query-string keys (Marketaux/TE/FMP
  style): URLs are never logged or persisted raw; all `error_reason` strings
  pass a redactor stripping `apikey|api_key|key|token` params and bearer
  material before storage (§8).
- **Prompt injection:** §5 delimiters + system-prompt data-only instruction +
  structured-output validation; evidence ids must resolve inside the bundle;
  verdict vocabulary is a closed enum (D4).
- **Output validation:** field caps, enum check, malformed → safe stored
  failure (§5). No output field is ever executed, templated into code, or
  passed to MT5/Telegram transports unescaped (Telegram has no markup mode
  enabled today **[V]** `disable_web_page_preview` only).
- **URL validation:** stored/displayed URLs must match `https?://`; anything
  else is kept as text, never linked.
- **Access control:** §9 matrix; admin diagnostics never mounted on client
  routes; feature-gate enforced server-side on data, per existing client
  pattern **[V]**.
- **Failure isolation:** providers, worker, and queue share no code path with
  signal generation, risk, or execution; `Executor` remains the sole
  `order_send` path **[V]** and gains no intelligence parameters.

## 14. Testing strategy (per task, offline, mocked providers — brief §9 matrix)

| Task | New tests (mocked transports/fixtures only) |
|---|---|
| 1 | This document only — contract fixtures drafted, no code |
| 2 | Provider down/disabled; malformed JSON; duplicate URL/content; stale item labelling; wrong-asset association (incl. two-currency assets); key redaction in errors; `NONE` provider end-to-end |
| 3 | Timezone conversion incl. DST edges; NULL forecast/actual never fabricated; stale-coverage labelling; revision upsert; currency→asset mapping |
| 4 | Insufficient bars → explicit unavailable; forming-bar exclusion; band boundaries; snapshot freshness gate; strategy modules import-check (no intel imports) |
| 5 | Provider down/timeout/malformed → signal+Telegram+execution unaffected **and non-blocking** (fake-clock timing assertion on `_on_signal`); prompt-injection fixture (news containing instructions); verdict enum enforcement; legacy `STRONG_BUY` output → malformed; legacy shim mapping |
| 6 | API envelope + 400/503 parity with Phase 2 tests; admin-only diagnostics (client 403/404); client feature-gate on/off; no-secret-in-response assertions |
| 7 | Page shell + access tests mirroring `test_performance_page.py`; JS wiring static checks; unavailable/stale rendering states |
| 8 | Original alert byte-identical when intelligence off; pending→edit flow with fake transport capturing `message_id`; edit failure leaves truthful message; **no second message ever sent**; channel mirror edit |
| 9 | Full-suite diff vs baseline (**2,486 passed / 122 pre-existing research failures [V]** `PHASE_2_COMPLETION.md §10`); outage-injection (all providers down, DB locked) proving deterministic pipeline green; `grep`-level isolation audits (no `order_send`, no MT5 init outside scanner) |

## 15. Exact implementation sequence for Tasks 2–9

Each task is independently reviewable, ends with its focused suites green, and
changes no behaviour outside its boundary. Commits only on explicit
authorisation (standing rule).

1. **Task 2 — News:** `market_intelligence/{contracts,asset_mapping}.py`,
   `providers/{base,none_provider,news_http}.py`, `news_items` model +
   repository methods, worker poll cycle (news only), `test_intelligence_news.py`.
   **Gate:** Marketaux licensing confirmation **[DECISION]** before any real key.
2. **Task 3 — Calendar:** `providers/calendar_http.py`, `economic_events`
   model/repo, calendar poll cycle, `test_intelligence_calendar.py`.
   **Gate:** TE quote obtained or FMP fallback chosen **[DECISION]**.
3. **Task 4 — Conditions:** `volatility.py`, stream-snapshot plumbing in
   scanner enqueue payload, `market_condition_snapshots` model/repo,
   band recalibration from captured medians, `test_intelligence_volatility.py`.
4. **Task 5 — AI engine + async move:** `providers/llm_http.py`,
   `service.py` (bundle assembly, validation, persistence, legacy shim),
   remove inline analyzer call from `scanner.py` (enqueue instead) — the one
   surgical scanner diff, gated by `test_scanner`/`test_ai`/`test_phase1_*`.
   Port/retire `ai/analyzer.py` tests. `test_intelligence_analysis.py`.
5. **Task 6 — Persistence & APIs:** remaining repository surface,
   `provider_runs`, retention purge job, §9 endpoints (admin complete;
   client endpoints behind `FEATURE_INTELLIGENCE`), `test_intelligence_api.py`.
6. **Task 7 — Dashboards:** console `/console/intelligence` + nav; client
   intelligence page + setup-detail block; `test_intelligence_pages.py`.
   **Gate:** `FEATURE_INTELLIGENCE` tiers per D-d (Premium + VIP), enforced
   server-side.
7. **Task 8 — Telegram D1:** additive `message_id` capture + `editMessageText`
   transport method (existing `format_signal_alert` untouched except the
   bulletin/pending block supplied by `service`), edit-on-completion wiring,
   `test_intelligence_telegram.py`. **Gate G4:** D-a edit spike (§4.2
   lifecycle) must pass; failure returns to operator — no follow-up fallback.
8. **Task 9 — Integrated review:** §14 matrix, baseline diff, outage drills,
   `docs/PHASE_3_COMPLETION.md`, operator runbook notes (keys, quotas,
   kill-switches). No production settings changed at any point.

New settings (Task 2+, all default-off; **not** added by Task 1):
`INTELLIGENCE_ENABLED=false`, `NEWS_PROVIDER=none`, `NEWS_API_KEY=`,
`NEWS_POLL_SECONDS=600`, `CALENDAR_PROVIDER=none`, `CALENDAR_API_KEY=`,
(existing `AI_ENABLED`/`LLM_*` retained), `INTELLIGENCE_QUEUE_MAX=64`,
`INTELLIGENCE_TELEGRAM_EDIT=true` (Task 8).

## 16. Risks (carried) and final decision record (2026-12-09)

**Risks.** (1) **Licensing is the critical path:** every free tier is
personal/dev-only **[V]**; Marketaux's own terms conflict with its paid plans
**[A]** — written confirmation gates Task 2 production enablement, and the
system must (and does, by design) run correctly with providers disabled.
(2) **Telegram edit semantics:** edits don't re-notify **[V]**; channel-edit
rights for bot posts need the Task 8 spike — mitigated by bulletin-first
design (message is truthful before any edit). (3) **Asset mis-association**
for two-currency crosses and index→USD spillover — mitigated by explicit
mapping + fixture tests. (4) **MT5-calendar temptation:** verified unavailable
in Python **[V]**; the EA-bridge workaround is deliberately deferred.
(5) **Phase 1 M1–M8 findings remain open [V]** — Phase 3 neither fixes nor
claims anything about trading approval. (6) Browser verification gap carried
from Phase 2 **[V]** unless tooling becomes available.

## 16. Final decision record (recorded 2026-12-09)

- **D-a — APPROVED (conditional).** Telegram A+B: original message sent
  immediately with deterministic market bulletin + pending AI status; the
  completed analysis edits that same message in place. **No second Telegram
  message, ever, as primary or fallback.** Condition: successful Telegram
  edit spike in Task 8 (channel-edit rights, `message_id` capture);
  failure returns to the operator — it does not silently fall back.
- **D-b — APPROVED.** Researching and obtaining written Marketaux licensing /
  redistribution clarification is authorised. This does **not** authorise any
  subscription, payment, or credential entry (§18).
- **D-c — APPROVED (conditional).** TradingEconomics is the preferred calendar
  provider, conditional on acceptable written pricing, licensing and
  redistribution terms. FMP remains the fallback candidate, subject to the
  same licensing checks.
- **D-d — APPROVED.** `FEATURE_INTELLIGENCE` proposed for **Premium and VIP**
  tiers (above Basic's monitoring-only set); authorisation enforced
  server-side on every client data route (§9), never markup-only hiding.
- **D-e — APPROVED.** Legacy `signals.ai_score` stays **NULL** for all new
  intelligence analyses. No score is fabricated or derived from the new
  verdicts (see §17 for the full compatibility mapping).
- **D-f — APPROVED (provisional).** §11 freshness, polling, timeout and
  circuit-breaker policies are provisional engineering defaults. Volatility
  bands specifically remain provisional until Task 4 distribution analysis.
  **No policy in §11 may gate, delay, or modify trade execution** — they
  bound intelligence behaviour only.

## 17. Legacy compatibility impact (resolved)

Verified consumers of the legacy `ai_*` fields **[V]** and their required
updates; the governing rule throughout: **old stored values are never
rewritten, reinterpreted, or presented as current analysis; new analyses
never fabricate legacy scores/decisions.**

**Shim mapping for NEW analyses (display-only, written by the worker via
existing `update_signal_ai`):** `ai_status`: completed→`ANALYZED`,
unavailable/timeout/malformed→`AI_UNAVAILABLE`, disabled→`DISABLED`
(unchanged vocabulary so existing badges keep working); `ai_decision`:
new verdict verbatim (`SUPPORTS|CONFLICTS|INCONCLUSIVE`); `ai_score`: **NULL
always (D-e)**; `ai_confidence`: NULL (no derived confidence); `ai_reasoning`:
the new `summary`; `ai_strengths`/`ai_risks`: bull/bear factor lists mapped
to strengths/risks respectively (display lists only). Historical rows keep
their original `STRONG_BUY`… values untouched — templates must not relabel
them (see below).

| Consumer | Today **[V]** | Required update (task) |
|---|---|---|
| Operator signals list `app/templates/signals.html:85` | Badge from `ai_status` only | None required — status vocabulary preserved by shim; optionally show verdict when present (Task 7) |
| Operator signal detail `signal_detail.html:100–104` | Badge + `score %.1f/100` when `ai_score` not none | Guard already null-safe; Task 7 adds verdict line from `intelligence_analyses` instead of score for new-schema rows; legacy rows render exactly as today |
| Client setup card API `app/client.py:248–255` (`setup_card`) | Exposes raw `ai_status/decision/score/confidence/reasoning/strengths/risks` JSON to every entitled client | Task 6: add `intelligence` object (verdict/facts/…) from new table gated by `FEATURE_INTELLIGENCE`; keep legacy keys for historical rows only — new rows expose `ai_score: null` honestly, never a derived number |
| Client setup detail `client/setup_detail.html:157–164` | Badge + score when present | Same treatment as operator detail (Task 7); null-safe already |
| Console live feed `app/api.py:_signal_json` (:317) | No AI fields at all **[V]** | Optional Task 6 addition of `verdict` (from new table) — no legacy field is added |
| `/api/status` `ai_status()` block (`api.py:965`) | Reports `enabled/model/provider_host`, no key **[V]** | Task 6: extend with intelligence provider health summary (admin-only endpoint already); shape unchanged for existing JS |
| Telegram `format_signal_alert` (`telegram.py:277–289`) | Renders legacy `ANALYZED` decision+score / unavailable / disabled lines in the original alert | TASK 8 ONLY, under D-a: the block becomes bulletin + `pending` at send time, verdict line after edit. Legacy `STRONG_*` rendering code path is retained for formatting *historical* stored signals (replays/backtests) — never applied to new analyses. Until Task 8, behaviour is byte-identical to today |
| Backtest/replay formatting & tests (`test_web.py:201`, `test_ui_markup.py:77`, `test_client_pages.py:288`, `test_database.py:176`) | Seed legacy values incl. scores | Untouched: they exercise historical-row rendering, which must keep working verbatim (§14/Task 9 regression gate) |
| `test_risk_signal.py:112` | Sets `ai_score=95` to prove risk ignores AI | Untouched; isolation invariant stands |

Net effect: no consumer ever displays a fabricated score, and a new-schema
verdict is never dressed in legacy `STRONG_BUY` language. Where a consumer
cannot distinguish schema generations from `signals` alone (templates), it
reads the verdict from `intelligence_analyses` (Tasks 6–7) rather than
inferring from `ai_*`.

## 18. Licensing, cost and activation boundaries (resolved)

Provider selection in §6 is **conditional** on four gates, none of which this
task or Tasks 2–9 may bypass silently: (1) written licensing confirmation
covering production/commercial use; (2) redistribution rights covering
dashboard display and Telegram excerpts (headline/summary/URL scope as
applicable); (3) written price/quota confirmation (TradingEconomics price is
still **[A]** unquoted); (4) production suitability (rate limits vs §11 poll
rates, timestamp accuracy). **Authorised now (D-b/D-c):** researching and
obtaining that written clarification/quote. **Not authorised by anything in
this document:** subscriptions, payments, entering credentials anywhere,
activating a provider in production, or committing spend. Until all four
gates pass for a provider, its setting stays `none` and the system runs —
by design — with that capability explicitly `UNAVAILABLE`, never faked.

## 19. Remaining risks and approval gates

**Risks** (carried from §16 analysis, unchanged): (1) licensing is the
critical path (§18) — mitigated by the disabled-by-default design;
(2) Telegram edits don't re-notify **[V]** — mitigated by bulletin-first;
(3) asset mis-association for two-currency crosses — explicit mapping +
fixtures; (4) MT5 calendar unavailable in Python **[V]** — EA bridge deferred;
(5) Phase 1 M1–M8 findings remain open **[V]** — Phase 3 claims nothing about
trading approval; (6) browser-verification gap from Phase 2 **[V]**.

**Approval gates ahead:** **G1 (Task 2)** Marketaux written licensing +
redistribution confirmation before any key entry · **G2 (Task 3)** TE written
pricing/licensing, else FMP under the same checks · **G3 (Task 5)** LLM model
spike result (quality/latency/cost on captured bundles) · **G4 (Task 8)**
Telegram edit spike pass/fail under D-a · **G5 (Task 4)** volatility-band
recalibration from captured distributions (D-f provisional → locked).
No gate may be passed by assumption; a failed gate returns to the operator.

---

*Task 1 FINALIZED 2026-12-09: architecture and decisions only. This
finalization changed documentation only (`docs/PHASE_3_TASK1_ARCHITECTURE.md`).
No Python application code, database schema, configuration, `.env`, scanner,
executor, risk, or Telegram behaviour was modified; no dependencies installed;
nothing committed, pushed, or deployed; branch unchanged. Awaiting explicit
approval before Task 2.*
