"""Phase 4 Task 6 — read-only Strategy Evaluation Lab.

A controlled, evidence-based evaluation layer for Models 1, 2 and 3. It
evaluates each model independently across instruments, sessions, direction,
market regime, execution quality and historical periods, reusing the Phase 4
Task 1–5 evidence and metric definitions (Task 1 outcomes through the Task 2
normalizers and monitor, Task 3 regime history through Task 5's causal
matcher, Task 4 broker execution diagnostics, and the Task 5 finding
classification vocabulary).

It is strictly read-only, deterministic and offline:

* no database writes, no MT5, no network, no AI provider, no new dependency;
* no strategy, risk, lot, session, asset or execution setting is changed;
* no synthetic trades are generated and no new backtest is run;
* findings are classified (``VERIFIED_OBSERVATION``,
  ``STATISTICAL_OBSERVATION``, ``HYPOTHESIS``, ``INSUFFICIENT_EVIDENCE`` or
  ``DATA_QUALITY_WARNING``) and traceable to the report's own sections.

The engine lives in :mod:`market_intelligence.evaluation.engine`; the
admin-only read-only endpoint lives in ``app.strategy_evaluation_api``. See
``docs/PHASE_4_TASK_6_STRATEGY_EVALUATION_LAB.md``.
"""
__all__ = ["contracts", "engine", "stats"]
