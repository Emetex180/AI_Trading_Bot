"""Synthetic timestamp experiment controls; no historical mapping or acquisition."""
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
import random

import pytest

from backtesting.model2_stage4.timestamp_validation import (
    RawPricePoint, TimestampExperimentPlan, UTCReferencePoint, ValidationWindow,
    load_raw_price_csv, load_utc_reference_csv, run_timestamp_validation,
)

BASE = 60 * 28_000_000


def plan(**changes):
    values = dict(
        experiment_id="synthetic-only", preregistered_at_utc=datetime(2026, 11, 19),
        raw_source_id="synthetic-raw", reference_source_id="synthetic-reference",
        reference_timestamp_authority="synthetic fixture, not feed authority",
        sampling_seconds=60, lag_min_seconds=-120, lag_max_seconds=120,
        lag_step_seconds=60, minimum_overlap_returns=20,
        minimum_correlation="0.9", minimum_winner_margin="0.2",
        windows=(ValidationWindow("first", BASE, BASE + 30 * 60, "DISCOVERY"),
                 ValidationWindow("second", BASE + 45 * 60, BASE + 75 * 60, "CONFIRMATION")),
    )
    values.update(changes)
    return TimestampExperimentPlan(**values)


def points(lag=-120):
    rng = random.Random(42)
    prices = [Decimal("100")]
    for _ in range(130):
        prices.append(prices[-1] * (1 + Decimal(rng.randint(-40, 40)) / 10000))
    reference = tuple(UTCReferencePoint(BASE - 600 + i * 60, price, i + 2)
                      for i, price in enumerate(prices))
    lookup = {item.utc_epoch: item.price for item in reference}
    raw = tuple(RawPricePoint(BASE + i * 60, lookup[BASE + i * 60 + lag], i + 2)
                for i in range(100))
    return raw, reference


def run(experiment=None, raw=None, reference=None):
    default_raw, default_reference = points()
    return run_timestamp_validation(
        experiment or plan(), default_raw if raw is None else raw,
        default_reference if reference is None else reference,
        raw_sha256="a" * 64, reference_sha256="b" * 64)


def test_positive_control_retains_full_search_and_only_window_support():
    result = run()
    assert result.status == "EMPIRICAL_MAPPING_CANDIDATE_NOT_ADMITTED"
    assert all(item.accepted and item.winning_lag_seconds == -120 for item in result.windows)
    assert all(tuple(score.lag_seconds for score in item.scores) == plan().candidate_lags
               for item in result.windows)
    assert len(result.candidate_mapping_eras) == 2
    first, second = result.candidate_mapping_eras
    assert first["raw_to_epoch_exclusive"] == BASE + 30 * 60
    assert second["raw_from_epoch"] == BASE + 45 * 60
    assert first["supporting_window_ids"] == ["first"]
    assert second["supporting_window_ids"] == ["second"]
    assert result.admitted_utc is False
    assert json.loads(result.to_json())["admitted_utc"] is False
    assert run() == result


def test_windows_are_canonical_and_never_bridge_unobserved_intervals():
    original = plan()
    reordered = replace(original, windows=tuple(reversed(original.windows)))
    assert reordered.fingerprint == original.fingerprint
    assert run(reordered) == run(original)


def test_incomplete_search_cannot_claim_margin_against_missing_competitors():
    raw, reference = points()
    # Exactly enough evidence at the true lag, less at a competing boundary lag.
    reference = tuple(item for item in reference if BASE - 120 <= item.utc_epoch < BASE + 28 * 60)
    result = run(plan(minimum_overlap_returns=29), raw, reference)
    assert result.status == "INSUFFICIENT_OR_CONFLICTING_EVIDENCE"
    assert len(result.windows[0].scores) == 5
    assert "preregistered_lag_search_incomplete" in result.windows[0].blockers
    assert any(score.blockers for score in result.windows[0].scores)
    assert not result.windows[0].accepted
    assert result.admitted_utc is False


def test_single_lag_never_has_an_invented_runner_up_margin():
    result = run(plan(lag_min_seconds=-120, lag_max_seconds=-120))
    assert all(item.winner_margin is None and not item.accepted for item in result.windows)
    assert all("no_comparable_runner_up" in item.blockers for item in result.windows)


def test_failed_discovery_not_hidden_by_successful_confirmation():
    raw, reference = points()
    raw = tuple(replace(item, price=Decimal("100")) if item.raw_epoch < BASE + 30 * 60
                else item for item in raw)
    result = run(raw=raw, reference=reference)
    assert not result.windows[0].accepted
    assert result.windows[1].accepted
    assert result.status == "INSUFFICIENT_OR_CONFLICTING_EVIDENCE"
    assert len(result.candidate_mapping_eras) == 1


def test_constant_prices_and_tied_periodic_prices_are_not_clock_proof():
    raw, reference = points()
    constant = run(raw=tuple(replace(item, price=Decimal("100")) for item in raw),
                   reference=tuple(replace(item, price=Decimal("100")) for item in reference))
    assert not any(item.accepted for item in constant.windows)
    assert all(score.correlation is None for item in constant.windows for score in item.scores)
    periodic_raw = tuple(replace(item, price=Decimal(100 + i % 2)) for i, item in enumerate(raw))
    periodic_ref = tuple(replace(item, price=Decimal(100 + i % 2)) for i, item in enumerate(reference))
    tied = run(plan(minimum_winner_margin="0"), periodic_raw, periodic_ref)
    assert all("winning_lag_tied" in item.blockers and not item.accepted for item in tied.windows)


def test_missing_return_is_not_filled_or_interpolated():
    raw, reference = points()
    complete = run(raw=raw, reference=reference)
    raw = tuple(item for item in raw if item.raw_epoch != BASE + 10 * 60)
    result = run(raw=raw, reference=reference)
    correct_lag = next(score for score in result.windows[0].scores if score.lag_seconds == -120)
    original = next(score for score in complete.windows[0].scores if score.lag_seconds == -120)
    assert correct_lag.overlap_returns == original.overlap_returns - 2


@pytest.mark.parametrize("side", ["raw", "reference"])
@pytest.mark.parametrize("failure", ["empty", "duplicate", "reverse", "off_grid"])
def test_programmatic_input_rejects_order_and_grid_failures(side, failure):
    raw, reference = points()
    values = raw if side == "raw" else reference
    if failure == "empty":
        values = ()
    elif failure == "duplicate":
        values = (values[0], *values)
    elif failure == "reverse":
        values = tuple(reversed(values))
    else:
        field = "raw_epoch" if side == "raw" else "utc_epoch"
        values = (replace(values[0], **{field: getattr(values[0], field) + 1}), *values[1:])
    with pytest.raises(ValueError):
        run(raw=values if side == "raw" else raw,
            reference=values if side == "reference" else reference)


@pytest.mark.parametrize("changes", [
    {"minimum_overlap_returns": 1}, {"sampling_seconds": True},
    {"lag_step_seconds": 0}, {"lag_max_seconds": -180},
    {"minimum_correlation": "NaN"}, {"minimum_correlation": "1.1"},
    {"minimum_winner_margin": "-1"}, {"version": "unsupported"},
    {"scoring_method": "select_price_spike"}, {"lag_min_seconds": -121},
    {"windows": ()},
    {"windows": (ValidationWindow("only", BASE, BASE + 1800, "DISCOVERY"),)},
])
def test_invalid_or_relabeled_plan_refused(changes):
    with pytest.raises(ValueError):
        plan(**changes)


def test_overlap_and_duplicate_windows_refused():
    with pytest.raises(ValueError, match="overlap"):
        plan(windows=(ValidationWindow("a", BASE, BASE + 1800, "DISCOVERY"),
                      ValidationWindow("b", BASE + 60, BASE + 3600, "CONFIRMATION")))
    with pytest.raises(ValueError, match="Duplicate"):
        plan(windows=(ValidationWindow("a", BASE, BASE + 1800, "DISCOVERY"),
                      ValidationWindow("a", BASE + 3600, BASE + 5400, "CONFIRMATION")))


def test_plan_fingerprint_tracks_thresholds_without_admitting_utc():
    assert plan().fingerprint != plan(minimum_winner_margin="0.3").fingerprint
    with pytest.raises(ValueError, match="cannot admit"):
        replace(run(), admitted_utc=True)


def test_csv_loaders_pin_exact_bytes_without_assigning_raw_utc(tmp_path):
    raw_path = tmp_path / "raw.csv"
    raw_path.write_bytes(b"raw_epoch,close\n1680000000,100\n1680000060,101\n")
    ref_path = tmp_path / "reference.csv"
    ref_path.write_bytes(b"time_utc,close\n2024-01-01T00:00:00Z,100\n2024-01-01T00:01:00+00:00,101\n")
    raw, digest = load_raw_price_csv(raw_path)
    reference, ref_digest = load_utc_reference_csv(ref_path)
    assert raw[0].raw_epoch == 1680000000 and raw[0].source_row == 2
    assert reference[0].utc_epoch == 1704067200
    assert len(digest) == len(ref_digest) == 64
    assert raw_path.read_bytes().startswith(b"raw_epoch")


@pytest.mark.parametrize("value", [
    "2024-01-01T00:00:00", "2024-01-01T03:00:00+03:00",
    "2024-01-01T00:00:00.001Z", "not-a-time",
])
def test_reference_clock_is_explicit_and_never_truncated(tmp_path, value):
    path = tmp_path / "reference.csv"
    path.write_text(f"time_utc,close\n{value},100\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_utc_reference_csv(path)


@pytest.mark.parametrize("raw", [
    "raw_epoch,close\n1,NaN\n", "raw_epoch,close\n1,0\n",
    "raw_epoch,close\n1,100\n1,101\n", "raw_epoch,close\n2,100\n1,101\n",
    "raw_epoch,close\n1,100,extra\n", "raw_epoch,close\n1\n",
    "raw_epoch,close,close\n1,100,100\n", "raw_epoch,close\n",
])
def test_raw_csv_malformed_or_invalid_data_never_repaired(tmp_path, raw):
    path = tmp_path / "raw.csv"
    path.write_text(raw, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ValueError):
        load_raw_price_csv(path)
    assert path.read_bytes() == before


def test_unrepresentable_numeric_return_is_refused_not_silently_scored():
    raw, reference = points()
    raw = (replace(raw[0], price=Decimal("1e-400")),
           replace(raw[1], price=Decimal("1e400")), *raw[2:])
    with pytest.raises(ValueError, match="numerically representable"):
        run(raw=raw, reference=reference)
