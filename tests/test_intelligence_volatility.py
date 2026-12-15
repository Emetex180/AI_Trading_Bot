"""Phase 3 Task 4: volatility intelligence — synthetic math + integrity tests.

Deterministic synthetic fixtures for correctness; no MT5, no network.
The genuine-history distribution analysis lives in the Task 4 report
(XAUUSD M1 demo export aggregated to M5), not in committed fixtures.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from database.repository import Repository, ensure_schema, get_engine
from market_intelligence.contracts import MarketConditions
from market_intelligence.volatility import (
    ATR_PERIOD, MIN_M5_BARS, VolatilityService, atr_at, atr_series, classify,
    clean_candles, compute_market_conditions, snapshot_from_stream)
from trading import time_utils as tu
from trading.bars import Candle

START = datetime(2026, 12, 9, 12, 0, 0)  # naive UTC


def make_candles(n, *, base=100.0, tf_minutes=5, start=START, range_fn=None):
    candles = []
    for i in range(n):
        r = range_fn(i) if range_fn else 2.0
        t = start + timedelta(minutes=tf_minutes * i)
        candles.append(Candle(
            t_utc=t, t_ny=tu.utc_to_ny(t), open=base,
            high=base + r / 2, low=base - r / 2, close=base, volume=1))
    return candles


def now_after(candles, tf_minutes=5):
    """A 'now' just after the last candle closes."""
    return candles[-1].t_utc + timedelta(minutes=tf_minutes + 1)


@pytest.fixture()
def repo(tmp_path):
    from dataclasses import replace

    from config import get_settings

    settings = replace(get_settings(), db_url=f"sqlite:///{tmp_path / 'vol.db'}")
    engine = get_engine(settings)
    try:
        ensure_schema(engine)
        with Repository(settings=settings, engine=engine) as r:
            yield r
    finally:
        engine.dispose()


# --------------------------------------------------------------------------- #
# ATR correctness (existing indicators.atr semantics, exactly)
# --------------------------------------------------------------------------- #
def test_atr_constant_range_is_range():
    candles = make_candles(20, range_fn=lambda i: 2.0)
    assert atr_at(candles, 19) == pytest.approx(2.0)
    series = atr_series(candles)
    assert series[12] is None
    assert series[13] == pytest.approx(2.0)


def test_atr_uses_true_range_with_prev_close():
    # Step prices up by 3 each bar (o=c=100+3i, h=c+1, l=c-1).
    candles = []
    for i in range(14):
        t = START + timedelta(minutes=5 * i)
        c = 100.0 + 3 * i
        candles.append(Candle(t_utc=t, t_ny=tu.utc_to_ny(t), open=c,
                              high=c + 1, low=c - 1, close=c, volume=1))
    # TR for bars 2..14: max(2, |h-prev_c|=4, |l-prev_c|=2) = 4
    assert atr_at(candles, 13) == pytest.approx(4.0)


def test_relative_atr_constant_volatility_is_normal():
    candles = make_candles(140)
    cond = compute_market_conditions(
        "EURUSD", {"M5": candles}, now_utc=now_after(candles))
    assert cond.status == "ok"
    assert cond.relative_atr_m5 == pytest.approx(1.0)
    assert cond.volatility_label == "normal"
    assert cond.atr_by_tf["M5"] == pytest.approx(2.0)
    assert cond.detail["reference_points_used"] == 100
    assert cond.detail["reference_median_atr14_m5"] == pytest.approx(2.0)


@pytest.mark.parametrize("r,label", [(0.69, "suppressed"), (0.7, "normal"),
                                     (1.0, "normal"), (1.3, "normal"),
                                     (1.31, "elevated"), (2.0, "elevated"),
                                     (2.01, "abnormal")])
def test_band_boundaries(r, label):
    assert classify(r) == label


@pytest.mark.parametrize("last_range,label", [(1.0, "suppressed"),
                                              (3.0, "elevated"),
                                              (5.0, "abnormal")])
def test_bands_via_compute(last_range, label):
    def ranges(i):
        return last_range if i >= 116 else 2.0

    candles = make_candles(130, range_fn=ranges)
    cond = compute_market_conditions(
        "XAUUSD", {"M5": candles}, now_utc=now_after(candles))
    assert cond.status == "ok" and cond.volatility_label == label


def test_scale_invariance_across_asset_classes():
    labels = set()
    for base in (1.10, 2400.0, 6000.0):  # FX-like, metal-like, index-like
        candles = make_candles(140, base=base,
                               range_fn=lambda i: base * 0.002 if i < 126 else base * 0.003)
        cond = compute_market_conditions(
            "X", {"M5": candles}, now_utc=now_after(candles))
        labels.add(cond.volatility_label)
    assert labels == {"elevated"}


# --------------------------------------------------------------------------- #
# Integrity: closed-only, duplicates, invalid OHLC, stale, insufficient
# --------------------------------------------------------------------------- #
def test_forming_candle_is_excluded():
    candles = make_candles(140)
    now = now_after(candles) - timedelta(minutes=2)  # last bar still forming
    cond = compute_market_conditions("EURUSD", {"M5": candles}, now_utc=now)
    assert cond.detail["candles"]["M5"]["forming_excluded"] == 1
    assert cond.as_of_candle_utc == candles[-2].t_utc


def test_insufficient_history_is_explicit():
    candles = make_candles(50)
    cond = compute_market_conditions(
        "EURUSD", {"M5": candles}, now_utc=now_after(candles))
    assert cond.status == "insufficient_data"
    assert cond.relative_atr_m5 is None and cond.volatility_label is None
    assert cond.detail["required_m5_bars"] == MIN_M5_BARS


def test_empty_is_unavailable():
    cond = compute_market_conditions("EURUSD", {"M5": []}, now_utc=START)
    assert cond.status == "unavailable" and cond.as_of_candle_utc is None


def test_duplicates_dropped_and_counted():
    candles = make_candles(140)
    dupes = candles + [candles[10], candles[10]]
    cond = compute_market_conditions(
        "EURUSD", {"M5": dupes}, now_utc=now_after(candles))
    assert cond.status == "ok"
    assert cond.detail["candles"]["M5"]["duplicates_dropped"] == 2


def test_invalid_ohlc_dropped_and_reported():
    candles = make_candles(140)
    bad1 = Candle(t_utc=START - timedelta(minutes=5), t_ny=tu.utc_to_ny(START),
                 open=100, high=99, low=101, close=100, volume=1)  # high<low
    bad2 = Candle(t_utc=START - timedelta(minutes=10), t_ny=tu.utc_to_ny(START),
                 open=100, high=101, low=99, close=float("nan"), volume=1)
    bad3 = Candle(t_utc=START - timedelta(minutes=15), t_ny=tu.utc_to_ny(START),
                 open=0, high=1, low=0, close=1, volume=1)  # zero price
    cond = compute_market_conditions(
        "EURUSD", {"M5": [bad1, bad2, bad3] + candles}, now_utc=now_after(candles))
    assert cond.status == "ok"
    assert cond.detail["candles"]["M5"]["invalid_dropped"] == 3


def test_invalid_plus_insufficient_is_invalid_data():
    candles = make_candles(50)
    bad = [Candle(t_utc=START - timedelta(minutes=5 * (i + 1)),
                  t_ny=tu.utc_to_ny(START), open=100, high=1, low=2, close=100)
           for i in range(5)]
    cond = compute_market_conditions(
        "EURUSD", {"M5": bad + candles}, now_utc=now_after(candles))
    assert cond.status == "invalid_data" and cond.volatility_label is None


def test_stale_market_data_blocks_classification():
    candles = make_candles(140)
    now = candles[-1].t_utc + timedelta(minutes=5 + 31)  # closed 31 min ago
    cond = compute_market_conditions("EURUSD", {"M5": candles}, now_utc=now)
    assert cond.status == "stale"
    assert cond.volatility_label is None and cond.relative_atr_m5 is None


def test_zero_atr_is_unavailable_never_a_measurement():
    candles = make_candles(140, range_fn=lambda i: 0.0)
    cond = compute_market_conditions(
        "EURUSD", {"M5": candles}, now_utc=now_after(candles))
    assert cond.status == "unavailable"
    assert cond.relative_atr_m5 is None and cond.volatility_label is None
    assert cond.atr_by_tf["M5"] is None


def test_deterministic_output():
    candles = make_candles(140, range_fn=lambda i: 2.0 + (i % 7) * 0.3)
    now = now_after(candles)
    a = compute_market_conditions("US500", {"M5": candles}, now_utc=now)
    b = compute_market_conditions("US500", {"M5": list(reversed(candles))},
                                  now_utc=now)
    assert a.relative_atr_m5 == b.relative_atr_m5
    assert a.volatility_label == b.volatility_label
    assert a.atr_by_tf == b.atr_by_tf


def test_provenance_recorded():
    candles = make_candles(140)
    now = now_after(candles)
    cond = compute_market_conditions("GBPUSD", {"M5": candles}, now_utc=now)
    assert cond.computed_at_utc == now
    assert cond.as_of_candle_utc == candles[-1].t_utc
    assert cond.detail["atr_period"] == 14
    assert cond.detail["candles"]["M5"]["valid"] == 140
    assert cond.range_expansion == pytest.approx(1.0)  # last range 2 / ATR 2


def test_m1_atr_reported_when_m5_insufficient():
    m5 = make_candles(50)
    m1 = make_candles(20, tf_minutes=1, range_fn=lambda i: 0.4)
    cond = compute_market_conditions(
        "EURUSD", {"M5": m5, "M1": m1}, now_utc=now_after(m5))
    assert cond.status == "insufficient_data"
    assert cond.atr_by_tf["M1"] == pytest.approx(0.4)
    assert cond.atr_by_tf["H1"] is None


# --------------------------------------------------------------------------- #
# Stream snapshot, persistence, isolation
# --------------------------------------------------------------------------- #
def test_snapshot_from_stream_slices_per_timeframe():
    class FakeStream:
        def tf(self, key):
            n = {"M5": 300, "H1": 50, "M1": 250}[key]
            return [SimpleNamespace(t_utc=START + timedelta(minutes=i))
                    for i in range(n)]

    snap = snapshot_from_stream(FakeStream())
    assert len(snap["M5"]) == 220 and len(snap["H1"]) == 50 and len(snap["M1"]) == 200


def test_service_persists_snapshot_and_latest(repo):
    candles = make_candles(140)
    now = now_after(candles)
    service = VolatilityService(repo, now_fn=lambda: now)
    cond = service.snapshot_and_store("EURUSD", {"M5": candles})
    assert isinstance(cond, MarketConditions) and cond.status == "ok"
    row = repo.latest_market_condition("EURUSD")
    assert row is not None and row.volatility_label == "normal"
    assert row.relative_atr_m5 == pytest.approx(1.0)
    assert row.atr == {"M1": None, "M5": 2.0, "M15": None, "H1": None}
    assert row.detail["atr_period"] == 14
    assert [r.id for r in repo.market_condition_snapshots("EURUSD")] == [row.id]


def test_service_persists_insufficient_state_honestly(repo):
    candles = make_candles(10)
    service = VolatilityService(repo, now_fn=lambda: now_after(candles))
    cond = service.snapshot_and_store("US500", {"M5": candles})
    assert cond.status == "insufficient_data"
    row = repo.latest_market_condition("US500")
    assert row.status == "insufficient_data"
    assert row.volatility_label is None and row.relative_atr_m5 is None


def test_no_mt5_or_execution_surface_in_package():
    root = Path(__file__).resolve().parent.parent / "market_intelligence"
    offenders = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for needle in ("MetaTrader5", "order_send", "mt5_client", "initialize"):
            if needle in text and "never" not in text.lower().split(needle)[0][-200:]:
                # doc-comments may mention MT5 to *forbid* it; imports/calls may not
                if needle == "MetaTrader5" and "import" in text.split(needle)[0].splitlines()[-1]:
                    offenders.append((path.name, needle))
                elif needle in ("order_send", "mt5_client"):
                    offenders.append((path.name, needle))
    assert offenders == []
    clean, stats = clean_candles(make_candles(3), 5, now_after(make_candles(3)))
    assert stats["valid"] == 3 and math.isfinite(ATR_PERIOD)
