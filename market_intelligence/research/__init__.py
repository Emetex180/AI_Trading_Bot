"""Phase 4 Task 5 — read-only AI research agent (deterministic engine).

This package turns the evidence produced by Phase 4 Tasks 1-4 into structured,
explainable research findings about Models 1, 2 and 3. It is strictly
read-only, offline and deterministic:

* it never writes to the database, never touches MT5, never calls the network
  and never requires an API key or a paid AI provider;
* it never changes a model, a signal, risk, execution, sessions or assets;
* every finding is classified (``VERIFIED_OBSERVATION``,
  ``STATISTICAL_OBSERVATION``, ``HYPOTHESIS``, ``INSUFFICIENT_EVIDENCE`` or
  ``DATA_QUALITY_WARNING``) and traceable to the report's own evidence
  sections.

The deterministic engine lives in :mod:`market_intelligence.research.engine`;
the admin-only read-only endpoint lives in ``app.research_api``. See
``docs/PHASE_4_TASK_5_AI_RESEARCH_AGENT.md`` for the architecture, thresholds
and limitations.
"""
__all__ = ["contracts", "engine"]
