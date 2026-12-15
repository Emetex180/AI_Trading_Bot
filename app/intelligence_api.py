"""Phase 3 intelligence read APIs (Task 6, architecture §9).

Read-only GET endpoints over the intelligence tables, following the Phase 2
performance-endpoint conventions: `Cache-Control: no-store`, the
`{available, items, total, limit, offset, filters}` success envelope and
`{available: false, reason}` refusals (400 invalid filters / 503 store
errors). Registered from `app.api.register_api` so there is exactly one
route set; the §9 split is enforced here per endpoint instead:

- operator-only diagnostics (`status`, `provider-runs`): `@admin_required`
- market data + signal analyses: admins, plus signed-in clients whose plan
  carries `FEATURE_INTELLIGENCE` (Premium/VIP — `app.access`), checked
  server-side on every request by `@require_feature`

Client serializers are deliberately narrower than admin ones: no provider
diagnostics, error reasons, token counts, latencies, or internal detail
payloads reach a client response (architecture §9 invariant). Keys never
leave `config` — the LLM section reports only enabled/model/host, mirroring
`app.api.ai_status`.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from flask import g, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from market_intelligence.asset_mapping import currencies_for
from market_intelligence.contracts import VERDICTS
from trading import time_utils as tu
from trading.intelligence import KNOWN_MODELS

from .access import FEATURE_INTELLIGENCE, require_feature
from .auth import admin_required, current_user

_HEADERS = {"Cache-Control": "no-store"}
_ASSET_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_ANALYSIS_STATUSES = frozenset({
    "queued", "running", "completed", "unavailable", "timeout",
    "malformed", "provider_disabled"})
_MAX_LIMIT = 200
_MAX_OFFSET = 100_000


def _err(reason: str, status: int):
    return jsonify(available=False, reason=reason), status, _HEADERS


def _is_admin() -> bool:
    user = current_user()
    return bool(user is not None and getattr(user, "is_admin", False))


def _ts(value):
    return value.isoformat() + "Z" if value is not None else None


def _paging():
    """(limit, offset, error_response). Defaults/bounds are server-side."""
    raw_limit = (request.args.get("limit") or "").strip()
    raw_offset = (request.args.get("offset") or "").strip()
    try:
        limit = int(raw_limit) if raw_limit else 50
        offset = int(raw_offset) if raw_offset else 0
    except ValueError:
        return None, None, _err("invalid_pagination", 400)
    if not (1 <= limit <= _MAX_LIMIT) or not (0 <= offset <= _MAX_OFFSET):
        return None, None, _err("invalid_pagination", 400)
    return limit, offset, None


def _asset_param():
    raw = (request.args.get("asset") or "").strip()
    if not raw:
        return None, None
    if not _ASSET_RE.match(raw):
        return None, _err("invalid_asset", 400)
    return raw.upper(), None


def _parse_iso_utc(raw: str, *, end_of_day: bool = False):
    """ISO date/datetime -> naive UTC. Date-only is midnight UTC (or the
    next midnight when `end_of_day`, for half-open `to` bounds). Returns
    None on unparseable input."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        if "T" not in text:
            parsed = datetime.strptime(text, "%Y-%m-%d")
            return parsed + timedelta(days=1) if end_of_day else parsed
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _bounds(from_name="date_from", to_name="date_to"):
    """(from_utc, to_utc, error). `to` is inclusive unless date-only."""
    raw_from = (request.args.get(from_name) or "").strip()
    raw_to = (request.args.get(to_name) or "").strip()
    from_utc = _parse_iso_utc(raw_from) if raw_from else None
    if raw_from and from_utc is None:
        return None, None, _err(f"invalid_{from_name}", 400)
    to_utc = _parse_iso_utc(raw_to, end_of_day=True) if raw_to else None
    if raw_to and to_utc is None:
        return None, None, _err(f"invalid_{to_name}", 400)
    if from_utc is not None and to_utc is not None and to_utc <= from_utc:
        return None, None, _err("invalid_range", 400)
    return from_utc, to_utc, None


def _ok(items, total, limit, offset, filters):
    return (jsonify(available=True, items=items, total=total, limit=limit,
                    offset=offset, filters=filters), 200, _HEADERS)


def _store_error():
    g.repo.session.rollback()
    return _err("intelligence_unavailable", 503)


# --------------------------------------------------------------------------- #
# Serializers (client shape is the default; admin adds diagnostics)
# --------------------------------------------------------------------------- #
def _news_json(row):
    return {
        "id": row.id, "headline": row.headline, "source": row.source,
        "summary": row.summary, "url": row.url,
        "published_at_utc": _ts(row.published_at_utc),
        "event_at_utc": _ts(row.event_at_utc),
        "assets": list(row.assets or []),
        "currencies": list(row.currencies or []),
        "fetched_at_utc": _ts(row.fetched_at_utc),
    }


def _event_json(row):
    return {
        "id": row.id, "name": row.name, "currency": row.currency,
        "country": row.country, "scheduled_at_utc": _ts(row.scheduled_at_utc),
        "importance": row.importance,
        "provider_importance": row.provider_importance,
        "previous_value": row.previous_value,
        "forecast_value": row.forecast_value,
        "actual_value": row.actual_value,
        "revised_value": row.revised_value, "unit": row.unit,
        "source_url": row.source_url, "updated_at_utc": _ts(row.updated_at_utc),
    }


def _condition_json(row, *, admin: bool, now=None):
    now = now or tu.now_utc()
    computed = row.computed_at_utc
    stale = computed is None or (now - computed) > timedelta(minutes=15)
    item = {
        "id": row.id, "asset": row.asset,
        "computed_at_utc": _ts(computed),
        "as_of_candle_utc": _ts(row.as_of_candle_utc),
        "status": row.status, "volatility_label": row.volatility_label,
        "relative_atr_m5": row.relative_atr_m5,
        "range_expansion": row.range_expansion,
        "spread_points": row.spread_points,
        "atr": dict(row.atr or {}), "is_stale": stale,
    }
    if admin:
        item["detail"] = row.detail or {}
    return item


def _analysis_json(row, *, admin: bool):
    item = {
        "id": row.id, "signal_id": row.signal_id,
        "fingerprint": row.fingerprint, "asset": row.asset,
        "model": row.model, "scope": row.scope,
        "verdict": row.verdict, "status": row.status,
        "summary": row.summary, "facts": row.facts or [],
        "interpretation": row.interpretation or [],
        "bullish_factors": row.bullish_factors or [],
        "bearish_factors": row.bearish_factors or [],
        "risks": row.risks or [], "unknowns": row.unknowns or [],
        "evidence_refs": row.evidence_refs or [],
        "context_as_of_utc": _ts(row.context_as_of_utc),
        "market_data_as_of_utc": _ts(row.market_data_as_of_utc),
        "analyzed_at_utc": _ts(row.analyzed_at_utc),
        "created_at_utc": _ts(row.created_at_utc),
    }
    if admin:
        item.update({
            "provider": row.provider, "provider_model": row.provider_model,
            "prompt_version": row.prompt_version,
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "latency_ms": row.latency_ms, "error_reason": row.error_reason,
            "claimed_at_utc": _ts(row.claimed_at_utc),
            "telegram_message_ids": row.telegram_message_ids,
            "telegram_edit_status": row.telegram_edit_status,
            "telegram_edited_at_utc": _ts(row.telegram_edited_at_utc),
        })
    return item


def _run_json(row):
    return {
        "id": row.id, "provider": row.provider, "kind": row.kind,
        "started_at_utc": _ts(row.started_at_utc),
        "finished_at_utc": _ts(row.finished_at_utc),
        "ok": bool(row.ok), "latency_ms": row.latency_ms,
        "items_count": row.items_count, "error_reason": row.error_reason,
        "detail": row.detail or {},
    }


# --------------------------------------------------------------------------- #
# Registration (called from app.api.register_api)
# --------------------------------------------------------------------------- #
def register_intelligence_api(app) -> None:
    cfg = app.config["CFG"]
    jobs = app.config["JOBS"]

    @app.get("/api/intelligence/analyses")
    @require_feature(FEATURE_INTELLIGENCE)
    def api_intelligence_analyses():
        limit, offset, error = _paging()
        if error is not None:
            return error
        asset, error = _asset_param()
        if error is not None:
            return error
        model = (request.args.get("model") or "").strip().upper() or None
        if model is not None and model not in KNOWN_MODELS:
            return _err("invalid_model", 400)
        verdict = (request.args.get("verdict") or "").strip().upper() or None
        if verdict is not None and verdict not in VERDICTS:
            return _err("invalid_verdict", 400)
        status = (request.args.get("status") or "").strip().lower() or None
        if status is not None and status not in _ANALYSIS_STATUSES:
            return _err("invalid_status", 400)
        from_utc, to_utc, error = _bounds()
        if error is not None:
            return error
        try:
            rows, total = g.repo.intelligence_analyses(
                asset=asset, model=model, verdict=verdict, status=status,
                from_utc=from_utc, to_utc=to_utc, limit=limit, offset=offset)
        except SQLAlchemyError:
            return _store_error()
        admin = _is_admin()
        return _ok([_analysis_json(r, admin=admin) for r in rows], total,
                   limit, offset,
                   {"asset": asset, "model": model, "verdict": verdict,
                    "status": status,
                    "date_from": (request.args.get("date_from") or "").strip() or None,
                    "date_to": (request.args.get("date_to") or "").strip() or None})

    @app.get("/api/intelligence/analyses/<int:signal_id>")
    @require_feature(FEATURE_INTELLIGENCE)
    def api_intelligence_analysis_for_signal(signal_id):
        try:
            row = g.repo.get_analysis_by_signal_id(signal_id)
        except SQLAlchemyError:
            return _store_error()
        if row is None:
            return _err("analysis_not_found", 404)
        return (jsonify(available=True,
                        item=_analysis_json(row, admin=_is_admin())),
                200, _HEADERS)

    @app.get("/api/intelligence/news")
    @require_feature(FEATURE_INTELLIGENCE)
    def api_intelligence_news():
        limit, offset, error = _paging()
        if error is not None:
            return error
        asset, error = _asset_param()
        if error is not None:
            return error
        raw_hours = (request.args.get("since_hours") or "").strip()
        try:
            since_hours = int(raw_hours) if raw_hours else 24
        except ValueError:
            return _err("invalid_since_hours", 400)
        if not (1 <= since_hours <= 2160):
            return _err("invalid_since_hours", 400)
        now = tu.now_utc()
        try:
            rows, total = g.repo.intelligence_news(
                asset=asset, since_utc=now - timedelta(hours=since_hours),
                until_utc=now, limit=limit, offset=offset)
        except SQLAlchemyError:
            return _store_error()
        return _ok([_news_json(r) for r in rows], total, limit, offset,
                   {"asset": asset, "since_hours": since_hours})

    @app.get("/api/intelligence/events")
    @require_feature(FEATURE_INTELLIGENCE)
    def api_intelligence_events():
        limit, offset, error = _paging()
        if error is not None:
            return error
        asset, error = _asset_param()
        if error is not None:
            return error
        from_utc, to_utc, error = _bounds("from", "to")
        if error is not None:
            return error
        now = tu.now_utc()
        from_utc = from_utc if from_utc is not None else now - timedelta(days=1)
        to_utc = to_utc if to_utc is not None else now + timedelta(days=7)
        if to_utc - from_utc > timedelta(days=366):
            return _err("invalid_range", 400)
        currencies = None
        if asset:
            mapped = currencies_for(asset)
            currencies = list(mapped) if mapped else ["__none__"]
        importance = (request.args.get("importance") or "").strip().lower() or None
        if importance is not None and importance not in ("low", "medium", "high"):
            return _err("invalid_importance", 400)
        try:
            rows, total = g.repo.intelligence_events(
                currencies=currencies, from_utc=from_utc, to_utc=to_utc,
                importance=importance, limit=limit, offset=offset)
        except SQLAlchemyError:
            return _store_error()
        return _ok([_event_json(r) for r in rows], total, limit, offset,
                   {"asset": asset,
                    "from": (request.args.get("from") or "").strip() or None,
                    "to": (request.args.get("to") or "").strip() or None,
                    "importance": importance})

    @app.get("/api/intelligence/conditions")
    @require_feature(FEATURE_INTELLIGENCE)
    def api_intelligence_conditions():
        asset, error = _asset_param()
        if error is not None:
            return error
        try:
            rows = g.repo.latest_conditions_by_asset(asset)
        except SQLAlchemyError:
            return _store_error()
        admin = _is_admin()
        now = tu.now_utc()
        items = [_condition_json(r, admin=admin, now=now) for r in rows]
        return _ok(items, len(items), len(items), 0, {"asset": asset})

    @app.get("/api/intelligence/provider-runs")
    @admin_required
    def api_intelligence_provider_runs():
        limit, offset, error = _paging()
        if error is not None:
            return error
        provider = (request.args.get("provider") or "").strip() or None
        kind = (request.args.get("kind") or "").strip() or None
        if provider and not re.match(r"^[A-Za-z0-9_.-]{1,32}$", provider):
            return _err("invalid_provider", 400)
        if kind and not re.match(r"^[A-Za-z0-9_.-]{1,32}$", kind):
            return _err("invalid_kind", 400)
        try:
            rows, total = g.repo.intelligence_provider_runs(
                provider=provider, kind=kind, limit=limit, offset=offset)
        except SQLAlchemyError:
            return _store_error()
        return _ok([_run_json(r) for r in rows], total, limit, offset,
                   {"provider": provider, "kind": kind})

    @app.get("/api/intelligence/status")
    @admin_required
    def api_intelligence_status():
        try:
            recent, _ = g.repo.intelligence_provider_runs(limit=50, offset=0)
            retention_recent, _ = g.repo.intelligence_provider_runs(
                kind="retention", limit=1, offset=0)
        except SQLAlchemyError:
            return _store_error()

        def last_run(matches):
            for row in recent:
                if matches(row):
                    return _run_json(row)
            return None

        queue_obj = getattr(jobs, "_analysis_queue", None)
        drops = getattr(jobs, "_analysis_drops", None)
        retention_thread = getattr(jobs, "_retention_thread", None)
        host = urlparse(cfg.llm_api_url).netloc or ""
        payload = {
            "available": True,
            "intelligence_enabled": bool(cfg.intelligence_enabled),
            "providers": {
                "news": {"name": cfg.news_provider,
                         "last_run": last_run(lambda r: r.kind == "news")},
                "calendar": {"name": cfg.calendar_provider,
                             "last_run": last_run(lambda r: r.kind == "calendar")},
                "llm": {"enabled": bool(cfg.ai_enabled),
                        "model": cfg.llm_model,
                        "provider_host": host,
                        "configured": bool(cfg.llm_api_key)},
            },
            "queue": {
                "depth": queue_obj.qsize() if queue_obj is not None else None,
                "capacity": getattr(queue_obj, "maxsize", None),
                "dropped_total": drops.total if drops is not None else None,
            },
            "retention": {
                "policy_days": {
                    "news": cfg.intelligence_news_retention_days or None,
                    "events": cfg.intelligence_events_retention_days or None,
                    "snapshots": cfg.intelligence_snapshots_retention_days or None,
                    "analyses": cfg.intelligence_analyses_retention_days or None,
                    "provider_runs":
                        cfg.intelligence_provider_runs_retention_days or None,
                },
                "last_run": _run_json(retention_recent[0]) if retention_recent else None,
                "worker_alive": bool(retention_thread is not None
                                     and retention_thread.is_alive()),
            },
            "recent_runs": [_run_json(r) for r in recent[:10]],
        }
        return jsonify(payload), 200, _HEADERS
