"""Phase 4 Task 3 — deterministic market-intelligence & regime analysis.

Read-only and descriptive only: identifies observable market conditions
(trending, ranging, high/low volatility, volatility expansion/contraction,
unclear) independently per instrument and timeframe from the local hash-pinned
market-data exports, with explicit data-quality statuses and a no-lookahead
historical view. It is not a signal, filter, or profitability claim, and it is
never read by Models 1-3, risk, the scanner or the executor. See
``docs/PHASE_4_TASK_3_MARKET_INTELLIGENCE.md``.
"""
__all__ = ["analysis", "contracts", "data", "history", "service"]
