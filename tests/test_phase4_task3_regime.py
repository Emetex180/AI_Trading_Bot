"""Phase 4 Task 3: deterministic market-intelligence & regime analysis.

Focused offline tests. All fixtures are synthetic candles or temporary export
trees; the production database, the real ``data/history`` exports, MT5 and the
network are never touched. These tests pin:

* the seven regime classifications and their documented precedence;
* data-quality statuses (valid / incomplete / stale / missing / invalid /
  insufficient history), missing/duplicate/invalid rows and no fabricated fill;
* per-instrument analysis and independent per-timeframe aggregation;
* the existing NY-clock session definitions and boundaries (incl. DST);
* historical analysis without lookahead, transitions/durations, reproducibility;
* the read-only admin API and its access control;
* that nothing in the regime package is imported by a trading model, risk,
  scanner or executor module.
"""
from __future__ import annotations

import calendar as _cal
import csv
import hashlib
import json
import math
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.web import create_app
from config import get_settings
from database.models import ROLE_ADMIN, ROLE_CLIENT
from market_intelligence.regime import analysis as ra
from market_intelligence.regime import contracts as rc
from market_intelligence.regime.data import LocalHistoryStore, summarize_spread
from market_intelligence.regime.history import build_history
from market_intelligence.regime.service import (
    build_regime_report, report_to_dict)
from trading import time_utils as tu
from trading.bars import make_candle

from test_web import _FakeJobs, _sign_in

ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- #
# Synthetic market data builders
# --------------------------------------------------------------------------- #
def rows_from_closes(closes: list[float], wick: float = 0.05,
                     start_price: float | None = None) -> list[tuple]:
    """(open, high, low, close) rows where each bar opens at the prior close.

    Every row is valid OHLC: the high/low envelope covers both open and close
    and the wick is at least the open→close move (so the fixture can never be
    rejected by the validator).
    """
    rows: list[tuple] = []
    for i, close in enumerate(closes):
        open_ = start_price if (i == 0 and start_price is not None) else (
            closes[i - 1] if i else close)
        rows.append((open_, max(open_, close) + wick,
                     min(open_, close) - wick, max(0.01, close)))
    return rows


def alternating(n: int, amplitude: float, wick: float,
                centre: float = 100.0) -> list[tuple]:
    """n bars alternating ±amplitude around ``centre`` with a fixed wick."""
    rows: list[tuple] = []
    current = centre
    for i in range(n):
        close = centre + (amplitude if i % 2 else -amplitude)
        rows.append((current, max(current, close) + wick,
                     min(current, close) - wick, close))
        current = close
    return rows


def trend_rows(n: int, step: float, wick: float, start: float = 100.0) -> list[tuple]:
    """A valid-OHLC steady trend: each bar opens at the prior close and closes
    ``step`` away, with the wick added beyond the open/close envelope."""
    rows: list[tuple] = []
    current = start
    for _ in range(n):
        close = current + step
        rows.append((current, max(current, close) + wick,
                     min(current, close) - wick, close))
        current = close
    return rows


def make_bars(rows: list[tuple], start: datetime | None = None) -> list:
    start = start or datetime(2026, 9, 1, 0, 0)
    return [make_candle(start + timedelta(minutes=i), o, h, l, c)
            for i, (o, h, l, c) in enumerate(rows)]


def features_for(rows: list[tuple], start: datetime | None = None):
    bars = make_bars(rows, start)
    return ra.compute_feature_series(bars, 1)


# Canonical fixtures — one observable regime each (verified in the doc).
TREND_UP = trend_rows(120, 0.5, 0.5)
TREND_DOWN = trend_rows(120, -0.5, 0.5)
RANGING = rows_from_closes(
    [100 + 0.5 * math.sin(i * math.pi / 10) for i in range(140)], wick=0.2)
HIGH_VOL = (alternating(120, 0.04, 0.01) + alternating(40, 0.8, 0.3))
LOW_VOL = (alternating(120, 1.5, 0.3) + alternating(40, 0.04, 0.01))


def _expansion_rows() -> list[tuple]:
    rows = alternating(100, 0.1, 0.01)
    current = rows[-1][3]
    for i in range(20):
        amp = 0.1 + 0.05 * i
        close = 100 + (amp if i % 2 else -amp)
        rows.append((current, max(current, close) + 0.05,
                     min(current, close) - 0.05, close))
        current = close
    return rows


def _contraction_rows() -> list[tuple]:
    rows = alternating(100, 1.5, 0.3)
    current = rows[-1][3]
    for i in range(20):
        amp = max(0.05, 1.5 - 0.08 * i)
        close = 100 + (amp if i % 2 else -amp)
        rows.append((current, max(current, close) + 0.05,
                     min(current, close) - 0.05, close))
        current = close
    return rows


def _unclear_rows() -> list[tuple]:
    rows: list[tuple] = []
    current = 100.0
    for i in range(150):
        step = 0.45 if i % 2 == 0 else -0.25
        close = current + step
        rows.append((current, max(current, close) + 0.2,
                     min(current, close) - 0.2, close))
        current = close
    return rows


def _trend_high_vol_rows() -> list[tuple]:
    rows: list[tuple] = []
    current = 100.0
    for _ in range(100):
        close = current + 0.5
        rows.append((current, close + 0.1, current - 0.1, close))
        current = close
    for _ in range(40):
        close = current + 0.5
        rows.append((current, close + 1.0, current - 1.0, close))
        current = close
    return rows


EXPANSION = _expansion_rows()
CONTRACTION = _contraction_rows()
UNCLEAR = _unclear_rows()
TREND_HIGH_VOL = _trend_high_vol_rows()


def last_feature(rows: list[tuple]):
    return features_for(rows)[-1]


# --------------------------------------------------------------------------- #
# Temporary export trees (dedicated manifest + adjusted view)
# --------------------------------------------------------------------------- #
def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _utc_z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(dt: datetime) -> int:
    return int(_cal.timegm(dt.timetuple()))


def write_dedicated_dataset(root: Path, asset: str, rows: list[tuple],
                            *, start: datetime, corrupt_sha: bool = False,
                            declared_rows: int | None = None) -> Path:
    """A dedicated manifest dataset (UTC-normalised with a +3h server offset).

    ``rows`` are (open, high, low, close) per M1 minute; ``spread_points`` is
    written as a fixed 12 points, matching the dedicated XAUUSD export layout.
    """
    dataset = root / f"metaquotes-demo-{asset.lower()}"
    dataset.mkdir(parents=True, exist_ok=True)
    csv_path = dataset / f"{asset}_M1.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["time", "time_server", "time_epoch_server",
                         "server_utc_offset_hours", "open", "high", "low",
                         "close", "volume", "spread_points", "real_volume"])
        for i, (o, h, l, c) in enumerate(rows):
            t = start + timedelta(minutes=i)
            writer.writerow([_utc_z(t), (t + timedelta(hours=3)).strftime(
                "%Y-%m-%dT%H:%M:%S"), _epoch(t + timedelta(hours=3)), 3.0,
                o, h, l, c, 10, 12, 0])
    sha = _sha(csv_path)
    manifest = {
        "asset": asset,
        "timestamp_normalization": {"server_offset_calendar": [
            {"from_utc_inclusive": "2026-09-01T00:00:00Z",
             "to_utc_exclusive": "2026-09-05T00:00:00Z",
             "server_minus_utc_hours": 3.0}]},
        "files": {"bars": {
            "path": f"{asset}_M1.csv",
            "rows": declared_rows if declared_rows is not None else len(rows),
            "sha256": "0" * 64 if corrupt_sha else sha}},
    }
    (dataset / "dataset_manifest.json").write_text(json.dumps(manifest),
                                                   encoding="utf-8")
    metadata = {
        "exact_symbol": asset,
        "symbol_specification": {"name": asset, "description": "Synthetic test contract",
                                 "path": f"Demo\\{asset}", "point": 0.01},
    }
    (dataset / f"{asset}_metadata.json").write_text(json.dumps(metadata),
                                                    encoding="utf-8")
    return dataset


def write_adjusted_view(root: Path, dataset_name: str, symbol: str,
                        rows: list[tuple], *, start: datetime,
                        offset_hours: float = 3.0,
                        raw_spread: int = 10,
                        raw_spread_rows: list[tuple] | None = None,
                        view_rows: int | None = None) -> Path:
    """An OFFSET_ADJUSTED_PROVISIONAL timestamp view + raw M1 spread source."""
    dataset = root / dataset_name
    view_dir = (dataset / "timestamp_views" / "OFFSET_ADJUSTED_PROVISIONAL"
                / symbol)
    view_dir.mkdir(parents=True, exist_ok=True)
    view_csv = view_dir / f"{symbol}_M1.csv"
    with view_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["time", "time_epoch_raw", "open", "high", "low",
                         "close", "volume"])
        for i, (o, h, l, c) in enumerate(rows):
            t = start + timedelta(minutes=i)
            writer.writerow([_utc_z(t), _epoch(t + timedelta(hours=offset_hours)),
                             o, h, l, c, 10])
    (view_dir / "timestamp_view.json").write_text(json.dumps({
        "bars": {"rows": view_rows if view_rows is not None else len(rows),
                 "sha256": _sha(view_csv)},
        "timestamp_hypothesis": {"offset_hours": offset_hours,
                                 "interpretation": "BROKER_WALL_CLOCK_EPOCH"},
        "timestamp_verification_status": "PROVISIONAL_UNRESOLVED",
    }), encoding="utf-8")

    raw_dir = dataset / symbol
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_rows = raw_spread_rows if raw_spread_rows is not None else rows
    raw_csv = raw_dir / f"{symbol}_M1_raw.csv"
    with raw_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["time_epoch_raw", "spread_points"])
        for i in range(len(raw_rows)):
            t = start + timedelta(minutes=i)
            writer.writerow([_epoch(t + timedelta(hours=offset_hours)),
                             raw_spread])
    (raw_dir / f"{symbol}_raw_metadata.json").write_text(json.dumps({
        "datasets": {"bars": {"sha256": _sha(raw_csv)}},
        "contract_snapshot": {"name": symbol, "description": "Synthetic FX",
                              "point": 0.00001},
    }), encoding="utf-8")
    return dataset


# --------------------------------------------------------------------------- #
# 1–7. Regime classification
# --------------------------------------------------------------------------- #
def test_trending_up_classification_explains_itself():
    feature = last_feature(TREND_UP)
    assert feature.regime == rc.REGIME_TRENDING
    assert feature.trend_direction == rc.DIRECTION_UP
    assert feature.efficiency_ratio >= ra.TREND_ER_THRESHOLD
    assert feature.displacement_atr >= ra.TREND_DISPLACEMENT_ATR
    observations = ra.build_observations(
        feature, status=rc.STATUS_VALID,
        quality={"issues": ()}, freshness={"age_minutes": 0,
                                           "stale_after_minutes": 3})
    assert observations[0].startswith("Trending:")
    assert "efficiency ratio" in observations[0]
    assert "displacement" in observations[0]


def test_trending_down_reports_direction():
    feature = last_feature(TREND_DOWN)
    assert feature.regime == rc.REGIME_TRENDING
    assert feature.trend_direction == rc.DIRECTION_DOWN
    assert feature.displacement_atr < 0


def test_ranging_classification():
    feature = last_feature(RANGING)
    assert feature.regime == rc.REGIME_RANGING
    assert feature.efficiency_ratio <= ra.RANGE_ER_THRESHOLD
    assert abs(feature.displacement_atr) < ra.RANGE_DISPLACEMENT_ATR
    assert feature.trend_direction is None


def test_high_volatility_classification():
    feature = last_feature(HIGH_VOL)
    assert feature.regime == rc.REGIME_HIGH_VOLATILITY
    assert feature.volatility_level == "high"
    assert feature.relative_atr > ra.VOLATILITY_HIGH_ABOVE
    assert feature.volatility_change == "stable"


def test_low_volatility_classification():
    feature = last_feature(LOW_VOL)
    assert feature.regime == rc.REGIME_LOW_VOLATILITY
    assert feature.volatility_level == "low"
    assert feature.relative_atr < ra.VOLATILITY_LOW_BELOW
    assert feature.volatility_change == "stable"


def test_volatility_expansion_classification():
    feature = last_feature(EXPANSION)
    assert feature.regime == rc.REGIME_VOLATILITY_EXPANSION
    assert feature.atr_change_ratio >= ra.EXPANSION_RATIO


def test_volatility_contraction_classification():
    feature = last_feature(CONTRACTION)
    assert feature.regime == rc.REGIME_VOLATILITY_CONTRACTION
    assert feature.atr_change_ratio <= ra.CONTRACTION_RATIO


def test_mixed_or_unclear_classification():
    feature = last_feature(UNCLEAR)
    assert feature.regime == rc.REGIME_UNCLEAR
    assert feature.trend_state == "unclear"


def test_all_seven_regimes_are_supported_vocabulary():
    assert set(rc.REGIMES) == {
        rc.REGIME_TRENDING, rc.REGIME_RANGING, rc.REGIME_HIGH_VOLATILITY,
        rc.REGIME_LOW_VOLATILITY, rc.REGIME_VOLATILITY_EXPANSION,
        rc.REGIME_VOLATILITY_CONTRACTION, rc.REGIME_UNCLEAR}


def test_trending_outranks_volatility_level_but_keeps_its_label():
    """A directional market with high relative ATR is Trending, volatility
    reported alongside (the spec's own example) — expansion/contraction still
    take precedence."""
    feature = last_feature(TREND_HIGH_VOL)
    assert feature.regime == rc.REGIME_TRENDING
    assert feature.trend_direction == rc.DIRECTION_UP
    assert feature.volatility_level == "high"
    observations = ra.build_observations(
        feature, status=rc.STATUS_VALID, quality={"issues": ()},
        freshness={"age_minutes": 0, "stale_after_minutes": 3})
    assert any("Volatility: relative ATR" in line and "level high" in line
               for line in observations)


def test_regime_precedence_in_methodology_matches_implementation():
    from market_intelligence.regime.service import methodology
    assert methodology()["regime_precedence"] == [
        rc.REGIME_VOLATILITY_EXPANSION, rc.REGIME_VOLATILITY_CONTRACTION,
        rc.REGIME_TRENDING, rc.REGIME_HIGH_VOLATILITY, rc.REGIME_LOW_VOLATILITY,
        rc.REGIME_RANGING, rc.REGIME_UNCLEAR]


# --------------------------------------------------------------------------- #
# 8. Insufficient historical data
# --------------------------------------------------------------------------- #
def test_insufficient_history_reports_explicit_status():
    m1 = make_bars(rows_from_closes([100 + 0.1 * i for i in range(ra.MIN_BARS - 5)]))
    as_of = m1[-1].t_utc + timedelta(minutes=1)
    context, _bars, features, _extra = ra.analyze_timeframe(
        "EURUSD", "M1", m1, as_of_utc=as_of)
    assert context["status"] == rc.STATUS_INSUFFICIENT
    assert context["classification_available"] is False
    assert context["regime"] is None
    assert context["unavailable_reason"] == "insufficient_history"
    assert context["data_quality"]["bars_used"] == ra.MIN_BARS - 5
    assert context["data_quality"]["required_bars"] == ra.MIN_BARS
    assert f"at least {ra.MIN_BARS} are required" in context["observations"][0]
    assert features[-1].regime is None
    assert features[-1].unavailable_reason == "warmup_insufficient_history"


def test_warmup_bars_are_unclassified_never_fabricated():
    rows = TREND_UP[:60]
    features = features_for(rows)
    unclassified = [f for f in features if f.regime is None]
    assert unclassified, "warm-up bars must not be classified"
    assert all(f.unavailable_reason == "warmup_insufficient_history"
               for f in unclassified)


# --------------------------------------------------------------------------- #
# 9–11. Missing, duplicate and invalid candles; no fabricated fill
# --------------------------------------------------------------------------- #
def test_missing_candles_are_reported_not_filled():
    bars = make_bars(TREND_UP[:120])
    as_of = bars[-1].t_utc + timedelta(minutes=1)
    full, *_ = ra.analyze_timeframe("EURUSD", "M1", bars, as_of_utc=as_of)
    holed = bars[:40] + bars[50:]  # ten missing minutes inside the session
    context, *_ = ra.analyze_timeframe("EURUSD", "M1", holed, as_of_utc=as_of)
    assert context["data_quality"]["missing_values_filled"] is False
    assert context["data_quality"]["gaps"] == 1
    assert context["data_quality"]["max_gap_m1_minutes"] >= 10
    assert context["data_quality"]["missing_m1_minutes"] >= 10
    # The gap is disclosed and downgrades the status — never silently repaired.
    assert context["status"] == rc.STATUS_INCOMPLETE
    assert any("missing_m1_minutes" in issue
               for issue in context["data_quality"]["issues"])
    assert any("Data quality: incomplete" in line
               for line in context["observations"])
    # The classification still only uses the bars actually present.
    assert context["data_quality"]["bars_used"] == len(holed)
    assert full["data_quality"]["missing_m1_minutes"] == 0


def test_missing_minutes_inside_sessions_are_distinguished_from_closures():
    # A gap spanning the 17:00-20:00 NY closure is outside-session; a gap in
    # the middle of NY AM is within-session.
    start = datetime(2026, 9, 1, 13, 0)  # 09:00 NY (EDT)
    bars = make_bars(rows_from_closes([100 + 0.1 * i for i in range(120)]),
                     start=start)
    gap_session = bars[:20] + bars[30:]   # 09:20-09:29 NY missing
    as_of = bars[-1].t_utc + timedelta(minutes=1)
    ctx, *_ = ra.analyze_timeframe("EURUSD", "M1", gap_session, as_of_utc=as_of)
    gaps = ctx["data_quality"]
    assert gaps["within_session_missing_m1_minutes"] >= 10
    assert gaps["outside_session_missing_m1_minutes"] == 0


def test_duplicate_candles_are_dropped_and_counted():
    bars = make_bars(TREND_UP[:100])
    duplicated = bars[:50] + [bars[49]] + bars[50:]
    as_of = bars[-1].t_utc + timedelta(minutes=1)
    context, *_ = ra.analyze_timeframe("EURUSD", "M1", duplicated,
                                       as_of_utc=as_of)
    quality = context["data_quality"]
    assert quality["duplicate_timestamps_dropped"] == 1
    assert quality["bars_used"] == 100
    assert quality["missing_values_filled"] is False
    assert any("duplicate_m1_timestamps_dropped:1" in issue
               for issue in quality["issues"])
    assert context["status"] == rc.STATUS_INCOMPLETE


def test_invalid_prices_are_dropped_and_counted():
    bars = make_bars(TREND_UP[:100])
    bad = list(bars)
    # A high below the low, and a negative price — both invalid OHLC rows.
    bad[30] = make_candle(bars[30].t_utc, 100.0, 99.0, 101.0, 100.5)
    bad[60] = make_candle(bars[60].t_utc, -1.0, -0.5, -2.0, -1.5)
    as_of = bars[-1].t_utc + timedelta(minutes=1)
    context, *_ = ra.analyze_timeframe("EURUSD", "M1", bad, as_of_utc=as_of)
    quality = context["data_quality"]
    assert quality["invalid_rows_dropped"] == 2
    assert quality["bars_used"] == 98
    assert context["status"] == rc.STATUS_INCOMPLETE


def test_source_with_only_invalid_rows_is_invalid_not_missing():
    bars = [make_candle(datetime(2026, 9, 1, 0, i), -1, -2, -3, -4)
            for i in range(40)]
    as_of = datetime(2026, 9, 1, 1, 0)
    context, *_ = ra.analyze_timeframe("EURUSD", "M1", bars, as_of_utc=as_of)
    assert context["status"] == rc.STATUS_INVALID
    assert context["unavailable_reason"] == "invalid_source_rows"
    assert context["regime"] is None


def test_parse_time_invalid_rows_surface_in_quality(tmp_path):
    """Rows rejected by the CSV loader (bad prices / timestamps) are counted
    in the timeframe data quality, not silently discarded."""
    rows = rows_from_closes([100 + 0.1 * i for i in range(80)])
    start = datetime(2026, 9, 1, 0, 0)
    dataset = write_dedicated_dataset(tmp_path, "XAUUSD", rows, start=start)
    csv_path = dataset / "XAUUSD_M1.csv"
    with csv_path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        bad_time = start + timedelta(minutes=80)
        writer.writerow([_utc_z(bad_time), (bad_time + timedelta(hours=3)).strftime(
            "%Y-%m-%dT%H:%M:%S"), _epoch(bad_time + timedelta(hours=3)), 3.0,
            "bad", 100, 100, 100, 10, 12, 0])
    manifest_path = dataset / "dataset_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["bars"]["sha256"] = _sha(csv_path)
    manifest["files"]["bars"]["rows"] = 81
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    store = LocalHistoryStore(tmp_path)
    loaded = store.load_m1("XAUUSD")
    assert loaded.parse_invalid == 1
    context, *_ = ra.analyze_timeframe(
        "XAUUSD", "M1", loaded.candles,
        as_of_utc=datetime(2026, 9, 1, 1, 22),
        validation=ra.validate_m1(loaded.candles, datetime(2026, 9, 1, 1, 22),
                                  source_dropped={"parse_invalid": 1}))
    assert context["data_quality"]["source_rows_dropped_at_parse"] == 1
    assert any("source_rows_dropped_at_parse:1" in issue
               for issue in context["data_quality"]["issues"])
    assert context["status"] == rc.STATUS_INCOMPLETE


# --------------------------------------------------------------------------- #
# 12. Stale data
# --------------------------------------------------------------------------- #
def test_stale_market_data_is_not_classified():
    bars = make_bars(TREND_UP[:120], start=datetime(2026, 9, 1, 0, 0))
    last_close = bars[-1].t_utc + timedelta(minutes=1)
    as_of = last_close + timedelta(minutes=ra.STALE_AFTER_BARS + 1)
    context, *_ = ra.analyze_timeframe("EURUSD", "M1", bars, as_of_utc=as_of)
    assert context["status"] == rc.STATUS_STALE
    assert context["classification_available"] is False
    assert context["regime"] is None
    assert context["unavailable_reason"] == "stale_data"
    assert context["freshness"]["is_stale"] is True
    assert context["freshness"]["last_bar_close_utc"] == last_close
    assert "stale" in context["observations"][0].lower()


def test_data_within_freshness_window_is_classified():
    bars = make_bars(TREND_UP[:120], start=datetime(2026, 9, 1, 0, 0))
    last_close = bars[-1].t_utc + timedelta(minutes=1)
    as_of = last_close + timedelta(minutes=ra.STALE_AFTER_BARS)
    context, *_ = ra.analyze_timeframe("EURUSD", "M1", bars, as_of_utc=as_of)
    assert context["status"] == rc.STATUS_VALID
    assert context["classification_available"] is True
    assert context["regime"] == rc.REGIME_TRENDING


def test_forming_bar_is_excluded_from_measurement():
    bars = make_bars(TREND_UP[:120], start=datetime(2026, 9, 1, 0, 0))
    # Evaluation instant is *inside* the last bar: it is still forming.
    as_of = bars[-1].t_utc + timedelta(seconds=30)
    context, *_ = ra.analyze_timeframe("EURUSD", "M1", bars, as_of_utc=as_of)
    assert context["data_quality"]["forming_m1_excluded"] == 1
    assert context["data_quality"]["bars_used"] == 119
    assert context["metrics"]["last_bar_utc"] == bars[-2].t_utc


def test_missing_source_reports_missing_status(tmp_path):
    store = LocalHistoryStore(tmp_path)
    loaded = store.load_m1("GER40")
    assert loaded.source.status == "missing"
    assert loaded.source.reason == "no_local_export"
    assert loaded.candles == []


# --------------------------------------------------------------------------- #
# 13. Multiple instruments — independent, no shared state
# --------------------------------------------------------------------------- #
def test_each_instrument_is_analysed_independently(tmp_path):
    start = datetime(2026, 9, 1, 0, 0)
    # Instrument A rises one point per bar; instrument B oscillates.
    a_rows = [(100 + i, 101 + i, 99.5 + i, 100.5 + i) for i in range(120)]
    b_rows = [(100 + 0.5 * (i % 2), 100.6 + 0.5 * (i % 2),
               99.4 + 0.5 * (i % 2), 100.0 + 0.5 * (i % 2))
              for i in range(120)]
    write_dedicated_dataset(tmp_path, "XAUUSD", a_rows, start=start)
    write_dedicated_dataset(tmp_path, "XAGUSD", b_rows, start=start)
    store = LocalHistoryStore(tmp_path)
    as_of = start + timedelta(minutes=120)
    a = store.load_m1("XAUUSD")
    b = store.load_m1("XAGUSD")
    ctx_a, *_ = ra.analyze_timeframe("XAUUSD", "M1", a.candles,
                                     as_of_utc=as_of)
    ctx_b, *_ = ra.analyze_timeframe("XAGUSD", "M1", b.candles,
                                     as_of_utc=as_of)
    assert ctx_a["asset"] == "XAUUSD" and ctx_b["asset"] == "XAGUSD"
    assert ctx_a["metrics"]["last_close"] != ctx_b["metrics"]["last_close"]
    # Different price behaviour yields different descriptors.
    assert ctx_a["metrics"]["efficiency_ratio"] != ctx_b["metrics"]["efficiency_ratio"]
    assert ctx_a["regime"] != ctx_b["regime"]


def test_high_and_low_volatility_are_instrument_specific_scales():
    """Thresholds are scale-free ratios, so different price levels behave
    consistently — a 50,000 index and a 1.10 FX pair are comparable."""
    for scale, base in ((1.0, 100.0), (0.0001, 1.10), (1.0, 50000.0)):
        closes = [base + scale * 0.5 * i for i in range(120)]
        feature = last_feature(rows_from_closes(closes, wick=scale * 0.5))
        assert feature.regime == rc.REGIME_TRENDING
        assert feature.trend_direction == rc.DIRECTION_UP
        assert feature.relative_atr is not None


# --------------------------------------------------------------------------- #
# 14. Multiple timeframes — aggregated independently, never mixed
# --------------------------------------------------------------------------- #
def test_m15_is_aggregated_from_complete_m1_buckets_only():
    start = datetime(2026, 9, 1, 0, 0)
    rows = [(100 + 0.01 * i, 100.05 + 0.01 * i, 99.95 + 0.01 * i, 100.02 + 0.01 * i)
            for i in range(600)]  # ten hours
    m1 = make_bars(rows, start)
    as_of = m1[-1].t_utc + timedelta(minutes=1)
    context, m15_bars, _features, extra = ra.analyze_timeframe(
        "EURUSD", "M15", m1, as_of_utc=as_of)
    assert context["timeframe"] == "M15"
    # 600 complete minutes = 40 complete M15 buckets.
    assert len(m15_bars) == 40
    assert m15_bars[0].t_utc == start
    assert extra["aggregation"]["incomplete"] == 0
    assert all((c.t_utc - start).total_seconds() % 900 == 0 for c in m15_bars)
    assert context["data_quality"]["bars_used"] == 40
    assert context["data_quality"]["complete_buckets"] == 40


def test_incomplete_bucket_is_excluded_never_interpolated():
    start = datetime(2026, 9, 1, 0, 0)
    m1 = make_bars([(100, 100.2, 99.8, 100.1)] * 600, start)
    holed = [c for i, c in enumerate(m1) if not (200 <= i < 205)]  # 5 missing minutes
    as_of = m1[-1].t_utc + timedelta(minutes=1)
    context, m15_bars, _f, extra = ra.analyze_timeframe(
        "EURUSD", "M15", holed, as_of_utc=as_of)
    assert extra["aggregation"]["incomplete"] == 1
    assert len(m15_bars) == 39
    assert any("incomplete_timeframe_buckets_excluded:1" in issue
               for issue in context["data_quality"]["issues"])
    assert context["status"] == rc.STATUS_INCOMPLETE


def test_forming_bucket_is_excluded():
    start = datetime(2026, 9, 1, 0, 0)
    m1 = make_bars([(100, 100.2, 99.8, 100.1)] * 75, start)
    # 75 minutes: 5 complete M15 buckets plus 15 minutes of a 6th. With the
    # evaluation instant at minute 75, the 6th bucket is still forming.
    as_of = m1[-1].t_utc
    _ctx, m15_bars, _f, extra = ra.analyze_timeframe(
        "EURUSD", "M15", m1, as_of_utc=as_of)
    assert extra["aggregation"]["forming_excluded"] == 1
    assert len(m15_bars) == 4  # the 75th minute is itself forming


def test_timeframes_are_independent_in_the_report(tmp_path):
    """M1 and M15 are each computed from their own bars; an M15 classification
    never borrows an M1 observation."""
    start = datetime(2026, 9, 1, 0, 0)
    # Alternating 5-minute blocks so M1 is choppy while M15 buckets are also
    # evaluated on their own aggregated closes.
    rows = []
    for i in range(1200):  # 20 hours
        block = (i // 5) % 2
        base = 100 + (0.4 if block else -0.4)
        rows.append((base, base + 0.25, base - 0.25, base + 0.01))
    write_dedicated_dataset(tmp_path, "EURUSD", rows, start=start)
    report = build_regime_report(
        assets=["EURUSD"], timeframes=["M1", "M5", "M15", "H1", "H4"],
        as_of_utc=start + timedelta(minutes=1200), include_history=False,
        data_root=tmp_path)
    asset = report.assets[0]
    assert set(asset.timeframes) == {"M1", "M5", "M15", "H1", "H4"}
    for tf, ctx in asset.timeframes.items():
        assert ctx.timeframe == tf
        assert ctx.asset == "EURUSD"
    # Each timeframe reports its own bar count (1200, 240, 80, 20, 5).
    assert asset.timeframes["M1"].metrics["bars"] == 1200
    assert asset.timeframes["M5"].metrics["bars"] == 240
    assert asset.timeframes["M15"].metrics["bars"] == 80
    # H1 has 20 complete buckets (< MIN_BARS 33) => explicit insufficient data.
    assert asset.timeframes["H1"].status == rc.STATUS_INSUFFICIENT
    assert asset.timeframes["H4"].status == rc.STATUS_INSUFFICIENT
    assert asset.timeframes["H4"].regime is None


def test_unsupported_timeframe_is_rejected():
    with pytest.raises(ValueError):
        ra.analyze_timeframe("EURUSD", "D1", [], as_of_utc=datetime(2026, 9, 1))


# --------------------------------------------------------------------------- #
# 15–16. Sessions and New York time handling
# --------------------------------------------------------------------------- #
def test_session_definitions_come_from_existing_core_sessions():
    from trading.sessions import CORE_SESSIONS
    assert [(w.key, w.label) for w in CORE_SESSIONS] == [
        ("asian_range", "Asian"), ("london_open", "London"),
        ("ny_am", "NY AM"), ("ny_lunch", "Lunch"), ("ny_pm", "NY PM")]


@pytest.mark.parametrize("utc_dt, expected", [
    # Summer (EDT, UTC-4): 13:00 UTC = 09:00 NY -> NY AM
    (datetime(2026, 9, 1, 13, 0), "ny_am"),
    (datetime(2026, 9, 1, 9, 59), "london_open"),    # 05:59 NY, London ends 06:00
    (datetime(2026, 9, 1, 10, 0), "outside_session"),  # 06:00 NY (gap hour)
    (datetime(2026, 9, 1, 11, 0), "ny_am"),          # 07:00 NY
    (datetime(2026, 9, 1, 15, 0), "ny_lunch"),       # 11:00 NY
    (datetime(2026, 9, 1, 17, 0), "ny_pm"),          # 13:00 NY
    (datetime(2026, 9, 1, 21, 0), "outside_session"),  # 17:00 NY (closed hour)
    (datetime(2026, 9, 1, 0, 30), "asian_range"),    # 20:30 NY previous day
    (datetime(2026, 9, 2, 4, 0), "outside_session"),   # 00:00 NY (outside core)
    (datetime(2026, 9, 2, 5, 0), "london_open"),     # 01:00 NY
    (datetime(2026, 9, 1, 23, 59), "outside_session"),  # 19:59 NY (before 20:00)
    (datetime(2026, 9, 2, 0, 0), "asian_range"),     # 20:00 NY
    (datetime(2026, 9, 4, 23, 59), "outside_session"),  # Fri 19:59 NY
    (datetime(2026, 9, 5, 0, 30), "asian_range"),    # Fri 20:30 NY
    # Winter (EST, UTC-5): 14:00 UTC = 09:00 NY -> NY AM
    (datetime(2026, 12, 1, 14, 0), "ny_am"),
    (datetime(2026, 12, 1, 11, 59), "outside_session"),  # 06:59 NY
    (datetime(2026, 12, 1, 12, 0), "ny_am"),         # 07:00 NY
    (datetime(2026, 12, 1, 5, 59), "outside_session"),   # 00:59 NY
    (datetime(2026, 12, 1, 6, 0), "london_open"),    # 01:00 NY
    # Weekend: Saturday NY -> outside regardless of clock hour.
    (datetime(2026, 9, 5, 14, 0), "outside_session"),
    (datetime(2026, 9, 6, 21, 0), "outside_session"),   # Sun 17:00 NY
    (datetime(2026, 9, 7, 1, 0), "outside_session"),    # Sun 21:00 NY
    (datetime(2026, 9, 7, 5, 0), "london_open"),        # Mon 01:00 NY
])
def test_session_key_for_utc_uses_ny_clock_and_boundaries(utc_dt, expected):
    assert ra.session_key_for_utc(utc_dt) == expected


def test_session_boundary_minute_is_exclusive_at_end():
    """A bar opening at 10:59 NY belongs to NY AM; 11:00 NY starts Lunch."""
    assert ra.session_key_for_utc(datetime(2026, 9, 1, 14, 59)) == "ny_am"
    assert ra.session_key_for_utc(datetime(2026, 9, 1, 15, 0)) == "ny_lunch"


def test_session_summaries_report_observable_behaviour():
    rows = trend_rows(120, 0.5, 0.05)
    # 03:00-05:00 UTC = 23:00-01:00 NY: one hour of Asian (23:00-24:00) and
    # one hour outside the five core sessions (00:00-01:00).
    start = datetime(2026, 9, 1, 3, 0)
    m1 = make_bars(rows, start=start)
    summaries, outside = ra.session_summaries(m1, 1)
    by_key = {s["key"]: s for s in summaries}
    assert set(by_key) == {"asian_range", "london_open", "ny_am",
                           "ny_lunch", "ny_pm"}
    for s in summaries:
        assert s["status"] in ("ok", "insufficient_data")
        if s["status"] == "ok":
            assert s["mean_range"] is not None and s["mean_range"] > 0
    assert by_key["asian_range"]["bars"] > 0
    assert outside >= 1


def test_session_summary_reports_insufficient_data_below_minimum():
    m1 = make_bars(rows_from_closes([100 + 0.01 * i for i in range(120)]),
                   start=datetime(2026, 9, 1, 0, 0))
    summaries, _outside = ra.session_summaries(m1, 1)
    # At most 120 minutes; each session has fewer than SESSION_MIN_BARS (10)?
    # NY AM (13:00-15:00 UTC) has 120 bars? no — 13:00-15:00 is only 1 hour.
    # Some sessions will be below the threshold and must say so explicitly.
    small = [s for s in summaries if s["bars"] < ra.SESSION_MIN_BARS]
    assert small
    assert all(s["status"] == "insufficient_data"
               and s["mean_range"] is None for s in small)


def test_sessions_are_not_reported_for_h4_but_history_marks_not_applicable():
    start = datetime(2026, 9, 1, 0, 0)
    m1 = make_bars([(100 + 0.01 * i, 100.05 + 0.01 * i, 99.95 + 0.01 * i,
                     100.02 + 0.01 * i) for i in range(240 * 40)], start)
    as_of = m1[-1].t_utc + timedelta(minutes=1)
    context, bars, features, extra = ra.analyze_timeframe(
        "EURUSD", "H4", m1, as_of_utc=as_of)
    assert context["sessions"] == ()
    assert context["data_quality"]["session_breakdown"] == "not_applicable"
    history = build_history(
        asset="EURUSD", timeframe="H4", bars=bars, features=features,
        validation=extra["validation"], aggregation=extra["aggregation"],
        status=context["status"])
    nonzero = {k: v for k, v in history["session_regime_counts"].items() if v}
    assert nonzero
    assert all(k.startswith(f"{rc.SESSION_NOT_APPLICABLE_KEY}:")
               for k in nonzero)


# --------------------------------------------------------------------------- #
# 17. Historical analysis without lookahead
# --------------------------------------------------------------------------- #
def test_historical_point_uses_only_bars_up_to_its_close():
    rows = RANGING + TREND_UP[:60]
    bars = make_bars(rows)
    features = ra.compute_feature_series(bars, 1)
    # Truncating the series at index k must not change bar k's classification.
    checkpoints = [50, 100, 139, 150, 179]
    for k in checkpoints:
        truncated = features_for(rows[:k + 1])
        assert truncated[-1] == features[k], f"bar {k} depends on the future"


def test_future_bars_do_not_change_the_classification_at_as_of():
    bars = make_bars(TREND_UP[:120])
    as_of = bars[-1].t_utc + timedelta(minutes=1)
    future = [make_candle(bars[-1].t_utc + timedelta(minutes=1 + j),
                          100, 500, 1, 400) for j in range(20)]
    ctx_a, *_ = ra.analyze_timeframe("EURUSD", "M1", bars, as_of_utc=as_of)
    ctx_b, *_ = ra.analyze_timeframe("EURUSD", "M1", bars + future,
                                     as_of_utc=as_of)
    assert ctx_a["regime"] == ctx_b["regime"]
    assert ctx_a["metrics"] == ctx_b["metrics"]
    assert ctx_b["data_quality"]["forming_m1_excluded"] == 20
    assert ctx_b["data_quality"]["bars_used"] == ctx_a["data_quality"]["bars_used"]


def test_swing_structure_only_uses_confirmed_pivots():
    """A pivot at index j is confirmed only once SWING_LOOKBACK bars after it
    have closed; structure at bar k must not see pivots to its right."""
    rows = [(100.0, 100.1, 99.9, 100.0)] * 44
    rows[20] = (100.0, 105.0, 99.9, 100.0)   # confirmed swing high
    rows[26] = (100.0, 100.1, 95.0, 100.0)   # confirmed swing low
    rows[32] = (100.0, 110.0, 99.9, 100.0)   # higher swing high
    rows[38] = (100.0, 100.1, 96.0, 100.0)   # higher swing low
    bars = [make_candle(datetime(2026, 9, 1, 0, 0) + timedelta(minutes=i), *r)
            for i, r in enumerate(rows)]
    features = ra.compute_feature_series(bars, 1)
    spike_index = 20
    for k in range(spike_index, spike_index + ra.SWING_LOOKBACK):
        structure = features[k].structure
        assert structure["last_swing_high"] is None
        assert structure["swings_high_count"] == 0
    final = features[spike_index + ra.SWING_LOOKBACK].structure
    assert final["last_swing_high"]["bar_open_utc"] == (
        datetime(2026, 9, 1, 0, 0) + timedelta(minutes=spike_index))
    assert final["last_swing_high"]["confirmed_at_utc"] == (
        datetime(2026, 9, 1, 0, 0) + timedelta(minutes=spike_index
                                              + ra.SWING_LOOKBACK + 1))
    # Once both highs and lows are confirmed the relation is described.
    later = features[38 + ra.SWING_LOOKBACK].structure
    assert later["swings_high_count"] == 2
    assert later["swings_low_count"] == 2
    assert later["higher_high"] is True and later["higher_low"] is True
    assert later["structure_bias"] == "higher_high_and_higher_low"


def _feature(regime, direction=None, t=None, **kw):
    """A minimal BarFeatures row for history-aggregate unit tests."""
    t = t or datetime(2026, 9, 1, 0, 0)
    defaults = dict(
        index=kw.pop("index", 0), t_utc=t, close_time_utc=t + timedelta(minutes=1),
        close=100.0, atr=1.0, reference_points=20, reference_atr_median=1.0,
        relative_atr=kw.pop("relative_atr", 1.0), volatility_label="normal",
        volatility_level=kw.pop("volatility_level", "normal"),
        atr_change_ratio=1.0, volatility_change="stable", net_change=0.0,
        price_path=1.0, efficiency_ratio=kw.pop("efficiency_ratio", 0.1),
        displacement_atr=0.0, trend_state=kw.pop("trend_state", "unclear"),
        trend_direction=direction, recent_high=101.0, recent_low=99.0,
        consolidation_range_atr=1.0, structure=ra._empty_structure(),
        regime=regime, unavailable_reason=None)
    defaults.update(kw)
    return ra.BarFeatures(**defaults)


def test_history_segments_transitions_and_durations():
    rows = TREND_UP[:80] + TREND_DOWN[:80] + RANGING[:80]
    bars = make_bars(rows)
    as_of = bars[-1].t_utc + timedelta(minutes=1)
    ctx, bars_out, feats, extra = ra.analyze_timeframe(
        "EURUSD", "M1", bars, as_of_utc=as_of)
    history = build_history(
        asset="EURUSD", timeframe="M1", bars=bars_out, features=feats,
        validation=extra["validation"], aggregation=extra["aggregation"],
        status=ctx["status"])
    assert history["classified_bars"] + history["unclassified_bars"] == history["bars"]
    assert history["classified_bars"] > 0
    assert sum(history["transition_counts"].values()) == len(history["transitions"])
    total_bars = sum(seg["bars"] for seg in history["segments"])
    assert total_bars == history["classified_bars"]
    assert all(seg["duration_minutes"] == seg["bars"] for seg in history["segments"])
    assert all(seg["end_utc"] > seg["start_utc"] for seg in history["segments"])
    durations = {d["regime"]: d for d in history["durations"]}
    assert durations["trending"]["observations"] > 0
    assert durations["ranging"]["observations"] > 0
    assert durations["trending"]["segments"] >= 1
    shares = sum(d["share_of_classified"] or 0 for d in history["durations"])
    assert abs(shares - 1.0) < 1e-3
    assert history["transitions"], "terrain changes must be recorded"


def test_trend_direction_flip_is_a_transition_and_a_new_segment():
    start = datetime(2026, 9, 1, 0, 0)
    features = [
        _feature(rc.REGIME_TRENDING, rc.DIRECTION_UP, start),
        _feature(rc.REGIME_TRENDING, rc.DIRECTION_UP,
                 start + timedelta(minutes=1)),
        _feature(rc.REGIME_TRENDING, rc.DIRECTION_DOWN,
                 start + timedelta(minutes=2)),
        _feature(rc.REGIME_TRENDING, rc.DIRECTION_DOWN,
                 start + timedelta(minutes=3)),
    ]
    history = build_history(
        asset="EURUSD", timeframe="M1", bars=[], features=features,
        validation={}, aggregation={}, status=rc.STATUS_VALID)
    assert len(history["segments"]) == 2
    assert history["segments"][0]["trend_direction"] == rc.DIRECTION_UP
    assert history["segments"][1]["trend_direction"] == rc.DIRECTION_DOWN
    assert history["segments"][1]["start_utc"] == start + timedelta(minutes=2)
    flips = [t for t in history["transitions"]
             if t["from_regime"] == rc.REGIME_TRENDING
             and t["to_regime"] == rc.REGIME_TRENDING]
    assert len(flips) == 1
    assert flips[0]["from_direction"] == rc.DIRECTION_UP
    assert flips[0]["to_direction"] == rc.DIRECTION_DOWN
    assert history["transition_counts"]["trending_up->trending_down"] == 1


def test_history_reports_unavailable_frequency_and_reasons():
    rows = TREND_UP[:60]  # includes warm-up bars
    bars = make_bars(rows)
    as_of = bars[-1].t_utc + timedelta(minutes=1)
    ctx, bars_out, feats, extra = ra.analyze_timeframe(
        "EURUSD", "M1", bars, as_of_utc=as_of)
    history = build_history(
        asset="EURUSD", timeframe="M1", bars=bars_out, features=feats,
        validation=extra["validation"], aggregation=extra["aggregation"],
        status=ctx["status"])
    assert history["unclassified_bars"] > 0
    assert history["unavailable_by_reason"]["warmup_insufficient_history"] > 0
    assert 0 < history["unavailable_frequency"] < 1
    assert history["data_quality"]["lookahead"] is False
    assert history["data_quality"]["missing_values_filled"] is False


def test_history_flags_are_descriptive_not_profitability_claims():
    from market_intelligence.regime.service import methodology
    method = methodology()
    assert method["signal_or_filter"] is False
    assert method["profitable_claim"] is False
    assert method["ai_or_llm_used"] is False
    assert method["lookahead"] is False
    assert "No numeric confidence score" in method["confidence"]


# --------------------------------------------------------------------------- #
# 18. Reproducibility
# --------------------------------------------------------------------------- #
def test_repeated_calculations_are_identical(tmp_path):
    start = datetime(2026, 9, 1, 0, 0)
    rows = [(100 + 0.02 * i, 100.5 + 0.02 * i, 99.5 + 0.02 * i,
             100.1 + 0.02 * i) for i in range(240 * 8)]
    write_dedicated_dataset(tmp_path, "XAUUSD", rows, start=start)
    as_of = start + timedelta(minutes=240 * 8)
    first = report_to_dict(build_regime_report(
        assets=["XAUUSD"], timeframes=["M1", "M15", "H1"], as_of_utc=as_of,
        include_history=True, history_limit=50, segment_limit=20,
        data_root=tmp_path))
    second = report_to_dict(build_regime_report(
        assets=["XAUUSD"], timeframes=["M1", "M15", "H1"], as_of_utc=as_of,
        include_history=True, history_limit=50, segment_limit=20,
        data_root=tmp_path))
    assert first == second


def test_tail_slice_context_is_bit_identical_to_full_series():
    bars = make_bars(rows_from_closes(
        [100 + 0.05 * i + 0.4 * math.sin(i / 3.0) for i in range(300)]))
    as_of = bars[-1].t_utc + timedelta(minutes=1)
    full, *_ = ra.analyze_timeframe("EURUSD", "M1", bars, as_of_utc=as_of,
                                    include_features_history=True)
    tail, *_ = ra.analyze_timeframe("EURUSD", "M1", bars, as_of_utc=as_of,
                                    include_features_history=False)
    assert full == tail


# --------------------------------------------------------------------------- #
# Spread evidence and data-source validation
# --------------------------------------------------------------------------- #
def test_spread_summary_never_fills_missing_or_zero():
    bars = make_bars(rows_from_closes([100 + 0.1 * i for i in range(10)]))
    spreads = {bars[0].t_utc: 0, bars[1].t_utc: 0, bars[2].t_utc: 15}
    summary = summarize_spread("XAUUSD", bars, spreads, point_size=0.01)
    assert summary.status == "limited"  # only 1 of 10 bars positive
    assert summary.positive_bars == 1 and summary.zero_bars == 2
    assert summary.missing_bars == 7
    assert summary.latest_points is None  # latest record missing
    assert summary.median_points == 15
    assert summary.median_spread_price == pytest.approx(0.15)
    assert "zero_spread_points_not_treated_as_evidence" in summary.notes
    empty = summarize_spread("XAUUSD", bars, {}, point_size=None)
    assert empty.status == "unavailable"
    assert empty.median_points is None and empty.latest_points is None


def test_dedicated_source_hash_and_timestamp_validation(tmp_path):
    rows = rows_from_closes([100 + 0.1 * i for i in range(60)])
    start = datetime(2026, 9, 1, 0, 0)
    write_dedicated_dataset(tmp_path, "XAUUSD", rows, start=start)
    loaded = LocalHistoryStore(tmp_path).load_m1("XAUUSD")
    assert loaded.source.status == "available"
    assert loaded.source.hash_verified is True
    assert loaded.source.rows == 60 and len(loaded.candles) == 60
    assert loaded.candles[0].t_utc == start
    assert loaded.spreads[loaded.candles[0].t_utc] == 12
    assert loaded.source.timestamp_verification_status == "PROVISIONAL_UNRESOLVED"


def test_dedicated_source_hash_mismatch_is_invalid(tmp_path):
    rows = rows_from_closes([100 + 0.1 * i for i in range(60)])
    write_dedicated_dataset(tmp_path, "XAUUSD", rows,
                            start=datetime(2026, 9, 1, 0, 0), corrupt_sha=True)
    loaded = LocalHistoryStore(tmp_path).load_m1("XAUUSD")
    assert loaded.source.status == "invalid"
    assert loaded.source.reason == "hash_mismatch"
    assert loaded.candles == []


def test_dedicated_source_row_count_mismatch_is_invalid(tmp_path):
    rows = rows_from_closes([100 + 0.1 * i for i in range(60)])
    write_dedicated_dataset(tmp_path, "XAUUSD", rows,
                            start=datetime(2026, 9, 1, 0, 0),
                            declared_rows=61)
    loaded = LocalHistoryStore(tmp_path).load_m1("XAUUSD")
    assert loaded.source.status == "invalid"
    assert loaded.source.reason == "row_count_mismatch"


def test_adjusted_view_source_loads_with_hash_pinned_spreads(tmp_path):
    rows = rows_from_closes([100 + 0.1 * i for i in range(80)])
    start = datetime(2026, 9, 1, 0, 0)
    write_adjusted_view(tmp_path, "multisymbol", "EURUSD", rows,
                        start=start, raw_spread=7)
    loaded = LocalHistoryStore(tmp_path).load_m1("EURUSD")
    assert loaded.source.status == "available"
    assert loaded.source.source_kind == "adjusted_view"
    assert loaded.source.hash_verified is True
    assert loaded.raw_spread_hash_verified is True
    assert len(loaded.candles) == 80
    assert loaded.spreads[loaded.candles[10].t_utc] == 7
    summary = summarize_spread("EURUSD", loaded.candles, loaded.spreads,
                               loaded.point_size)
    assert summary.status == "usable"
    assert summary.median_points == 7


def test_missing_export_is_reported_not_invented(tmp_path):
    report = build_regime_report(assets=["EURUSD"], as_of_utc=datetime(2026, 9, 5),
                                 include_history=False, data_root=tmp_path)
    asset = report.assets[0]
    assert asset.source.status == "missing"
    assert asset.source.reason == "no_local_export"
    assert asset.spread.status == "unavailable"
    for ctx in asset.timeframes.values():
        assert ctx.status == rc.STATUS_MISSING
        assert ctx.regime is None
        assert ctx.classification_available is False


def test_export_blocked_symbol_is_reported_as_missing(tmp_path):
    blocked = tmp_path / "dataset" / "UK100"
    blocked.mkdir(parents=True)
    (blocked / "failure.json").write_text(json.dumps(
        {"status": "RAW_EXPORT_BLOCKED"}), encoding="utf-8")
    loaded = LocalHistoryStore(tmp_path).load_m1("UK100")
    assert loaded.source.status == "missing"
    assert loaded.source.reason == "export_blocked"


def test_invalid_source_reports_invalid_status_in_report(tmp_path):
    rows = rows_from_closes([100 + 0.1 * i for i in range(60)])
    write_dedicated_dataset(tmp_path, "XAUUSD", rows,
                            start=datetime(2026, 9, 1, 0, 0), corrupt_sha=True)
    report = build_regime_report(assets=["XAUUSD"],
                                 as_of_utc=datetime(2026, 9, 2),
                                 timeframes=["M1"], include_history=False,
                                 data_root=tmp_path)
    asset = report.assets[0]
    assert asset.source.status == "invalid"
    ctx = asset.timeframes["M1"]
    assert ctx.status == rc.STATUS_INVALID
    assert ctx.unavailable_reason == "source_hash_mismatch"
    assert "invalid" in ctx.observations[0].lower()


def test_unknown_asset_is_rejected():
    with pytest.raises(ValueError):
        build_regime_report(assets=["NOT_AN_ASSET"], as_of_utc=datetime(2026, 9, 5),
                            include_history=False)


# --------------------------------------------------------------------------- #
# Service: stored Phase 3 snapshot is read-only context
# --------------------------------------------------------------------------- #
def test_stored_snapshot_absent_is_reported_not_invented():
    from market_intelligence.regime.service import stored_snapshot_context
    ctx = stored_snapshot_context(None, "XAUUSD", now_utc=datetime(2026, 9, 5))
    assert ctx.present is False
    assert ctx.stale is True
    assert ctx.volatility_label is None
    assert "none was fabricated" in ctx.note


def test_stored_snapshot_present_is_marked_stale_by_age():
    from market_intelligence.contracts import MarketConditions
    from market_intelligence.regime.service import stored_snapshot_context

    class _Row:
        status = "ok"
        volatility_label = "normal"
        relative_atr_m5 = 1.0
        atr = {"M5": 2.0}
        range_expansion = 0.5
        spread_points = 12.0
        as_of_candle_utc = datetime(2026, 9, 5, 0, 0)
        computed_at_utc = datetime(2026, 9, 5, 0, 10)

    class _Repo:
        def latest_conditions_by_asset(self, asset):
            return [_Row()]

    fresh = stored_snapshot_context(_Repo(), "XAUUSD",
                                    now_utc=datetime(2026, 9, 5, 0, 15))
    assert fresh.present is True and fresh.stale is False
    assert fresh.relative_atr_m5 == 1.0 and fresh.atr_by_tf == {"M5": 2.0}
    stale = stored_snapshot_context(_Repo(), "XAUUSD",
                                    now_utc=datetime(2026, 9, 5, 1, 0))
    assert stale.stale is True
    assert "stale" in stale.note


# --------------------------------------------------------------------------- #
# Report shape and JSON serialization
# --------------------------------------------------------------------------- #
def test_report_serializes_to_json_with_methodology_and_notes(tmp_path):
    start = datetime(2026, 9, 1, 0, 0)
    rows = trend_rows(120, 0.5, 0.3)
    write_dedicated_dataset(tmp_path, "EURUSD", rows, start=start)
    report = build_regime_report(
        assets=["EURUSD"], timeframes=["M1"], as_of_utc=start + timedelta(minutes=120),
        include_history=True, history_limit=10, segment_limit=5,
        data_root=tmp_path)
    payload = report_to_dict(report)
    text = json.dumps(payload)  # must be JSON-serializable
    assert "NaN" not in text and "Infinity" not in text
    assert payload["generated_at_utc"].endswith("Z")
    method = payload["methodology"]
    assert method["analysis_kind"] == "descriptive_market_regime"
    assert method["thresholds_are_engineering_defaults"] is True
    assert method["signal_or_filter"] is False
    assert method["atr_period"] == ra.ATR_PERIOD
    assert method["expansion_ratio"] == ra.EXPANSION_RATIO
    assert method["contraction_ratio"] == ra.CONTRACTION_RATIO
    assert method["trend_efficiency_ratio_min"] == ra.TREND_ER_THRESHOLD
    assert any("not a buy or sell signal" in note for note in payload["notes"])
    asset = payload["assets"][0]
    assert asset["histories"]["M1"]["points_total"] == 120
    assert len(asset["histories"]["M1"]["points"]) == 10
    assert asset["histories"]["M1"]["points_truncated"] is True
    assert asset["timeframes"]["M1"]["regime"] == rc.REGIME_TRENDING


# --------------------------------------------------------------------------- #
# 19. API access control and validation
# --------------------------------------------------------------------------- #
def _client(repo, *, role=None, username="tester"):
    settings = replace(get_settings(), telegram_enabled=False,
                       telegram_bot_token="", telegram_chat_id="",
                       flask_secret_key="test-secret")
    app = create_app(settings=settings, repository=repo, setup_db=False,
                     jobs=_FakeJobs())
    client = app.test_client()
    if role is not None:
        _sign_in(client, repo, role=role, username=username,
                 plan="vip" if role == ROLE_CLIENT else "vip")
    return client


@pytest.fixture
def repo():
    from test_web import _repo
    return _repo()


def test_regime_api_is_admin_only(repo):
    anon = _client(repo)
    response = anon.get("/api/intelligence/regime")
    assert response.status_code == 401
    assert response.get_json()["reason"] == "authentication_required"
    client = _client(repo, role=ROLE_CLIENT, username="regime-client")
    forbidden = client.get("/api/intelligence/regime")
    assert forbidden.status_code == 403
    assert forbidden.get_json()["reason"] == "admin_required"


def test_regime_api_read_only_and_validation(repo, tmp_path):
    admin = _client(repo, role=ROLE_ADMIN, username="regime-admin")
    for query, reason in (
        ("?asset=NOT_AN_ASSET", "invalid_asset"),
        ("?asset=../../etc", "invalid_asset"),
        ("?timeframe=D1", "invalid_timeframe"),
        ("?history_limit=0", "invalid_history_limit"),
        ("?history_limit=99999", "invalid_history_limit"),
        ("?segment_limit=0", "invalid_segment_limit"),
        ("?history=maybe", "invalid_history"),
        ("?as_of=not-a-date", "invalid_as_of"),
    ):
        bad = admin.get("/api/intelligence/regime" + query)
        assert bad.status_code == 400, query
        assert bad.get_json()["reason"] == reason, query
    # The endpoint exposes only GET (read-only), and refuses non-GET verbs.
    for verb in ("post", "put", "patch", "delete"):
        assert getattr(admin, verb)("/api/intelligence/regime").status_code == 405


def test_regime_api_returns_read_only_report(repo, tmp_path, monkeypatch):
    """A successful response carries the report, no-store caching, and never
    writes to the database session."""
    admin = _client(repo, role=ROLE_ADMIN, username="regime-admin-2")
    start = datetime(2026, 9, 1, 0, 0)
    rows = trend_rows(120, 0.5, 0.3)
    write_dedicated_dataset(tmp_path, "XAUUSD", rows, start=start)

    real_store = LocalHistoryStore

    def _fake_store(root=None):
        return real_store(tmp_path)

    monkeypatch.setattr(
        "market_intelligence.regime.service.LocalHistoryStore", _fake_store)
    response = admin.get(
        "/api/intelligence/regime?asset=XAUUSD&timeframe=M1"
        "&history=1&history_limit=5&as_of=2026-09-01T02:00:00Z")
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    payload = response.get_json()
    assert payload["available"] is True
    assert payload["filters"]["asset"] == "XAUUSD"
    assert payload["filters"]["timeframe"] == "M1"
    assert payload["filters"]["history"] is True
    report = payload["report"]
    assert report["generated_at_utc"].startswith("2026-09-01T02:00:00")
    asset = report["assets"][0]
    assert asset["asset"] == "XAUUSD"
    assert asset["timeframes"]["M1"]["regime"] == rc.REGIME_TRENDING
    assert asset["histories"]["M1"]["points_total"] == 120
    # Default request omits history (fast path).
    default = admin.get("/api/intelligence/regime?asset=XAUUSD&timeframe=M1"
                        "&as_of=2026-09-01T02:00:00Z").get_json()
    assert default["filters"]["history"] is False
    assert default["report"]["assets"][0]["histories"] == {}


def test_regime_api_requires_no_session_write(repo, tmp_path, monkeypatch):
    """The endpoint must not commit anything: a session whose commit raises
    still serves the report."""
    admin = _client(repo, role=ROLE_ADMIN, username="regime-admin-3")
    start = datetime(2026, 9, 1, 0, 0)
    rows = trend_rows(120, 0.5, 0.3)
    write_dedicated_dataset(tmp_path, "XAUUSD", rows, start=start)
    real_store = LocalHistoryStore
    monkeypatch.setattr(
        "market_intelligence.regime.service.LocalHistoryStore",
        lambda root=None: real_store(tmp_path))

    def _no_commit():
        raise AssertionError("regime endpoint must never write")

    monkeypatch.setattr(repo.session, "commit", _no_commit)
    response = admin.get(
        "/api/intelligence/regime?asset=XAUUSD&timeframe=M1"
        "&as_of=2026-09-01T02:00:00Z")
    assert response.status_code == 200


# --------------------------------------------------------------------------- #
# 20. Regression protection: Model 1–3 and Tasks 1/2 are untouched
# --------------------------------------------------------------------------- #
REGIME_MODULES = (
    "market_intelligence.regime",
    "market_intelligence.regime.analysis",
    "market_intelligence.regime.contracts",
    "market_intelligence.regime.data",
    "market_intelligence.regime.history",
    "market_intelligence.regime.service",
    "market_intelligence.regime_api",
)


def test_no_trading_module_imports_the_regime_package():
    trading_dir = ROOT / "trading"
    offenders = []
    for path in sorted(trading_dir.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for module in ("market_intelligence.regime", "regime_api"):
            if module in text:
                offenders.append((path.name, module))
    assert offenders == []


def test_regime_package_does_not_import_strategy_or_execution_modules():
    """The regime layer is read-only: it must not reach into model, risk,
    scanner or executor code (bar the neutral helpers it reuses)."""
    forbidden = ("trading.model2", "trading.model3", "trading.strategy",
                 "trading.executor", "trading.risk_manager",
                 "trading.risk_limits", "trading.signal_engine",
                 "trading.model2_scanner", "trading.model3_live",
                 "trading.mt5_client", "app.intelligence_api")
    package = ROOT / "market_intelligence" / "regime"
    files = list(package.glob("*.py")) + [
        ROOT / "market_intelligence" / "regime_api.py"]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for name in forbidden:
            assert name not in text, (path.name, name)


def test_regime_package_has_no_database_or_network_writes():
    package = ROOT / "market_intelligence" / "regime"
    files = list(package.glob("*.py")) + [
        ROOT / "market_intelligence" / "regime_api.py"]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for token in ("requests.get", "urllib.request", "mt5.initialize",
                      "save_market_condition_snapshot", "session.add(",
                      "session.commit("):
            assert token not in text, (path.name, token)


def test_tasks_one_and_two_modules_still_present():
    for rel in ("trading/outcomes.py", "trading/reconciliation_audit.py",
                "trading/monitor.py", "docs/PHASE_4_TASK2_MONITOR.md",
                "tests/test_phase4_task2_monitor.py"):
        assert (ROOT / rel).exists(), rel


def test_regime_endpoint_is_registered_alongside_existing_intelligence_routes(repo):
    app = create_app(settings=replace(get_settings(),
                                      flask_secret_key="test-secret"),
                     repository=repo, setup_db=False, jobs=_FakeJobs())
    rules = {str(rule) for rule in app.url_map.iter_rules()}
    assert "/api/intelligence/regime" in rules
    assert "/api/intelligence/analyses" in rules
    assert "/api/performance/monitor" in rules
