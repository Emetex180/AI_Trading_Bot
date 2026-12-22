"""Read-only research-agent endpoint (Phase 4 Task 5).

``GET /api/research`` — admin-only, read-only, ``Cache-Control: no-store``.
Exposes the deterministic research report built by
:func:`market_intelligence.research.engine.build_research_report` over the
existing Phase 4 evidence (Tasks 1-4). It never writes to the database, never
touches MT5 or the network, never calls an AI provider and is not read by any
trading model, risk check or execution path.

Query parameters (all optional):
  * ``date_from`` / ``date_to``  the same NY-date bounds as the Phase 2
                                 performance and Task 2 monitor endpoints
                                 (half-open UTC entry-time range)
  * ``model``                    ``MODEL_1`` | ``MODEL_2`` | ``MODEL_3``
  * ``environment``              ``paper`` | ``broker`` | ``backtest``
  * ``timeframe``                market-regime timeframe to match trade
                                 entries to: ``M5`` | ``M15`` | ``H1`` | ``H4``
                                 (default ``M15``)
  * ``as_of``                    ISO-8601 UTC instant for the regime
                                 evaluation "now"; defaults to real UTC now
  * ``include_execution``        ``1``/``true`` (default) adds the Task 4
                                 broker execution evidence; ``0``/``false``
                                 omits it
  * ``refresh``                  ``1``/``true`` bypasses the in-process TTL
                                 cache for this request (the result is still
                                 cached for later requests)
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from flask import g, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from market_intelligence.research import engine as research_engine
from market_intelligence.research.contracts import CONFIDENCE_LEVELS
from market_intelligence.research.engine import (
    DEFAULT_REGIME_TIMEFRAME, ENVIRONMENTS, MODELS, REGIME_TIMEFRAMES)
from trading import time_utils as tu

from .auth import admin_required

_HEADERS = {"Cache-Control": "no-store"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?$")


def _err(reason: str, status: int):
    return jsonify(available=False, reason=reason), status, _HEADERS


def _parse_ny_bound(raw: str, *, end_of_day: bool):
    """Mirror of app.api._parse_ny_bound (kept local, like Task 4's API)."""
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


def _parse_as_of(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        if len(text) == 10:
            return datetime.strptime(text, "%Y-%m-%d")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _flag(name: str, default: bool):
    raw = (request.args.get(name) or "").strip().lower()
    if raw in ("",):
        return default, None
    if raw in ("1", "true", "yes"):
        return True, None
    if raw in ("0", "false", "no"):
        return False, None
    return None, _err(f"invalid_{name}", 400)


def register_research_api(app) -> None:
    """Attach ``GET /api/research`` (called from app.api)."""

    @app.get("/api/research")
    @admin_required
    def api_research():
        date_from, date_to, error = _bounds()
        if error is not None:
            return error
        model = (request.args.get("model") or "").strip() or None
        environment = (request.args.get("environment") or "").strip() or None
        raw_timeframe = (request.args.get("timeframe") or "").strip()
        timeframe = (raw_timeframe.upper() if raw_timeframe
                     else DEFAULT_REGIME_TIMEFRAME)
        if model is not None and model not in MODELS:
            return _err("invalid_model", 400)
        if environment is not None and environment not in ENVIRONMENTS:
            return _err("invalid_environment", 400)
        if timeframe not in REGIME_TIMEFRAMES:
            return _err("invalid_timeframe", 400)
        raw_as_of = (request.args.get("as_of") or "").strip()
        as_of = _parse_as_of(raw_as_of)
        if raw_as_of and as_of is None:
            return _err("invalid_as_of", 400)
        include_execution, error = _flag("include_execution", True)
        if error is not None:
            return error
        refresh, error = _flag("refresh", False)
        if error is not None:
            return error
        try:
            report = research_engine.build_research_report(
                g.repo, date_from=date_from, date_to=date_to,
                models=(model,) if model else None,
                environments=(environment,) if environment else None,
                timeframe=timeframe, as_of_utc=as_of,
                include_execution=include_execution,
                use_cache=True, refresh=refresh)
        except SQLAlchemyError:
            g.repo.session.rollback()
            return _err("research_unavailable", 503)
        except OSError:
            return _err("research_data_unavailable", 503)
        except ValueError:
            return _err("invalid_request", 400)
        payload = research_engine.report_to_dict(report)
        return (jsonify(available=True,
                        report=payload,
                        filters={
                            "date_from": (date_from.isoformat() + "Z") if date_from else None,
                            "date_to": (date_to.isoformat() + "Z") if date_to else None,
                            "model": model,
                            "environment": environment,
                            "timeframe": timeframe,
                            "as_of": (as_of.isoformat() + "Z") if as_of else None,
                            "include_execution": include_execution,
                            "refresh": refresh,
                        },
                        confidence_levels=list(CONFIDENCE_LEVELS)),
                200, _HEADERS)
