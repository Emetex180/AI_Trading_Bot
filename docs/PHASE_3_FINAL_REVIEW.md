# Phase 3 — AI Market Intelligence: Final Review (Task 9)

**Status:** Engineering-complete for the approved scope, subject to the
release gates in §10. This document is the factual record of what was
verified, what was fixed during final review, and what remains blocked.
Nothing in this review asserts trading profitability; engineering tests
cannot establish that.

- Branch: `phase-1-reliability` · HEAD at review start: `2f4f47d`
- Baseline entering Task 9: **2,683 passed / 42 failed / 1 skipped / 80 errors**
- Final full suite (Task 9): **2,690 passed / 42 failed / 1 skipped / 80 errors**

## 1. Scope and architecture reviewed

Phase 3 adds an advisory-only intelligence layer beside the unchanged
deterministic engine: news collection, economic calendar, volatility
conditions, per-signal LLM analysis, read APIs, operator/client surfaces,
retention, and Telegram A+B enrichment (bulletin + pending at send,
in-place edit at completion). Design source of truth:
`docs/PHASE_3_TASK1_ARCHITECTURE.md` (decisions D1–D6, D-a–D-f, gates
G1–G5). Hard isolation invariant throughout: intelligence never reads
into signal generation, risk, sizing, or execution; the Executor remains
the only order-submission path; `signals.ai_score` stays NULL for
new-schema analyses (D-e).

All Phase 3 work remains **uncommitted** in the working tree (no stage,
commit, push, deploy, or restart performed in any task).

## 2. Task completion matrix

| Task | Scope | Status | Evidence |
|---|---|---|---|
| 0 | Read-only architecture audit | Complete | Audit report against 11-section brief |
| 1 | Architecture + provider selection | Complete (approved D1–D6, D-a–D-f) | `docs/PHASE_3_TASK1_ARCHITECTURE.md` |
| 2 | News intelligence (Marketaux adapter, dedup, persistence) | Complete; **G1 licensing gate open** | `test_intelligence_news.py` |
| 3 | Economic calendar (TradingEconomics adapter, revision-safe) | Complete; **G2 gate open** | `test_intelligence_calendar.py` |
| 4 | Volatility (ATR14 M5 ÷ trailing-100 median, provisional bands) | Complete; **G5 recalibration open** | `test_intelligence_volatility.py` |
| 5 | AI analysis engine (async, verdicts, validation, shim) | Complete after audit fixes M-1–M-3 | `test_intelligence_analysis.py` |
| 6 | Intelligence APIs + retention | Complete; provider_runs period unapproved (indefinite default) | `test_intelligence_api.py`, `test_intelligence_retention.py` |
| 7 | Operator console + client portal | Complete | `test_intelligence_pages.py` |
| 8 | Telegram A+B (bulletin/pending/edit, journal) | Complete (mock-verified); **G4 live spike unverified** | `test_intelligence_telegram.py` |
| 9 | Integrated testing + this review | Complete | `test_intelligence_integration.py`, §8 below |

## 3. Integrated pipeline results

Verified end-to-end with fakes (`test_intelligence_integration.py`):
scanner step (intelligence on) → alert with Pending + journal line →
analysis worker ingest/claim → LLM-mocked analysis citing stored news →
in-place edit of both destinations → row `telegram_edit_status=edited`,
exactly one edit per destination, zero second messages, execution record
unaffected. Intelligence-disabled path: legacy alert bytes, no journal
file, no enqueue, execution unchanged. Restart recovery: journal replay
recreates queued rows and completes terminal edits exactly once across
duplicate deliveries and worker instances. JobManager lifecycle: exactly
one news/calendar/analysis/retention thread set under the lease, re-start
is a no-op, shared stop joins all (no duplicate workers in web process —
retention/pollers exist only in `JobManager._start_intelligence_worker`).

## 4. Model 1/2/3 and shared-path regression results

Model 1 scanner, Model 2 production scanner paths, Model 3, shared
executor, live execution, auto-trading, risk, and Telegram suites were run
in Tasks 5–9 regression batches (all passing; counts in the Task 9 report).
No strategy, risk, session, geometry, or execution code was modified by
Phase 3 except the approved scanner hand-off (inline AI call replaced by
non-blocking enqueue + journal, Task 5/8 boundary).

## 5. Worker lifecycle and recovery results

- Single lease-owned thread set; clean shutdown via shared stop event.
- Claim guard (`queued|timeout|unavailable → running`, atomic) prevents
  double-processing; 15-minute expired-claim reset + sweep re-enqueue
  (including stranded `queued` rows, audit M-1 fix) prevents stranding.
- Transient provider failures retry via sweep after a 1-hour age gate
  (M-3 fix); deterministic outcomes never re-claim.
- Queue overflow: bounded 64, scanner never blocks; drops counted and
  persisted asynchronously; restart sweep recovers within 24h.
- Retention: batched, idempotent, referenced-evidence preserving (§8 of
  Task 6 report); runs only on the lease-owned thread.

## 6. Telegram G4 status — BLOCKED / UNVERIFIED

**G4 is not verified.** Configuration inspection (values never printed):
`TELEGRAM_ENABLED=true`, bot token configured, primary chat configured,
channel configured, `INTELLIGENCE_ENABLED=false`,
`AI_ENABLED=false`. No message may be sent without explicit operator
approval for a live test, and none was given for Task 9; therefore no
live send/edit was attempted and **no live success is claimed**.
Mocked verification is complete: ID capture (both destinations),
editMessageText parsing (`not modified`, 429 `retry_after`, errors),
once-plus-429-retry policy, journal durability/replay/rotation,
duplicate suppression (Task 8 suite, 19 tests).

**Safety change made in Task 9:** `INTELLIGENCE_TELEGRAM_EDIT` default
changed `true → false` (config + `.env.example`; `.env` does not override
it) so production editing cannot activate before G4 passes.

### Safe one-off G4 procedure (operator-run, requires explicit approval)

1. Point the bot at a **dedicated test chat** (and, if mirroring is to be
   verified, a test channel where the bot is an admin with edit rights).
   Never a production trading chat for the first run.
2. Set `INTELLIGENCE_ENABLED=true`, `AI_ENABLED=true` with the test LLM
   key, `INTELLIGENCE_TELEGRAM_EDIT=true` in the *test* environment only.
3. Generate exactly one demo signal (no real-money account). Observe:
   alert arrives immediately with bulletin + `AI analysis: Pending`;
   note its message ID in `data/intelligence_outbox.jsonl`.
4. Wait for analysis completion; verify the **same** message (same ID)
   now shows the verdict — and that **no second message** arrived.
5. Verify DB: `telegram_edit_status='edited'`, `telegram_edited_at_utc`
   set, `provider_runs(kind='telegram_edit', ok=true)` rows for both
   destinations.
6. Negative control: remove the bot's edit permission in the test
   channel; trigger one more analysis; verify status `failed` is
   recorded, the original message is unchanged, and no replacement
   message is sent.
7. Record results against G4; only then consider flipping
   `INTELLIGENCE_TELEGRAM_EDIT=true` in production configuration.

## 7. Durability limitations (accepted, documented)

- **Response→append crash window:** process death or power loss between
  Telegram's response and the journal append (no fsync by design) loses
  that message ID permanently → `skipped_no_message_id`; the alert keeps
  its truthful bulletin+pending text and the dashboard row carries the
  analysis. No recovery is claimed for this window (Bot API cannot
  recover a bot's own post IDs).
- Journal append is synchronous local file I/O on the scanner thread
  (typically sub-ms; a pathological disk stall is not interruptible) —
  the explicit trade-off recorded in architecture §4.2.
- Queue-saturated drops leave Pending until a restart sweep recovers
  the signal (24h window); archived journals accumulate per rotation
  (tiny lines; operator retention).

## 8. Security and entitlement review

- APIs: admin-only diagnostics; Premium/VIP `FEATURE_INTELLIGENCE`
  enforced server-side (401/403 JSON, expiry honoured); client
  serializers exclude provider diagnostics, error reasons, tokens,
  latencies and internal detail; keys never leave config (status
  endpoint reports booleans/hosts only); all parameters validated and
  bounded; no raw provider payloads exposed.
- **Task 9 fixes (verified defects):** provider-supplied URLs were
  accepted without scheme checks and rendered as anchors in the console,
  portal JS and setup-detail — a `javascript:` URL would execute on
  click. Fixed at ingestion (`news_http` rejects non-http(s)), in
  `intelligence.js` (`safeUrl` allowlist), and in `setup_detail.html`
  (scheme-conditional anchor), each with regression tests.
- Edited-message text now includes attributed evidence labels (was IDs
  only); plain-text transport (no parse_mode) makes markup injection
  inert; bot token redacted from edit diagnostics; no token/key logging
  found in new code (grep-verified).
- No intelligence component can submit orders or alter risk settings
  (source scans + isolation tests across Tasks 5–9).

## 9. Full-suite comparison and known baseline failures

**2,690 passed / 42 failed / 1 skipped / 80 errors** (895s) vs the Task 8
baseline of 2,683/42/1/80 — delta exactly +7 (the Task 9 integration
tests in `test_intelligence_integration.py`). Verified on this run: all
42 FAILED entries are in `test_model2_*` research files (0 outside
Model 2), and all 80 ERRORs are in
`test_model2_historical_preparation.py` — identical to baseline.

## 10. Remaining risks and release blockers

1. **Phase 1 release gate — NOT CLEARED.** Per `docs/PHASE_1_REVIEW.md`,
   Phase 1 is explicitly *not approved for trading-enabled validation,
   including on demo, or for deployment*; findings **M1–M8 remain open**
   (collectively: request-build capacity holds, risk-read rollback,
   reconciliation gaps, pending-preview crowding, wrong-process risk
   reporting, stale connection evidence, Model 2 quote-availability
   health). Phase 3 completion does **not** change that status, and this
   review makes no trading-readiness claim.
2. **G1** Marketaux written licensing/redistribution — open; provider
   stays `none` until confirmed.
3. **G2** TradingEconomics pricing/licensing (FMP fallback candidate
   only) — open.
4. **G3** LLM model spike — open; no live LLM behaviour is verified.
5. **G4** Telegram live-edit verification — BLOCKED/UNVERIFIED (§6);
   `INTELLIGENCE_TELEGRAM_EDIT` now defaults off until it passes.
6. **G5** Volatility band recalibration on genuine per-asset history —
   bands remain provisional (Task 4 evidence was XAUUSD-only).
7. `provider_runs` retention period unapproved (indefinite default;
   90d proposed). LOW-1…LOW-4 from the Task 5 audit remain documented
   non-blockers.
8. Browser-level JS execution is verified by source/contract tests and
   Flask test-client rendering, not a live browser (environment gap,
   carried from Phase 2).

## 11. Production-readiness conclusion

**Phase 3 engineering is complete within its approved scope and is safe
to keep disabled-by-default.** It is **not** production-ready to enable:
provider licensing (G1/G2), LLM validation (G3), live Telegram edit
verification (G4), and the pre-existing Phase 1 release gate (M1–M8)
all remain open. With `INTELLIGENCE_ENABLED=false` (current production
configuration), behaviour is byte-identical to pre-Phase-3.

## 12. Recommended next steps

1. Operator decision on G1/G2 licensing engagement (no keys before
   written terms), then G3 model spike against the Task 5 contracts.
2. Run the §6 G4 procedure in a test chat; only then enable
   `INTELLIGENCE_TELEGRAM_EDIT` deliberately.
3. Decide the `provider_runs` retention period (proposed 90d).
4. Address Phase 1 M1–M8 under their own approvals before any
   trading-enabled validation is considered — Phase 3 provides no
   shortcut around that gate.
5. Commit the accumulated Phase 2/3 working tree when the operator is
   ready (no commit was made during Tasks 1–9).
