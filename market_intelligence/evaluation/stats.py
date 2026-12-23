"""Pure statistical helpers for the Phase 4 Task 6 Strategy Evaluation Lab.

Every method is deterministic given a seed and documents its assumptions.
NumPy is already a project requirement (``requirements.txt``); no new
dependency is introduced and no SciPy is used.

* **Bootstrap percentile confidence interval for a mean.** Resamples the
  closed trades of one slice with replacement (seeded) and takes the
  percentile interval of the resampled means. Assumes the trades are an
  exchangeable (roughly i.i.d.) sample from one distribution. It is a
  descriptive interval and is not adjusted for multiple comparisons.
* **Two-sided permutation test for a difference in means.** The null
  hypothesis is that the two groups' labels are exchangeable (the two
  samples come from the same distribution). Exact enumeration is used when
  the number of assignments is small (``<= PERMUTATION_EXACT_MAX``);
  otherwise a seeded Monte Carlo sample is used with the
  ``(extreme + 1) / (iterations + 1)`` correction. No normality assumption.
* **Fisher's exact test (two-sided) for a difference in win proportions.**
  Exact hypergeometric calculation over the 2x2 table (wins / non-wins);
  valid for small counts and makes no asymptotic assumption.
* **Holm-Bonferroni step-down adjustment** of a family of p-values, so a
  dimension that tests several slices does not inflate its false-positive
  rate.

These helpers are called only when the evaluation's documented evidence
gates are met; otherwise the lab reports insufficient evidence instead.
"""
from __future__ import annotations

import itertools
import math
import zlib

import numpy as np

ALPHA = 0.05
BOOTSTRAP_ITERATIONS = 1000
PERMUTATION_ITERATIONS = 2000
PERMUTATION_EXACT_MAX = 5000
_CHUNK = 250


def seed_for(*parts) -> int:
    """Deterministic 32-bit seed derived from the test's identity."""
    text = "|".join(str(part) for part in parts)
    return int(zlib.crc32(text.encode("utf-8")) & 0xFFFFFFFF)


def bootstrap_mean_ci(values, *, confidence: float = 0.95,
                      iterations: int = BOOTSTRAP_ITERATIONS,
                      seed: int = 0) -> dict | None:
    """Seeded bootstrap percentile CI for the mean (``None`` if empty)."""
    data = [float(v) for v in values]
    n = len(data)
    if n == 0:
        return None
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be between 0 and 1")
    if iterations < 1:
        raise ValueError("iterations must be >= 1")
    arr = np.asarray(data, dtype=float)
    rng = np.random.Generator(np.random.PCG64(int(seed)))
    means = np.empty(iterations, dtype=float)
    done = 0
    while done < iterations:
        chunk = min(_CHUNK, iterations - done)
        index = rng.integers(0, n, size=(chunk, n))
        means[done:done + chunk] = arr[index].mean(axis=1)
        done += chunk
    low_pct = (1.0 - confidence) / 2.0 * 100.0
    high_pct = (1.0 + confidence) / 2.0 * 100.0
    low, high = np.percentile(means, [low_pct, high_pct])
    return {
        "low": round(float(low), 4),
        "high": round(float(high), 4),
        "method": "bootstrap_percentile",
        "confidence": confidence,
        "iterations": iterations,
        "samples": n,
        "seed": int(seed),
    }


def permutation_test_mean_diff(a, b, *, iterations: int = PERMUTATION_ITERATIONS,
                               seed: int = 0) -> dict | None:
    """Two-sided permutation test for ``mean(a) - mean(b) == 0``."""
    xs = [float(v) for v in a]
    ys = [float(v) for v in b]
    n1, n2 = len(xs), len(ys)
    if n1 == 0 or n2 == 0:
        return None
    if iterations < 1:
        raise ValueError("iterations must be >= 1")
    n = n1 + n2
    pooled = xs + ys
    observed = (sum(xs) / n1) - (sum(ys) / n2)
    threshold = abs(observed) - 1e-12
    total = math.comb(n, n1)
    if total <= PERMUTATION_EXACT_MAX:
        extreme = 0
        for combo in itertools.combinations(range(n), n1):
            s1 = sum(pooled[i] for i in combo)
            s2 = sum(pooled) - s1
            if abs(s1 / n1 - s2 / n2) >= threshold:
                extreme += 1
        return {
            "p_value": round(extreme / total, 6),
            "method": "exact_permutation",
            "assignments": total,
            "iterations": total,
            "observed_diff": round(observed, 4),
            "n_a": n1,
            "n_b": n2,
            "seed": int(seed),
        }
    arr = np.asarray(pooled, dtype=float)
    rng = np.random.Generator(np.random.PCG64(int(seed)))
    extreme = 0
    done = 0
    while done < iterations:
        chunk = min(_CHUNK, iterations - done)
        tiled = np.tile(arr, (chunk, 1))
        permuted = rng.permuted(tiled, axis=1)
        diffs = (permuted[:, :n1].mean(axis=1)
                 - permuted[:, n1:].mean(axis=1))
        extreme += int(np.sum(np.abs(diffs) >= threshold))
        done += chunk
    p_value = (extreme + 1) / (iterations + 1)
    return {
        "p_value": round(p_value, 6),
        "method": "monte_carlo_permutation",
        "assignments": iterations,
        "iterations": iterations,
        "observed_diff": round(observed, 4),
        "n_a": n1,
        "n_b": n2,
        "seed": int(seed),
    }


def fisher_exact_two_sided(wins_a: int, n_a: int, wins_b: int, n_b: int) -> float | None:
    """Two-sided Fisher exact p-value for a difference in win proportions."""
    if n_a <= 0 or n_b <= 0:
        return None
    a = int(wins_a)
    c = int(wins_b)
    b = int(n_a) - a
    d = int(n_b) - c
    if min(a, b, c, d) < 0:
        raise ValueError("win counts must be within 0..n")
    row1 = a + b
    row2 = c + d
    col1 = a + c
    n = row1 + row2
    denominator = math.comb(n, col1)
    if denominator == 0:
        return None
    low = max(0, col1 - row2)
    high = min(row1, col1)

    def weight(x: int) -> int:
        return math.comb(row1, x) * math.comb(row2, col1 - x)

    observed = weight(a)
    extreme = sum(weight(x) for x in range(low, high + 1)
                  if weight(x) <= observed)
    return round(min(1.0, extreme / denominator), 6)


def holm_bonferroni(p_values) -> list[float]:
    """Holm-Bonferroni step-down adjusted p-values (same order as input)."""
    values = [float(p) for p in p_values]
    m = len(values)
    adjusted: list[float] = [0.0] * m
    order = sorted(range(m), key=lambda i: values[i])
    running = 0.0
    for rank, index in enumerate(order):
        candidate = values[index] * (m - rank)
        running = max(running, candidate)
        adjusted[index] = min(1.0, running)
    return [round(value, 6) for value in adjusted]
