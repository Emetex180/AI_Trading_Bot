"""Local historical market-data access and source validation (Phase 4 Task 3).

This module only reads the hash-pinned MetaQuotes-Demo exports already present
under ``data/history/`` (dedicated XAUUSD manifest dataset and the
multi-symbol raw export with its OFFSET_ADJUSTED_PROVISIONAL timestamp views).
It never opens MT5, the network, the production database or any paid provider.
Missing exports are reported as missing — nothing is interpolated or invented.

Source precedence per configured asset name:

1. a dedicated manifest dataset (``dataset_manifest.json`` with ``asset``), e.g.
   XAUUSD (hash-pinned, UTC-normalised with a documented +3h server offset);
2. an adjusted timestamp view (``timestamp_views/OFFSET_ADJUSTED_PROVISIONAL/
   <SYMBOL>/<SYMBOL>_M1.csv``) for the same export symbol, with spreads read
   from the aligned raw M1 export when its hash matches its metadata.

The only configured-asset → export-symbol alias is ``JP225`` → ``JPN225`` (the
export contract's metadata describes it as the Nikkei 225). Other broker-style
aliases are deliberately NOT applied: the supplemental ``DAX`` export is a
"Global X DAX Germany ETF" and is not the configured ``GER40`` index contract.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from trading import time_utils as tu
from trading.bars import Candle, make_candle

from .contracts import SourceInfo, SpreadSummary

DEDICATED_MANIFEST = "dataset_manifest.json"
VIEW_HYPOTHESIS_ID = "OFFSET_ADJUSTED_PROVISIONAL"
TIMESTAMP_PROVISIONAL = "PROVISIONAL_UNRESOLVED"
TIMESTAMP_INTERPRETATION = "BROKER_WALL_CLOCK_EPOCH"

#: Configured asset -> export symbol, only where the contract identity matches.
EXPORT_SYMBOL_ALIASES: dict[str, str] = {"JP225": "JPN225"}

#: Source kinds.
KIND_DEDICATED = "dedicated_manifest"
KIND_ADJUSTED_VIEW = "adjusted_view"
KIND_NONE = "none"

#: Spread evidence needs at least this share of bars carrying a positive value;
#: below it the summary is "limited" (and "unavailable" with no positive value).
SPREAD_MIN_POSITIVE_COVERAGE = 0.5

_EPOCH = datetime(1970, 1, 1)


def _sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _json_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _parse_utc_z(text: str) -> datetime | None:
    """Parse a UTC ISO timestamp (trailing Z or +00:00) into naive UTC."""
    value = (text or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(
            value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _finite_float(text) -> float | None:
    try:
        value = float(str(text).strip())
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


@dataclass
class _Descriptor:
    asset: str
    export_symbol: str
    kind: str
    dataset: str
    bars_path: Path
    bars_file: str
    expected_sha: str | None
    declared_rows: int | None
    timestamp_interpretation: str
    timestamp_verification_status: str
    offset_hours: float | None
    raw_csv_path: Path | None
    raw_expected_sha: str | None
    metadata: dict
    contract_name: str | None = None
    contract_description: str | None = None
    contract_path: str | None = None
    point_size: float | None = None
    contract_verified: bool = False


@dataclass
class LoadedM1:
    """Parsed M1 rows + source validation statistics for one asset."""

    asset: str
    source: SourceInfo
    candles: list[Candle] = field(default_factory=list)
    spreads: dict[datetime, int] = field(default_factory=dict)
    point_size: float | None = None
    row_count: int = 0
    parse_invalid: int = 0
    timestamp_mismatch: int = 0
    unparseable_timestamps: int = 0
    raw_spread_rows: int = 0
    raw_spread_hash_verified: bool = False
    raw_spread_error: str | None = None


_PARSE_CACHE: dict[tuple, object] = {}


def _cache_key(path: Path, *extra) -> tuple | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size, *extra)


def _cached_parse(path: Path, kind: str, offset_hours: float | None
                  ) -> tuple[list[Candle], dict[datetime, int], dict] | None:
    key = _cache_key(path, kind, offset_hours)
    if key is None:
        return None
    cached = _PARSE_CACHE.get(key)
    if cached is None:
        return None
    candles, spreads, stats = cached
    return list(candles), dict(spreads), dict(stats)


def _store_parse(path: Path, kind: str, offset_hours: float | None,
                 candles: list[Candle], spreads: dict[datetime, int],
                 stats: dict) -> None:
    key = _cache_key(path, kind, offset_hours)
    if key is None:
        return
    if len(_PARSE_CACHE) > 64:
        _PARSE_CACHE.clear()
    _PARSE_CACHE[key] = (list(candles), dict(spreads), dict(stats))


class LocalHistoryStore:
    """Read-only access to the local ``data/history`` exports."""

    def __init__(self, root: str | Path | None = None):
        if root is None:
            from config import DATA_DIR
            root = Path(DATA_DIR) / "history"
        self.root = Path(root)

    # ------------------------------------------------------------------ #
    # Discovery
    # ------------------------------------------------------------------ #
    def _discover(self) -> tuple[dict[str, _Descriptor], dict[str, _Descriptor],
                                 dict[str, str]]:
        dedicated: dict[str, _Descriptor] = {}
        views: dict[str, _Descriptor] = {}
        blocked: dict[str, str] = {}
        if not self.root.is_dir():
            return dedicated, views, blocked
        for dataset_dir in sorted(p for p in self.root.iterdir() if p.is_dir()):
            manifest = _json_file(dataset_dir / DEDICATED_MANIFEST)
            if manifest is not None:
                desc = self._dedicated_descriptor(dataset_dir, manifest)
                if desc is not None and desc.asset not in dedicated:
                    dedicated[desc.asset] = desc
            view_root = dataset_dir / "timestamp_views" / VIEW_HYPOTHESIS_ID
            if view_root.is_dir():
                for symbol_dir in sorted(p for p in view_root.iterdir()
                                         if p.is_dir()):
                    desc = self._view_descriptor(dataset_dir, symbol_dir)
                    if desc is not None and desc.export_symbol not in views:
                        views[desc.export_symbol] = desc
            for sub in sorted(p for p in dataset_dir.iterdir() if p.is_dir()):
                failure = _json_file(sub / "failure.json")
                if failure is not None:
                    blocked.setdefault(
                        sub.name,
                        str(failure.get("status") or "RAW_EXPORT_BLOCKED"))
        return dedicated, views, blocked

    def _dedicated_descriptor(self, dataset_dir: Path,
                              manifest: dict) -> _Descriptor | None:
        asset = str(manifest.get("asset") or "").strip()
        bars = ((manifest.get("files") or {}).get("bars") or {})
        bars_name = str(bars.get("path") or "").strip()
        if not asset or not bars_name:
            return None
        normalization = manifest.get("timestamp_normalization") or {}
        calendar = normalization.get("server_offset_calendar") or []
        offset = None
        if len(calendar) == 1:
            try:
                offset = float(calendar[0].get("server_minus_utc_hours"))
            except (TypeError, ValueError):
                offset = None
        metadata = {}
        for path in sorted(dataset_dir.glob("*_metadata.json")):
            loaded = _json_file(path)
            if loaded is not None:
                metadata = loaded
                break
        spec = metadata.get("symbol_specification") or {}
        return _Descriptor(
            asset=asset, export_symbol=asset, kind=KIND_DEDICATED,
            dataset=self._relative(dataset_dir),
            bars_path=dataset_dir / bars_name,
            bars_file=self._relative(dataset_dir / bars_name),
            expected_sha=bars.get("sha256"),
            declared_rows=bars.get("rows"),
            timestamp_interpretation=TIMESTAMP_INTERPRETATION,
            timestamp_verification_status=TIMESTAMP_PROVISIONAL,
            offset_hours=offset,
            raw_csv_path=None, raw_expected_sha=None, metadata=metadata,
            contract_name=str(metadata.get("exact_symbol") or spec.get("name") or "") or None,
            contract_description=str(spec.get("description") or "") or None,
            contract_path=str(spec.get("path") or "") or None,
            point_size=_positive_or_none(spec.get("point")),
            contract_verified=bool(
                str(metadata.get("exact_symbol") or spec.get("name") or "") == asset
                and str(spec.get("description") or "").strip()),
        )

    def _view_descriptor(self, dataset_dir: Path,
                         symbol_dir: Path) -> _Descriptor | None:
        symbol = symbol_dir.name
        descriptor = _json_file(symbol_dir / "timestamp_view.json")
        csv_path = symbol_dir / f"{symbol}_M1.csv"
        if descriptor is None or not csv_path.is_file():
            return None
        hypothesis = descriptor.get("timestamp_hypothesis") or {}
        bars = descriptor.get("bars") or {}
        raw_csv = dataset_dir / symbol / f"{symbol}_M1_raw.csv"
        raw_meta = _json_file(dataset_dir / symbol / f"{symbol}_raw_metadata.json") or {}
        snapshot = raw_meta.get("contract_snapshot") or {}
        raw_expected = ((raw_meta.get("datasets") or {}).get("bars") or {}).get("sha256")
        if not raw_csv.is_file():
            raw_csv = None
            raw_expected = None
        try:
            offset = float(hypothesis.get("offset_hours"))
        except (TypeError, ValueError):
            offset = None
        name = str(snapshot.get("name") or "") or None
        description = str(snapshot.get("description") or "") or None
        return _Descriptor(
            asset=symbol, export_symbol=symbol, kind=KIND_ADJUSTED_VIEW,
            dataset=self._relative(dataset_dir),
            bars_path=csv_path,
            bars_file=self._relative(csv_path),
            expected_sha=bars.get("sha256"),
            declared_rows=bars.get("rows"),
            timestamp_interpretation=str(hypothesis.get("interpretation")
                                         or TIMESTAMP_INTERPRETATION),
            timestamp_verification_status=str(
                descriptor.get("timestamp_verification_status")
                or TIMESTAMP_PROVISIONAL),
            offset_hours=offset,
            raw_csv_path=raw_csv, raw_expected_sha=raw_expected,
            metadata=raw_meta,
            contract_name=name, contract_description=description,
            contract_path=str(snapshot.get("path") or "") or None,
            point_size=_positive_or_none(snapshot.get("point")),
            contract_verified=bool(name == symbol and description),
        )

    def _relative(self, path: Path) -> str:
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return path.as_posix()

    # ------------------------------------------------------------------ #
    # Loading
    # ------------------------------------------------------------------ #
    def load_m1(self, asset: str, *, enabled: bool = True) -> LoadedM1:
        """Load and validate the M1 series for one configured asset name."""
        dedicated, views, blocked = self._discover()
        descriptor = dedicated.get(asset)
        if descriptor is None:
            symbol = EXPORT_SYMBOL_ALIASES.get(asset, asset)
            descriptor = views.get(symbol)
            if descriptor is None:
                if asset in blocked or symbol in blocked:
                    reason = "export_blocked"
                    status = "missing"
                else:
                    reason = "no_local_export"
                    status = "missing"
                notes = ("export_blocked",) if reason == "export_blocked" else (
                    "no_matching_export_contract",)
                return LoadedM1(
                    asset=asset,
                    source=SourceInfo(
                        asset=asset, configured=True, enabled=enabled,
                        export_symbol=symbol if symbol in blocked else None,
                        status=status, reason=reason, source_kind=KIND_NONE,
                        dataset=None, bars_file=None, rows=0, sha256=None,
                        hash_verified=False, timestamp_interpretation=None,
                        timestamp_verification_status=None, offset_hours=None,
                        contract_verified=False, contract_description=None,
                        contract_path=None, notes=notes))
        if descriptor.kind == KIND_DEDICATED:
            return self._load_dedicated(descriptor, asset, enabled)
        return self._load_view(descriptor, asset, enabled)

    def _invalid_source(self, descriptor: _Descriptor, asset: str, *,
                        enabled: bool, reason: str, notes: tuple[str, ...],
                        rows: int = 0, actual_sha: str | None = None,
                        point_size: float | None = None,
                        raw_spread_error: str | None = None) -> LoadedM1:
        source = SourceInfo(
            asset=asset, configured=True, enabled=enabled,
            export_symbol=descriptor.export_symbol, status="invalid",
            reason=reason, source_kind=descriptor.kind,
            dataset=descriptor.dataset, bars_file=descriptor.bars_file,
            rows=rows, sha256=actual_sha, hash_verified=False,
            timestamp_interpretation=descriptor.timestamp_interpretation,
            timestamp_verification_status=descriptor.timestamp_verification_status,
            offset_hours=descriptor.offset_hours,
            contract_verified=descriptor.contract_verified,
            contract_description=descriptor.contract_description,
            contract_path=descriptor.contract_path, notes=notes)
        return LoadedM1(asset=asset, source=source,
                        point_size=descriptor.point_size,
                        raw_spread_error=raw_spread_error)

    def _load_dedicated(self, descriptor: _Descriptor, asset: str,
                        enabled: bool) -> LoadedM1:
        path = descriptor.bars_path
        actual = _sha256_file(path)
        if actual is None:
            return self._invalid_source(
                descriptor, asset, enabled=enabled, reason="unreadable",
                notes=("source_file_unreadable",))
        notes: list[str] = ["dedicated_manifest_source",
                            "timestamp_provisional_unresolved"]
        if descriptor.expected_sha:
            if actual.lower() != str(descriptor.expected_sha).lower():
                return self._invalid_source(
                    descriptor, asset, enabled=enabled, reason="hash_mismatch",
                    notes=("sha256_mismatch",), actual_sha=actual)
            hash_verified = True
        else:
            hash_verified = False
            notes.append("sha256_not_declared")
        candles, spreads, stats = self._parse_csv(
            path, kind=descriptor.kind, offset_hours=descriptor.offset_hours,
            raw_spreads=None)
        if descriptor.declared_rows is not None and stats["rows"] != descriptor.declared_rows:
            return self._invalid_source(
                descriptor, asset, enabled=enabled, reason="row_count_mismatch",
                notes=("declared_row_count_mismatch",), rows=stats["rows"],
                actual_sha=actual)
        if stats["unparseable"] or stats["unparseable_timestamps"]:
            notes.append("unparseable_rows_skipped")
        if stats["timestamp_mismatch"]:
            notes.append("timestamp_formula_mismatch_rows_skipped")
        if not descriptor.contract_verified:
            notes.append("contract_identity_unverified")
        source = SourceInfo(
            asset=asset, configured=True, enabled=enabled,
            export_symbol=descriptor.export_symbol, status="available",
            reason="ok", source_kind=descriptor.kind,
            dataset=descriptor.dataset, bars_file=descriptor.bars_file,
            rows=stats["rows"], sha256=actual, hash_verified=hash_verified,
            timestamp_interpretation=descriptor.timestamp_interpretation,
            timestamp_verification_status=descriptor.timestamp_verification_status,
            offset_hours=descriptor.offset_hours,
            contract_verified=descriptor.contract_verified,
            contract_description=descriptor.contract_description,
            contract_path=descriptor.contract_path, notes=tuple(notes))
        return LoadedM1(
            asset=asset, source=source, candles=candles, spreads=spreads,
            point_size=descriptor.point_size, row_count=stats["rows"],
            parse_invalid=stats["unparseable"],
            timestamp_mismatch=stats["timestamp_mismatch"],
            unparseable_timestamps=stats["unparseable_timestamps"])

    def _load_view(self, descriptor: _Descriptor, asset: str,
                   enabled: bool) -> LoadedM1:
        path = descriptor.bars_path
        actual = _sha256_file(path)
        if actual is None:
            return self._invalid_source(
                descriptor, asset, enabled=enabled, reason="unreadable",
                notes=("source_file_unreadable",))
        notes: list[str] = ["offset_adjusted_provisional_view"]
        if descriptor.timestamp_verification_status == TIMESTAMP_PROVISIONAL:
            notes.append("timestamp_provisional_unresolved")
        if descriptor.expected_sha:
            if actual.lower() != str(descriptor.expected_sha).lower():
                return self._invalid_source(
                    descriptor, asset, enabled=enabled, reason="hash_mismatch",
                    notes=("sha256_mismatch",), actual_sha=actual)
            hash_verified = True
        else:
            hash_verified = False
            notes.append("sha256_not_declared")

        # Raw M1 (same export) is the spread source, keyed by raw epoch.
        raw_spreads: dict[int, int] = {}
        raw_error: str | None = None
        raw_rows = 0
        raw_hash_ok = False
        if descriptor.raw_csv_path is None:
            raw_error = "raw_m1_missing"
            notes.append("spread_source_missing")
        else:
            raw_actual = _sha256_file(descriptor.raw_csv_path)
            if raw_actual is None:
                raw_error = "raw_m1_unreadable"
                notes.append("spread_source_unreadable")
            elif (descriptor.raw_expected_sha
                  and raw_actual.lower() != str(descriptor.raw_expected_sha).lower()):
                raw_error = "raw_m1_hash_mismatch"
                notes.append("spread_source_hash_mismatch")
            else:
                raw_hash_ok = bool(descriptor.raw_expected_sha)
                if not descriptor.raw_expected_sha:
                    notes.append("raw_sha256_not_declared")
                raw_spreads, raw_rows, raw_parse_err = self._read_raw_spreads(
                    descriptor.raw_csv_path)
                if raw_parse_err:
                    raw_error = raw_parse_err
                    notes.append("spread_source_unparseable")

        candles, spreads, stats = self._parse_csv(
            path, kind=descriptor.kind, offset_hours=descriptor.offset_hours,
            raw_spreads=raw_spreads,
            raw_key=(_cache_key(descriptor.raw_csv_path, "raw_spreads")
                     if descriptor.raw_csv_path is not None else None))
        if descriptor.declared_rows is not None and stats["rows"] != descriptor.declared_rows:
            return self._invalid_source(
                descriptor, asset, enabled=enabled, reason="row_count_mismatch",
                notes=("declared_row_count_mismatch",), rows=stats["rows"],
                actual_sha=actual, raw_spread_error=raw_error)
        if stats["unparseable"] or stats["unparseable_timestamps"]:
            notes.append("unparseable_rows_skipped")
        if stats["timestamp_mismatch"]:
            notes.append("timestamp_formula_mismatch_rows_skipped")
        if not descriptor.contract_verified:
            notes.append("contract_identity_unverified")
        source = SourceInfo(
            asset=asset, configured=True, enabled=enabled,
            export_symbol=descriptor.export_symbol, status="available",
            reason="ok", source_kind=descriptor.kind,
            dataset=descriptor.dataset, bars_file=descriptor.bars_file,
            rows=stats["rows"], sha256=actual, hash_verified=hash_verified,
            timestamp_interpretation=descriptor.timestamp_interpretation,
            timestamp_verification_status=descriptor.timestamp_verification_status,
            offset_hours=descriptor.offset_hours,
            contract_verified=descriptor.contract_verified,
            contract_description=descriptor.contract_description,
            contract_path=descriptor.contract_path, notes=tuple(notes))
        return LoadedM1(
            asset=asset, source=source, candles=candles, spreads=spreads,
            point_size=descriptor.point_size, row_count=stats["rows"],
            parse_invalid=stats["unparseable"],
            timestamp_mismatch=stats["timestamp_mismatch"],
            unparseable_timestamps=stats["unparseable_timestamps"],
            raw_spread_rows=raw_rows, raw_spread_hash_verified=raw_hash_ok,
            raw_spread_error=raw_error)

    # ------------------------------------------------------------------ #
    # CSV parsing
    # ------------------------------------------------------------------ #
    @staticmethod
    def _read_raw_spreads(path: Path) -> tuple[dict[int, int], int, str | None]:
        key = _cache_key(path, "raw_spreads")
        cached = _PARSE_CACHE.get(key) if key is not None else None
        if cached is not None:
            spreads, rows, error = cached
            return dict(spreads), rows, error
        result = LocalHistoryStore._read_raw_spreads_uncached(path)
        if key is not None and result[2] is None:
            if len(_PARSE_CACHE) > 64:
                _PARSE_CACHE.clear()
            _PARSE_CACHE[key] = (dict(result[0]), result[1], result[2])
        return result

    @staticmethod
    def _read_raw_spreads_uncached(path: Path) -> tuple[dict[int, int], int, str | None]:
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                if not reader.fieldnames or "spread_points" not in reader.fieldnames:
                    return {}, 0, "raw_m1_missing_spread_column"
                if "time_epoch_raw" not in reader.fieldnames:
                    return {}, 0, "raw_m1_missing_epoch_column"
                out: dict[int, int] = {}
                rows = 0
                for row in reader:
                    rows += 1
                    try:
                        epoch = int(str(row.get("time_epoch_raw") or "").strip())
                    except ValueError:
                        continue
                    raw = str(row.get("spread_points") or "").strip()
                    if raw == "":
                        continue
                    value = _finite_float(raw)
                    if value is None or value < 0:
                        continue
                    out.setdefault(epoch, int(value))
        except OSError:
            return {}, 0, "raw_m1_unreadable"
        return out, rows, None

    @staticmethod
    def _parse_csv(path: Path, *, kind: str, offset_hours: float | None,
                   raw_spreads: dict[int, int] | None = None,
                   raw_key: tuple | None = None
                   ) -> tuple[list[Candle], dict[datetime, int], dict]:
        tag = kind if raw_key is None else f"{kind}:{raw_key}"
        cached = _cached_parse(path, tag, offset_hours)
        if cached is not None:
            return cached
        candles, spreads, stats = LocalHistoryStore._parse_csv_uncached(
            path, kind=kind, offset_hours=offset_hours,
            raw_spreads=raw_spreads)
        _store_parse(path, tag, offset_hours, candles, spreads, stats)
        return candles, spreads, stats

    @staticmethod
    def _parse_csv_uncached(path: Path, *, kind: str, offset_hours: float | None,
                            raw_spreads: dict[int, int] | None = None
                            ) -> tuple[list[Candle], dict[datetime, int], dict]:
        candles: list[Candle] = []
        spreads: dict[datetime, int] = {}
        stats = {"rows": 0, "unparseable": 0, "unparseable_timestamps": 0,
                 "timestamp_mismatch": 0}
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                for row in reader:
                    stats["rows"] += 1
                    timestamp = _parse_utc_z(str(row.get("time") or ""))
                    if timestamp is None:
                        stats["unparseable_timestamps"] += 1
                        continue
                    if offset_hours is not None:
                        epoch_col = ("time_epoch_server" if kind == KIND_DEDICATED
                                     else "time_epoch_raw")
                        raw_epoch = str(row.get(epoch_col) or "").strip()
                        if raw_epoch:
                            try:
                                epoch = int(raw_epoch)
                            except ValueError:
                                stats["timestamp_mismatch"] += 1
                                continue
                            expected = _EPOCH + timedelta(seconds=epoch) - timedelta(
                                hours=float(offset_hours))
                            if expected != timestamp:
                                stats["timestamp_mismatch"] += 1
                                continue
                    o = _finite_float(row.get("open"))
                    h = _finite_float(row.get("high"))
                    l = _finite_float(row.get("low"))
                    c = _finite_float(row.get("close"))
                    if None in (o, h, l, c):
                        stats["unparseable"] += 1
                        continue
                    volume_raw = _finite_float(row.get("volume"))
                    volume = int(volume_raw) if volume_raw is not None and volume_raw >= 0 else 0
                    candles.append(make_candle(timestamp, o, h, l, c, volume))
                    spread_raw = str(row.get("spread_points") or "").strip()
                    value: int | None = None
                    if spread_raw != "":
                        parsed = _finite_float(spread_raw)
                        if parsed is not None and parsed >= 0:
                            value = int(parsed)
                    elif raw_spreads is not None:
                        epoch_raw = str(row.get("time_epoch_raw") or "").strip()
                        try:
                            value = raw_spreads.get(int(epoch_raw))
                        except ValueError:
                            value = None
                    if value is not None:
                        spreads.setdefault(timestamp, value)
        except OSError:
            return [], {}, stats
        return candles, spreads, stats


def _positive_or_none(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


# --------------------------------------------------------------------------- #
# Spread summary (computed from M1 rows actually used)
# --------------------------------------------------------------------------- #
def summarize_spread(asset: str, m1_candles: list[Candle],
                     spreads: dict[datetime, int],
                     point_size: float | None) -> SpreadSummary:
    """Summarise recorded spread evidence; zero/missing is never filled in."""
    notes: list[str] = []
    bars = len(m1_candles)
    with_record = 0
    positive: list[int] = []
    zero = 0
    missing = 0
    for candle in m1_candles:
        if candle.t_utc not in spreads:
            missing += 1
            continue
        with_record += 1
        value = spreads[candle.t_utc]
        if value > 0:
            positive.append(value)
        else:
            zero += 1
    latest_raw = spreads.get(m1_candles[-1].t_utc) if m1_candles else None
    latest_points = latest_raw if latest_raw and latest_raw > 0 else None
    coverage = (len(positive) / bars) if bars else None
    if not positive:
        status = "unavailable"
    elif coverage is not None and coverage < SPREAD_MIN_POSITIVE_COVERAGE:
        status = "limited"
    else:
        status = "usable"
    if bars == 0:
        notes.append("no_m1_rows")
    if zero:
        notes.append("zero_spread_points_not_treated_as_evidence")
    if missing:
        notes.append("bars_without_spread_record")
    if latest_raw is not None and latest_raw <= 0:
        notes.append("latest_spread_record_is_zero")
    if positive:
        ordered = sorted(positive)
        n = len(ordered)
        median = (ordered[(n - 1) // 2] + ordered[n // 2]) / 2.0
        mean = sum(ordered) / n
        min_positive = ordered[0]
        max_points = ordered[-1]
        median_price = (median * point_size) if point_size else None
    else:
        median = mean = median_price = None
        min_positive = max_points = None
    if point_size is None and positive:
        notes.append("point_size_unavailable")
    return SpreadSummary(
        asset=asset, unit="broker_points", m1_bars=bars,
        bars_with_record=with_record, positive_bars=len(positive),
        zero_bars=zero, missing_bars=missing,
        positive_coverage_ratio=round(coverage, 6) if coverage is not None else None,
        latest_raw_points=latest_raw, latest_points=latest_points,
        median_points=round(median, 6) if median is not None else None,
        mean_points=round(mean, 6) if mean is not None else None,
        min_positive_points=min_positive, max_points=max_points,
        point_size=point_size,
        median_spread_price=round(median_price, 8) if median_price is not None else None,
        status=status, notes=tuple(notes))
