"""Intelligence retention cleanup (Phase 3 Task 6, architecture §8).

Runs only on the intelligence worker thread owned by `runner.JobManager`
(the lease-holding process) — never in the web process, never concurrently
with itself. Deletes are batched (one commit per batch) so SQLite write
locks stay short, and the whole pass is idempotent: a second run over the
same cutoffs deletes nothing.

Policies (days, by the columns the architecture names):
- news      — `fetched_at_utc` older than 90d (default)
- events    — `scheduled_at_utc` older than 365d (default)
- snapshots — `computed_at_utc` older than 90d (default)
- analyses  — indefinite by default (0 = audit records, §8); finite only
              when an operator configures it
- provider_runs — indefinite by default (architecture specifies no period;
              the mechanism exists so a period can be set deliberately)

Rows referenced by retained analyses (evidence ids in `evidence_refs`) are
never deleted: protection is computed from the analyses that will still be
retained after this pass, so finite analysis retention releases evidence
only once the referencing analysis itself ages out.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from trading import time_utils as tu

log = logging.getLogger(__name__)


def policy_from_settings(settings) -> dict:
    """Retention days per table from Settings (0/None = indefinite)."""
    def days(name, default):
        value = getattr(settings, name, default)
        try:
            value = int(value)
        except (TypeError, ValueError):
            return default
        return value if value > 0 else None

    return {
        "news": days("intelligence_news_retention_days", 90),
        "events": days("intelligence_events_retention_days", 365),
        "snapshots": days("intelligence_snapshots_retention_days", 90),
        "analyses": days("intelligence_analyses_retention_days", 0),
        "provider_runs": days("intelligence_provider_runs_retention_days", 0),
    }


class RetentionService:
    """One cleanup pass: bounded batches per table, honest counts."""

    def __init__(self, repo, policy: dict, *, batch_size: int = 500,
                 now_fn=tu.now_utc):
        self.repo = repo
        self.policy = dict(policy)
        self.batch_size = max(1, int(batch_size))
        self._now = now_fn

    def _cutoff(self, days: int, now: datetime) -> datetime:
        return now - timedelta(days=days)

    def _delete_batched(self, delete_fn, cutoff, **kwargs) -> tuple[int, int]:
        deleted = skipped = 0
        while True:
            done, skip = delete_fn(cutoff, limit=self.batch_size, **kwargs)
            deleted += done
            skipped += skip
            if done < self.batch_size:
                break
        return deleted, skipped

    def run_once(self) -> dict:
        started = self._now()
        now = started
        stats: dict = {"deleted": {}, "skipped_protected": {}, "retained": {}}

        analyses_days = self.policy.get("analyses")
        analyses_cutoff = (self._cutoff(analyses_days, now)
                           if analyses_days else None)
        # Protection is based on analyses retained *after* this pass.
        news_ids, event_ids, vol_keys = self.repo.referenced_evidence_ids(
            since_utc=analyses_cutoff)

        plan = [
            ("news", self.repo.delete_news_older_than,
             {"protect_ids": news_ids}),
            ("events", self.repo.delete_events_older_than,
             {"protect_ids": event_ids}),
            ("snapshots", self.repo.delete_snapshots_older_than,
             {"protect_keys": vol_keys}),
            ("analyses", self.repo.delete_analyses_older_than, {}),
            ("provider_runs", self.repo.delete_provider_runs_older_than, {}),
        ]
        for table, delete_fn, kwargs in plan:
            days = self.policy.get(table)
            if not days:
                stats["deleted"][table] = 0
                stats["skipped_protected"][table] = 0
                continue
            deleted, skipped = self._delete_batched(
                delete_fn, self._cutoff(days, now), **kwargs)
            stats["deleted"][table] = deleted
            stats["skipped_protected"][table] = skipped

        stats["retained"] = self.repo.count_intelligence_rows()
        stats["policy_days"] = dict(self.policy)
        stats["deleted_total"] = sum(stats["deleted"].values())

        try:
            self.repo.record_provider_run(
                provider="intelligence", kind="retention",
                started_at_utc=started, finished_at_utc=self._now(),
                ok=True, latency_ms=None,
                items_count=stats["deleted_total"], error_reason=None,
                detail={"deleted": stats["deleted"],
                        "skipped_protected": stats["skipped_protected"],
                        "retained": stats["retained"],
                        "policy_days": stats["policy_days"]})
        except Exception as exc:  # diagnostics must never break cleanup
            log.warning("could not record retention run: %s", exc)
        log.info("intelligence retention: deleted=%s skipped_protected=%s",
                 stats["deleted"], stats["skipped_protected"])
        return stats
