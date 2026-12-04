"""Small stdlib-only statistics helpers shared by the accounting and evaluation modules.

Everything here is deterministic for a given seed. Missing values (``None``) are never
coerced to zero: callers get an explicit count of what was dropped.
"""
from __future__ import annotations

import math
import random
from typing import Any, Callable, Iterable, Sequence

Z95 = 1.959963984540054


def finite(value: Any) -> float | None:
    """Return ``value`` as a float when it is a real, finite, non-negative-or-negative number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def percentile(values: Sequence[float], p: float) -> float | None:
    """Nearest-rank percentile: never invents a value between observed samples."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, math.ceil(p * len(ordered)) - 1))]


def bootstrap_ci(
    values: Iterable[Any],
    *,
    stat: Callable[[Sequence[float]], float | None] = mean,
    resamples: int = 5000,
    seed: int = 0,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Percentile bootstrap CI of ``stat`` over the finite values; ``None`` entries are counted, not zeroed."""
    raw = list(values)
    vals = [v for v in (finite(x) for x in raw) if v is not None]
    out: dict[str, Any] = {"n": len(vals), "n_missing": len(raw) - len(vals), "estimate": None,
                           "ci_low": None, "ci_high": None, "confidence": 1 - alpha,
                           "method": "percentile bootstrap", "resamples": resamples, "seed": seed}
    if not vals:
        return out
    out["estimate"] = stat(vals)
    if len(vals) < 2:
        out["note"] = "n<2: no interval"
        return out
    rng = random.Random(seed)
    n = len(vals)
    draws: list[float] = []
    for _ in range(max(100, resamples)):
        s = stat([vals[rng.randrange(n)] for _ in range(n)])
        if s is not None and math.isfinite(s):
            draws.append(s)
    draws.sort()
    if draws:
        out["ci_low"] = draws[int((alpha / 2) * (len(draws) - 1))]
        out["ci_high"] = draws[int((1 - alpha / 2) * (len(draws) - 1))]
    return out


def paired_differences(pairs: Iterable[tuple[Any, Any]]) -> tuple[list[float], int]:
    """``b - a`` for pairs where both sides are present; returns (diffs, number of pairs dropped)."""
    diffs: list[float] = []
    dropped = 0
    for a, b in pairs:
        fa, fb = finite(a), finite(b)
        if fa is None or fb is None:
            dropped += 1
        else:
            diffs.append(fb - fa)
    return diffs, dropped


def paired_bootstrap(pairs: Iterable[tuple[Any, Any]], **kw: Any) -> dict[str, Any]:
    """Bootstrap CI of the mean paired difference (second minus first)."""
    diffs, dropped = paired_differences(pairs)
    res = bootstrap_ci(diffs, **kw)
    res["pairs_dropped_missing"] = dropped
    res["statistic"] = "mean(second - first) over complete pairs"
    return res


def wilson_interval(successes: int, count: int) -> list[float] | None:
    """95% Wilson interval for an observed proportion (descriptive, not causal)."""
    if count <= 0:
        return None
    p = successes / count
    den = 1 + Z95 * Z95 / count
    centre = (p + Z95 * Z95 / (2 * count)) / den
    margin = Z95 * math.sqrt(p * (1 - p) / count + Z95 * Z95 / (4 * count * count)) / den
    return [max(0.0, centre - margin), min(1.0, centre + margin)]


def mcnemar_exact(only_first: int, only_second: int) -> dict[str, Any]:
    """Exact two-sided McNemar test on discordant pairs (paired success regression)."""
    n = only_first + only_second
    if n == 0:
        return {"discordant": 0, "p_value": 1.0, "only_first": 0, "only_second": 0}
    k = min(only_first, only_second)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return {"discordant": n, "p_value": min(1.0, 2 * tail), "only_first": only_first, "only_second": only_second}
