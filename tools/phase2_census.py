#!/usr/bin/env python3
"""Phase 2, Task 0 - read-only deployment database census (aggregate counts only).

Safety contract
---------------
* SQLite is opened with ``mode=ro`` and ``PRAGMA query_only=ON``: this script
  cannot write to the database, even by accident.
* Nothing in this module imports MT5 or the application packages. It is safe
  to run while the live scanner owns the terminal - a second process must
  never call ``mt5.initialize()`` (that would disrupt the running engine).
* Output is aggregate counts only. No individual trade or signal records are
  exported, and no account numbers, login hashes, server names, credentials
  or connection strings are printed. ``DATABASE_URL`` is read when present
  but its value is never displayed.

Usage
-----
    py -3.12 tools/phase2_census.py [--db PATH] [--format text|json]

Path resolution: ``--db`` wins; otherwise a ``sqlite:///`` ``DATABASE_URL``
from the environment; otherwise ``<repo>/data/trading.db``.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

# Paper executors record these exact reasons (trading/model2_paper.py,
# trading/model3_paper.py). Environment classification is read-only derivation
# from existing fields - Phase 2 decision D6. Broker demo/live classification
# is not recorded anywhere and is therefore reported as unknown, never guessed.
PAPER_REASONS = (
    "model2_paper_forward_test_no_broker_order",
    "model3_paper_forward_test_no_broker_order",
)

TABLES_OF_INTEREST = (
    "signals", "trades", "broker_submissions", "broker_observations",
    "execution_events", "backtests", "backtest_trades", "system_events",
)


def resolve_db_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    url = os.environ.get("DATABASE_URL", "").strip()
    if url.startswith("sqlite:///"):
        raw = url[len("sqlite:///"):]
        # sqlite:////abs/path -> raw starts with '/'; sqlite:///rel -> relative.
        candidate = Path(raw)
        if candidate.is_file():
            return candidate
    return Path(__file__).resolve().parent.parent / "data" / "trading.db"


class Census:
    def __init__(self, con: sqlite3.Connection) -> None:
        self.con = con
        self.tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self._columns: dict[str, set[str]] = {}

    # ------------------------------------------------------------------ util
    def has_table(self, name: str) -> bool:
        return name in self.tables

    def has_column(self, table: str, column: str) -> bool:
        if table not in self._columns:
            self._columns[table] = {
                r[1] for r in self.con.execute(f"PRAGMA table_info({table})")}
        return column in self._columns[table]

    def scalar(self, sql: str, params: tuple = ()) -> int:
        return int(self.con.execute(sql, params).fetchone()[0] or 0)

    def grouped(self, sql: str, params: tuple = ()) -> dict:
        """{key: count} from a two-column aggregate query, order preserved."""
        return {str(k): int(v) for k, v in self.con.execute(sql, params)}

    def safe(self, label: str, fn, section: dict) -> None:
        try:
            section[label] = fn()
        except sqlite3.Error as exc:  # keep going: one gap must not hide the rest
            section[label] = f"unavailable ({exc})"

    def date_range(self, table: str, column: str) -> dict:
        row = self.con.execute(
            f"SELECT MIN({column}), MAX({column}) FROM {table}").fetchone()
        return {"min": row[0], "max": row[1]} if row else {"min": None, "max": None}

    # -------------------------------------------------------------- sections
    def schema(self) -> dict:
        out: dict = {
            "tables_present": sorted(t for t in TABLES_OF_INTEREST if self.has_table(t)),
            "tables_absent": sorted(t for t in TABLES_OF_INTEREST if not self.has_table(t)),
            "row_counts": {},
        }
        for table in TABLES_OF_INTEREST:
            if self.has_table(table):
                self.safe(table, lambda t=table: self.scalar(f"SELECT COUNT(*) FROM {t}"),
                          out["row_counts"])
        if self.has_table("trades"):
            out["trades_columns"] = sorted(self._columns.get("trades") or {
                r[1] for r in self.con.execute("PRAGMA table_info(trades)")})
        return out

    def signals(self) -> dict:
        if not self.has_table("signals"):
            return {"present": False}
        out: dict = {"present": True, "total": self.scalar("SELECT COUNT(*) FROM signals")}
        if self.has_column("signals", "model"):
            self.safe("by_model_status", lambda: self.grouped(
                "SELECT COALESCE(NULLIF(model,''),'(missing)') || ' / ' || status, COUNT(*)"
                " FROM signals GROUP BY 1"), out)
            self.safe("missing_model", lambda: self.scalar(
                "SELECT COUNT(*) FROM signals WHERE model IS NULL OR model=''"), out)
        if self.has_column("signals", "session_primary"):
            self.safe("missing_session_primary", lambda: self.scalar(
                "SELECT COUNT(*) FROM signals WHERE session_primary IS NULL OR session_primary=''"),
                out)
        self.safe("missing_asset", lambda: self.scalar(
            "SELECT COUNT(*) FROM signals WHERE asset IS NULL OR asset=''"), out)
        self.safe("date_range_entry_time_utc",
                  lambda: self.date_range("signals", "entry_time_utc"), out)
        return out

    def trades(self) -> dict:
        if not self.has_table("trades"):
            return {"present": False}
        out: dict = {"present": True, "total": self.scalar("SELECT COUNT(*) FROM trades")}
        self.safe("by_status", lambda: self.grouped(
            "SELECT status, COUNT(*) FROM trades GROUP BY status"), out)
        has_outcome = self.has_column("trades", "outcome")
        if has_outcome:
            self.safe("by_outcome", lambda: self.grouped(
                "SELECT CASE WHEN outcome='' THEN '(blank)' ELSE outcome END, COUNT(*)"
                " FROM trades GROUP BY 1"), out)
        self.safe("missing_signal_link", lambda: self.scalar(
            "SELECT COUNT(*) FROM trades WHERE signal_id IS NULL"), out)
        self.safe("orphan_signal_link", lambda: self.scalar(
            "SELECT COUNT(*) FROM trades t WHERE t.signal_id IS NOT NULL AND NOT EXISTS"
            " (SELECT 1 FROM signals s WHERE s.id = t.signal_id)"), out)

        join_model = ("COALESCE(NULLIF(s.model,''),'(missing model)')"
                      if self.has_column("signals", "model") else "'(no model column)'")
        if self.has_table("signals"):
            if has_outcome:
                self.safe("by_model_status_outcome", lambda: self.grouped(
                    f"SELECT {join_model} || ' / ' || t.status || ' / ' ||"
                    " CASE WHEN t.outcome='' THEN '(blank)' ELSE t.outcome END, COUNT(*)"
                    " FROM trades t LEFT JOIN signals s ON t.signal_id = s.id GROUP BY 1"), out)
                self.safe("paper_settled_by_model", lambda: self.grouped(
                    f"SELECT {join_model}, COUNT(*) FROM trades t"
                    " JOIN signals s ON t.signal_id = s.id"
                    " WHERE t.outcome IN ('WIN','LOSS') GROUP BY 1"), out)
                self.safe("paper_open_by_model", lambda: self.grouped(
                    f"SELECT {join_model}, COUNT(*) FROM trades t"
                    " JOIN signals s ON t.signal_id = s.id"
                    " WHERE t.outcome = 'OPEN' GROUP BY 1"), out)
            else:
                self.safe("by_model_status", lambda: self.grouped(
                    f"SELECT {join_model} || ' / ' || t.status, COUNT(*)"
                    " FROM trades t LEFT JOIN signals s ON t.signal_id = s.id GROUP BY 1"), out)

        # Mutually exclusive environment partition (D6 read-only derivation).
        # Demo vs real broker account type is not recorded anywhere: both fall
        # under the broker buckets and remain classified as unknown.
        placeholders = ",".join("?" * len(PAPER_REASONS))
        linked = ("EXISTS (SELECT 1 FROM broker_submissions bs WHERE bs.trade_id = t.id)"
                  if self.has_table("broker_submissions") else "0")
        self.safe("environment_partition", lambda: self.grouped(
            "SELECT CASE"
            f" WHEN t.reason IN ({placeholders}) THEN 'paper'"
            f" WHEN {linked} THEN 'broker-linked'"
            " WHEN t.status = 'SENT' OR (t.status = 'FAILED' AND"
            "   (t.reason LIKE 'broker_rejected:%' OR t.reason LIKE 'order_send_error:%'))"
            "   THEN 'broker-unlinked-legacy'"
            " WHEN t.status = 'SKIPPED' THEN 'alert-only'"
            " ELSE 'other' END, COUNT(*)"
            " FROM trades t GROUP BY 1", PAPER_REASONS), out)
        self.safe("date_range_requested_at_utc",
                  lambda: self.date_range("trades", "requested_at_utc"), out)
        return out

    def broker_submissions(self) -> dict:
        if not self.has_table("broker_submissions"):
            return {"present": False}
        out: dict = {"present": True}
        checks = {
            "total": "SELECT COUNT(*) FROM broker_submissions",
            "rejected": "SELECT COUNT(*) FROM broker_submissions WHERE rejected <> 0",
            "voided": "SELECT COUNT(*) FROM broker_submissions WHERE voided <> 0",
            "with_order_ticket": "SELECT COUNT(*) FROM broker_submissions WHERE order_ticket IS NOT NULL",
            "with_deal_ticket": "SELECT COUNT(*) FROM broker_submissions WHERE deal_ticket IS NOT NULL",
            "linked_to_trade": "SELECT COUNT(*) FROM broker_submissions WHERE trade_id IS NOT NULL",
            "unlinked_not_voided": "SELECT COUNT(*) FROM broker_submissions"
                                   " WHERE trade_id IS NULL AND voided = 0",
        }
        for label, sql in checks.items():
            self.safe(label, lambda s=sql: self.scalar(s), out)
        return out

    def broker_observations(self) -> dict:
        if not self.has_table("broker_observations"):
            return {"present": False}
        out: dict = {"present": True}
        self.safe("by_kind", lambda: self.grouped(
            "SELECT kind, COUNT(*) FROM broker_observations GROUP BY kind"), out)
        # Number of distinct account scopes only - the keys themselves (login
        # hashes) are never printed.
        self.safe("distinct_account_scopes", lambda: self.scalar(
            "SELECT COUNT(DISTINCT account_key) FROM broker_observations"), out)
        self.safe("checked_at_range",
                  lambda: self.date_range("broker_observations", "checked_at_utc"), out)
        # Evidence state lives in the details JSON. A position counts as a
        # *verified close* only when the reconciler proved CLOSED with no
        # outstanding issues; anything else stays unverified (D4).
        # Shape check first: if any row's details is not a JSON object (e.g.
        # double-encoded text), the state queries below under-report those
        # rows instead of failing loudly - surface the anomaly explicitly.
        self.safe("details_not_valid_json", lambda: self.scalar(
            "SELECT COUNT(*) FROM broker_observations WHERE NOT json_valid(details)"), out)
        self.safe("details_json_shapes", lambda: self.grouped(
            "SELECT COALESCE(json_type(details),'(unreadable)'), COUNT(*)"
            " FROM broker_observations WHERE json_valid(details) GROUP BY 1"), out)
        self.safe("by_kind_and_state", lambda: self.grouped(
            "SELECT kind || ' / ' || COALESCE(json_extract(details,'$.state'),'(no state)'),"
            " COUNT(*) FROM broker_observations GROUP BY 1"), out)
        self.safe("positions", lambda: {
            "open": self.scalar(
                "SELECT COUNT(*) FROM broker_observations WHERE kind='position'"
                " AND json_extract(details,'$.state')='OPEN'"),
            "closed_verified_clean": self.scalar(
                "SELECT COUNT(*) FROM broker_observations WHERE kind='position'"
                " AND json_extract(details,'$.state')='CLOSED'"
                " AND COALESCE(json_array_length(details,'$.issues'),0)=0"),
            "closed_with_issues": self.scalar(
                "SELECT COUNT(*) FROM broker_observations WHERE kind='position'"
                " AND json_extract(details,'$.state')='CLOSED'"
                " AND COALESCE(json_array_length(details,'$.issues'),0)>0"),
            "other_or_unverified": self.scalar(
                "SELECT COUNT(*) FROM broker_observations WHERE kind='position'"
                " AND COALESCE(json_extract(details,'$.state'),'')<>'OPEN'"
                " AND COALESCE(json_extract(details,'$.state'),'')<>'CLOSED'"),
        }, out)
        return out

    def execution_events(self) -> dict:
        if not self.has_table("execution_events"):
            return {"present": False}
        out: dict = {"present": True}
        self.safe("total", lambda: self.scalar("SELECT COUNT(*) FROM execution_events"), out)
        self.safe("by_stage", lambda: self.grouped(
            "SELECT stage, COUNT(*) FROM execution_events GROUP BY stage"), out)
        return out

    def backtests(self) -> dict:
        out: dict = {}
        if self.has_table("backtests"):
            bt: dict = {"present": True,
                        "total": self.scalar("SELECT COUNT(*) FROM backtests")}
            self.safe("by_params_model", lambda: self.grouped(
                "SELECT COALESCE(NULLIF(json_extract(params_json,'$.model'),''),"
                "'(not recorded - legacy)'), COUNT(*) FROM backtests GROUP BY 1"), bt)
            self.safe("missing_batch_id", lambda: self.scalar(
                "SELECT COUNT(*) FROM backtests WHERE batch_id IS NULL"), bt)
            out["backtests"] = bt
        if self.has_table("backtest_trades"):
            btt: dict = {"present": True}
            self.safe("by_outcome", lambda: self.grouped(
                "SELECT outcome, COUNT(*) FROM backtest_trades GROUP BY outcome"), btt)
            self.safe("trades_with_exit_time", lambda: self.scalar(
                "SELECT COUNT(*) FROM backtest_trades WHERE exit_time_utc IS NOT NULL"), btt)
            self.safe("date_range_entry_time_utc",
                      lambda: self.date_range("backtest_trades", "entry_time_utc"), btt)
            out["backtest_trades"] = btt
        return out

    def run(self) -> dict:
        return {
            "signals": self.signals(),
            "trades": self.trades(),
            "broker_submissions": self.broker_submissions(),
            "broker_observations": self.broker_observations(),
            "execution_events": self.execution_events(),
            "backtests": self.backtests(),
        }


def render_text(report: dict, schema: dict, db_name: str, db_size: int) -> str:
    lines = [
        "3rader Phase 2 census - READ-ONLY aggregate counts (no records exported)",
        f"database file: {db_name} ({db_size} bytes)",
        "",
        "Schema inventory",
        f"  present: {', '.join(schema['tables_present']) or '(none of interest)'}",
        f"  absent:  {', '.join(schema['tables_absent']) or '(none)'}",
    ]
    for table, count in schema["row_counts"].items():
        lines.append(f"  rows[{table}]: {count}")

    def dump(title: str, section: dict, indent: str = "  ") -> None:
        lines.append("")
        lines.append(title)
        for key, value in section.items():
            if isinstance(value, dict):
                lines.append(f"{indent}{key}:")
                for k2, v2 in value.items():
                    lines.append(f"{indent}  {k2}: {v2}")
            else:
                lines.append(f"{indent}{key}: {value}")

    for title, section in report.items():
        dump(title.replace("_", " ").title(), section)
    lines.append("")
    lines.append("Notes: broker demo/live account type is not recorded in the")
    lines.append("database and is therefore not classified. Legacy backtests")
    lines.append("without a recorded model are reported as not recorded.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", help="Path to the SQLite database (read-only).")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)

    path = resolve_db_path(args.db)
    if not path.is_file():
        print(f"Census target not found: {path.name} (no such file). "
              "Pass --db PATH to the deployment database.", file=sys.stderr)
        return 2
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30.0)
        con.execute("PRAGMA query_only = ON")
    except sqlite3.Error as exc:
        print(f"Could not open {path.name} read-only: {exc}. Run this on the "
              "machine holding the database, with read access to its directory.",
              file=sys.stderr)
        return 2
    try:
        census = Census(con)
        schema = census.schema()
        report = census.run()
    finally:
        con.close()

    if args.format == "json":
        print(json.dumps({"schema": schema, **report}, indent=2, default=str))
    else:
        print(render_text(report, schema, path.name, path.stat().st_size))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
