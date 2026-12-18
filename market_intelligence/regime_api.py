"""Read-only market-regime intelligence endpoint (Phase 4 Task 3).

``GET /api/intelligence/regime`` — admin-only, read-only, ``Cache-Control:
no-store``. It exposes the deterministic market-intelligence report built by
:mod:`market_intelligence.regime.service` from the local hash-pinned market
data exports. It never writes to the database, never touches MT5 or the
network, and is not read by any trading model, risk check or execution path.

Query parameters (all optional):
  * ``asset``         configured asset name (e.g. ``XAUUSD``); omit for all
  * ``timeframe``     ``M1`` | ``M5`` | ``M15`` | ``H1`` | ``H4``; omit for all
  * ``history``       ``1``/``true`` adds the per-bar historical analysis
                      (default off: the current-condition report stays fast;
                      combine with ``asset``/``timeframe`` for a focused
                      historical view)
  * ``history_limit`` trailing points per timeframe (default 200, max 5000)
  * ``segment_limit`` trailing segments/transitions per timeframe (default 100)
  * ``as_of``         ISO-8601 UTC instant for the evaluation "now"; defaults
                      to the real current UTC time
"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import wraps

from flask import g, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from app.auth import admin_required

from .regime.service import (
    HISTORY_DEFAULT_LIMIT, HISTORY_MAX_LIMIT, SEGMENT_DEFAULT_LIMIT,
    build_regime_report, report_to_dict)

_HEADERS = {"Cache-Control": "no-store"}


def _err(reason: str, status: int):
    return jsonify(available=False, reason=reason), status, _HEADERS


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


def _int_param(name: str, default: int, minimum: int, maximum: int):
    raw = (request.args.get(name) or "").strip()
    if not raw:
        return default, None
    try:
        value = int(raw)
    except ValueError:
        return None, _err(f"invalid_{name}", 400)
    if not (minimum <= value <= maximum):
        return None, _err(f"invalid_{name}", 400)
    return value, None


def register_regime_api(app) -> None:
    """Attach ``GET /api/intelligence/regime`` (called from app.api)."""

    @app.get("/api/intelligence/regime")
    @admin_required
    def api_intelligence_regime():
        raw_asset = (request.args.get("asset") or "").strip()
        if raw_asset and not raw_asset.replace("-", "").replace("_", "").isalnum():
            return _err("invalid_asset", 400)
        raw_timeframe = (request.args.get("timeframe") or "").strip()
        timeframes = [raw_timeframe.upper()] if raw_timeframe else None
        history_raw = (request.args.get("history") or "").strip().lower()
        if history_raw in ("", "0", "false", "no"):
            include_history = False
        elif history_raw in ("1", "true", "yes"):
            include_history = True
        else:
            return _err("invalid_history", 400)
        history_limit, error = _int_param(
            "history_limit", HISTORY_DEFAULT_LIMIT, 1, HISTORY_MAX_LIMIT)
        if error is not None:
            return error
        segment_limit, error = _int_param(
            "segment_limit", SEGMENT_DEFAULT_LIMIT, 1, HISTORY_MAX_LIMIT)
        if error is not None:
            return error
        raw_as_of = (request.args.get("as_of") or "").strip()
        as_of = _parse_as_of(raw_as_of)
        if raw_as_of and as_of is None:
            return _err("invalid_as_of", 400)
        try:
            report = build_regime_report(
                g.repo, as_of_utc=as_of,
                assets=([raw_asset.upper()] if raw_asset else None),
                timeframes=timeframes, include_history=include_history,
                history_limit=history_limit, segment_limit=segment_limit)
        except ValueError as exc:
            message = str(exc).lower()
            if "configured" in message:
                return _err("invalid_asset", 400)
            if "timeframe" in message:
                return _err("invalid_timeframe", 400)
            return _err("invalid_request", 400)
        except SQLAlchemyError:
            g.repo.session.rollback()
            return _err("regime_unavailable", 503)
        except OSError:
            return _err("regime_data_unavailable", 503)
        payload = report_to_dict(report)
        return (jsonify(available=True, report=payload, filters={
            "asset": raw_asset.upper() or None,
            "timeframe": raw_timeframe.upper() or None,
            "history": include_history,
            "history_limit": history_limit,
            "segment_limit": segment_limit,
            "as_of": as_of.isoformat() + "Z" if as_of is not None else None,
        }), 200, _HEADERS)
