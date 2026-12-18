"""Read-only execution-intelligence endpoint (Phase 4 Task 4).

``GET /api/execution-intelligence`` — admin-only, read-only, ``Cache-Control:
no-store``. Exposes the deterministic execution diagnostics built by
:mod:`trading.execution_intelligence` from the existing execution journal,
broker-history evidence and Task 1 outcomes. It never writes to the database,
never touches MT5 or the network, and is not read by any trading model, risk
check or execution path.

Query parameters (all optional):
  * ``date_from`` / ``date_to``  the same NY-date bounds as the Phase 2
                                 performance endpoints (half-open UTC range
                                 over each attempt's signal observation time)
  * ``model``                    ``MODEL_1`` | ``MODEL_2`` | ``MODEL_3``
  * ``environment``              ``broker`` (the only execution environment);
                                 ``paper``/``backtest`` carry no execution
                                 evidence and are refused as filters
  * ``asset``                    exact instrument/asset name
  * ``session``                  a configured session key (e.g. ``ny_am``)
  * ``direction``                ``buy`` | ``sell``
  * ``order_type``               ``market`` (the only evidenced order type)
  * ``include_attempts``         ``1``/``true`` adds the per-attempt sample
                                 records (default off; newest first)
  * ``attempt_limit``            per-model attempt rows (default 200, max 2000)
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from flask import g, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from trading import time_utils as tu
from trading.execution_intelligence import (
    DIRECTIONS, EXECUTION_ENVIRONMENT, MODELS, ORDER_TYPES, SESSIONS,
    build_execution_intelligence_report, report_to_dict)

from .auth import admin_required

_HEADERS = {"Cache-Control": "no-store"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?$")
_ASSET_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_ATTEMPT_DEFAULT_LIMIT = 200
_ATTEMPT_MAX_LIMIT = 2000


def _err(reason: str, status: int):
    return jsonify(available=False, reason=reason), status, _HEADERS


def _parse_ny_bound(raw: str, *, end_of_day: bool):
    """Mirror of app.api._parse_ny_bound (kept local so this module has no
    dependency on the route module's internals)."""
    text = (raw or "").strip()
    if not text:
        return None, "missing"
    if not _DATE_RE.match(text):
        return None, "unparseable"
    parsed = None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        return None, "unparseable"
    if len(text) == 10 and end_of_day:
        parsed = parsed.replace(hour=23, minute=59)
    return tu.ny_to_utc(parsed), None


def _bounds():
    raw_from = (request.args.get("date_from") or "").strip()
    raw_to = (request.args.get("date_to") or "").strip()
    date_from = date_to = None
    if raw_from:
        date_from, _why = _parse_ny_bound(raw_from, end_of_day=False)
        if date_from is None:
            return None, None, _err("invalid_date_from", 400)
    if raw_to:
        parsed_to, _why = _parse_ny_bound(raw_to, end_of_day=True)
        if parsed_to is None:
            return None, None, _err("invalid_date_to", 400)
        date_to = parsed_to + timedelta(minutes=1)
    if date_from is not None and date_to is not None and date_to <= date_from:
        return None, None, _err("invalid_range", 400)
    return date_from, date_to, None


def register_execution_intelligence_api(app) -> None:
    """Attach ``GET /api/execution-intelligence`` (called from app.api)."""

    @app.get("/api/execution-intelligence")
    @admin_required
    def api_execution_intelligence():
        date_from, date_to, error = _bounds()
        if error is not None:
            return error
        model = (request.args.get("model") or "").strip() or None
        environment = (request.args.get("environment") or "").strip() or None
        asset = (request.args.get("asset") or "").strip() or None
        session = (request.args.get("session") or "").strip() or None
        direction = (request.args.get("direction") or "").strip() or None
        order_type = (request.args.get("order_type") or "").strip() or None
        if model is not None and model not in MODELS:
            return _err("invalid_model", 400)
        if asset is not None and not _ASSET_RE.match(asset):
            return _err("invalid_asset", 400)
        if environment is not None and environment != EXECUTION_ENVIRONMENT:
            return _err("invalid_environment", 400)
        if session is not None and session not in SESSIONS:
            return _err("invalid_session", 400)
        if direction is not None and direction not in DIRECTIONS:
            return _err("invalid_direction", 400)
        if order_type is not None and order_type not in ORDER_TYPES:
            return _err("invalid_order_type", 400)
        include_raw = (request.args.get("include_attempts") or "").strip().lower()
        if include_raw in ("", "0", "false", "no"):
            include_attempts = False
        elif include_raw in ("1", "true", "yes"):
            include_attempts = True
        else:
            return _err("invalid_include_attempts", 400)
        limit_raw = (request.args.get("attempt_limit") or "").strip()
        attempt_limit = _ATTEMPT_DEFAULT_LIMIT
        if limit_raw:
            try:
                attempt_limit = int(limit_raw)
            except ValueError:
                return _err("invalid_attempt_limit", 400)
            if not 1 <= attempt_limit <= _ATTEMPT_MAX_LIMIT:
                return _err("invalid_attempt_limit", 400)
        try:
            report = build_execution_intelligence_report(
                g.repo, date_from=date_from, date_to=date_to,
                models=(model,) if model else None,
                assets=(asset,) if asset else None,
                sessions=(session,) if session else None,
                directions=(direction,) if direction else None,
                order_types=(order_type,) if order_type else None,
                include_attempts=include_attempts,
                attempt_limit=attempt_limit)
        except SQLAlchemyError:
            g.repo.session.rollback()
            return _err("execution_intelligence_unavailable", 503)
        except ValueError:
            return _err("invalid_request", 400)
        payload = report_to_dict(report)
        return (jsonify(available=True,
                        report=payload,
                        filters={
                            "date_from": (date_from.isoformat() + "Z") if date_from else None,
                            "date_to": (date_to.isoformat() + "Z") if date_to else None,
                            "model": model,
                            "environment": environment,
                            "asset": asset,
                            "session": session,
                            "direction": direction,
                            "order_type": order_type,
                            "include_attempts": include_attempts,
                            "attempt_limit": attempt_limit,
                        }),
                200, _HEADERS)
