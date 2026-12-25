"""Phase 4 Task 7 — Evidence-Based Recommendations (read-only, deterministic).

The recommendations package converts the evidence produced by Phase 4
Tasks 1-6 into explainable, prioritised recommendations for human
investigation. It reuses the Task 6 Strategy Evaluation Lab report and the
Task 5 AI Research Agent report (which themselves reuse Tasks 1-4) and never
re-derives a metric, writes to the database, touches MT5, calls the network,
runs a backtest or changes any strategy, risk, execution or settings.
"""
from __future__ import annotations

__all__ = ["contracts", "engine"]
