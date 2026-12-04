#!/usr/bin/env python3
"""Offline cold-vs-warm catalog search benchmark: latency, retained memory and declaration tokens.

Synthetic generated catalogs only. It measures local query-result reuse keyed by catalog
generation (``mcp_deferred`` rank cache) and verifies a catalog change invalidates it. It does not
evaluate provider-native retrieval, tool-selection quality on real tasks, or billed tokens; token
figures are local estimates."""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime import mcp_catalog_tokens, mcp_deferred  # noqa: E402

_QUERIES = ("fetch invoice number", "delete record", "list repositories", "update customer", "search tickets")


def make_catalog(n: int) -> dict[str, dict]:
    cat = {}
    for i in range(n):
        name = f"svc{i % 15}__op{i}"
        cat[name] = {"name": name, "description": f"Operation {i} on resource r{i % 40}: create, read or update records",
                     "annotations": {"readOnlyHint": i % 3 != 0},
                     "inputSchema": {"type": "object", "properties": {"filter": {"type": "object", "properties": {
                         f"field{i}": {"type": "string", "description": "identifier"}}}}}}
    return cat


def _timed(fn, reps: int) -> float:
    samples = []
    for _ in range(reps):
        t = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t) * 1000)
    return statistics.median(samples)


def run(sizes=(30, 150, 600), reps: int = 5) -> dict:
    out = []
    for n in sizes:
        cat = make_catalog(n)

        def sweep():
            for q in _QUERIES:
                mcp_deferred.search(cat, {"query": q, "format": "structured", "limit": 5})

        cold = []
        for _ in range(reps):
            mcp_deferred.clear_caches()
            t = time.perf_counter()
            sweep()
            cold.append((time.perf_counter() - t) * 1000)
        mcp_deferred.clear_caches()
        tracemalloc.start()
        sweep()
        current, _peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        warm = _timed(sweep, reps)
        info = mcp_deferred.cache_info()
        cat[next(iter(cat))] = dict(cat[next(iter(cat))], description="changed after generation")
        before = mcp_deferred.cache_info()
        sweep()
        after = mcp_deferred.cache_info()
        eager = mcp_catalog_tokens.declaration_cost(list(cat.values()))
        out.append({"tools": n, "cold_ms_median": round(statistics.median(cold), 3), "warm_ms_median": round(warm, 3),
                    "retained_kib_after_cold_sweep": round(current / 1024, 1), "rank_entries": info["rank_entries"],
                    "catalog_change_recomputed": after["rank_builds"] > before["rank_builds"],
                    "eager_declaration_tokens_est": eager.get("eager_tokens"),
                    "deferred_proxy_tokens_est": eager.get("deferred_proxy_tokens")})
    return {"label": "synthetic catalogs; local estimates; not provider-measured", "queries": len(_QUERIES), "results": out}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sizes", default="30,150,600")
    p.add_argument("--reps", type=int, default=5)
    a = p.parse_args(argv)
    try:
        sizes = tuple(int(x) for x in a.sizes.split(","))
        if not sizes or any(s < 1 or s > 5000 for s in sizes) or not 1 <= a.reps <= 50:
            raise ValueError("sizes must be 1-5000 and reps 1-50")
    except ValueError as exc:
        print(f"benchmark: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(run(sizes, a.reps), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
