"""Read model for the admin console. Never calls MT5 or changes execution state."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.exc import SQLAlchemyError

from runner import JobManager
from trading import time_utils as tu
from trading.reconciliation import POLL_SECONDS

from .api import _risk_json

_ROW_LIMIT = 12
_MODELS = ("MODEL_1", "MODEL_2", "MODEL_3")
_LIMITS = (
    ("daily_loss", "Daily booked loss", "account currency · NY day"),
    ("weekly_loss", "Weekly booked loss", "account currency · NY week"),
    ("drawdown", "Equity drawdown", "account currency · from observed peak"),
    ("open_positions", "Open-position capacity", "positions + working orders + proposed order"),
    ("concurrent_exposure", "Concurrent exposure", "estimated loss to stops · account currency"),
    ("trades_per_model", "Submissions per model", "attempts · NY day"),
)
_ORDER_LABELS = {
    "SUBMISSION_PREPARED": "Prepared · dispatch not verified",
    "ORDER_SUBMITTED": "Invoked · outcome not verified",
    "EXECUTION_UNCERTAIN": "Dispatch outcome uncertain",
    "ACCEPTED": "Accepted · final disposition not verified",
    "ORDER_STARTED": "Last observed: started",
    "ORDER_PLACED": "Last observed: working",
    "ORDER_PARTIAL": "Last observed: partial fill",
    "ORDER_UNVERIFIED": "Broker order status unverified",
    "ORDER_REQUEST_ADD": "Last observed: adding order",
    "ORDER_REQUEST_MODIFY": "Last observed: modifying order",
    "ORDER_REQUEST_CANCEL": "Last observed: cancelling order",
    "EXECUTION_FAILED": "Execution failed",
    "EXECUTOR_ERROR": "Local executor error",
}


def _utc(value) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _fresh(stamp, now, seconds) -> bool:
    return stamp is not None and 0 <= (now - stamp).total_seconds() <= seconds


def _status(label, tone="secondary", detail="", **extra):
    return {"label": label, "tone": tone, "detail": detail, **extra}


def _engine_row(repo) -> dict:
    row = repo.load_engine_state()
    if row is None:
        return {}
    return {name: getattr(row, name) for name in (
        "state", "active", "heartbeat_utc", "lease_seconds", "started_at_utc",
        "operator_snapshot", "price_times")}


def _scanner(engine, local, now, readable):
    if not readable:
        return "unknown", _status("Unavailable", "warning", "The scanner snapshot could not be read.")
    state = engine.get("state", "idle")
    started = engine.get("started_at_utc")
    local_state, local_start = local.get("state"), local.get("started_at_utc")
    if local_start and (started is None or local_start >= started):
        if local_state in {"starting", "stopping", "error", "stopped"}:
            state = local_state
        elif local_state == "running" and (started is None or local_start > started):
            return "unknown", _status("Awaiting scanner publication", "warning")
    if state == "error":
        return state, _status("Error", "danger", "The scanner reported a run error.")
    if state in {"starting", "stopping"} and state == local.get("state") and local_start:
        return state, _status(state.capitalize(), "info")
    if state not in {"running", "starting", "stopping"}:
        return "stopped", _status("Not running")
    if not _fresh(engine.get("heartbeat_utc"), now,
                  (engine.get("lease_seconds") or 0) + JobManager.LEASE_SLACK_SECONDS):
        return "stale", _status("Heartbeat stale", "warning", "No current scanner publication.")
    if state == "running" and not engine.get("active"):
        return "waiting", _status("Waiting for session", "info")
    return state, _status(state.capitalize(), "info")


def _broker_rows(repo, account):
    rows = repo.broker_dashboard_rows(account, _ROW_LIMIT + 1)
    positions = []
    for row in rows["positions"]:
        facts = row.details.get("last_open") or {}
        if not all(facts.get(field) for field in ("symbol", "direction", "ticket", "volume")):
            # A broken or older open row is neither a position we can show
            # nor evidence that this account is empty.
            rows["state"], positions = "UNAVAILABLE", []
            break
        positions.append(dict(facts, identifier=row.record_key))
    rows["positions"] = positions
    rows["issues"] = [dict(kind=r.kind.replace("_", " "), reference=r.record_key,
                          issues=r.details["issues"], at=r.checked_at_utc) for r in rows["issues"]]
    return rows


def _position_status(book, scanner_state, enabled, started, terminal, terminal_at, now):
    if book is None:
        return _status("Unavailable", "warning", "The reconciliation store could not be read.")
    if enabled is False:
        return _status("Reconciliation off", detail="No current broker positions are reported.")
    if scanner_state not in {"running", "waiting"}:
        return _status("Not monitored", detail="A current scanner publication is required.")
    if enabled is not True:
        return _status("No scanner evidence", "warning", "The scanner has not published reconciliation settings.")
    epoch = book["checked_at"]
    if book["state"] in {"UNAVAILABLE", "CHANGED"} or (
            terminal.get("available") is False and terminal_at and (not epoch or terminal_at >= epoch)):
        return _status("Broker snapshot unavailable", "warning", "An unavailable read is not evidence of closure.")
    if not epoch or not started or epoch < started or not book["matched"]:
        return _status("Awaiting matching snapshot", "warning", "No matching broker observation from this scanner session.")
    if not _fresh(epoch, now, 2 * POLL_SECONDS):
        return _status("Broker snapshot stale", "warning", "Waiting for the scanner's next reconciliation pass.", at=epoch)
    if book["state"] != "OBSERVED":
        return _status("Broker snapshot unverified", "warning")
    return _status("Broker snapshot verified", "success", at=epoch, current=True)


def _terminal_status(scanner_state, reading, stamp, broker_status, now, ttl):
    if scanner_state not in {"running", "waiting"}:
        return _status("Not monitored", detail="Account balances, if shown, are saved snapshots.")
    if broker_status.get("current") and (not stamp or broker_status["at"] > stamp):
        return _status("Connected at last check", "success", "From scanner reconciliation.", at=broker_status["at"])
    if not stamp:
        return _status("Not observed", "warning")
    if not _fresh(stamp, now, ttl):
        return _status("Connection evidence stale", "warning", at=stamp)
    if reading.get("available") is not True:
        return _status("MT5 account read unavailable", "warning", at=stamp)
    return _status("Connected at last check", "success",
                   "Terminal Algo Trading was off." if reading.get("trade_allowed") is False else "", at=stamp)


def _model_health(engine, snapshot, scanner_state, connected, now, ttl):
    expected, loaded = snapshot.get("expected", {}), snapshot.get("loaded", {})
    scanned = _fresh(_utc(snapshot.get("scan_completed_at_utc")), now, ttl)
    models = []
    for model in _MODELS:
        target = set(expected.get(model, ()))
        running = target.intersection(loaded.get(model, ()))
        missing = sorted(target - running)
        stale = sorted(name for name in running if not _fresh(
            _utc((engine.get("price_times") or {}).get(name)), now, max(180, ttl)))
        if scanner_state not in {"running", "waiting"}:
            label = _status("Not observed", "warning") if scanner_state in {"stale", "unknown"} else _status(scanner_state.capitalize())
        elif model not in expected:
            label = _status("Not observed", "warning", "No model evidence published by the scanner.")
        elif not target:
            label = _status("Disabled", detail="No configured asset routes for this model.")
        elif missing:
            label = _status("Degraded", "warning", "Scanners missing: " + ", ".join(missing))
        elif scanner_state == "waiting":
            label = _status("Waiting for session", "info")
        elif not scanned or not connected:
            label = _status("Degraded", "warning", "No recent completed scan or verified MT5 connection.")
        elif stale:
            label = _status("Degraded", "warning", "Stale or missing M1 data: " + ", ".join(stale))
        else:
            label = _status("Operational", "success", "Completed scan with recent closed M1 data.")
        models.append(dict(label, model=model.replace("_", " "),
                           coverage=f"{len(running)} / {len(target)}" if model in expected else "—"))
    return models


def _risk_view(risk, snapshot):
    owner_config = "limits" in snapshot
    source = "Scanner settings" if owner_config else "Console settings · not verified against a running scanner"
    limits = snapshot["limits"] if owner_config else risk["limits"]
    configured = snapshot.get("configured_stop") if owner_config else risk["configured_stop"]
    stop = risk["emergency_stop"] or {}
    if stop.get("active"):
        status = _status("Active · new orders blocked", "danger", stop["reason"], at=_utc(stop["activated_at_utc"]))
    elif configured and owner_config:
        status = _status("Configuration hold", "danger", "New automated submissions are blocked.")
    elif not risk["available"]:
        status = _status("Stop status unavailable", "warning", "The database stop could not be verified.")
    elif configured:
        status = _status("Configuration hold in console settings", "warning")
    else:
        status = _status("No active stop" if owner_config else "No persisted stop",
                         detail="This does not mean a new order is eligible.")
    events = risk["recent_events"] or []
    breaches = [{"message": event["message"], "at": _utc(event["time_utc"])} for event in events
                if event["message"].startswith(tuple(f"{model} " for model in _MODELS))
                and ": risk_limit:" in event["message"]]
    return dict(status=status, holds=len(risk["capacity_claims"] or []) if risk["available"] else None,
                limits=[(label, limits.get(key), unit) for key, label, unit in _LIMITS] if limits is not None else None,
                source=source, breaches=breaches if risk["available"] else None)


def _event_rows(rows):
    return [dict(signal_id=row.signal_id, asset=row.asset, model=row.model.replace("_", " "),
                 direction=row.direction, label=_ORDER_LABELS[row.stage], at=row.occurred_at_utc,
                 reason=row.reason) for row in rows]


def operator_snapshot(cfg, repo, jobs) -> dict:
    """Assemble one read-only console frame; unavailable data never looks empty."""
    now = tu.now_utc()
    failed = set()

    def read(section, load):
        try:
            return load()
        except SQLAlchemyError:
            repo.session.rollback()
            failed.add(section)
            return None

    engine = read("scanner", lambda: _engine_row(repo)) or {}
    # Some integrations provide only the existing status() contract.
    local = jobs.live_state() if hasattr(jobs, "live_state") else jobs.status().get("live", {})
    scanner_state, scanner_status = _scanner(engine, local, now, "scanner" not in failed)
    active_owner = scanner_state in {"running", "waiting"}
    published = engine.get("operator_snapshot") or {}
    snapshot = published if active_owner else {}
    terminal = snapshot.get("terminal", {})
    terminal_at = _utc(terminal.get("checked_at_utc"))
    last_account = (published.get("terminal") or {}).get("account_key")
    book = read("reconciliation", lambda: _broker_rows(repo, last_account))
    broker_status = _position_status(book, scanner_state,
        snapshot.get("reconciliation_enabled", False if not getattr(cfg, "broker_reconciliation_enabled", False)
                     and not active_owner else None), engine.get("started_at_utc"), terminal, terminal_at, now)
    ttl = max(30, 3 * (snapshot.get("poll_seconds") or 0))
    mt5 = _terminal_status(scanner_state, terminal, terminal_at, broker_status, now, ttl)
    models = _model_health(engine, snapshot, scanner_state, mt5["tone"] == "success", now, ttl)
    risk = _risk_json(cfg, repo)
    if not risk["available"]:
        failed.add("risk")
    pending = read("pending attempts", lambda: _event_rows(repo.pending_execution_events(_ROW_LIMIT + 1)))
    failures = read("execution failures", lambda: _event_rows(repo.recent_execution_failures(_ROW_LIMIT + 1)))
    database = (_status("Some reads unavailable", "warning", ", ".join(sorted(failed)).capitalize() + ".")
                if failed else _status("Readable", "success"))
    return dict(scanner=scanner_status, mt5=mt5, database=database,
                heartbeat=engine.get("heartbeat_utc"), models=models,
                operational=sum(row["label"] == "Operational" for row in models),
                risk=_risk_view(risk, snapshot), broker=broker_status,
                positions=book["positions"] if book and broker_status.get("current") else None,
                issues=book["issues"] if book and book["state"] != "CHANGED" else None,
                pending=pending, failures=failures, row_limit=_ROW_LIMIT)
