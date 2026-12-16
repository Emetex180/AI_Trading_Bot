"""Phase 4 A3: reconciliation integrity audit and strict historical backfill.

Two read-first operations live here, and neither touches the live path:

* :func:`audit_reconciliation` compares the persisted Phase 1 evidence
  (position/submission observations) with the Phase 4 outcome rows and
  reports every discrepancy it can prove from stored facts. It never writes.
* :func:`backfill_historical_outcomes` plans outcome rows that the persisted
  evidence *fully* supports and, only when explicitly asked with
  ``apply=True``, writes them. The default is a dry run. Only trades of paper
  attempts and verified broker closures/openings are eligible; a missing
  fact makes the item skipped with a reason instead of an invented row, and
  model attribution is copied from the stored signal — never inferred.

Production safety
-----------------
Nothing here connects to MT5, reads a candle, or converts a broker timestamp
without a verified offset. The audit and the default dry run are read-only;
``apply=True`` exists for fixture tests and approved offline maintenance and
is deliberately not exposed by any CLI flag.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Iterable

from . import intelligence as intel
from . import outcomes as oc

__all__ = [
    "CLASSIFICATIONS", "Finding", "AuditReport", "audit_reconciliation",
    "BackfillItem", "BackfillReport", "backfill_historical_outcomes",
]

# --------------------------------------------------------------------------- #
# Audit
# --------------------------------------------------------------------------- #
#: Every discrepancy class the audit can raise. Names are stable: they are the
#: report's vocabulary, not messages.
CLASSIFICATIONS = (
    "confirmed_position_without_outcome",
    "closed_trade_without_outcome",
    "outcome_not_finalized_for_verified_close",
    "closed_outcome_contradicted",
    "open_outcome_without_position",
    "outcome_ambiguous_linkage",
    "position_linkage_ambiguous",
    "closure_evidence_incomplete",
    "submission_link_inconsistency",
    "duplicate_or_conflicting_deals",
    "outcome_field_evidence_incomplete",
    "outcome_missing_trade_or_signal",
)

#: Evidence reasons that mean "cannot decide" (ambiguous) rather than
#: "decided there is a contradiction".
_AMBIGUOUS_REASONS = {
    "position_not_linked", "position_multiple_links",
    "duplicate_broker_record", "linked_trade_missing",
}
#: Evidence reasons that mean the closure evidence is incomplete.
_INCOMPLETE_REASONS = {
    "partial_close_evidence_incomplete", "opening_deals_missing",
    "linked_signal_missing", "position_history_incomplete",
}

_PRICE_EPS = 1e-9


@dataclass(frozen=True)
class Finding:
    """One provable discrepancy, with the reference needed to investigate it."""

    classification: str
    reason: str
    account_key: str = ""
    position_identifier: str = ""
    trade_id: int | None = None
    evidence: dict = field(default_factory=dict, compare=False)

    def as_dict(self) -> dict:
        return {
            "classification": self.classification,
            "reason": self.reason,
            "account_key": self.account_key or None,
            "position_identifier": self.position_identifier or None,
            "trade_id": self.trade_id,
            "evidence": self.evidence,
        }


@dataclass
class AuditReport:
    findings: list[Finding]
    counts: dict[str, int]
    scanned: dict[str, int]

    @property
    def ok(self) -> bool:
        return not self.findings

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "counts": dict(sorted(self.counts.items())),
            "scanned": self.scanned,
            "findings": [finding.as_dict() for finding in self.findings],
        }


def _fill_msc(fills, *, last: bool = False) -> int | None:
    values = [int(fill["broker_time_msc"]) for fill in fills or ()
              if isinstance(fill, dict)
              and isinstance(fill.get("broker_time_msc"), int)]
    if not values:
        return None
    return max(values) if last else min(values)


def _json_safe(value):
    try:
        json.dumps(value, allow_nan=False)
        return value
    except (TypeError, ValueError):
        return str(value)


def _counts(findings: Iterable[Finding]) -> dict[str, int]:
    counts = {name: 0 for name in CLASSIFICATIONS}
    for finding in findings:
        counts[finding.classification] = counts.get(finding.classification, 0) + 1
    return counts


def _outcome_field_problems(row, fills) -> list[str]:
    """Which stored fields a verified closure contradicts or leaves empty."""
    problems: list[str] = []
    if row.direction != fills.record.direction:
        problems.append("direction_mismatch")
    if row.entry is None or abs(float(row.entry) - fills.entry_vwap) > _PRICE_EPS:
        problems.append("entry_mismatch")
    if row.exit_price is None \
            or abs(float(row.exit_price) - fills.exit_vwap) > _PRICE_EPS:
        problems.append("exit_price_mismatch")
    if row.pnl_r is None or abs(float(row.pnl_r) - float(fills.record.pnl_r)) > _PRICE_EPS:
        problems.append("pnl_r_mismatch")
    if row.entry_fill_msc != _fill_msc(fills.entry_fills):
        problems.append("entry_fill_msc_mismatch")
    if row.exit_fill_msc != _fill_msc(fills.exit_fills, last=True):
        problems.append("exit_fill_msc_mismatch")
    if row.entry_fill_time_utc is not None and row.entry_fill_msc is not None \
            and row.broker_offset_hours is None:
        problems.append("fill_time_without_offset_basis")
    return problems


def _audit_deals(position_rows) -> list[Finding]:
    """Duplicate, conflicting or internally inconsistent persisted deal sets."""
    findings: list[Finding] = []
    for row in position_rows:
        details = row.details or {}
        deals = details.get("deals")
        if not isinstance(deals, list) or not deals:
            continue
        ident = str(row.record_key)
        by_ticket: dict[str, list[str]] = {}
        side_by_ticket: dict[str, set] = {}
        for deal in deals:
            if not isinstance(deal, dict):
                findings.append(Finding(
                    "duplicate_or_conflicting_deals", "deal_not_an_object",
                    row.account_key, ident, evidence={"deal": _json_safe(deal)}))
                continue
            if str(deal.get("position")) != ident:
                findings.append(Finding(
                    "duplicate_or_conflicting_deals", "deal_position_mismatch",
                    row.account_key, ident,
                    evidence={"ticket": deal.get("ticket"),
                              "position": _json_safe(deal.get("position"))}))
            ticket = str(deal.get("ticket"))
            try:
                payload = json.dumps(deal, sort_keys=True, default=str,
                                     allow_nan=False)
            except (TypeError, ValueError):
                payload = repr(_json_safe(deal))
            by_ticket.setdefault(ticket, []).append(payload)
            side_by_ticket.setdefault(ticket, set()).add(deal.get("entry"))
        for ticket, payloads in by_ticket.items():
            if len(payloads) > 1:
                reason = "conflicting_duplicate_ticket" \
                    if len(set(payloads)) > 1 else "duplicate_ticket"
                findings.append(Finding(
                    "duplicate_or_conflicting_deals", reason,
                    row.account_key, ident,
                    evidence={"ticket": ticket, "occurrences": len(payloads)}))
        for ticket, sides in side_by_ticket.items():
            if len(sides) > 1:
                findings.append(Finding(
                    "duplicate_or_conflicting_deals",
                    "ticket_on_both_sides", row.account_key, ident,
                    evidence={"ticket": ticket,
                              "entries": sorted(str(s) for s in sides)}))
        closing = details.get("closing_deal")
        if isinstance(closing, dict) and closing.get("ticket") is not None:
            ticket = str(closing["ticket"])
            if ticket not in by_ticket:
                findings.append(Finding(
                    "duplicate_or_conflicting_deals",
                    "closing_deal_not_in_deals", row.account_key, ident,
                    evidence={"ticket": ticket}))
    return findings


def _audit_submissions(repo, submissions) -> tuple[list[Finding], set[str]]:
    findings: list[Finding] = []
    references_by_trade: dict[int, list[str]] = {}
    for row in submissions:
        details = row.details or {}
        trade_id = details.get("trade_id")
        state = details.get("state") or ""
        if trade_id is None:
            if details.get("deals") or state in ("FILLED", "PARTIAL"):
                findings.append(Finding(
                    "submission_link_inconsistency",
                    "filled_submission_without_trade", row.account_key,
                    evidence={"reference": row.record_key, "state": state,
                              "deal_count": len(details.get("deals") or [])}))
        else:
            references_by_trade.setdefault(int(trade_id), []).append(row.record_key)
    if references_by_trade:
        trades = repo.trades_by_ids(list(references_by_trade))
        for trade_id, references in references_by_trade.items():
            if trade_id not in trades:
                for reference in references:
                    findings.append(Finding(
                        "submission_link_inconsistency",
                        "linked_trade_missing",
                        trade_id=trade_id,
                        evidence={"reference": reference}))
            if len(references) > 1:
                findings.append(Finding(
                    "submission_link_inconsistency",
                    "multiple_submissions_for_trade", trade_id=trade_id,
                    evidence={"references": sorted(references)}))
    return findings, {row.record_key for row in submissions}


def audit_reconciliation(repo) -> AuditReport:
    """Read-only comparison of persisted broker evidence against outcomes.

    Nothing is written and nothing is inferred: every finding names a stored
    row (position identifier, submission reference, or outcome trade id), a
    reason code, and the facts behind it. A position whose evidence is
    ambiguous is reported as ambiguous; it is never silently assigned a trade.
    """
    position_rows = repo.all_broker_observations(kind="position")
    submission_rows = repo.all_broker_observations(kind="submission")
    evidence = intel.broker_position_evidence(repo)
    outcomes = list(repo.trade_outcomes(environment=intel.ENV_BROKER))
    outcomes_by_trade = {row.trade_id: row for row in outcomes
                         if row.trade_id is not None}

    trade_ids = {item.trade_id for item in evidence if item.trade_id is not None}
    trade_ids |= {row.trade_id for row in outcomes if row.trade_id is not None}
    trades = repo.trades_by_ids([tid for tid in trade_ids if tid is not None])
    signals = repo.signals_by_ids(
        [t.signal_id for t in trades.values() if t.signal_id is not None])

    findings: list[Finding] = []

    def add(classification, reason, *, account="", position="", trade_id=None,
            evidence_facts=None):
        findings.append(Finding(classification, reason, account, position,
                                trade_id, _json_safe(evidence_facts or {})))

    # ---- outcome rows: linkage and field integrity ----------------------- #
    for row in outcomes:
        trade = trades.get(row.trade_id) if row.trade_id is not None else None
        signal = signals.get(trade.signal_id) \
            if trade is not None and trade.signal_id is not None else None
        if row.trade_id is None or trade is None:
            add("outcome_missing_trade_or_signal",
                "trade_missing" if row.trade_id is not None else "no_trade_reference",
                trade_id=row.trade_id,
                evidence_facts={"outcome_id": row.id, "state": row.state})
        elif signal is None:
            add("outcome_missing_trade_or_signal", "signal_missing",
                trade_id=row.trade_id,
                evidence_facts={"outcome_id": row.id, "state": row.state})
        if row.state == oc.STATE_CLOSED and row.path_status == oc.PATH_OPEN:
            add("outcome_field_evidence_incomplete", "finalized_path_still_open",
                trade_id=row.trade_id,
                evidence_facts={"outcome_id": row.id})
        if row.state == oc.STATE_CLOSED and row.environment == intel.ENV_BROKER:
            missing = []
            if row.entry_fill_time_utc is None:
                missing.append("entry_fill_time_utc")
            if row.exit_fill_time_utc is None:
                missing.append("exit_fill_time_utc")
            if row.entry_fill_msc is None:
                missing.append("entry_fill_msc")
            if row.exit_fill_msc is None:
                missing.append("exit_fill_msc")
            if missing:
                add("outcome_field_evidence_incomplete", "broker_fill_fields_missing",
                    trade_id=row.trade_id,
                    evidence_facts={"outcome_id": row.id, "missing": missing,
                                    "path_reason": row.path_reason,
                                    "offset_source": row.broker_offset_source})
        if row.state == oc.STATE_OPEN and row.environment == intel.ENV_BROKER:
            # An OPEN broker row that could not be anchored on an actual fill
            # is not wrong, but it is unfinished evidence an operator should
            # be able to see (most often: no verified server offset yet).
            missing = []
            if row.entry_fill_msc is None:
                missing.append("entry_fill_msc")
            if row.entry_fill_time_utc is None:
                missing.append("entry_fill_time_utc")
            if row.broker_offset_hours is None:
                missing.append("broker_offset_hours")
            if missing:
                add("outcome_field_evidence_incomplete",
                    "entry_fill_not_anchored", trade_id=row.trade_id,
                    evidence_facts={"outcome_id": row.id, "state": row.state,
                                    "missing": missing,
                                    "path_reason": row.path_reason,
                                    "offset_source": row.broker_offset_source})
        if row.environment == intel.ENV_BROKER \
                and row.exit_time_utc is not None \
                and row.exit_fill_time_utc is not None \
                and row.exit_time_utc != row.exit_fill_time_utc:
            add("outcome_field_evidence_incomplete", "exit_time_mismatch",
                trade_id=row.trade_id,
                evidence_facts={"outcome_id": row.id,
                                "exit_time_utc": row.exit_time_utc.isoformat(),
                                "exit_fill_time_utc":
                                    row.exit_fill_time_utc.isoformat()})

    # ---- positions ------------------------------------------------------- #
    seen_open_trades: set[int] = set()
    for item in evidence:
        row = outcomes_by_trade.get(item.trade_id)
        trade = trades.get(item.trade_id) if item.trade_id is not None else None
        base = {"state": item.state, "reason": item.reason,
                "references": list(item.references)}
        if item.fills is not None:
            if row is None:
                add("closed_trade_without_outcome", "verified_closure_without_outcome",
                    account=item.account_key, position=item.position_identifier,
                    trade_id=item.trade_id, evidence_facts=base)
            elif row.state == oc.STATE_OPEN:
                add("outcome_not_finalized_for_verified_close",
                    "outcome_still_open", account=item.account_key,
                    position=item.position_identifier, trade_id=item.trade_id,
                    evidence_facts=base)
            else:
                problems = _outcome_field_problems(row, item.fills)
                if problems:
                    add("closed_outcome_contradicted", "stored_fields_disagree",
                        account=item.account_key, position=item.position_identifier,
                        trade_id=item.trade_id,
                        evidence_facts=dict(base, problems=problems,
                                            outcome_id=row.id))
            continue
        if item.state == "OPEN" and not item.details.get("issues"):
            opening = intel.opening_fill_evidence(
                item.details, trade, item.position_identifier) \
                if trade is not None else None
            if opening is not None:
                seen_open_trades.add(item.trade_id)
                if row is None:
                    add("confirmed_position_without_outcome",
                        "confirmed_open_without_outcome",
                        account=item.account_key,
                        position=item.position_identifier,
                        trade_id=item.trade_id,
                        evidence_facts=dict(base, entry_vwap=opening[0]))
                elif row.state == oc.STATE_CLOSED:
                    add("closed_outcome_contradicted",
                        "position_currently_open", account=item.account_key,
                        position=item.position_identifier, trade_id=item.trade_id,
                        evidence_facts=dict(base, outcome_id=row.id))
            elif row is not None:
                add("outcome_ambiguous_linkage",
                    "opening_evidence_unproven", account=item.account_key,
                    position=item.position_identifier, trade_id=item.trade_id,
                    evidence_facts=dict(base, outcome_id=row.id))
            continue
        if item.state != "CLOSED":
            if row is not None and row.state == oc.STATE_OPEN:
                add("open_outcome_without_position", "position_not_confirmed_open",
                    account=item.account_key, position=item.position_identifier,
                    trade_id=item.trade_id,
                    evidence_facts=dict(base, outcome_id=row.id))
            continue
        # A CLOSED observation that is not a verified closure.
        if row is not None and row.state == oc.STATE_OPEN:
            # The position looks closed but its closure is not proven, so the
            # outcome must not be finalized — and the unfinished state must be
            # visible rather than silently ignored.
            classification = "outcome_ambiguous_linkage" \
                if item.reason in _AMBIGUOUS_REASONS \
                else "closure_evidence_incomplete"
            add(classification, "open_outcome_for_unverified_closure",
                account=item.account_key, position=item.position_identifier,
                trade_id=item.trade_id,
                evidence_facts=dict(base, outcome_id=row.id,
                                    outcome_state=row.state,
                                    underlying_reason=item.reason
                                    or "closure_not_verified"))
        elif row is not None and row.state == oc.STATE_CLOSED:
            if item.reason in _AMBIGUOUS_REASONS:
                classification = "outcome_ambiguous_linkage"
            elif item.reason in _INCOMPLETE_REASONS:
                classification = "closure_evidence_incomplete"
            else:
                classification = "closed_outcome_contradicted"
            add(classification, item.reason or "closure_not_verified",
                account=item.account_key, position=item.position_identifier,
                trade_id=item.trade_id,
                evidence_facts=dict(base, outcome_id=row.id))
        elif row is None:
            if item.reason in _AMBIGUOUS_REASONS:
                linked = {int(tid) for tid in
                          (item.details.get("links") or {}).values()
                          if tid is not None}
                claimed = sorted(tid for tid in linked
                                 if outcomes_by_trade.get(tid) is not None)
                if claimed:
                    for tid in claimed:
                        add("outcome_ambiguous_linkage",
                            item.reason or "not_linked",
                            account=item.account_key,
                            position=item.position_identifier,
                            trade_id=tid,
                            evidence_facts=dict(
                                base, linked_trades=sorted(linked),
                                outcome_id=outcomes_by_trade[tid].id))
                else:
                    add("position_linkage_ambiguous", item.reason or "not_linked",
                        account=item.account_key,
                        position=item.position_identifier, trade_id=item.trade_id,
                        evidence_facts=base)

    # ---- one trade claimed by several evidenced positions ----------------- #
    # Proven-closure duplicates are already refused by the evidence validator;
    # this also catches a confirmed OPEN claim competing with a closure (or
    # with another OPEN claim), which the per-row checks cannot see.
    claims: dict[int, list] = {}
    for item in evidence:
        trade = trades.get(item.trade_id) if item.trade_id is not None else None
        if trade is None or trade.reason in oc._PAPER_REASONS:
            continue
        if item.fills is not None:
            claims.setdefault(item.trade_id, []).append(item)
            continue
        if item.state != "OPEN" or item.details.get("issues"):
            continue
        if trade.status not in ("SENT", "FAILED"):
            continue
        if intel.opening_fill_evidence(item.details, trade,
                                       item.position_identifier) is None:
            continue
        claims.setdefault(item.trade_id, []).append(item)
    for trade_id, group in sorted(claims.items()):
        identifiers = {item.position_identifier for item in group}
        if len(group) < 2 or len(identifiers) < 2:
            continue
        if not any(item.state == "OPEN" for item in group):
            continue  # two proven closures: already reported as ambiguous
        row = outcomes_by_trade.get(trade_id)
        add("outcome_ambiguous_linkage" if row is not None
            else "position_linkage_ambiguous", "multiple_broker_claims",
            trade_id=trade_id,
            evidence_facts={
                "outcome_id": row.id if row is not None else None,
                "positions": [{"account_key": item.account_key,
                               "identifier": item.position_identifier,
                               "state": item.state,
                               "reason": item.reason}
                              for item in group],
            })

    # ---- OPEN outcomes with no current position at all ------------------- #
    for row in outcomes:
        if row.state != oc.STATE_OPEN or row.trade_id is None:
            continue
        if row.trade_id in seen_open_trades:
            continue
        if any(item.trade_id == row.trade_id for item in evidence):
            continue
        add("open_outcome_without_position", "no_position_observation",
            trade_id=row.trade_id,
            evidence_facts={"outcome_id": row.id, "asset": row.asset})

    # ---- submissions and persisted deal sets ----------------------------- #
    submission_findings, references = _audit_submissions(repo, submission_rows)
    findings.extend(submission_findings)
    for row in position_rows:
        details = row.details or {}
        for reference in (details.get("links") or {}):
            if reference not in references:
                add("submission_link_inconsistency", "linked_submission_missing",
                    account=row.account_key, position=row.record_key,
                    evidence_facts={"reference": reference})
    findings.extend(_audit_deals(position_rows))

    counts = _counts(findings)
    scanned = {
        "positions": len(position_rows),
        "submissions": len(submission_rows),
        "broker_outcomes": len(outcomes),
        "trades": len(trades),
    }
    return AuditReport(findings=findings, counts=counts, scanned=scanned)


# --------------------------------------------------------------------------- #
# Historical backfill
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class BackfillItem:
    """One plan line: what could be written, and why it was or was not."""

    source: str           # paper_trade / broker_closure / broker_open
    status: str           # planned / applied / skipped
    reason: str           # explicit, e.g. already_recorded, signal_missing
    trade_id: int | None = None
    account_key: str = ""
    position_identifier: str = ""
    asset: str = ""
    model: str = ""
    environment: str = ""

    def as_dict(self) -> dict:
        return {
            "source": self.source, "status": self.status, "reason": self.reason,
            "trade_id": self.trade_id, "account_key": self.account_key or None,
            "position_identifier": self.position_identifier or None,
            "asset": self.asset or None, "model": self.model or None,
            "environment": self.environment or None,
        }


@dataclass
class BackfillReport:
    applied: bool
    items: list[BackfillItem]
    audit: AuditReport
    counts: dict[str, int]
    skipped_reasons: dict[str, int]

    @property
    def eligible(self) -> int:
        return sum(1 for item in self.items if item.status in ("planned", "applied"))

    @property
    def backfilled(self) -> int:
        return sum(1 for item in self.items if item.status == "applied")

    def as_dict(self) -> dict:
        return {
            "applied": self.applied,
            "counts": dict(sorted(self.counts.items())),
            "skipped_reasons": dict(sorted(self.skipped_reasons.items())),
            "eligible": self.eligible,
            "backfilled": self.backfilled,
            "broker_outcomes_requiring_investigation": (
                self.audit.counts.get("closed_outcome_contradicted", 0)
                + self.audit.counts.get("outcome_ambiguous_linkage", 0)
                + self.audit.counts.get("outcome_field_evidence_incomplete", 0)
                + self.audit.counts.get("outcome_missing_trade_or_signal", 0)
                + self.audit.counts.get("outcome_not_finalized_for_verified_close", 0)
                + self.audit.counts.get("open_outcome_without_position", 0)),
            "items": [item.as_dict() for item in self.items],
            "audit": self.audit.as_dict(),
        }


def _paper_plan(repo, existing: set[int]) -> list[BackfillItem]:
    items: list[BackfillItem] = []
    for trade, signal in repo.execution_attempts_by_reason(oc._PAPER_REASONS):
        base = dict(source="paper_trade", trade_id=trade.id,
                    asset=trade.asset or "", environment=intel.ENV_PAPER,
                    model=(signal.model or "") if signal else "")
        if trade.id in existing:
            items.append(BackfillItem(status="skipped", reason="already_recorded",
                                      **base))
            continue
        if signal is None:
            items.append(BackfillItem(status="skipped", reason="signal_missing",
                                      **base))
            continue
        if trade.outcome not in ("WIN", "LOSS"):
            items.append(BackfillItem(status="skipped", reason="not_settled",
                                      **base))
            continue
        if trade.direction not in ("buy", "sell") \
                or not (oc._finite(trade.entry) and oc._finite(trade.sl)) \
                or trade.entry == trade.sl:
            items.append(BackfillItem(status="skipped",
                                      reason="invalid_trade_geometry", **base))
            continue
        if not oc._finite(trade.exit_price) or trade.exit_time_utc is None \
                or not oc._finite(trade.pnl_r):
            items.append(BackfillItem(status="skipped",
                                      reason="incomplete_settlement", **base))
            continue
        items.append(BackfillItem(status="planned", reason="", **base))
    return items


def _broker_plan(repo, existing: set[int], items: list[BackfillItem]) -> None:
    evidence = intel.broker_position_evidence(repo)
    claims = oc._confirmed_claims(repo, evidence)
    ambiguous = {trade_id for trade_id, group in claims.items()
                 if len({item.position_identifier for item in group}) > 1}
    planned = {item.trade_id for item in items
               if item.status == "planned" and item.trade_id is not None}
    for item in evidence:
        base = dict(source="broker_closure" if item.fills is not None else "broker_open",
                    trade_id=item.trade_id, account_key=item.account_key,
                    position_identifier=item.position_identifier,
                    environment=intel.ENV_BROKER)
        if item.trade_id is None:
            items.append(BackfillItem(status="skipped", reason="ambiguous_linkage",
                                      **base))
            continue
        trade, signal = _load(repo, item.trade_id)
        base["asset"] = (trade.asset or signal.asset) if signal else ""
        base["model"] = (signal.model or "") if signal else ""
        if item.trade_id in ambiguous:
            # Several independently evidenced positions claim this trade; no
            # claimant is allowed to win by being planned first.
            items.append(BackfillItem(status="skipped", reason="ambiguous_linkage",
                                      **base))
            continue
        if item.trade_id in existing:
            items.append(BackfillItem(status="skipped", reason="already_recorded",
                                      **base))
            continue
        if trade is None:
            items.append(BackfillItem(status="skipped", reason="trade_missing",
                                      **base))
            continue
        if signal is None:
            items.append(BackfillItem(status="skipped", reason="signal_missing",
                                      **base))
            continue
        if trade.reason in oc._PAPER_REASONS:
            # A paper attempt never becomes a broker outcome (same rule as
            # live capture); its paper settlement owns it.
            items.append(BackfillItem(status="skipped",
                                      reason="not_an_execution_attempt", **base))
            continue
        if item.trade_id in planned:
            items.append(BackfillItem(status="skipped", reason="already_planned",
                                      **base))
            continue
        if item.fills is not None:
            items.append(BackfillItem(status="planned", reason="", **base))
            planned.add(item.trade_id)
            continue
        if item.reason in _AMBIGUOUS_REASONS:
            items.append(BackfillItem(status="skipped", reason="ambiguous_linkage",
                                      **base))
            continue
        if item.reason in _INCOMPLETE_REASONS:
            items.append(BackfillItem(status="skipped", reason="incomplete_evidence",
                                      **base))
            continue
        if item.details.get("issues"):
            items.append(BackfillItem(status="skipped",
                                      reason="position_has_issues", **base))
            continue
        if item.state != "OPEN":
            items.append(BackfillItem(status="skipped",
                                      reason="closure_not_verified", **base))
            continue
        if trade.status not in ("SENT", "FAILED"):
            items.append(BackfillItem(status="skipped",
                                      reason="not_an_execution_attempt", **base))
            continue
        if intel.opening_fill_evidence(item.details, trade,
                                       item.position_identifier) is None:
            items.append(BackfillItem(status="skipped",
                                      reason="incomplete_evidence", **base))
            continue
        items.append(BackfillItem(status="planned", reason="", **base))
        planned.add(item.trade_id)


def _load(repo, trade_id):
    trade = repo.trades_by_ids([trade_id]).get(trade_id)
    if trade is None or trade.signal_id is None:
        return trade, None
    return trade, repo.signals_by_ids([trade.signal_id]).get(trade.signal_id)


def _count_by(items, key) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        counts[key(item)] = counts.get(key(item), 0) + 1
    return counts


def backfill_historical_outcomes(repo, *, apply: bool = False) -> BackfillReport:
    """Plan (and, with ``apply=True``, write) only fully evidenced outcomes.

    Default ``apply=False`` is a dry run: the audit and the plan are computed,
    nothing is staged or committed. ``apply=True`` writes exactly the planned
    rows through the same constructors and finalizers live capture uses; the
    caller owns the commit boundary and this function commits once at the end.
    A second run is idempotent — every written row makes its trade
    ``already_recorded``.

    No price, timestamp, volume, P&L or model is manufactured: paper rows copy
    the settled trade and stored signal, broker rows copy the verified deal
    evidence and Phase 2 result, and a path that could not be observed stays
    ``INCOMPLETE`` with ``historical_backfill`` as its reason.
    """
    audit = audit_reconciliation(repo)
    existing = {row.trade_id for row in repo.trade_outcomes()
                if row.trade_id is not None}
    items = _paper_plan(repo, existing)
    _broker_plan(repo, existing, items)

    if apply:
        _apply_plan(repo, items)
    counts = {
        "eligible": sum(1 for item in items
                        if item.status in ("planned", "applied")),
        "backfilled": sum(1 for item in items if item.status == "applied"),
        "skipped": sum(1 for item in items if item.status == "skipped"),
        "ambiguous": sum(1 for item in items
                         if item.status == "skipped"
                         and item.reason == "ambiguous_linkage"),
        "contradictory": sum(1 for item in items
                             if item.status == "skipped"
                             and item.reason in ("closure_not_verified",
                                                 "evidence_changed")),
        "incomplete": sum(1 for item in items
                          if item.status == "skipped"
                          and item.reason in ("incomplete_evidence",
                                              "incomplete_settlement",
                                              "position_has_issues")),
    }
    skipped_reasons = _count_by(
        [item for item in items if item.status == "skipped"],
        lambda item: item.reason)
    return BackfillReport(applied=bool(apply), items=items, audit=audit,
                          counts=counts, skipped_reasons=skipped_reasons)


def _replace(item: BackfillItem, *, status: str, reason: str) -> BackfillItem:
    return BackfillItem(source=item.source, status=status, reason=reason,
                        trade_id=item.trade_id, account_key=item.account_key,
                        position_identifier=item.position_identifier,
                        asset=item.asset, model=item.model,
                        environment=item.environment)


def _apply_plan(repo, items: list[BackfillItem]) -> None:
    """Write each planned line; only proven evidence reaches this point."""
    evidence = [item for item in intel.broker_position_evidence(repo)
                if item.trade_id is not None]
    by_position = {(item.account_key, item.position_identifier): item
                   for item in evidence}
    claims = oc._confirmed_claims(repo, evidence)
    ambiguous = {trade_id for trade_id, group in claims.items()
                 if len({item.position_identifier for item in group}) > 1}
    written = 0
    for index, item in enumerate(items):
        if item.status != "planned" or item.trade_id is None:
            continue
        trade, signal = _load(repo, item.trade_id)
        if trade is None or signal is None:
            items[index] = _replace(item, status="skipped",
                                    reason="evidence_changed")
            continue
        if item.source in ("broker_closure", "broker_open") \
                and (item.trade_id in ambiguous
                     or trade.reason in oc._PAPER_REASONS):
            items[index] = _replace(item, status="skipped",
                                    reason="evidence_changed")
            continue
        if item.source == "paper_trade":
            row = repo.save_trade_outcome(oc.outcome_fields_for_trade(
                trade, signal, environment=intel.ENV_PAPER))
            if row is None or row.state == oc.STATE_CLOSED:
                items[index] = _replace(item, status="skipped",
                                        reason="already_recorded")
                continue
            oc._finalize_paper_row(row, trade, observed_exit_bar=False)
        elif item.source == "broker_closure":
            closure = by_position.get(
                (item.account_key, item.position_identifier))
            if closure is None or closure.fills is None:
                items[index] = _replace(item, status="skipped",
                                        reason="evidence_changed")
                continue
            row = repo.save_trade_outcome(oc.outcome_fields_for_trade(
                trade, signal, environment=intel.ENV_BROKER))
            if row is None or row.state == oc.STATE_CLOSED:
                items[index] = _replace(item, status="skipped",
                                        reason="already_recorded")
                continue
            oc._finalize_broker_row(row, closure, trade)
        elif item.source == "broker_open":
            observation = by_position.get(
                (item.account_key, item.position_identifier))
            if observation is None or observation.state != "OPEN" \
                    or observation.details.get("issues"):
                items[index] = _replace(item, status="skipped",
                                        reason="evidence_changed")
                continue
            opening = intel.opening_fill_evidence(
                observation.details, trade, observation.position_identifier)
            if opening is None:
                items[index] = _replace(item, status="skipped",
                                        reason="evidence_changed")
                continue
            entry_vwap, entry_fills = opening
            times = oc.broker_fill_times(entry_fills,
                                         order_time=trade.requested_at_utc)
            fields = oc.outcome_fields_for_trade(
                trade, signal, environment=intel.ENV_BROKER)
            fields.update(
                state=oc.STATE_OPEN, account_key=item.account_key,
                position_identity=item.position_identifier,
                entry=entry_vwap,
                risk_points=oc._risk_points(trade.entry, trade.sl),
                entry_fill_msc=oc._fill_msc(entry_fills),
                entry_fill_time_utc=times.entry_utc,
                broker_offset_hours=times.offset_hours,
                broker_offset_source=times.offset_source or None,
                path_status=oc.PATH_OPEN,
                path_reason="" if times.entry_utc is not None
                else times.entry_reason,
            )
            row = repo.save_trade_outcome(fields)
            if row is None or row.state == oc.STATE_CLOSED:
                items[index] = _replace(item, status="skipped",
                                        reason="already_recorded")
                continue
        else:  # pragma: no cover - source values are fixed above
            items[index] = _replace(item, status="skipped",
                                    reason="unknown_source")
            continue
        items[index] = _replace(item, status="applied", reason="")
        written += 1
    if written:
        repo.session.commit()
