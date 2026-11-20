"""Strict, provider-neutral historical market-data ingestion for Model 2.

This module never opens MT5, a database, or a network connection. It normalizes
only caller-supplied CSV files and preserves every detected gap/ordering issue.
No strategy route is evaluated here.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import StringIO
from pathlib import Path
from typing import Iterable

_TIMEFRAME_SECONDS = {"TICK": 0, "M1": 60, "M5": 300, "M15": 900, "H1": 3600, "D1": 86400}
_TIMESTAMP_INTERPRETATIONS = {
    "MT5_DOCUMENTED_UTC",
    "BROKER_WALL_CLOCK_EPOCH",
    "SYNTHETIC_UTC",
    "PROVISIONAL_UNRESOLVED",
}
_TIMESTAMP_VERIFICATION_STATUSES = {
    "VERIFIED",
    "SYNTHETIC_VERIFIED",
    "PROVISIONAL_UNRESOLVED",
}


def _text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value.strip()


def _decimal(value, name: str, *, nonnegative: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not result.is_finite() or (result < 0 if nonnegative else result <= 0):
        raise ValueError(f"Invalid {name}")
    return result


def parse_utc(value: str, semantics: str) -> datetime:
    """Normalize one timestamp to the project's naive-true-UTC convention."""
    value = _text(value, "timestamp")
    if len(value) < 19 or value[10] not in {"T", " "}:
        raise ValueError("Timestamp must include an explicit date and time")
    if semantics == "naive_utc":
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            raise ValueError("naive_utc input must not include an offset")
        return parsed
    if semantics == "utc_iso":
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
            raise ValueError("utc_iso input must carry a zero UTC offset")
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    raise ValueError("Unsupported timestamp semantics")


@dataclass(frozen=True)
class DataSourceManifest:
    dataset_id: str
    asset: str
    contract: str
    source: str
    provenance: str
    timeframe: str
    timestamp_semantics: str
    quote_basis: str
    calendar: str
    gap_policy: str = "reject"  # reject | report
    expected_sha256: str | None = None
    license: str = "unspecified"
    # Parsing semantics (utc_iso/naive_utc) are distinct from what the source
    # epoch means.  A normalized ISO string can still rest on a provisional
    # interpretation, so performance readiness must check these fields.
    timestamp_interpretation: str = "PROVISIONAL_UNRESOLVED"
    timestamp_verification_status: str = "PROVISIONAL_UNRESOLVED"
    timestamp_authority: str = "unspecified"
    # Explicit UTC intervals during which authoritative evidence says the market
    # was closed.  They explain gaps; they never remove or fill rows.
    market_closures: tuple[tuple[str, str], ...] = ()
    # Intervals with no returned bars/quotes but no authoritative closure proof.
    # They remain visible and cannot be promoted to verified closures.
    observed_no_quote_intervals: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        for name in ("dataset_id", "asset", "contract", "source", "provenance", "calendar",
                     "license", "timestamp_authority"):
            object.__setattr__(self, name, _text(getattr(self, name), name))
        if self.timeframe not in _TIMEFRAME_SECONDS:
            raise ValueError("Unsupported timeframe")
        if self.timestamp_semantics not in {"naive_utc", "utc_iso"}:
            raise ValueError("Unsupported timestamp semantics")
        if self.timestamp_interpretation not in _TIMESTAMP_INTERPRETATIONS:
            raise ValueError("Unsupported timestamp interpretation")
        if self.timestamp_verification_status not in _TIMESTAMP_VERIFICATION_STATUSES:
            raise ValueError("Unsupported timestamp verification status")
        if (self.timestamp_verification_status == "SYNTHETIC_VERIFIED"
                and self.timestamp_interpretation != "SYNTHETIC_UTC"):
            raise ValueError("Synthetic verification requires SYNTHETIC_UTC interpretation")
        if self.timestamp_verification_status == "VERIFIED" and self.timestamp_interpretation in {
                "SYNTHETIC_UTC", "PROVISIONAL_UNRESOLVED"}:
            raise ValueError("Verified timestamps need a non-provisional real-data interpretation")
        if self.quote_basis not in {"bid", "ask", "mid", "last", "bid_ask"}:
            raise ValueError("Unsupported quote basis")
        if self.gap_policy not in {"reject", "report"}:
            raise ValueError("gap_policy must be reject or report")
        if self.expected_sha256 is not None:
            digest = self.expected_sha256.lower()
            if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
                raise ValueError("Invalid expected SHA-256")
            object.__setattr__(self, "expected_sha256", digest)
        def normalized_intervals(values, name):
            result: list[tuple[str, str]] = []
            previous_end: datetime | None = None
            for item in values:
                if not isinstance(item, (tuple, list)) or len(item) != 2:
                    raise ValueError(f"{name} entries must be (start, end)")
                start = parse_utc(str(item[0]), self.timestamp_semantics)
                end = parse_utc(str(item[1]), self.timestamp_semantics)
                if end <= start:
                    raise ValueError(f"{name} end must follow its start")
                if previous_end is not None and start < previous_end:
                    raise ValueError(f"{name} must be ordered and non-overlapping")
                previous_end = end
                result.append((str(item[0]).strip(), str(item[1]).strip()))
            return tuple(result)

        closures = normalized_intervals(self.market_closures, "market_closures")
        observed = normalized_intervals(
            self.observed_no_quote_intervals, "observed_no_quote_intervals")
        closure_ranges = [
            (parse_utc(start, self.timestamp_semantics), parse_utc(end, self.timestamp_semantics))
            for start, end in closures
        ]
        for start_text, end_text in observed:
            start = parse_utc(start_text, self.timestamp_semantics)
            end = parse_utc(end_text, self.timestamp_semantics)
            if any(start < closed_end and end > closed_start
                   for closed_start, closed_end in closure_ranges):
                raise ValueError("Observed no-quote interval overlaps a verified market closure")
        object.__setattr__(self, "market_closures", closures)
        object.__setattr__(self, "observed_no_quote_intervals", observed)

    @property
    def timestamp_verified(self) -> bool:
        return self.timestamp_verification_status in {"VERIFIED", "SYNTHETIC_VERIFIED"}

    @property
    def interval_seconds(self) -> int:
        return _TIMEFRAME_SECONDS[self.timeframe]

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


@dataclass(frozen=True)
class BarRecord:
    open_time_utc: datetime
    available_at_utc: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    source_row: int

    def __post_init__(self):
        if self.open_time_utc.tzinfo is not None or self.available_at_utc.tzinfo is not None:
            raise ValueError("Bars use naive true-UTC timestamps")
        if self.available_at_utc <= self.open_time_utc:
            raise ValueError("Bar availability must follow its open")
        for name in ("open", "high", "low", "close"):
            object.__setattr__(self, name, _decimal(getattr(self, name), name))
        object.__setattr__(self, "volume", _decimal(self.volume, "volume", nonnegative=True))
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close) or self.low > self.high:
            raise ValueError("Invalid OHLC geometry")
        if not isinstance(self.source_row, int) or self.source_row < 2:
            raise ValueError("Invalid source row")


@dataclass(frozen=True)
class QuoteRecord:
    at_utc: datetime
    bid: Decimal
    ask: Decimal
    source_row: int
    sequence: int = 0

    def __post_init__(self):
        if self.at_utc.tzinfo is not None:
            raise ValueError("Quotes use naive true-UTC timestamps")
        object.__setattr__(self, "bid", _decimal(self.bid, "bid"))
        object.__setattr__(self, "ask", _decimal(self.ask, "ask"))
        if self.ask < self.bid:
            raise ValueError("Crossed historical quote")
        if not isinstance(self.source_row, int) or self.source_row < 2:
            raise ValueError("Invalid source row")
        if not isinstance(self.sequence, int) or self.sequence < 0:
            raise ValueError("Invalid quote sequence")


@dataclass(frozen=True)
class DataQualityReport:
    rows: int
    first_utc: datetime | None
    last_utc: datetime | None
    duplicate_timestamps: tuple[str, ...]
    out_of_order_rows: tuple[int, ...]
    gaps: tuple[tuple[str, str, int], ...]
    market_closure_gaps: tuple[tuple[str, str, int], ...]
    observed_no_quote_gaps: tuple[tuple[str, str, int], ...]
    warnings: tuple[str, ...]
    blockers: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.blockers and self.rows > 0

    def as_dict(self) -> dict:
        return {
            "rows": self.rows,
            "first_utc": self.first_utc.isoformat() if self.first_utc else None,
            "last_utc": self.last_utc.isoformat() if self.last_utc else None,
            "duplicate_timestamps": list(self.duplicate_timestamps),
            "out_of_order_rows": list(self.out_of_order_rows),
            "gaps": [list(item) for item in self.gaps],
            "market_closure_gaps": [list(item) for item in self.market_closure_gaps],
            "observed_no_quote_gaps": [list(item) for item in self.observed_no_quote_gaps],
            "warnings": list(self.warnings),
            "blockers": list(self.blockers),
            "ready": self.ready,
        }


@dataclass(frozen=True)
class HistoricalDataset:
    manifest: DataSourceManifest
    source_sha256: str
    bars: tuple[BarRecord, ...] = ()
    quotes: tuple[QuoteRecord, ...] = ()
    quality: DataQualityReport | None = None

    @property
    def ready(self) -> bool:
        """Structurally ingestible, including observation-only provisional data."""
        return self.quality is not None and self.quality.ready

    @property
    def performance_blockers(self) -> tuple[str, ...]:
        blockers: list[str] = []
        if not self.ready:
            blockers.extend(self.quality.blockers if self.quality else ("not_validated",))
        if not self.manifest.timestamp_verified:
            blockers.append("timestamp_interpretation_provisional")
        return tuple(dict.fromkeys(blockers))

    @property
    def performance_ready(self) -> bool:
        return not self.performance_blockers

    def as_dict(self) -> dict:
        return {
            "manifest": self.manifest.as_dict(),
            "source_sha256": self.source_sha256,
            "bar_rows": len(self.bars),
            "quote_rows": len(self.quotes),
            "quality": None if self.quality is None else self.quality.as_dict(),
            "performance_blockers": list(self.performance_blockers),
            "performance_ready": self.performance_ready,
        }


def _quality(times: Iterable[datetime], source_rows: Iterable[int],
             manifest: DataSourceManifest,
             sequences: Iterable[int] | None = None) -> DataQualityReport:
    stamps = list(times)
    rows = list(source_rows)
    seqs = list(sequences) if sequences is not None else None
    if seqs is not None and len(seqs) != len(stamps):
        raise ValueError("Quote sequence count does not match timestamp count")
    duplicates: list[str] = []
    out_of_order: list[int] = []
    gaps: list[tuple[str, str, int]] = []
    closure_gaps: list[tuple[str, str, int]] = []
    observed_no_quote_gaps: list[tuple[str, str, int]] = []
    seen: set[object] = set()
    invalid_spacing = False
    interval = manifest.interval_seconds
    closures = [
        (parse_utc(start, manifest.timestamp_semantics),
         parse_utc(end, manifest.timestamp_semantics))
        for start, end in manifest.market_closures
    ]
    observed_no_quote = [
        (parse_utc(start, manifest.timestamp_semantics),
         parse_utc(end, manifest.timestamp_semantics))
        for start, end in manifest.observed_no_quote_intervals
    ]
    for idx, stamp in enumerate(stamps):
        key: object = stamp if seqs is None else (stamp, seqs[idx])
        if key in seen:
            suffix = "" if seqs is None else f"#{seqs[idx]}"
            duplicates.append(stamp.isoformat() + suffix)
        seen.add(key)
        if idx:
            elapsed = (stamp - stamps[idx - 1]).total_seconds()
            sequence_regressed = (
                seqs is not None and seqs[idx] <= seqs[idx - 1]
            )
            if elapsed < 0 or sequence_regressed or (elapsed == 0 and seqs is None):
                out_of_order.append(rows[idx])
            elif interval > 0:
                if elapsed < interval or elapsed % interval:
                    invalid_spacing = True
                if elapsed > interval:
                    gap = (stamps[idx - 1].isoformat(), stamp.isoformat(), int(elapsed))
                    missing_start = stamps[idx - 1] + timedelta(seconds=interval)
                    explained = any(start <= missing_start and end >= stamp
                                    for start, end in closures)
                    observed = any(start <= missing_start and end >= stamp
                                   for start, end in observed_no_quote)
                    if explained:
                        closure_gaps.append(gap)
                    elif observed:
                        observed_no_quote_gaps.append(gap)
                    else:
                        gaps.append(gap)
    blockers: list[str] = []
    warnings: list[str] = []
    if not stamps:
        blockers.append("empty_dataset")
    if duplicates:
        blockers.append("duplicate_timestamps")
    if out_of_order:
        blockers.append("out_of_order_timestamps")
    if invalid_spacing:
        blockers.append("invalid_bar_spacing")
    if gaps:
        (blockers if manifest.gap_policy == "reject" else warnings).append("timestamp_gaps")
    if closure_gaps:
        warnings.append("verified_market_closures")
    if observed_no_quote_gaps:
        warnings.append("observed_no_quote_intervals")
    return DataQualityReport(
        len(stamps), min(stamps) if stamps else None, max(stamps) if stamps else None,
        tuple(duplicates), tuple(out_of_order), tuple(gaps), tuple(closure_gaps),
        tuple(observed_no_quote_gaps), tuple(warnings), tuple(blockers),
    )


def _read(path: str | Path, manifest: DataSourceManifest) -> tuple[bytes, str]:
    raw = Path(path).read_bytes()
    digest = sha256(raw).hexdigest()
    if manifest.expected_sha256 is not None and digest != manifest.expected_sha256:
        raise ValueError("Historical source SHA-256 mismatch")
    return raw, digest


def _csv_rows(raw: bytes, required: set[str]):
    reader = csv.DictReader(StringIO(raw.decode("utf-8-sig")))
    fields = reader.fieldnames
    if fields is None or not required.issubset(fields):
        raise ValueError("CSV is missing required columns")
    if len(fields) != len(set(fields)):
        raise ValueError("CSV has duplicate column names")
    for row in reader:
        if None in row or any(value is None or not value.strip() for value in row.values()):
            raise ValueError(f"CSV row {reader.line_num} has missing or extra values")
        yield reader.line_num, row


def load_bar_csv(path: str | Path, manifest: DataSourceManifest) -> HistoricalDataset:
    """Load normalized bar CSV with time,open,high,low,close[,volume]."""
    raw, digest = _read(path, manifest)
    if manifest.interval_seconds <= 0:
        raise ValueError("Bar CSV requires a fixed bar timeframe")
    if manifest.quote_basis == "bid_ask":
        raise ValueError("Bar CSV requires a single price basis, not bid_ask")
    bars: list[BarRecord] = []
    for row_number, row in _csv_rows(raw, {"time", "open", "high", "low", "close"}):
        opened = parse_utc(row["time"], manifest.timestamp_semantics)
        bars.append(BarRecord(
            opened, opened + timedelta(seconds=manifest.interval_seconds),
            row["open"], row["high"], row["low"], row["close"],
            row.get("volume") or "0", row_number,
        ))
    report = _quality((bar.open_time_utc for bar in bars), (bar.source_row for bar in bars), manifest)
    return HistoricalDataset(manifest, digest, tuple(bars), (), report)


def load_quote_csv(path: str | Path, manifest: DataSourceManifest) -> HistoricalDataset:
    """Load normalized quote CSV with time,bid,ask."""
    if manifest.quote_basis != "bid_ask":
        raise ValueError("Quote CSV requires bid_ask quote basis")
    raw, digest = _read(path, manifest)
    quotes: list[QuoteRecord] = []
    for row_number, row in _csv_rows(raw, {"time", "bid", "ask"}):
        raw_sequence = row.get("sequence")
        try:
            sequence = int(raw_sequence) if raw_sequence is not None else row_number - 1
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid quote sequence on CSV row {row_number}") from exc
        quotes.append(QuoteRecord(parse_utc(row["time"], manifest.timestamp_semantics),
                                  row["bid"], row["ask"], row_number, sequence))
    report = _quality((quote.at_utc for quote in quotes),
                      (quote.source_row for quote in quotes), manifest,
                      (quote.sequence for quote in quotes))
    return HistoricalDataset(manifest, digest, (), tuple(quotes), report)
