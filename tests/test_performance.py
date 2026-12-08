"""Task 1 (Phase 2): pure metrics core - deterministic synthetic fixtures.

All expectations are hand-computed from the definitions in
:mod:`trading.performance`. No database, MT5 or network is involved.
"""
from datetime import datetime, timedelta

import pytest

from trading.performance import (
    SAMPLE_DEVELOPING,
    SAMPLE_INSUFFICIENT,
    SAMPLE_LIMITED,
    SAMPLE_NO_DATA,
    SAMPLE_STRONGER,
    ClosedTrade,
    classify_sample,
    compute_metrics,
)

BASE = datetime(2026, 1, 5, 9, 0, 0)


def trade(pnl_r, minute=0, **kwargs):
    """A closed trade exiting `minute` minutes after BASE (entry 1m prior)."""
    exit_time = BASE + timedelta(minutes=minute)
    kwargs.setdefault("entry_time", exit_time - timedelta(minutes=1))
    kwargs.setdefault("exit_time", exit_time)
    return ClosedTrade(pnl_r=pnl_r, **kwargs)


def series(pnls):
    """Closed trades with strictly increasing exit times, in the given order."""
    return [trade(p, minute=i + 1) for i, p in enumerate(pnls)]


# --------------------------------------------------------------------------- #
# Core calculations
# --------------------------------------------------------------------------- #

MIXED = [2.0, -1.0, 3.0, -1.0, -1.0, 0.0, 1.5]  # last-but-one is a breakeven


def test_mixed_set_hand_computed():
    m = compute_metrics(series(MIXED))
    assert (m.n_trades, m.wins, m.losses, m.breakevens) == (7, 3, 3, 1)
    assert m.wins + m.losses + m.breakevens == m.n_trades
    assert m.sample_label == SAMPLE_INSUFFICIENT
    assert m.gross_profit_r == 6.5
    assert m.gross_loss_r == -3.0
    assert m.total_r == 3.5
    assert m.win_rate == 0.4286            # 3/7, breakeven in denominator
    assert m.profit_factor == 2.1667       # 6.5 / 3.0
    assert m.expectancy_r == 0.5           # 3.5 / 7
    assert m.avg_win_r == 2.1667           # 6.5 / 3
    assert m.avg_loss_r == -1.0            # -3.0 / 3 (negative by convention)
    assert m.avg_achieved_r == 0.5833      # 3.5 / 6 decisive trades
    assert m.payoff_ratio == 2.1667        # avg win / |avg loss|
    assert [v for _, v in m.equity_curve] == [2.0, 1.0, 4.0, 3.0, 2.0, 2.0, 3.5]
    assert m.max_drawdown_r == 2.0
    assert m.longest_win_streak == 1
    assert m.longest_loss_streak == 2


def test_breakeven_flows():
    # One win + one breakeven: win rate uses all closed trades (1/2);
    # average achieved R uses decisive trades only (1/1).
    m = compute_metrics(series([1.0, 0.0]))
    assert (m.wins, m.losses, m.breakevens) == (1, 0, 1)
    assert m.win_rate == 0.5
    assert m.expectancy_r == 0.5
    assert m.avg_achieved_r == 1.0
    assert m.profit_factor is None         # no losing trades -> undefined
    assert m.payoff_ratio is None
    assert m.avg_loss_r is None


def test_all_wins_zero_gross_loss_profit_factor_is_none():
    m = compute_metrics(series([1.0, 2.0, 1.5]))
    assert m.win_rate == 1.0
    assert m.gross_profit_r == 4.5
    assert m.gross_loss_r == 0.0           # measured zero, not unavailable
    assert m.profit_factor is None         # zero gross losses -> undefined
    assert m.payoff_ratio is None
    assert m.avg_win_r == 1.5
    assert m.avg_loss_r is None
    assert m.total_r == 4.5
    assert m.expectancy_r == 1.5
    assert m.avg_achieved_r == 1.5
    assert m.max_drawdown_r == 0.0
    assert (m.longest_win_streak, m.longest_loss_streak) == (3, 0)


def test_all_losses_profit_factor_is_zero_and_drawdown_from_zero_baseline():
    m = compute_metrics(series([-1.0, -2.0, -1.0]))
    assert m.win_rate == 0.0               # measured zero with trades present
    assert m.gross_profit_r == 0.0
    assert m.profit_factor == 0.0          # 0 profit / 4 loss is defined
    assert m.avg_win_r is None
    assert m.avg_loss_r == -1.3333
    assert m.payoff_ratio is None
    assert m.total_r == -4.0
    assert m.expectancy_r == -1.3333
    # Cumulative -1, -2, -4 from the 0.0 origin peaks at 0 -> drawdown 4.0.
    # (The backtest engine's variant reports 0.0 here; see module docstring.)
    assert m.max_drawdown_r == 4.0
    assert (m.longest_win_streak, m.longest_loss_streak) == (0, 3)


def test_all_breakeven():
    m = compute_metrics(series([0.0, 0.0, 0.0]))
    assert (m.n_trades, m.wins, m.losses, m.breakevens) == (3, 0, 0, 3)
    assert m.win_rate == 0.0
    assert m.total_r == 0.0
    assert m.gross_profit_r == 0.0 and m.gross_loss_r == 0.0
    assert m.profit_factor is None
    assert m.expectancy_r == 0.0
    assert m.avg_achieved_r is None        # no decisive trades
    assert m.avg_win_r is None and m.avg_loss_r is None
    assert m.max_drawdown_r == 0.0
    assert (m.longest_win_streak, m.longest_loss_streak) == (0, 0)
    assert [v for _, v in m.equity_curve] == [0.0, 0.0, 0.0]


def test_empty_is_all_unavailable_not_zero():
    m = compute_metrics([])
    assert m.n_trades == 0
    assert m.sample_label == SAMPLE_NO_DATA
    for field in ("win_rate", "gross_profit_r", "gross_loss_r", "total_r",
                  "profit_factor", "expectancy_r", "avg_win_r", "avg_loss_r",
                  "avg_achieved_r", "payoff_ratio", "max_drawdown_r"):
        assert getattr(m, field) is None, field
    assert (m.wins, m.losses, m.breakevens) == (0, 0, 0)
    assert (m.longest_win_streak, m.longest_loss_streak) == (0, 0)
    assert m.equity_curve == ()


def test_single_trades():
    win = compute_metrics(series([2.5]))
    assert win.win_rate == 1.0 and win.total_r == 2.5
    assert win.profit_factor is None and win.max_drawdown_r == 0.0
    loss = compute_metrics(series([-1.0]))
    assert loss.win_rate == 0.0 and loss.avg_loss_r == -1.0
    assert loss.profit_factor == 0.0 and loss.max_drawdown_r == 1.0


# --------------------------------------------------------------------------- #
# Drawdown, streaks, ordering
# --------------------------------------------------------------------------- #

def test_drawdown_peak_to_trough_with_recovery():
    # cum: 5, 2, -1, 9, 5 -> worst peak-to-trough is 5 -> -1 = 6.0
    m = compute_metrics(series([5.0, -3.0, -3.0, 10.0, -4.0]))
    assert [v for _, v in m.equity_curve] == [5.0, 2.0, -1.0, 9.0, 5.0]
    assert m.max_drawdown_r == 6.0


def test_drawdown_monotonic_up_is_zero():
    assert compute_metrics(series([1.0, 1.0, 1.0])).max_drawdown_r == 0.0


def test_streaks_and_breakeven_reset():
    m = compute_metrics(series([1.0, 1.0, 0.0, 1.0, -1.0, -1.0, 0.0, -1.0]))
    assert m.longest_win_streak == 2
    assert m.longest_loss_streak == 2


def test_input_order_does_not_change_result():
    forward = series(MIXED)
    assert compute_metrics(forward) == compute_metrics(list(reversed(forward)))


def test_same_timestamp_tiebreak_is_by_pnl_then_stable():
    a = trade(1.0, minute=5)
    b = trade(-1.0, minute=5)  # identical entry/exit times
    m1 = compute_metrics([a, b])
    m2 = compute_metrics([b, a])
    assert m1 == m2
    # pnl_r asc tiebreak: the loss realizes first on the curve.
    assert [v for _, v in m1.equity_curve] == [-1.0, 0.0]
    assert m1.max_drawdown_r == 1.0


def test_curve_timestamps_prefer_exit_then_entry_then_none():
    bare = ClosedTrade(pnl_r=1.0)
    entry_only = ClosedTrade(pnl_r=1.0, entry_time=BASE)
    both = ClosedTrade(pnl_r=1.0, entry_time=BASE, exit_time=BASE + timedelta(hours=2))
    m = compute_metrics([both, entry_only, bare])
    times = [t for t, _ in m.equity_curve]
    assert times[0] is None
    assert times[1] == BASE
    assert times[2] == BASE + timedelta(hours=2)


def test_attribution_fields_do_not_affect_metrics():
    plain = series([1.0, -1.0])
    tagged = [trade(1.0, minute=1, asset="XAUUSD", session_key="ny_am", direction="buy"),
              trade(-1.0, minute=2, asset="EURUSD", session_key="london_open",
                    direction="sell")]
    assert compute_metrics(plain) == compute_metrics(tagged)


def test_accepts_any_iterable_and_int_pnl():
    m = compute_metrics(iter(series([2, -1])))
    assert m.total_r == 1.0
    assert isinstance(ClosedTrade(pnl_r=-1).pnl_r, float)


def test_reported_floats_are_rounded():
    m = compute_metrics(series([0.1, 0.1, 0.1]))
    assert m.total_r == 0.3  # not 0.30000000000000004


# --------------------------------------------------------------------------- #
# Sample classification
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("n,label", [
    (0, SAMPLE_NO_DATA),
    (1, SAMPLE_INSUFFICIENT),
    (9, SAMPLE_INSUFFICIENT),
    (10, SAMPLE_LIMITED),
    (29, SAMPLE_LIMITED),
    (30, SAMPLE_DEVELOPING),
    (49, SAMPLE_DEVELOPING),
    (50, SAMPLE_STRONGER),
    (101, SAMPLE_STRONGER),
])
def test_classify_sample_thresholds(n, label):
    assert classify_sample(n) == label


def test_compute_metrics_exposes_label_and_count_together():
    m = compute_metrics(series([1.0] * 10))
    assert m.n_trades == 10
    assert m.sample_label == SAMPLE_LIMITED


def test_classify_sample_rejects_bad_counts():
    for bad in (-1, 1.5, True, "10", None):
        with pytest.raises(ValueError):
            classify_sample(bad)


# --------------------------------------------------------------------------- #
# Malformed input fails loudly (Task 2 normalizer must pre-filter)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"),
                                 float("-inf"), "1.0", True])
def test_malformed_pnl_r_rejected(bad):
    with pytest.raises(ValueError):
        ClosedTrade(pnl_r=bad)


def test_non_record_input_rejected():
    with pytest.raises(ValueError):
        compute_metrics(["not-a-trade"])
