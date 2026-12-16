"""Model attribution rules for stored backtest runs (Phase 4 A1).

One place decides what a backtest run may claim about the model that produced
it. Two properties matter:

* **A stored tag is validated.** Saving a run that declares a tag this project
  does not know (a typo, a removed model) would silently create a new bucket in
  every attribution rollup. That is refused at write time instead.
* **Attribution is never inferred.** A run that declares no model is stored as
  NULL/empty and reads back unattributed. The repository does not fall back to
  ``MODEL_1`` because "probably Model 1" is a guess about history.

Nothing here executes strategy code, and nothing here writes to a database.
"""
from __future__ import annotations

__all__ = [
    "BACKTEST_MODELS", "LIVE_MODELS", "AttributionError",
    "ATTRIBUTED_FROM_COLUMN", "ATTRIBUTED_FROM_PARAMS",
    "ATTRIBUTION_MISSING", "ATTRIBUTION_INVALID",
    "is_known_backtest_model", "attribution_to_store", "resolve_backtest_model",
]

#: The live strategy models, mirrored from ``trading.intelligence.KNOWN_MODELS``
#: rather than imported: the repository imports this module, and the database
#: layer must not pull in the intelligence read stack to load. A test asserts
#: the mirror stays exact (the same pattern as ``PAPER_REASONS``).
LIVE_MODELS: tuple[str, ...] = ("MODEL_1", "MODEL_2", "MODEL_3")

#: Every tag a backtest run may declare. The first three are the live strategy
#: models (the Phase 2 read layer's ``KNOWN_MODELS``); ``MODEL_2_SIMPLE`` is the
#: bar-only research harness in :mod:`backtesting.model2_simple`, which persists
#: its own tag and version into ``params_json``. The Phase 2 filter still treats
#: the simple harness as outside its three-model vocabulary — that is a read
#: decision, not a statement that the stored tag is unknown.
BACKTEST_MODELS: tuple[str, ...] = LIVE_MODELS + ("MODEL_2_SIMPLE",)

#: Where a resolved tag came from.
ATTRIBUTED_FROM_COLUMN = "column"     # backtests.model (the explicit statement)
ATTRIBUTED_FROM_PARAMS = "params"     # legacy fallback: params_json["model"]
ATTRIBUTION_MISSING = "unattributed"  # neither recorded anything
ATTRIBUTION_INVALID = "invalid"       # something is recorded but is not a tag


class AttributionError(ValueError):
    """A run declared a model tag this project does not recognise."""


def is_known_backtest_model(value) -> bool:
    """True when ``value`` is one of :data:`BACKTEST_MODELS`."""
    return isinstance(value, str) and value.strip() in BACKTEST_MODELS


def _tag(value, *, where: str) -> str:
    """Stripped tag from ``value``; raises for a non-string declaration."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise AttributionError(
            f"{where} must be a string model tag, got {type(value).__name__}")
    return value.strip()


def attribution_to_store(model: str | None = None, params: dict | None = None
                         ) -> str | None:
    """The model tag to persist for a run, or ``None`` when it declared none.

    ``model`` is the explicit declaration; ``params["model"]`` is the tag the
    backtest engine already records. Either alone is enough; when both are
    given they must agree, because storing one while the other says something
    different would leave two contradictory attributions in the same row.

    Raises :class:`AttributionError` for an unknown tag rather than storing it.
    Never returns a default: no declaration means NULL.
    """
    explicit = _tag(model, where="model")
    declared = ""
    if params is not None:
        if not isinstance(params, dict):
            raise AttributionError(
                f"params must be a dict, got {type(params).__name__}")
        declared = _tag(params.get("model"), where="params['model']")

    for tag, where in ((explicit, "model"), (declared, "params['model']")):
        if tag and tag not in BACKTEST_MODELS:
            raise AttributionError(
                f"{where}: unknown model tag {tag!r}; expected one of "
                f"{BACKTEST_MODELS}")

    if explicit and declared and explicit != declared:
        raise AttributionError(
            f"model {explicit!r} contradicts params['model'] {declared!r} for "
            "the same run")

    return explicit or declared or None


def resolve_backtest_model(backtest) -> tuple[str, str]:
    """``(tag, source)`` for a stored run; never guesses and never repairs.

    The explicit ``backtests.model`` column wins. A legacy row — NULL column —
    falls back to the tag its ``params_json`` recorded, which is the value the
    Phase 2 read layer uses today; the column is *not* written back. A value
    that is recorded but unrecognised is reported as
    :data:`ATTRIBUTION_INVALID` with an empty tag, so a reader can count it
    instead of silently absorbing it into a real model's bucket.
    """
    column = getattr(backtest, "model", None)
    if column is not None and not (isinstance(column, str) and not column.strip()):
        return ((column.strip(), ATTRIBUTED_FROM_COLUMN)
                if is_known_backtest_model(column)
                else ("", ATTRIBUTION_INVALID))

    params = getattr(backtest, "params_json", None)
    declared = params.get("model") if isinstance(params, dict) else None
    if declared is not None and not (isinstance(declared, str) and not declared.strip()):
        return ((declared.strip(), ATTRIBUTED_FROM_PARAMS)
                if is_known_backtest_model(declared)
                else ("", ATTRIBUTION_INVALID))

    return "", ATTRIBUTION_MISSING
