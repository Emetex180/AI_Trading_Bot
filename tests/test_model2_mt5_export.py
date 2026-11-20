"""Offline-only tests for the Model 2 MT5 acquisition boundary.

Every MT5-facing test installs an in-memory fake and marks the client connected;
``initialize`` and ``shutdown`` are deliberately absent so an accidental lifecycle
call fails the test immediately.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import csv
import json

import pytest

from backtesting.model2_stage4 import DataSourceManifest, load_bar_csv, load_quote_csv
from config import get_settings
from tools import model2_mt5_export as exporter
from trading import mt5_client as mc

UTC = timezone.utc
START = datetime(2026, 1, 6, 12, tzinfo=UTC)
OFFSET_CALENDAR = ((
    datetime(2020, 1, 1, tzinfo=UTC),
    datetime(2030, 1, 1, tzinfo=UTC),
    0.0,
),)


class FakeMT5:
    COPY_TICKS_INFO = 1

    def __init__(self):
        self.rate_args = []
        self.tick_args = []

    def terminal_info(self):
        return SimpleNamespace(
            connected=True, company="MetaQuotes Ltd.", name="MetaTrader 5",
            language="English", path=r"C:\Program Files\MetaTrader 5",
            data_path=r"C:\MT5", commondata_path=r"C:\MT5Common",
            trade_allowed=False, tradeapi_disabled=False, build=6316,
            maxbars=100000, dlls_allowed=False,
        )

    def account_info(self):
        return SimpleNamespace(
            server="MetaQuotes-Demo", currency="USD", leverage=100,
            trade_mode=0, margin_mode=2, trade_allowed=True, trade_expert=True,
        )

    def version(self):
        return (500, 6316, "01 Nov 2026")

    def last_error(self):
        return (1, "Success")

    def symbols_get(self):
        return [SimpleNamespace(name="XAUUSD")]

    def symbol_info(self, symbol):
        if symbol != "XAUUSD":
            return None
        return SimpleNamespace(
            name=symbol, digits=2, point=0.01, trade_mode=4, visible=True,
            trade_contract_size=100.0, volume_min=0.01, volume_step=0.01,
            volume_max=50.0, volume_limit=0.0, trade_tick_size=0.01,
            trade_tick_value=1.0, trade_tick_value_profit=1.0,
            trade_tick_value_loss=1.0, filling_mode=1, currency_base="XAU",
            currency_profit="USD", currency_margin="USD", spread=20,
            spread_float=True, swap_mode=1, swap_long=-10.0, swap_short=4.0,
            swap_rollover3days=3, trade_calc_mode=1, trade_exemode=2,
            order_mode=127, order_gtc_mode=0, expiration_mode=15,
            trade_stops_level=0, trade_freeze_level=0, margin_initial=0.0,
            margin_maintenance=0.0, margin_hedged=0.0,
            margin_hedged_use_leg=False, trade_liquidity_rate=1.0,
            description="Gold vs US Dollar", path="Metals\\XAUUSD",
        )

    def copy_rates_range(self, symbol, timeframe, date_from, date_to):
        self.rate_args.append((symbol, timeframe, date_from, date_to))
        return [
            (int(START.timestamp()), 2640.1, 2641.0, 2639.8, 2640.8, 12, 20, 0),
            (int((START + timedelta(minutes=1)).timestamp()),
             2640.8, 2641.2, 2640.5, 2641.0, 15, 22, 0),
        ]

    def copy_ticks_range(self, symbol, date_from, date_to, flags):
        self.tick_args.append((symbol, date_from, date_to, flags))
        stamp = int(START.timestamp())
        return [
            (stamp, 2640.10, 2640.30, 0.0, 0, stamp * 1000 + 123, 6, 0.0),
            (stamp, 2640.12, 2640.32, 0.0, 0, stamp * 1000 + 123, 6, 0.0),
        ]


@pytest.fixture
def connected_client(monkeypatch):
    fake = FakeMT5()
    monkeypatch.setattr(mc, "_mt5", fake)
    client = mc.MT5Client(get_settings())
    client._connected = True
    return client, fake


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _normalised_bar_rows():
    return [
        {"time": int(START.timestamp()), "open": 2640.1, "high": 2641.0,
         "low": 2639.8, "close": 2640.8, "tick_volume": 12,
         "spread": 20, "real_volume": 0},
        {"time": int((START + timedelta(minutes=1)).timestamp()),
         "open": 2640.8, "high": 2641.2, "low": 2640.5,
         "close": 2641.0, "tick_volume": 15, "spread": 22,
         "real_volume": 0},
    ]


def test_export_normalizes_server_wall_clock_epochs_to_true_utc(
        connected_client, monkeypatch, tmp_path):
    client, _fake = connected_client
    offset = 2
    offset_seconds = offset * 3600
    bar_calls = []
    tick_calls = []
    bars = _normalised_bar_rows()
    for row in bars:
        row["time"] += offset_seconds
    ticks = [
        {"time": int(START.timestamp()) + offset_seconds,
         "bid": 2640.10, "ask": 2640.30, "last": 0.0, "volume": 0,
         "time_msc": (int(START.timestamp()) + offset_seconds) * 1000 + 123,
         "flags": 6, "volume_real": 0.0, "api_sequence": 1},
        {"time": int(START.timestamp()) + offset_seconds,
         "bid": 2640.12, "ask": 2640.32, "last": 0.0, "volume": 0,
         "time_msc": (int(START.timestamp()) + offset_seconds) * 1000 + 123,
         "flags": 6, "volume_real": 0.0, "api_sequence": 2},
    ]

    def server_bars(_symbol, _timeframe, start, end):
        bar_calls.append((start, end))
        return bars

    def server_ticks(_symbol, start, end, *, flags):
        assert flags == "INFO"
        tick_calls.append((start, end))
        return ticks

    monkeypatch.setattr(client, "copy_rates_range_utc_raw", server_bars)
    monkeypatch.setattr(client, "copy_ticks_range_utc_raw", server_ticks)
    result = exporter.export_connected(
        client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
        start_utc=START, end_utc=START + timedelta(minutes=2),
        output_dir=tmp_path, provenance="fixture", license_name="fixture",
        calendar="fixture",
        server_offset_calendar=((START, START + timedelta(minutes=2), 2.0),),
        offset_calendar_source="verified-fixture-offsets",
        minimum_free_bytes=0)

    assert bar_calls == [(
        START + timedelta(hours=2),
        START + timedelta(hours=2, minutes=2) - timedelta(seconds=1))]
    assert tick_calls == [(
        START + timedelta(hours=2),
        START + timedelta(hours=2, minutes=2) - timedelta(milliseconds=1))]
    with (tmp_path / "XAUUSD_M1.csv").open(
            "r", encoding="utf-8", newline="") as handle:
        bar_rows = list(csv.DictReader(handle))
    with (tmp_path / "XAUUSD_ticks.csv").open(
            "r", encoding="utf-8", newline="") as handle:
        tick_rows = list(csv.DictReader(handle))
    assert bar_rows[0]["time"] == "2026-01-06T12:00:00Z"
    assert bar_rows[0]["time_server"] == "2026-01-06T14:00:00"
    assert bar_rows[0]["time_epoch_server"] == str(
        int(START.timestamp()) + offset_seconds)
    assert tick_rows[0]["time"] == "2026-01-06T12:00:00.123Z"
    assert tick_rows[0]["time_server"] == "2026-01-06T14:00:00.123"
    assert tick_rows[0]["time_msc_utc"] == str(int(START.timestamp()) * 1000 + 123)
    assert result["raw_timestamp_semantics"] == "broker_server_wall_clock_epoch"
    assert result["timestamp_interpretation"] == "BROKER_WALL_CLOCK_EPOCH"
    assert result["timestamp_verification_status"] == "PROVISIONAL_UNRESOLVED"
    assert result["timestamp_authority"] == "verified-fixture-offsets"
    assert result["timestamp_normalization"]["offset_calendar_source"] == \
        "verified-fixture-offsets"
    bar_dataset = load_bar_csv(
        tmp_path / "XAUUSD_M1.csv",
        _manifest(timeframe="M1", quote_basis="bid"))
    quote_dataset = load_quote_csv(
        tmp_path / "XAUUSD_ticks.csv",
        _manifest(timeframe="TICK", quote_basis="bid_ask"))
    assert bar_dataset.bars[0].open_time_utc == START.replace(tzinfo=None)
    assert quote_dataset.quotes[0].at_utc == START.replace(tzinfo=None) + \
        timedelta(milliseconds=123)
    assert [quote.sequence for quote in quote_dataset.quotes] == [1, 2]


def test_offset_transition_requires_verified_market_closure():
    boundary = START + timedelta(hours=1)
    calendar = (
        (START, boundary, 3.0),
        (boundary, START + timedelta(hours=2), 2.0),
    )

    with pytest.raises(ValueError, match="inside a verified market closure"):
        exporter._normalise_offset_calendar(
            calendar, start=START, end=START + timedelta(hours=2),
            closures=())

    normalized = exporter._normalise_offset_calendar(
        calendar, start=START, end=START + timedelta(hours=2),
        closures=((boundary - timedelta(seconds=1),
                   boundary + timedelta(seconds=1)),))
    assert normalized == calendar
    assert list(exporter._offset_slices(START, START + timedelta(hours=2),
                                        normalized)) == list(calendar)


def test_raw_utc_rates_are_not_shifted(connected_client):
    client, fake = connected_client
    end = START + timedelta(minutes=2)
    rows = client.copy_rates_range_utc_raw("XAUUSD", "M1", START, end)

    assert fake.rate_args[0][2:] == (START, end)
    assert rows[0]["time"] == int(START.timestamp())
    assert rows[0]["spread"] == 20


def test_tick_api_order_and_same_millisecond_are_preserved(connected_client):
    client, _fake = connected_client
    rows = client.copy_ticks_range_utc_raw(
        "XAUUSD", START, START + timedelta(seconds=1), flags="INFO")

    assert [row["bid"] for row in rows] == [2640.10, 2640.12]
    assert [row["time_msc"] for row in rows] == [
        int(START.timestamp()) * 1000 + 123,
        int(START.timestamp()) * 1000 + 123,
    ]
    assert [row["api_sequence"] for row in rows] == [1, 2]


def test_terminal_and_symbol_snapshots_are_read_only_and_complete(connected_client):
    client, _fake = connected_client
    inspected = exporter.inspect_connected(client, "XAUUSD", "MetaQuotes-Demo")

    assert inspected["status"] == "INSPECTED_READ_ONLY"
    assert inspected["terminal"]["terminal"]["maxbars"] == 100000
    assert inspected["symbol_specification"]["trade_contract_size"] == 100.0
    assert inspected["symbol_specification"]["swap_long"] == -10.0
    assert inspected["orders_or_strategy_accessed"] is False
    assert inspected["performance_backtest_authorized"] is False


def test_probe_reports_utc_counts_spreads_and_original_tick_order(connected_client):
    client, fake = connected_client
    result = exporter.probe_connected(
        client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
        start_utc=START, end_utc=START + timedelta(minutes=2))

    assert fake.rate_args[0][2:] == (
        START, START + timedelta(minutes=2) - timedelta(seconds=1))
    assert result["status"] == "PROBED_READ_ONLY_IN_MEMORY"
    assert result["requested_interval"]["semantics"] == \
        "half-open [from_utc, to_utc)"
    assert result["files_written"] is False
    assert result["timestamp_verification"]["broker_offset_applied"] is True
    assert result["timestamp_verification"]["interpretation_id"] == \
        "BROKER_WALL_CLOCK_EPOCH"
    assert result["timestamp_verification"]["verification_status"] == \
        "PROVISIONAL_UNRESOLVED"
    assert result["timestamp_verification"]["bar_epochs_roundtrip_to_utc"] is True
    assert result["timestamp_verification"]["tick_time_msc_matches_time_seconds"] is True
    assert result["bars"]["rows"] == 2
    assert result["bars"]["first_utc"] == "2026-01-06T12:00:00Z"
    assert result["bars"]["spread_points"] == {
        "observations": 2, "minimum": 20, "maximum": 22}
    assert result["ticks"]["historical_data_available"] is True
    assert result["ticks"]["rows"] == 2
    assert result["ticks"]["sequence_contiguous"] is True
    assert result["ticks"]["original_api_order_preserved"] is True
    assert result["ticks"]["same_millisecond_transitions"] == 1
    assert [row["api_sequence"] for row in result["ticks"]["sample"]] == [1, 2]


def test_five_minute_probe_returns_five_m1_bars(connected_client, monkeypatch):
    client, _fake = connected_client
    rows = [{
        "time": int((START + timedelta(minutes=minute)).timestamp()),
        "open": 2640.0 + minute,
        "high": 2641.0 + minute,
        "low": 2639.0 + minute,
        "close": 2640.5 + minute,
        "tick_volume": 10 + minute,
        "spread": 20,
        "real_volume": 0,
    } for minute in range(6)]

    def inclusive_rates(_symbol, _timeframe, start, end):
        return [row for row in rows
                if start.timestamp() <= row["time"] <= end.timestamp()]

    monkeypatch.setattr(client, "copy_rates_range_utc_raw", inclusive_rates)
    result = exporter.probe_connected(
        client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
        start_utc=START, end_utc=START + timedelta(minutes=5))

    assert result["bars"]["rows"] == 5
    assert result["bars"]["last_utc"] == "2026-01-06T12:04:00Z"
    assert result["bars"]["synchronization"][
        "api_to_server_time_inclusive"] == \
        START + timedelta(minutes=5) - timedelta(seconds=1)
    assert result["timestamp_verification"][
        "bar_timestamps_inside_requested_utc_window"] is True


def test_probe_reports_tick_history_unavailable_without_fabrication(connected_client):
    client, fake = connected_client
    fake.copy_ticks_range = lambda *_args: []

    result = exporter.probe_connected(
        client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
        start_utc=START, end_utc=START + timedelta(minutes=2))

    assert result["ticks"]["historical_data_available"] is False
    assert result["ticks"]["rows"] == 0
    assert result["ticks"]["first_utc"] is None
    assert result["ticks"]["sample"] == []


def test_probe_retries_identical_interval_until_m1_history_is_available(
        connected_client, monkeypatch):
    client, _fake = connected_client
    clock = FakeClock()
    responses = [[], [], _normalised_bar_rows()]
    calls = []

    def delayed_rates(symbol, timeframe, start, end):
        calls.append((symbol, timeframe, start, end))
        return responses.pop(0)

    monkeypatch.setattr(client, "copy_rates_range_utc_raw", delayed_rates)
    result = exporter.probe_connected(
        client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
        start_utc=START, end_utc=START + timedelta(minutes=2),
        history_sync_window_seconds=30, history_retry_delay_seconds=1,
        monotonic=clock.monotonic, sleep=clock.sleep)

    assert result["status"] == "PROBED_READ_ONLY_IN_MEMORY"
    assert result["bars"]["history_status"] == "M1_HISTORY_AVAILABLE"
    assert [attempt["rows"] for attempt in
            result["bars"]["synchronization"]["attempts"]] == [0, 0, 2]
    assert [attempt["api_status"] for attempt in
            result["bars"]["synchronization"]["attempts"]] == [
                {"code": 1, "message": "Success"},
                {"code": 1, "message": "Success"},
                {"code": 1, "message": "Success"},
            ]
    assert calls == [(
        "XAUUSD", "M1", START,
        START + timedelta(minutes=2) - timedelta(seconds=1),
    )] * 3
    assert clock.sleeps == [1, 1]


def test_probe_reports_persistently_empty_m1_history_as_unavailable(
        connected_client, monkeypatch):
    client, _fake = connected_client
    clock = FakeClock()
    monkeypatch.setattr(client, "copy_rates_range_utc_raw", lambda *_args: [])

    result = exporter.probe_connected(
        client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
        start_utc=START, end_utc=START + timedelta(minutes=2),
        history_sync_window_seconds=2, history_retry_delay_seconds=1,
        monotonic=clock.monotonic, sleep=clock.sleep)

    assert result["status"] == "HISTORY_UNAVAILABLE_OR_UNSYNCHRONIZED"
    assert result["bars"]["history_status"] == \
        "HISTORY_UNAVAILABLE_OR_UNSYNCHRONIZED"
    synchronization = result["bars"]["synchronization"]
    assert [attempt["rows"] for attempt in synchronization["attempts"]] == [0, 0, 0]
    assert [attempt["elapsed_seconds"] for attempt in
            synchronization["attempts"]] == [0.0, 1.0, 2.0]
    assert synchronization["elapsed_seconds"] == 2.0


def test_probe_cli_returns_failure_status_when_history_stays_empty(
        monkeypatch, capsys):
    class FakeConnectedClient:
        def __init__(self, _settings):
            self.disconnected = False

        def connect(self):
            return True

        def disconnect(self):
            self.disconnected = True

    monkeypatch.setattr(
        exporter, "assert_safe_mt5_ownership",
        lambda **_kwargs: {"terminal_pid": 10})
    monkeypatch.setattr(exporter, "MT5Client", FakeConnectedClient)
    monkeypatch.setattr(
        exporter, "probe_connected",
        lambda *_args, **_kwargs: {
            "status": "HISTORY_UNAVAILABLE_OR_UNSYNCHRONIZED",
            "files_written": False,
        })

    result = exporter.main([
        "--maintenance-authorized", "--terminal-path", "unused",
        "probe", "--probe-authorized", "--server-offset-hours", "0",
        "--from-utc", "2026-01-06T12:00:00Z",
        "--to-utc", "2026-01-06T12:02:00Z",
    ])

    assert result == 2
    assert "HISTORY_UNAVAILABLE_OR_UNSYNCHRONIZED" in capsys.readouterr().out


def test_m1_history_api_error_is_recorded_and_not_retried(
        connected_client, monkeypatch):
    client, _fake = connected_client
    clock = FakeClock()

    def failed_rates(*_args):
        raise mc.MT5Error("copy_rates_range failed: (-4, 'No connection')")

    monkeypatch.setattr(client, "copy_rates_range_utc_raw", failed_rates)
    monkeypatch.setattr(
        client, "last_error_info",
        lambda: {"code": -4, "message": "No connection"})

    with pytest.raises(exporter.HistorySynchronizationError) as caught:
        exporter._synchronize_m1_history(
            client, symbol="XAUUSD", start_utc=START,
            end_utc=START + timedelta(minutes=2),
            monotonic=clock.monotonic, sleep=clock.sleep)

    assert clock.sleeps == []
    assert caught.value.attempts == [{
        "attempt": 1,
        "rows": None,
        "api_status": {"code": -4, "message": "No connection"},
        "elapsed_seconds": 0.0,
        "error_type": "MT5Error",
        "error": "copy_rates_range failed: (-4, 'No connection')",
    }]


def test_m1_history_synchronization_never_exceeds_thirty_seconds(
        connected_client, monkeypatch):
    client, _fake = connected_client
    clock = FakeClock()
    monkeypatch.setattr(client, "copy_rates_range_utc_raw", lambda *_args: [])

    rows, synchronization = exporter._synchronize_m1_history(
        client, symbol="XAUUSD", start_utc=START,
        end_utc=START + timedelta(minutes=2),
        max_wait_seconds=30, retry_delay_seconds=10,
        monotonic=clock.monotonic, sleep=clock.sleep)

    assert rows == []
    assert clock.sleeps == [10, 10, 10]
    assert clock.now == 30
    assert [attempt["elapsed_seconds"] for attempt in
            synchronization["attempts"]] == [0.0, 10.0, 20.0, 30.0]
    assert synchronization["status"] == "HISTORY_UNAVAILABLE_OR_UNSYNCHRONIZED"


def test_m1_history_synchronization_clamps_final_sleep_to_deadline(
        connected_client, monkeypatch):
    client, _fake = connected_client
    clock = FakeClock()
    monkeypatch.setattr(client, "copy_rates_range_utc_raw", lambda *_args: [])

    _rows, synchronization = exporter._synchronize_m1_history(
        client, symbol="XAUUSD", start_utc=START,
        end_utc=START + timedelta(minutes=2),
        max_wait_seconds=2.5, retry_delay_seconds=2,
        monotonic=clock.monotonic, sleep=clock.sleep)

    assert clock.sleeps == [2, 0.5]
    assert synchronization["elapsed_seconds"] == 2.5


def test_probe_is_bounded_and_requires_separate_authorization(connected_client, capsys):
    client, _fake = connected_client
    with pytest.raises(ValueError, match="15-minute safety limit"):
        exporter.probe_connected(
            client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
            start_utc=START, end_utc=START + timedelta(minutes=16))

    result = exporter.main([
        "--maintenance-authorized", "--terminal-path", "unused",
        "probe", "--from-utc", "2026-01-06T12:00:00Z",
        "--to-utc", "2026-01-06T12:02:00Z",
    ])
    assert result == 2
    assert "--probe-authorized is required" in capsys.readouterr().err


def test_export_writes_ordered_ticks_hashes_and_metadata(connected_client, tmp_path):
    client, _fake = connected_client
    result = exporter.export_connected(
        client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
        start_utc=START, end_utc=START + timedelta(minutes=2),
        output_dir=tmp_path, provenance="MetaQuotes-Demo terminal API fixture",
        license_name="fixture-only", calendar="fixture-continuous",
        server_offset_calendar=OFFSET_CALENDAR,
        offset_calendar_source="fixture-offset-calendar",
        minimum_free_bytes=0,
    )

    bars = tmp_path / "XAUUSD_M1.csv"
    ticks = tmp_path / "XAUUSD_ticks.csv"
    metadata = tmp_path / "XAUUSD_metadata.json"
    assert bars.is_file() and ticks.is_file() and metadata.is_file()
    assert (tmp_path / "XAUUSD_M1.csv.sha256").is_file()
    assert (tmp_path / "XAUUSD_ticks.csv.sha256").is_file()
    assert (tmp_path / "XAUUSD_metadata.json.sha256").is_file()
    with ticks.open("r", encoding="utf-8", newline="") as handle:
        tick_rows = list(csv.DictReader(handle))
    assert [row["sequence"] for row in tick_rows] == ["1", "2"]
    sidecar = json.loads(metadata.read_text(encoding="utf-8"))
    assert sidecar["status"] == "EXPORTED_ACQUISITION_ONLY"
    assert sidecar["datasets"]["ticks"]["rows"] == 2
    assert result["performance_backtest_authorized"] is False


def test_export_requires_verified_server_offset_calendar(connected_client, tmp_path):
    client, _fake = connected_client

    with pytest.raises(ValueError, match="offset calendar source"):
        exporter.export_connected(
            client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
            start_utc=START, end_utc=START + timedelta(minutes=2),
            output_dir=tmp_path, provenance="fixture", license_name="fixture",
            calendar="fixture", minimum_free_bytes=0)

    assert list(tmp_path.iterdir()) == []


def test_streaming_export_retries_chunks_and_audits_ownership(
        connected_client, monkeypatch, tmp_path):
    client, _fake = connected_client
    clock = FakeClock()
    responses = [[], _normalised_bar_rows()]
    ownership_checks = []

    monkeypatch.setattr(
        client, "copy_rates_range_utc_raw",
        lambda *_args: responses.pop(0))

    result = exporter.export_connected(
        client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
        start_utc=START, end_utc=START + timedelta(minutes=2),
        output_dir=tmp_path, provenance="fixture", license_name="fixture",
        calendar="fixture", server_offset_calendar=OFFSET_CALENDAR,
        offset_calendar_source="fixture-offset-calendar",
        minimum_free_bytes=0, max_wait_seconds=2, retry_delay_seconds=1,
        ownership_check=lambda: ownership_checks.append(True),
        monotonic=clock.monotonic, sleep=clock.sleep)

    bar_call = result["api_calls"][0]
    assert [attempt["rows"] for attempt in bar_call["attempts"]] == [0, 2]
    assert clock.sleeps == [1]
    assert len(ownership_checks) == 4
    assert result["datasets"]["bars"]["rows"] == 2
    assert result["timestamp_normalization"][
        "raw_server_epoch_columns_preserved"] is True
    assert "time_epoch_server" in (tmp_path / "XAUUSD_M1.csv").read_text(
        encoding="utf-8").splitlines()[0]
    assert "time_msc_server" in (tmp_path / "XAUUSD_ticks.csv").read_text(
        encoding="utf-8").splitlines()[0]


def test_streaming_export_fails_closed_and_removes_parts_on_api_errors(
        connected_client, monkeypatch, tmp_path):
    client, _fake = connected_client
    clock = FakeClock()

    def failed_rates(*_args):
        raise mc.MT5Error("Terminal: Call failed")

    monkeypatch.setattr(client, "copy_rates_range_utc_raw", failed_rates)
    with pytest.raises(exporter.HistorySynchronizationError) as caught:
        exporter.export_connected(
            client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
            start_utc=START, end_utc=START + timedelta(minutes=2),
            output_dir=tmp_path, provenance="fixture", license_name="fixture",
            calendar="fixture", server_offset_calendar=OFFSET_CALENDAR,
            offset_calendar_source="fixture-offset-calendar",
            minimum_free_bytes=0, max_wait_seconds=2, retry_delay_seconds=1,
            monotonic=clock.monotonic, sleep=clock.sleep)

    assert len(caught.value.attempts) == 3
    assert all(attempt["rows"] is None for attempt in caught.value.attempts)
    assert clock.sleeps == [1, 1]
    assert list(tmp_path.glob("*.csv")) == []
    assert list(tmp_path.glob("*.part")) == []


def test_verified_closure_allows_one_empty_tick_chunk(
        connected_client, monkeypatch, tmp_path):
    client, _fake = connected_client
    first_day_ticks = client.copy_ticks_range_utc_raw(
        "XAUUSD", START, START + timedelta(minutes=1), flags="INFO")

    def ticks_by_day(_symbol, start, _end, *, flags):
        assert flags == "INFO"
        return first_day_ticks if start < START + timedelta(days=1) else []

    monkeypatch.setattr(client, "copy_ticks_range_utc_raw", ticks_by_day)
    result = exporter.export_connected(
        client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
        start_utc=START, end_utc=START + timedelta(days=2),
        output_dir=tmp_path, provenance="fixture", license_name="fixture",
        calendar="fixture", server_offset_calendar=OFFSET_CALENDAR,
        offset_calendar_source="fixture-offset-calendar",
        minimum_free_bytes=0,
        tick_chunk_days=1,
        market_closures=((START + timedelta(days=1), START + timedelta(days=2)),))

    tick_calls = [row for row in result["api_calls"]
                  if row["operation"] == "copy_ticks_range_server_time"]
    assert [row["rows"] for row in tick_calls] == [2, 0]
    assert tick_calls[1]["expected_market_closure"] is True
    assert tick_calls[1]["attempts"][0]["expected_market_closure"] is True


def test_export_refuses_existing_files_without_overwrite(connected_client, tmp_path):
    client, _fake = connected_client
    kwargs = dict(
        client=client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
        start_utc=START, end_utc=START + timedelta(minutes=2),
        output_dir=tmp_path, provenance="fixture", license_name="fixture",
        calendar="fixture", server_offset_calendar=OFFSET_CALENDAR,
        offset_calendar_source="fixture-offset-calendar",
        minimum_free_bytes=0)
    exporter.export_connected(**kwargs)

    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        exporter.export_connected(**kwargs)


def test_export_rejects_unbounded_tick_chunks(connected_client, tmp_path):
    client, _fake = connected_client

    with pytest.raises(ValueError, match="exactly 1"):
        exporter.export_connected(
            client, symbol="XAUUSD", expected_server="MetaQuotes-Demo",
            start_utc=START, end_utc=START + timedelta(minutes=2),
            output_dir=tmp_path, provenance="fixture", license_name="fixture",
            calendar="fixture", server_offset_calendar=OFFSET_CALENDAR,
            offset_calendar_source="fixture-offset-calendar",
            minimum_free_bytes=0, tick_chunk_days=2)


def test_file_digest_streams_without_path_read_bytes(monkeypatch, tmp_path):
    path = tmp_path / "large.bin"
    path.write_bytes(b"abc" * 1000)
    monkeypatch.setattr(
        Path, "read_bytes",
        lambda _self: (_ for _ in ()).throw(AssertionError("read_bytes used")))

    digest = exporter._file_digest(path)

    assert digest["bytes"] == 3000
    assert len(digest["sha256"]) == 64


def test_export_cli_requires_offset_calendar_before_mt5_access(capsys):
    result = exporter.main([
        "--maintenance-authorized", "--terminal-path", "unused",
        "export", "--acknowledge-data-write",
        "--from-utc", "2026-01-06T12:00:00Z",
        "--to-utc", "2026-01-06T12:02:00Z",
        "--output-dir", "unused", "--provenance", "fixture",
        "--license", "fixture", "--calendar", "fixture",
        "--offset-calendar-source", "fixture",
    ])

    assert result == 2
    assert "at least one --server-offset is required" in capsys.readouterr().err


def test_ownership_guard_rejects_scanner_and_accepts_one_matching_terminal(tmp_path):
    terminal = r"C:\Program Files\MetaTrader 5\terminal64.exe"
    base = [{
        "ProcessId": 10, "Name": "terminal64.exe",
        "ExecutablePath": terminal, "CommandLine": f'"{terminal}"',
    }]
    stopped = {"alive": False, "pid": None, "state": "stopped"}
    result = exporter.assert_safe_mt5_ownership(
        db_path=tmp_path / "unused.db", terminal_path=terminal,
        inventory=base, lease=stopped)
    assert result["terminal_pid"] == 10

    scanner = base + [{
        "ProcessId": 20, "Name": "python.exe", "ExecutablePath": "python.exe",
        "CommandLine": "python run.py scan",
    }]
    with pytest.raises(exporter.OwnershipError, match="scanner process"):
        exporter.assert_safe_mt5_ownership(
            db_path=tmp_path / "unused.db", terminal_path=terminal,
            inventory=scanner, lease=stopped)
    with pytest.raises(exporter.OwnershipError, match="lease is alive"):
        exporter.assert_safe_mt5_ownership(
            db_path=tmp_path / "unused.db", terminal_path=terminal,
            inventory=base, lease={"alive": True, "pid": 20, "state": "running"})


def _manifest(**changes):
    values = dict(
        dataset_id="fixture", asset="XAUUSD", contract="XAUUSD-MetaQuotes-Demo",
        source="fixture", provenance="explicit fixture", timeframe="TICK",
        timestamp_semantics="utc_iso", quote_basis="bid_ask",
        calendar="fixture calendar", gap_policy="reject", license="fixture-only",
        timestamp_interpretation="SYNTHETIC_UTC",
        timestamp_verification_status="SYNTHETIC_VERIFIED",
        timestamp_authority="test fixture",
    )
    values.update(changes)
    return DataSourceManifest(**values)


def test_stage4_quote_loader_preserves_same_millisecond_sequence(tmp_path):
    path = tmp_path / "ticks.csv"
    path.write_text(
        "time,bid,ask,sequence\n"
        "2026-01-06T12:00:00.123Z,100,100.02,1\n"
        "2026-01-06T12:00:00.123Z,100.01,100.03,2\n",
        encoding="utf-8")
    dataset = load_quote_csv(path, _manifest())

    assert dataset.ready
    assert [quote.sequence for quote in dataset.quotes] == [1, 2]
    assert dataset.quality.duplicate_timestamps == ()


def test_stage4_bar_loader_distinguishes_verified_market_closure(tmp_path):
    path = tmp_path / "bars.csv"
    path.write_text(
        "time,open,high,low,close,volume\n"
        "2026-01-06T12:00:00Z,100,101,99,100,1\n"
        "2026-01-06T12:03:00Z,100,101,99,100,1\n",
        encoding="utf-8")
    manifest = _manifest(
        timeframe="M1", quote_basis="bid",
        market_closures=(("2026-01-06T12:01:00Z", "2026-01-06T12:03:00Z"),),
    )
    dataset = load_bar_csv(path, manifest)

    assert dataset.ready
    assert dataset.quality.gaps == ()
    assert len(dataset.quality.market_closure_gaps) == 1
    assert dataset.quality.warnings == ("verified_market_closures",)
    assert dataset.manifest.as_dict()["license"] == "fixture-only"
