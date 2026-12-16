# Phase 4 — Component A3: reconciliation integrity, historical evidence and broker path accuracy

Status: implemented, not committed, not deployed, capture **disabled by
default**, no production database touched. A1/A2 structures are preserved;
A3 adds columns and behaviour, never rewrites a finalized result.

## What changed

| File | Change |
| --- | --- |
| `database/models.py` | `TradeOutcome` gains the verified broker clock basis (`broker_offset_hours`, `broker_offset_source`), distinct fill instants (`entry_fill_time_utc`, `exit_fill_time_utc`), the path boundary/checkpoint fields (`path_first_bar_utc`, `path_reason`) and the broker raw-bar history (`path_json`) |
| `database/repository.py` | the same seven columns declared additively (`_ADDED_COLUMNS`) for idempotent schema upgrades |
| `trading/outcomes.py` | verified broker msc→UTC conversion, fill-time anchoring and order-time validation, close-based bar eligibility, first/last expected bars, path reasons, post-exit bar correction at finalization, anchor refresh for unobserved OPEN rows, paper boundary checks |
| `trading/reconciliation_audit.py` | **new**: read-only discrepancy audit and strict historical backfill (dry run by default) |
| `tests/test_phase4_a3_broker_path.py` | **new**: 16 deterministic broker path/conversion tests |
| `tests/test_phase4_a3_audit.py` | **new**: 24 deterministic audit/backfill tests |

No strategy, liquidity-purge, CISD, FVG, entry-generation, SL/TP/RR, executor,
risk, scanner, reconciliation-writer, intelligence or notification code was
changed. No CLI exposes the backfill's write path.

## Broker fill-time anchoring

A broker deal's `broker_time_msc` is an epoch whose **calendar value is the
server wall clock**. `broker_msc_to_utc` reads it back through
`time_utils.utc_epoch_to_naive` (never `datetime.fromtimestamp` on the host
zone) and subtracts the server offset.

A UTC fill instant is produced **only** when the offset is verified:
`MT5_SERVER_UTC_OFFSET` pinned by the operator (`configured`) or measured from
the live terminal (`measured`). The unverified fallback never anchors a
measurement. The offset value and its source are stored on the outcome, so the
conversion is auditable after the fact. When no verified offset exists:

* `entry_fill_time_utc`/`exit_fill_time_utc` stay NULL;
* the row gets `path_reason = unverified_broker_offset`;
* no candle is applied to a broker path (signal time is never substituted);
* the raw `*_fill_msc` values and the signal/order times remain untouched.

A converted entry fill earlier than the application's `order_time_utc` by more
than 5 seconds is refused (`entry_fill_before_order`): a fill before its order
is a contradiction, and a stale offset is the realistic cause. Exit earlier
than entry is refused the same way (`exit_fill_before_entry`).

### Distinct times kept distinct

| Column | Meaning |
| --- | --- |
| `entry_time_utc` | the signal's own entry time — never overwritten |
| `order_time_utc` | when the application requested the order |
| `entry_fill_time_utc` | verified UTC instant of the actual (VWAP) opening fills |
| `exit_fill_time_utc` | verified UTC instant of the last closing deal |
| `entry_fill_msc`, `exit_fill_msc` | raw broker clocks, retained unconverted |

## First and last eligible candle

A bar `t` covers `[t, t+1 min)`. It is eligible when its **close** is after
the entry fill and at or before the exit fill:

* first eligible = `floor(entry_fill)` — the bar closing one minute after the
  fill. A fill at 10:30:00 excludes the 10:29 bar (closing exactly at the
  fill) and starts at 10:30; a fill at 10:30:20 also starts at 10:30, the bar
  that closes at 10:31. Every candle that closed at or before the fill is
  therefore excluded.
* last eligible = `floor(exit_fill − 1 min)` — the last bar closing at or
  before the actual close. A close at 10:35:30 ends with the 10:34 bar
  (closing 10:35); the 10:35 bar closes at 10:36 and is excluded.

Finalization replays the retained `path_json` history under these boundaries,
so a bar observed between the real exit and its detection is **dropped**, not
counted. A `COMPLETE` broker path requires both verified fill instants, the
expected first and last bars applied, and no missing minute between them.
Anything else is `INCOMPLETE` with a `path_reason`:

| Reason | Meaning |
| --- | --- |
| `complete` | all expected closed bars observed |
| `missing_bars` | a minute (including a late start) was absent |
| `missing_last_bar` | the expected final bar was not observed |
| `no_eligible_bars` | no full M1 bar fit between the fills |
| `unverified_broker_offset` | no established clock basis |
| `missing_entry_fill` / `missing_exit_fill` | the deal clock was absent |
| `entry_fill_before_order` / `exit_fill_before_entry` | contradictory conversion |
| `historical_backfill` | the outcome was created after the fact |
| `unanchored_legacy_path` | an A2-era path measured from an unverified clock; kept, never relabelled complete |

Paper paths keep `entry_time + 1 min` as their first bar (the settlement rule)
and the settlement bar as the last; the same completeness rule applies. A
paper path that starts late is `INCOMPLETE/missing_bars`.

### Re-anchoring and immutability

* An OPEN broker row created while the offset was unverified is anchored on
  its actual fill once a verified offset exists — **only while it has applied
  no bars** (`path_bars == 0`).
* A row that already tracked bars is never rewritten and never marked
  complete if its anchor is absent; it is marked
  `INCOMPLETE/unanchored_legacy_path`.
* A `CLOSED` outcome is skipped by every later sync: finalized MFE/MAE, R and
  P&L are never silently rewritten.

## Reconciliation integrity audit

`audit_reconciliation(repo)` is strictly read-only. It rebuilds
`broker_position_evidence` (the same Phase 2 validator capture uses), reads
the persisted positions/submissions and outcome rows, and reports findings
with `classification`, `reason`, `account_key`, `position_identifier`,
`trade_id` and the evidence behind them.

| Classification | Detected when |
| --- | --- |
| `confirmed_position_without_outcome` | a clean, uniquely linked OPEN position with proven opening fills has no outcome |
| `closed_trade_without_outcome` | a verified broker closure has no outcome |
| `outcome_not_finalized_for_verified_close` | a verified closure exists but its outcome is still OPEN |
| `closed_outcome_contradicted` | the current evidence shows the position open, fields disagree with the verified closure, or the closure is contradicted |
| `open_outcome_without_position` | an OPEN outcome has no confirmed position observation |
| `outcome_ambiguous_linkage` | an outcome's position has multiple links / conflicting claims / a missing linked trade |
| `position_linkage_ambiguous` | an unlinked or multi-linked position with no outcome to attribute |
| `closure_evidence_incomplete` | a CLOSED observation cannot prove its closure (partial close, missing opening deals, missing signal) while an outcome claims CLOSED |
| `submission_link_inconsistency` | a filled submission without a trade, one trade with several submission references, a missing linked submission, or a missing linked trade |
| `duplicate_or_conflicting_deals` | a duplicate ticket with different facts, one ticket on both sides, a mismatched position, or a closing deal absent from the deal list |
| `outcome_field_evidence_incomplete` | missing broker fill fields, or a finalized outcome whose path is still OPEN |
| `outcome_missing_trade_or_signal` | the outcome has no trade reference, or its trade/signal row is missing |

## Historical backfill

`backfill_historical_outcomes(repo, apply=False)` — **dry run by default**.
The audit and the full plan are computed first; with `apply=False` nothing is
staged or committed. With `apply=True` it writes exactly the planned rows
through the same constructors and finalizers live capture uses, and commits
once.

Eligible sources, and nothing else:

* **paper**: an attempt recorded by a Model 2/3 paper executor whose stored
  trade is settled `WIN`/`LOSS` with a finite exit price, an exit time, a
  P&L, and a valid entry/SL geometry, plus its stored signal;
* **broker closure**: `item.fills is not None` — the Phase 2 validator proved
  a uniquely linked, issue-free closure from persisted deals;
* **broker open**: a clean, uniquely linked OPEN position whose persisted
  opening deals prove an exact VWAP, for a `SENT`/`FAILED` non-paper attempt.

Everything else is skipped with an explicit reason: `already_recorded`,
`not_settled`, `incomplete_settlement`, `invalid_trade_geometry`,
`signal_missing`, `trade_missing`, `ambiguous_linkage`,
`incomplete_evidence`, `position_has_issues`, `closure_not_verified`,
`not_an_execution_attempt`, `evidence_changed`.

Guarantees:

* no price, volume, P&L or timestamp is manufactured — every value is copied
  from the stored trade or the verified deal evidence;
* no accepted submission is treated as a position; positions are the only
  source;
* a CLOSED row is created only from a verified closure;
* model attribution is copied from `Signal.model`; an empty model stays empty
  (`""`), never a guessed default;
* backfilled closed paths are `INCOMPLETE/historical_backfill` — broker and
  paper alike — because no bar history was observed;
* a second run is idempotent: each written row makes its trade
  `already_recorded`.

`BackfillReport.as_dict()` carries the counts required for review:
`eligible`, `backfilled`, `skipped`, `ambiguous`, `contradictory`,
`incomplete`, `broker_outcomes_requiring_investigation`, the per-reason skip
counts, the per-item plan and the embedded audit.

## Task 1 follow-up corrections

The integration review produced a narrow follow-up, implemented without changing
the A1–A3 architecture:

* **Audit coverage (F1).** An OPEN outcome whose linked position is CLOSED but
  not verifiably closed is now reported
  (`open_outcome_for_unverified_closure`, classified as
  `closure_evidence_incomplete` or `outcome_ambiguous_linkage`). An OPEN broker
  outcome without a verified entry-fill anchor is reported as
  `outcome_field_evidence_incomplete/entry_fill_not_anchored`.
* **Duplicate OPEN claims (F2).** `sync_broker_outcomes` builds the set of
  evidenced claims per trade (verified closures plus confirmed opens). More
  than one distinct claim is ambiguous: nothing is created from either, an
  existing OPEN row is held with `path_reason=ambiguous_broker_claims`, its
  entry and identity are never overwritten by the other claimant, and the
  tracker stops advancing it. When the competing claim disappears and the
  surviving claim is the position the row already names (and no bars were
  measured), the hold clears. The audit reports `multiple_broker_claims`.
* **Capture-failure logging (F3).** A capture failure is logged on an
  independent session; it can no longer commit the caller's pending work. If
  the database itself is unavailable or locked, the warning falls back to the
  process log.
* **Broker bar indexing (F4).** Broker minutes are counted from the entry
  fill's minute, so the first eligible bar is index 0; the actual fill instant
  still bounds eligibility and completeness.
* **Classification and counting (F5/F10).** A paper-reason attempt never
  becomes a broker outcome, in live sync or in the backfill plan. The backfill
  plans a verified closure in preference to an open claim and never plans one
  trade twice (`already_planned`), so dry-run eligibility counts unique trades.
* **Timestamp consistency (F6).** The audit reports a broker outcome whose
  `exit_time_utc` and `exit_fill_time_utc` disagree
  (`exit_time_mismatch`).
* **Documentation (F9).** The backtest-excursion and `TradeOutcome` model
  comments now describe the A2/A3 behaviour.

Regression tests live in `tests/test_phase4_task1_followup.py` and the new
runner-level test in `tests/test_runner.py`.

## Safety

* `TRADE_OUTCOME_CAPTURE_ENABLED` remains `false`; `.env` is unchanged.
* No production database migration, write, backfill or restart was performed.
  The backfill was exercised only on temporary fixture databases, and its
  write path is not exposed by any CLI.
* No MT5 connection is opened. No terminal is competed for.
* No new external API or paid service is used.
* No strategy, execution, risk, scanner, reconciliation-writer or Phase 3 code
  is modified; Q03/Q11 holds are untouched.

## Tests

`tests/test_phase4_a3_broker_path.py` (16) covers: msc→UTC conversion and
offset sources; unverified offsets never anchoring; entry-before-order
refusal; long/short independence; first-eligible-bar boundaries at :00/:20/:59;
post-exit bars dropped at finalization with `COMPLETE`; missing exit stamp,
missing bar, late start and no-history paths staying `INCOMPLETE`; re-anchoring
once and freezing afterwards; legacy A2 tracking marked but not rewritten;
finalized rows never revisited; paper complete vs late-start paths.

`tests/test_phase4_a3_audit.py` (24) covers every audit classification, the
audit's read-only behaviour, dry-run no-write behaviour, paper and broker
backfill content, OPEN anchor backfill, idempotency, ambiguous/incomplete/
unsettled/unproven refusals with reasons, no invented attribution, the
investigation count and JSON serialisation.

## Verification and rollback

* Full suite compared with the pre-A3 baseline (2749 passed / 42 failed /
  80 errors / 1 skipped, 122 known failing nodes): the same 122 nodes only.
* Schema upgrade on a temporary copy of the production database with
  `ensure_schema` run twice; the production file's mtime and the `.env` mtime
  are unchanged.
* Rollback: revert the A3 columns in `database/models.py` /
  `database/repository.py` and the A3 additions in `trading/outcomes.py`; the
  new module and tests can be deleted. A1/A2 behaviour and rows are preserved.
  Dropping the seven additive columns is possible on SQLite but not required —
  all are nullable/defaulted, so leaving them costs nothing.

## Known limitations

* When the exit deal carries no usable clock, bars observed between the real
  exit and detection cannot be clipped; the path is explicitly
  `INCOMPLETE/missing_exit_fill` and its MFE/MAE are an over-inclusive bound,
  never labelled complete.
* The broker offset is not persisted historically per deal by Phase 1. An
  offset that changed between the fill and the audit cannot be detected; the
  stored `broker_offset_hours`/`source` record what was used, and the
  order-time sanity check refuses the clearest stale-offset case.
* Historical fills whose broker offset was never verified remain
  unanchorable; no timestamp is invented for them.
