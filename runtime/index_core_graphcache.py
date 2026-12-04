"""Bounded impact reach (importer BFS) with an optional generation-keyed cache.

The cache memoizes per-start reverse-import reach up to depth 3.  It is keyed by repo and a graph
generation (hash of file digests + extractor tag), so any edit, deletion or parser change drops it.
It defaults to ``auto``: enabled only for large graphs where the measured uncached cost warrants it
(``TERSER_REACH_CACHE=on|off`` overrides).  Results always carry edge provenance (import-token
resolution) and an ``incomplete`` flag derived from unresolved import tokens: an incomplete graph
never implies verified absence of dependents.
"""
from __future__ import annotations

import os
import statistics
import time
from collections import OrderedDict, deque
from typing import Any

MAX_DEPTH = 3
AUTO_MIN_FILES = 2000
MAX_GRAPHS = 4
MAX_ENTRIES_PER_GRAPH = 256
_CACHE: "OrderedDict[tuple[str, str], dict[str, Any]]" = OrderedDict()
STATS = {"hits": 0, "misses": 0, "invalidations": 0}


def _graph_state(ctx: Any) -> dict[str, Any]:
    from runtime import index_mcp

    graph = index_mcp._file_graph(ctx)
    reverse: dict[str, set[str]] = {}
    for src, targets in graph.items():
        for t in targets:
            reverse.setdefault(t, set()).add(src)
    resolved = sum(len(v) for v in graph.values())
    tokens = sum(len(v) for v in ctx.imports().values())
    return {"reverse": reverse, "edges": resolved, "tokens": tokens, "entries": {}}


def _generation(ctx: Any) -> str:
    from runtime.index_core_freshness import coverage_contract

    gen = coverage_contract(ctx.slug, ctx.env).get("generation")
    return str(gen or "")


def cache_enabled(file_count: int, env: dict[str, str] | None = None) -> bool:
    mode = str({**os.environ, **(env or {})}.get("TERSER_REACH_CACHE", "auto")).lower()
    return mode in ("on", "1", "true") or (mode == "auto" and file_count >= AUTO_MIN_FILES)


def _bfs(reverse: dict[str, set[str]], start: str, depth: int) -> dict[str, int]:
    seen = {start: 0}
    queue = deque([start])
    while queue:
        cur = queue.popleft()
        if seen[cur] >= depth:
            continue
        for nxt in sorted(reverse.get(cur, ())):
            if nxt not in seen:  # cycles terminate here
                seen[nxt] = seen[cur] + 1
                queue.append(nxt)
    seen.pop(start)
    return seen


def reach(ctx: Any, file: str, depth: int = MAX_DEPTH, *, use_cache: bool | None = None) -> dict[str, Any]:
    depth = max(1, min(MAX_DEPTH, depth))
    if file not in set(ctx.files):
        return {"error": "file_not_indexed", "file": file}
    gen = _generation(ctx)
    key = (ctx.slug, gen)
    enabled = cache_enabled(len(ctx.files), ctx.env) if use_cache is None else use_cache
    state = _CACHE.get(key) if enabled and gen else None
    if enabled and gen and state is None:
        for old in [k for k in _CACHE if k[0] == ctx.slug and k[1] != gen]:
            del _CACHE[old]
            STATS["invalidations"] += 1
        state = _CACHE[key] = _graph_state(ctx)
        while len(_CACHE) > MAX_GRAPHS:
            _CACHE.popitem(last=False)
    cached = False
    if state is not None:
        _CACHE.move_to_end(key)
        hit = state["entries"].get((file, depth))
        if hit is not None:
            STATS["hits"] += 1
            cached, reached = True, hit
        else:
            STATS["misses"] += 1
            reached = _bfs(state["reverse"], file, depth)
            if len(state["entries"]) < MAX_ENTRIES_PER_GRAPH:
                state["entries"][(file, depth)] = reached
        edges, tokens = state["edges"], state["tokens"]
    else:
        st = _graph_state(ctx)
        reached, edges, tokens = _bfs(st["reverse"], file, depth), st["edges"], st["tokens"]
    unresolved = max(0, tokens - edges)
    by_depth: dict[int, list[str]] = {}
    for f, d in sorted(reached.items(), key=lambda kv: (kv[1], kv[0])):
        by_depth.setdefault(d, []).append(f)
    return {"repo": ctx.slug, "file": file, "depth": depth, "dependents": {str(d): v for d, v in by_depth.items()},
            "count": len(reached), "cached": cached, "graph_generation": gen or None,
            "provenance": "import-token resolution to indexed files (same language family, ambiguity dropped)",
            "incomplete": unresolved > 0, "unresolved_import_tokens": unresolved,
            "note": "Dependents are candidates from resolved import edges. With incomplete=true, other dependents may exist."}


def benchmark(ctx: Any, samples: int = 20) -> dict[str, Any]:
    """Time uncached vs cached reach on up to ``samples`` files (wall clock, this machine only)."""
    files = sorted(ctx.files)[:: max(1, len(ctx.files) // max(1, samples))][:samples]
    if not files:
        return {"error": "no_files"}
    unc, hot = [], []
    for f in files:
        t = time.perf_counter()
        reach(ctx, f, use_cache=False)
        unc.append((time.perf_counter() - t) * 1000)
    for f in files:
        reach(ctx, f, use_cache=True)
    for f in files:
        t = time.perf_counter()
        reach(ctx, f, use_cache=True)
        hot.append((time.perf_counter() - t) * 1000)
    mu, mh = statistics.median(unc), statistics.median(hot)
    return {"files_sampled": len(files), "graph_files": len(ctx.files), "uncached_median_ms": round(mu, 3),
            "cached_median_ms": round(mh, 3), "speedup": round(mu / mh, 2) if mh else None,
            "cache_recommended": mu > 50.0, "auto_threshold_files": AUTO_MIN_FILES,
            "note": "Uncached cost includes graph construction per query; measure on your repository before enabling."}


def _a_reach(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    if args.get("benchmark") is True:
        return {"repo": ctx.slug, **benchmark(ctx, int(args.get("samples") or 20))}
    return reach(ctx, str(args.get("file") or ""), int(args.get("depth") or MAX_DEPTH))


ACTIONS = {"get_file_reach": {"handler": _a_reach,
                              "args": '{"repo": "<name>", "file": "<path>", "depth": 3, "benchmark": false}',
                              "desc": "Depth-limited importer reach of a file (optional generation-keyed cache; benchmark mode)"}}
