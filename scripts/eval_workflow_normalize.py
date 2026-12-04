#!/usr/bin/env python3
"""Normalize workflow comparisons by logical work (offline; complements benchmark_workflow.py).

Input: ``{"runs": [...]}``, each run::

    {"arm", "cohort": {"workload": str, "context_bucket": str}, "logical_tasks": int,
     "batching": "none"|"explicit"|..., "main": {tokens...}, "subagents": {tokens...} | null,
     "latency_s": [..] | null, "usage": {"fresh_input","cache_read","cache_write","output"} | null}

Reports per-arm denominators (per logical task; main and subagent kept separate, subagent ``None`` stays
unknown rather than 0), compares only cohorts present in BOTH arms (others are listed as dropped), latency
distributions (nearest-rank), and cache-price sensitivity. Everything is observational unless the input
declares ``"randomized": true``; observational output is labelled noncausal.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runtime.accounting_evidence import cost_sensitivity
from runtime.accounting_stats import finite, percentile


def _tok(d: Any) -> float | None:
    if not isinstance(d, dict):
        return None
    vals = [finite(v) for v in d.values()]
    return None if not vals or any(v is None or v < 0 for v in vals) else sum(vals)


def normalize(data: dict[str, Any], *, price: dict[str, float] | None = None) -> dict[str, Any]:
    runs = data.get("runs")
    if not isinstance(runs, list):
        raise ValueError("'runs' list required")
    for run in runs:
        if not isinstance(run, dict) or not isinstance(run.get("arm"), str) or not run["arm"].strip():
            raise ValueError("each run needs a nonempty arm")
        cohort = run.get("cohort")
        if not isinstance(cohort, dict) or not all(isinstance(cohort.get(k), str) and cohort[k].strip()
                                                  for k in ("workload", "context_bucket")):
            raise ValueError("each run needs workload and context_bucket cohort labels")
        tasks = run.get("logical_tasks")
        if isinstance(tasks, bool) or not isinstance(tasks, int) or tasks <= 0:
            raise ValueError("logical_tasks must be a positive integer")
        if run.get("latency_s") is not None and not isinstance(run["latency_s"], list):
            raise ValueError("latency_s must be a list or null")
    arms = sorted({r["arm"] for r in runs})
    cohorts: dict[str, set[str]] = defaultdict(set)
    key = lambda r: json.dumps(r.get("cohort") or {}, sort_keys=True)  # noqa: E731
    for r in runs:
        cohorts[r["arm"]].add(key(r))
    shared = set.intersection(*cohorts.values()) if len(cohorts) >= 2 else set()
    dropped = {a: sorted(c - shared) for a, c in cohorts.items() if c - shared}
    per_arm: dict[str, Any] = {}
    for arm in arms:
        rs = [r for r in runs if r["arm"] == arm and key(r) in shared]
        tasks = sum(int(r.get("logical_tasks") or 0) for r in rs)
        main = [_tok(r.get("main")) for r in rs]
        sub = [_tok(r.get("subagents")) for r in rs]
        lat = [v for r in rs for v in (r.get("latency_s") or []) if finite(v) is not None and v >= 0]
        usage = [r.get("usage") for r in rs]
        mix = None
        if usage and all(isinstance(u, dict) for u in usage):
            mix = {k: (sum(u[k] for u in usage) if all(finite(u.get(k)) is not None and u[k] >= 0 for u in usage) else None)
                   for k in ("fresh_input", "cache_read", "cache_write", "output")}
        main_known = all(v is not None for v in main)
        sub_known = all(v is not None for v in sub)
        per_arm[arm] = {
            "runs": len(rs), "logical_tasks": tasks,
            "batching": sorted({str(r.get("batching") or "unspecified") for r in rs}),
            "main_tokens_per_logical_task": (sum(main) / tasks) if tasks and main_known else None,
            "subagent_tokens_per_logical_task": (sum(sub) / tasks) if tasks and sub_known else None,
            "subagent_runs_unknown": sum(1 for v in sub if v is None),
            "latency_s": ({"n": len(lat), "p50": percentile(lat, .5), "p90": percentile(lat, .9), "p99": percentile(lat, .99),
                           "max": max(lat), "method": "nearest-rank"} if lat else None),
            "cache_price_sensitivity": cost_sensitivity(mix, price) if mix and price else None,
        }
    randomized = data.get("randomized") is True
    return {"arms": per_arm, "matched_cohorts": len(shared), "dropped_unmatched_cohorts": dropped,
            "comparison_label": "randomized" if randomized else "observational, noncausal",
            "note": "tokens per logical task use the declared logical_tasks count; differing batching definitions are "
                    "shown, not reconciled"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("runs", type=Path)
    a = ap.parse_args(argv)
    print(json.dumps(normalize(json.loads(a.runs.read_text(encoding="utf-8"))), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
