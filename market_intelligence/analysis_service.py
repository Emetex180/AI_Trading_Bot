"""Signal-specific AI analysis engine (Phase 3 Task 5, architecture §8).

Advisory only. This service runs entirely on the intelligence worker
thread — never in the scanner's critical path, never in a Flask request —
and it can only read signals/evidence and write `intelligence_analyses`
rows plus the best-effort legacy ``signals.ai_*`` shim (``ai_score`` stays
NULL, D-e). It never touches entries, SL/TP, sizing, MT5, or the executor.

Evidence assembly is deterministic and signal-relative: stored news
associated with the asset in the hours around the signal, calendar events
in [-2h, +8h] for the asset's currencies, and a volatility snapshot
computed from the candles captured at signal time (falling back to the
latest stored snapshot only when fresh relative to the signal). Every
evidence class that cannot be obtained is named in ``missing`` — absence
is never presented as support.

Provider output is untrusted: verdict vocabulary is enforced, every
fact/interpretation item must cite a bundle evidence id, sizes are capped,
and SUPPORTS/CONFLICTS require at least one item with the matching stance
(otherwise the verdict is downgraded to INCONCLUSIVE). An empty evidence
bundle short-circuits to INCONCLUSIVE without calling the provider.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from trading import time_utils as tu

from .asset_mapping import currencies_for
from .contracts import (
    VERDICT_CONFLICTS, VERDICT_INCONCLUSIVE, VERDICT_SUPPORTS,
    VERDICT_UNAVAILABLE, LLM_VERDICTS, PROMPT_VERSION, STANCES,
    ContextBundle, EvidenceRef, ProviderUnavailable)
from .redaction import redact
from .volatility import compute_market_conditions

log = logging.getLogger(__name__)

NEWS_LOOKBACK_HOURS = 4
NEWS_CAP = 8
EVENT_BEFORE_HOURS = 2
EVENT_AFTER_HOURS = 8
EVENT_CAP = 6
EVENT_IMPORTANCE = frozenset({"medium", "high"})
ITEM_CAP = 6
SUMMARY_MAX = 600
ITEM_MAX = 280
SNAPSHOT_FRESH_MINUTES = 15


def _naive_utc(value):
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _clean_str_list(raw, *, cap=ITEM_CAP, max_len=ITEM_MAX):
    out = []
    if not isinstance(raw, (list, tuple)):
        return out
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()[:max_len]
        if text:
            out.append(text)
        if len(out) >= cap:
            break
    return out


def _failure_status(reason: str) -> str:
    if reason in ("disabled", "missing_credentials") or "disabled" in reason:
        return "provider_disabled"
    if reason.startswith("timeout"):
        return "timeout"
    if reason == "malformed_response":
        return "malformed"
    return "unavailable"


class AnalysisService:
    """One queued payload -> one persisted analysis. Idempotent by fingerprint."""

    def __init__(self, repo, provider, *, secrets=(), now_fn=tu.now_utc):
        self.repo = repo
        self.provider = provider
        self.secrets = tuple(s for s in secrets if s)
        self._now = now_fn

    # ------------------------------------------------------------------ #
    # Evidence assembly
    # ------------------------------------------------------------------ #
    def _signal_dict(self, row, payload) -> dict:
        if row is not None:
            return {
                "id": getattr(row, "id", None),
                "fingerprint": row.fingerprint,
                "asset": row.asset,
                "direction": row.direction,
                "model": row.model,
                "entry_time_utc": _naive_utc(row.entry_time_utc).isoformat()
                if _naive_utc(row.entry_time_utc) else None,
                "session_primary": row.session_primary,
                "macro": row.macro,
                "liquidity_type": row.liquidity_type,
                "cisd_tf": row.cisd_tf,
                "rr": row.rr,
            }
        return {
            "id": payload.get("signal_id"),
            "fingerprint": payload.get("fingerprint", ""),
            "asset": payload.get("asset", ""),
            "direction": payload.get("direction", ""),
            "model": payload.get("model", ""),
            "entry_time_utc": payload.get("entry_time_utc"),
        }

    def _assemble_news(self, asset, signal_time, now):
        since = signal_time - timedelta(hours=NEWS_LOOKBACK_HOURS)
        rows = self.repo.recent_news(since_utc=since, limit=100)
        news, refs = [], []
        for row in rows:
            published = _naive_utc(row.published_at_utc)
            if published is None or published > now or published < since:
                continue
            assets = list(getattr(row, "assets", None) or [])
            if asset not in assets:
                continue
            ref_id = f"news:{row.id}"
            news.append({
                "id": ref_id,
                "headline": (row.headline or "")[:512],
                "summary": (row.summary or "")[:600] if row.summary else None,
                "source": row.source,
                "published_at_utc": published.isoformat(),
                "url": row.url,
            })
            refs.append(EvidenceRef(
                kind="news", ref_id=ref_id, label=(row.headline or "")[:200],
                at_utc=published, url=row.url))
            if len(news) >= NEWS_CAP:
                break
        return news, refs

    def _assemble_events(self, asset, signal_time):
        start = signal_time - timedelta(hours=EVENT_BEFORE_HOURS)
        end = signal_time + timedelta(hours=EVENT_AFTER_HOURS)
        currencies = set(currencies_for(asset))
        rows = self.repo.economic_events_in_window(
            start_utc=start, end_utc=end, limit=200)
        events, refs = [], []
        for row in rows:
            if (row.currency or "").upper() not in currencies:
                continue
            if row.importance is not None and row.importance not in EVENT_IMPORTANCE:
                continue
            ref_id = f"event:{row.id}"
            events.append({
                "id": ref_id,
                "name": row.name,
                "currency": row.currency,
                "scheduled_at_utc": _naive_utc(row.scheduled_at_utc).isoformat()
                if _naive_utc(row.scheduled_at_utc) else None,
                "importance": row.importance,
                "previous_value": row.previous_value,
                "forecast_value": row.forecast_value,
                "actual_value": row.actual_value,
                "revised_value": row.revised_value,
                "unit": row.unit,
            })
            refs.append(EvidenceRef(
                kind="event", ref_id=ref_id, label=row.name,
                at_utc=_naive_utc(row.scheduled_at_utc), url=row.source_url))
            if len(events) >= EVENT_CAP:
                break
        return events, refs

    def _assemble_conditions(self, asset, signal_time, payload, now):
        """Volatility from signal-time candles, else a fresh stored snapshot."""
        candles = (payload.get("candles") or {}) if isinstance(payload, dict) else {}
        data_now = signal_time + timedelta(minutes=5)
        cond = None
        if candles:
            try:
                cond = compute_market_conditions(
                    asset, candles, now_utc=data_now)
            except Exception:
                cond = None
        if cond is not None and cond.status == "ok":
            return cond, cond.as_of_candle_utc, None
        # Fallback: latest stored snapshot, only if fresh relative to signal.
        try:
            stored = self.repo.latest_market_condition(asset)
        except Exception:
            stored = None
        if stored is not None and getattr(stored, "status", None) == "ok":
            computed = _naive_utc(getattr(stored, "computed_at_utc", None))
            as_of = _naive_utc(getattr(stored, "as_of_candle_utc", None))
            if (computed is not None and as_of is not None
                    and computed <= now
                    and signal_time - computed <= timedelta(
                        minutes=SNAPSHOT_FRESH_MINUTES)
                    and computed - as_of <= timedelta(
                        minutes=SNAPSHOT_FRESH_MINUTES)):
                return stored, as_of, None
            return None, as_of, f"volatility:stale"
        status = getattr(cond, "status", None) or "unavailable"
        return None, (getattr(cond, "as_of_candle_utc", None) if cond else None), \
            f"volatility:{status}"

    def build_bundle(self, payload, row, now):
        signal_time = _naive_utc(
            getattr(row, "entry_time_utc", None) if row is not None
            else payload.get("entry_time_utc"))
        if signal_time is None:
            signal_time = now
        asset = (getattr(row, "asset", None) or payload.get("asset") or "")
        news, news_refs = self._assemble_news(asset, signal_time, now)
        events, event_refs = self._assemble_events(asset, signal_time)
        cond_obj, market_as_of, vol_missing = self._assemble_conditions(
            asset, signal_time, payload, now)

        missing = []
        if not news:
            missing.append("news")
        if not events:
            missing.append("calendar")
        conditions = None
        vol_refs = []
        if cond_obj is not None:
            if hasattr(cond_obj, "as_row_fields"):  # MarketConditions
                conditions = {
                    "asset": cond_obj.asset, "status": cond_obj.status,
                    "volatility_label": cond_obj.volatility_label,
                    "relative_atr_m5": cond_obj.relative_atr_m5,
                    "atr": dict(cond_obj.atr_by_tf),
                    "as_of_candle_utc": cond_obj.as_of_candle_utc.isoformat()
                    if cond_obj.as_of_candle_utc else None,
                }
                as_of = cond_obj.as_of_candle_utc
            else:  # stored snapshot row
                conditions = {
                    "asset": cond_obj.asset, "status": cond_obj.status,
                    "volatility_label": cond_obj.volatility_label,
                    "relative_atr_m5": cond_obj.relative_atr_m5,
                    "atr": dict(cond_obj.atr or {}),
                    "as_of_candle_utc": _naive_utc(
                        cond_obj.as_of_candle_utc).isoformat()
                    if _naive_utc(cond_obj.as_of_candle_utc) else None,
                }
                as_of = _naive_utc(cond_obj.as_of_candle_utc)
            ref_id = f"volatility:{asset}@{as_of.isoformat() if as_of else ''}"
            vol_refs.append(EvidenceRef(
                kind="volatility", ref_id=ref_id,
                label=f"{asset} volatility: {conditions['volatility_label']}",
                at_utc=as_of))
        elif vol_missing:
            missing.append(vol_missing)

        fingerprint = payload.get("fingerprint") or getattr(row, "fingerprint", "")
        refs = [EvidenceRef(
            kind="signal", ref_id=f"signal:{fingerprint}",
            label=f"{asset} {payload.get('direction') or getattr(row, 'direction', '')}",
            at_utc=signal_time), *news_refs, *event_refs, *vol_refs]
        bundle = ContextBundle(
            signal=self._signal_dict(row, payload),
            news=tuple(news), events=tuple(events), conditions=conditions,
            evidence_refs=tuple(refs), missing=tuple(missing),
            context_as_of_utc=now, market_data_as_of_utc=market_as_of)
        return bundle

    # ------------------------------------------------------------------ #
    # Validation of untrusted provider output
    # ------------------------------------------------------------------ #
    def _validate_items(self, raw, valid_ids):
        items, dropped = [], 0
        if not isinstance(raw, (list, tuple)):
            return items, dropped
        for entry in raw:
            if not isinstance(entry, dict):
                dropped += 1
                continue
            text = str(entry.get("text") or "").strip()[:ITEM_MAX]
            evidence = str(entry.get("evidence") or "").strip()
            stance = str(entry.get("stance") or "neutral").strip().lower()
            if stance not in STANCES:
                stance = "neutral"
            if not text or evidence not in valid_ids:
                dropped += 1
                continue
            items.append({"text": text, "evidence": evidence, "stance": stance})
            if len(items) >= ITEM_CAP:
                break
        return items, dropped

    def validate_output(self, parsed, bundle):
        """Return (verdict, fields) or None when the output is malformed."""
        if not isinstance(parsed, dict):
            return None
        verdict = str(parsed.get("verdict") or "").strip().upper()
        if verdict not in LLM_VERDICTS:
            return None
        valid_ids = bundle.evidence_ids()
        facts, dropped_f = self._validate_items(parsed.get("facts"), valid_ids)
        interp, dropped_i = self._validate_items(
            parsed.get("interpretation"), valid_ids)
        stances = {i["stance"] for i in facts + interp}
        if verdict == VERDICT_SUPPORTS and "supporting" not in stances:
            verdict = VERDICT_INCONCLUSIVE
        elif verdict == VERDICT_CONFLICTS and "conflicting" not in stances:
            verdict = VERDICT_INCONCLUSIVE
        unknowns = _clean_str_list(parsed.get("unknowns"))
        for m in bundle.missing:
            note = f"Missing evidence: {m}"
            if note not in unknowns:
                unknowns.append(note)
        fields = {
            "summary": str(parsed.get("summary") or "").strip()[:SUMMARY_MAX],
            "facts": facts,
            "interpretation": interp,
            "bullish_factors": _clean_str_list(parsed.get("bullish_factors")),
            "bearish_factors": _clean_str_list(parsed.get("bearish_factors")),
            "risks": _clean_str_list(parsed.get("risks")),
            "unknowns": unknowns[:ITEM_CAP + len(bundle.missing)],
            "dropped_evidence_items": dropped_f + dropped_i,
        }
        return verdict, fields

    # ------------------------------------------------------------------ #
    # Legacy shim (best effort; never populates ai_score)
    # ------------------------------------------------------------------ #
    def _legacy_shim(self, signal_id, verdict, status, fields):
        if signal_id is None:
            return
        try:
            if status == "provider_disabled":
                ai_status = "DISABLED"
            elif verdict == VERDICT_UNAVAILABLE:
                ai_status = "AI_UNAVAILABLE"
            else:
                ai_status = "ANALYZED"
            shim = SimpleNamespace(
                ai_status=ai_status, ai_score=None,
                ai_decision=verdict if ai_status == "ANALYZED" else None,
                ai_reasoning=(fields.get("summary") or None)
                if ai_status == "ANALYZED" else None,
                ai_confidence=None,
                ai_strengths=list(fields.get("bullish_factors") or []),
                ai_risks=list(fields.get("risks") or []),
            )
            self.repo.update_signal_ai(signal_id, shim)
        except Exception as exc:  # shim must never fail the analysis
            log.warning("legacy ai shim failed for signal %s: %s", signal_id, exc)

    # ------------------------------------------------------------------ #
    # Main entry point (worker thread only)
    # ------------------------------------------------------------------ #
    def analyze_payload(self, payload) -> dict:
        fingerprint = str(payload.get("fingerprint") or "")
        signal_id = payload.get("signal_id")
        provider_name = getattr(self.provider, "name", "none")
        provider_model = getattr(self.provider, "model", "") or ""
        if not fingerprint:
            return {"fingerprint": "", "status": "rejected_no_fingerprint",
                    "verdict": None}
        row, created = self.repo.get_or_create_analysis({
            "signal_id": signal_id,
            "fingerprint": fingerprint,
            "asset": payload.get("asset") or "",
            "model": payload.get("model") or "",
            "scope": "signal",
            "status": "queued",
            "provider": provider_name,
            "provider_model": provider_model,
            "prompt_version": PROMPT_VERSION,
        })
        if signal_id is None:
            signal_id = getattr(row, "signal_id", None)
        now = self._now()
        if not self.repo.claim_analysis(fingerprint, now_utc=now):
            existing = self.repo.get_analysis_by_fingerprint(fingerprint)
            return {"fingerprint": fingerprint, "status": "duplicate",
                    "verdict": getattr(existing, "verdict", None),
                    "created": created}
        # Claim won: this thread owns the analysis from here on.
        started = time.monotonic()
        signal_row = None
        if signal_id is not None:
            try:
                signal_row = self.repo.get_signal(signal_id)
            except Exception:
                signal_row = None
        # `_finish` is defined before the bundle is built so that a failure
        # during assembly can still finish the row terminally instead of
        # stranding it in `running` (audit M-1). It reads `bundle` lazily.
        bundle = None

        def _finish(verdict, status, fields, error_reason=None,
                    model="", in_tok=None, out_tok=None):
            latency = int((time.monotonic() - started) * 1000)
            finish = {
                "evidence_refs": [r.as_dict() for r in bundle.evidence_refs]
                if bundle is not None else [],
                "context_as_of_utc": now,
                "market_data_as_of_utc": bundle.market_data_as_of_utc
                if bundle is not None else None,
                "provider": provider_name,
                "prompt_version": PROMPT_VERSION,
                "analyzed_at_utc": now,
            }
            finish.update({
                "verdict": verdict, "status": status,
                "summary": fields.get("summary"),
                "facts": fields.get("facts") or [],
                "interpretation": fields.get("interpretation") or [],
                "bullish_factors": fields.get("bullish_factors") or [],
                "bearish_factors": fields.get("bearish_factors") or [],
                "risks": fields.get("risks") or [],
                "unknowns": fields.get("unknowns") or [],
                "provider_model": model or provider_model,
                "input_tokens": in_tok, "output_tokens": out_tok,
                "latency_ms": latency,
                "error_reason": (redact(error_reason, self.secrets)[:512]
                                 if error_reason else None),
            })
            self.repo.finish_analysis(fingerprint, finish)
            self._legacy_shim(signal_id, verdict, status, fields)
            return {"fingerprint": fingerprint, "status": status,
                    "verdict": verdict, "created": created}

        try:
            bundle = self.build_bundle(payload, signal_row, now)
        except Exception as exc:  # never strand a claimed row in `running`
            reason = redact(f"{type(exc).__name__}:{exc}", self.secrets)
            return _finish(VERDICT_UNAVAILABLE, "unavailable", {},
                           error_reason=reason)

        # Empty bundle: no LLM call, absence is not support.
        if not bundle.news and not bundle.events and bundle.conditions is None:
            unknowns = [f"Missing evidence: {m}" for m in bundle.missing]
            return _finish(VERDICT_INCONCLUSIVE, "completed", {
                "summary": "Insufficient evidence available for this signal: "
                           + (", ".join(bundle.missing) or "no evidence"),
                "unknowns": unknowns,
            })

        try:
            raw = self.provider.analyze(bundle)
        except ProviderUnavailable as exc:
            reason = exc.reason or "unavailable"
            return _finish(VERDICT_UNAVAILABLE, _failure_status(reason), {},
                           error_reason=reason)
        except Exception as exc:
            reason = redact(f"{type(exc).__name__}:{exc}", self.secrets)
            return _finish(VERDICT_UNAVAILABLE, "unavailable", {},
                           error_reason=reason)

        validated = self.validate_output(getattr(raw, "parsed", None), bundle)
        if validated is None:
            return _finish(VERDICT_UNAVAILABLE, "malformed", {},
                           error_reason="malformed_response",
                           model=getattr(raw, "model", "") or provider_model,
                           in_tok=getattr(raw, "input_tokens", None),
                           out_tok=getattr(raw, "output_tokens", None))
        verdict, fields = validated
        return _finish(verdict, "completed", fields,
                       model=getattr(raw, "model", "") or provider_model,
                       in_tok=getattr(raw, "input_tokens", None),
                       out_tok=getattr(raw, "output_tokens", None))
