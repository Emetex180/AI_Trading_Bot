"""Task 4 (Phase 2): Model 2 paper settlement lifecycle.

Mirrors the Model 3 paper settler: OPEN on creation, settled on later closed
M1 candles, SL wins TP/SL collisions, exactly-once via the repository guard.
Completed rows must be recognized by Task 2's paper normalizer.
"""
from dataclasses import replace
from datetime import timedelta

from trading import intelligence as intel
from trading.bars import make_candle
from trading.model2_paper import Model2PaperExecutor, Model2PaperScanner
from test_model2 import ASSET, _repo, _settings
from test_model2_lifecycle import example_signal


def make_scanner(repo=None, settings=None):
    return Model2PaperScanner(ASSET, settings=settings or _settings(),
                              repo=repo or _repo())


def open_trade(scanner, repo, signal):
    """Drive one approved signal through the paper pipeline; return the trade."""
    assert scanner._on_signal(signal)
    return repo.trades_for_fingerprint(signal.fingerprint())[0]


def candle_at(signal, minutes, *, open_, high, low, close):
    return make_candle(signal.entry_time_utc + timedelta(minutes=minutes),
                       open_, high, low, close)


def aligned_candle_at(signal, minutes, *, open_, high, low, close):
    """Minute-aligned variant for warm/step (the engine feed requires them)."""
    base = signal.entry_time_utc.replace(second=0, microsecond=0)
    return make_candle(base + timedelta(minutes=minutes), open_, high, low, close)


def trade_row(repo, trade_id):
    return repo.trades_by_ids([trade_id])[trade_id]


# Buy geometry of example_signal(): entry 75, sl 59, tp 105, rr 30/16.
TP_CANDLE = dict(open_=100.0, high=106.0, low=99.0, close=105.0)
SL_CANDLE = dict(open_=70.0, high=72.0, low=58.0, close=60.0)
COLLISION_CANDLE = dict(open_=80.0, high=106.0, low=58.0, close=70.0)
NEITHER_CANDLE = dict(open_=80.0, high=90.0, low=70.0, close=85.0)


def test_executor_marks_paper_attempt_open():
    repo, settings = _repo(), _settings()
    executor = Model2PaperExecutor(settings=settings, asset=ASSET)
    result = executor.execute(example_signal(), symbol="XAUUSD")
    assert result.status == "SKIPPED"
    assert result.outcome == "OPEN"  # enters the settlement lifecycle


def test_trade_reaching_tp_settles_win_with_exact_fields():
    repo = _repo()
    scanner = make_scanner(repo)
    signal = example_signal()
    trade = open_trade(scanner, repo, signal)
    assert trade_row(repo, trade.id).outcome == "OPEN"

    candle = candle_at(signal, 2, **TP_CANDLE)
    scanner._settle_paper_positions(candle)

    settled = trade_row(repo, trade.id)
    assert settled.outcome == "WIN"
    assert settled.exit_price == 105.0
    assert settled.exit_time_utc == candle.t_utc
    assert settled.pnl_r == 30 / 16
    assert settled.bars_held == 2
    assert scanner._paper_positions == []


def test_trade_reaching_sl_settles_loss():
    repo = _repo()
    scanner = make_scanner(repo)
    signal = example_signal()
    trade = open_trade(scanner, repo, signal)
    scanner._settle_paper_positions(candle_at(signal, 3, **SL_CANDLE))

    settled = trade_row(repo, trade.id)
    assert settled.outcome == "LOSS"
    assert settled.exit_price == 59.0
    assert settled.pnl_r == -1.0
    assert settled.bars_held == 3


def test_same_candle_collision_uses_conservative_sl_rule():
    repo = _repo()
    scanner = make_scanner(repo)
    signal = example_signal()
    trade = open_trade(scanner, repo, signal)
    scanner._settle_paper_positions(candle_at(signal, 1, **COLLISION_CANDLE))

    settled = trade_row(repo, trade.id)
    assert settled.outcome == "LOSS"  # SL wins the tie, as in Model 3
    assert settled.exit_price == 59.0
    assert settled.pnl_r == -1.0


def test_trade_stays_open_when_neither_level_reached():
    repo = _repo()
    scanner = make_scanner(repo)
    signal = example_signal()
    trade = open_trade(scanner, repo, signal)
    scanner._settle_paper_positions(candle_at(signal, 5, **NEITHER_CANDLE))

    settled = trade_row(repo, trade.id)
    assert settled.outcome == "OPEN"
    assert settled.exit_price is None and settled.exit_time_utc is None
    assert [t.id for t, _ in scanner._paper_positions] == [trade.id]


def test_entry_candle_cannot_settle():
    repo = _repo()
    scanner = make_scanner(repo)
    signal = example_signal()
    trade = open_trade(scanner, repo, signal)
    scanner._settle_paper_positions(candle_at(signal, 0, **TP_CANDLE))
    assert trade_row(repo, trade.id).outcome == "OPEN"


def test_invalid_price_candle_fabricates_nothing():
    repo = _repo()
    scanner = make_scanner(repo)
    signal = example_signal()
    trade = open_trade(scanner, repo, signal)

    bad = candle_at(signal, 1, **TP_CANDLE)
    object.__setattr__(bad, "high", float("nan"))
    scanner._settle_paper_positions(bad)
    assert trade_row(repo, trade.id).outcome == "OPEN"

    # A later valid candle still settles normally (guard poisons nothing).
    scanner._settle_paper_positions(candle_at(signal, 2, **TP_CANDLE))
    assert trade_row(repo, trade.id).outcome == "WIN"


def test_settled_trade_cannot_settle_again_or_duplicate():
    repo = _repo()
    scanner = make_scanner(repo)
    signal = example_signal()
    trade = open_trade(scanner, repo, signal)
    first = candle_at(signal, 2, **TP_CANDLE)
    scanner._settle_paper_positions(first)
    settled = trade_row(repo, trade.id)
    assert settled.outcome == "WIN"

    # Re-processing (even a later SL-touching candle) changes nothing, and a
    # restarted scanner does not even restore the closed trade as open.
    scanner._settle_paper_positions(candle_at(signal, 3, **SL_CANDLE))
    scanner._settle_paper_positions(first)
    again = trade_row(repo, trade.id)
    assert (again.outcome, again.exit_price, again.exit_time_utc) == (
        "WIN", 105.0, first.t_utc)
    assert make_scanner(repo)._paper_positions == []


def test_sell_direction_settlement():
    repo = _repo()
    scanner = make_scanner(repo)
    signal = replace(example_signal(direction="sell"), setup_id="m2-paper-sell")
    trade = open_trade(scanner, repo, signal)
    # Sell: entry 125, sl 141, tp 95. TP candle: low <= 95, high < 141.
    scanner._settle_paper_positions(candle_at(
        signal, 2, open_=110.0, high=115.0, low=94.0, close=96.0))
    settled = trade_row(repo, trade.id)
    assert settled.outcome == "WIN"
    assert settled.exit_price == 95.0
    assert settled.pnl_r == 30 / 16


def test_warm_settles_positions_while_offline():
    repo = _repo()
    settings = _settings()
    scanner1 = make_scanner(repo, settings)
    signal = example_signal()
    trade = open_trade(scanner1, repo, signal)

    restarted = make_scanner(repo, settings)
    assert [t.id for t, _ in restarted._paper_positions] == [trade.id]
    restarted.warm([aligned_candle_at(signal, 4, **TP_CANDLE)])
    assert trade_row(repo, trade.id).outcome == "WIN"


def test_step_settles_and_feeds():
    repo = _repo()
    scanner = make_scanner(repo)
    signal = example_signal()
    trade = open_trade(scanner, repo, signal)
    scanner.step([aligned_candle_at(signal, 2, **TP_CANDLE)])
    assert trade_row(repo, trade.id).outcome == "WIN"


def test_legacy_unsettled_row_is_never_backfilled():
    repo = _repo()
    settings = _settings()
    scanner = make_scanner(repo, settings)
    signal = example_signal()
    trade = open_trade(scanner, repo, signal)
    trade.outcome = ""  # pre-lifecycle row shape
    repo.session.commit()

    restarted = make_scanner(repo, settings)
    assert restarted._paper_positions == []
    restarted.warm([aligned_candle_at(signal, 2, **TP_CANDLE)])
    restarted.step([aligned_candle_at(signal, 3, **TP_CANDLE)])
    assert trade_row(repo, trade.id).outcome == ""  # untouched, not fabricated


def test_task2_normalizer_recognizes_completed_model2_paper():
    repo = _repo()
    scanner = make_scanner(repo)
    signal = example_signal()
    trade = open_trade(scanner, repo, signal)

    before = intel.paper_closed_trades(repo, model="MODEL_2")
    assert before.records == ()
    assert before.reason_counts == {"paper_still_open": 1}

    scanner._settle_paper_positions(candle_at(signal, 2, **TP_CANDLE))

    after = intel.paper_closed_trades(repo, model="MODEL_2")
    assert after.excluded_total == 0
    assert len(after.records) == 1
    record = after.records[0]
    assert record.pnl_r == 30 / 16
    assert record.model == "MODEL_2"
    assert record.environment == "paper"
    assert record.exit_time == trade_row(repo, trade.id).exit_time_utc
