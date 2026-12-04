"""Registry of extra read-only ``terser-index`` analysis actions (backlog 242/243/244/269/270).

``ACTIONS`` maps action name -> {"handler": callable(args, ctx) -> dict, "doc": str, "readonly": True}.
``ctx`` is the index graph context (``files``, ``symbols``, ``text(rel)``, ``root``, ``slug``). Handlers
are thin: they gather bounded file text, call the pure functions in the sibling ``index_*`` modules and
return JSON-ready dicts. None of them writes to disk or mutates the index.
"""
from __future__ import annotations

import hashlib
from typing import Any

from runtime import index_antipatterns, index_coupling, index_dataflow, index_preview, index_refactor_plan

MAX_FILES = 2000
MAX_BYTES = 600_000


def _int(args: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(args.get(key) if args.get(key) is not None else default)))
    except (TypeError, ValueError):
        return default


def gather_files(ctx: Any, args: dict[str, Any], *, suffixes: tuple[str, ...] | None = None) -> tuple[dict[str, str], dict[str, Any]]:
    """Bounded {rel: text} for indexed files, optionally restricted by ``file_path``/``path_glob``."""
    only = str(args.get("file_path") or "").strip()
    out: dict[str, str] = {}
    meta = {"files_total": len(ctx.files), "files_read": 0, "unreadable": 0, "file_cap_hit": False}
    for rel in sorted(ctx.files):
        if only and rel != only and not rel.startswith(only.rstrip("/") + "/"):
            continue
        if suffixes and not rel.endswith(suffixes):
            continue
        if len(out) >= MAX_FILES:
            meta["file_cap_hit"] = True
            break
        text = ctx.text(rel)
        if text is None:
            meta["unreadable"] += 1
            continue
        out[rel] = text[:MAX_BYTES * 2] if len(text) > MAX_BYTES * 2 else text
    meta["files_read"] = len(out)
    return out, meta


def _with(result: dict[str, Any], ctx: Any, meta: dict[str, Any]) -> dict[str, Any]:
    if "error" in result:
        return result
    result = dict(result)
    result["repo"] = getattr(ctx, "slug", "")
    result["read_coverage"] = meta
    return result


def _antipatterns(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    presets = args.get("presets") or args.get("preset")
    if isinstance(presets, str):
        presets = [presets]
    if presets is not None and not (isinstance(presets, list) and all(isinstance(p, str) for p in presets)):
        return {"error": "presets must be a list of preset names."}
    files, meta = gather_files(ctx, args)
    limits = {k: args.get(k) for k in index_antipatterns.DEFAULTS if k in args}
    return _with(index_antipatterns.find_antipatterns(files, presets, **limits), ctx, meta)


def _coupling(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    files, meta = gather_files(ctx, args)
    edges, unresolved, external = index_coupling.python_import_edges(files)
    evidence_edges = 0
    try:
        from runtime import index_graph

        graph_edges, node_file = index_graph._evidence(ctx)
        for e in sorted(graph_edges):
            s, d = node_file.get(e.source), node_file.get(e.target)
            if s in files and d in files and s != d:
                edges.append((s, d))
                evidence_edges += 1
    except Exception:  # graph evidence is optional; fall back to Python import edges only
        pass
    sort = str(args.get("sort") or "instability")
    report = index_coupling.coupling_report(
        edges, list(files), unresolved=unresolved, limit=_int(args, "limit", 30, 1, 200),
        max_nodes=_int(args, "max_nodes", index_coupling.MAX_NODES, 10, index_coupling.MAX_NODES),
        sort=sort if sort in ("instability", "afferent", "efferent") else "instability")
    report["external_imports_not_counted"] = external
    report["graph_evidence_edges_merged"] = evidence_edges
    non_py = sum(1 for f in ctx.files if not f.endswith(".py"))
    report["non_python_files_unknown"] = non_py
    return _with(report, ctx, meta)


def _is_test_fn(ctx: Any):
    try:
        from runtime import index_analysis

        globs = index_analysis._test_globs(ctx)
        return lambda rel: bool(index_analysis._is_test(rel, globs))
    except Exception:
        return lambda rel: "test" in rel.lower().split("/")[-1] or "/tests/" in "/" + rel.lower()


def _preview_edit(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    edits = args.get("edits")
    if not isinstance(edits, list):
        return {"error": "Provide `edits`: list of {file, content | old+new | delete}."}
    files, meta = gather_files(ctx, {})
    edited = sorted({str(e.get("file") or "").replace("\\", "/") for e in edits if isinstance(e, dict)})

    def disk_state() -> str:
        h = hashlib.sha256()
        for rel in edited:
            try:
                h.update((ctx.root / rel).read_bytes())
            except (OSError, ValueError):
                h.update(b"<absent>")
        return h.hexdigest()

    index_before = hashlib.sha256("\n".join(sorted(str(s.get("id")) for s in ctx.symbols)).encode()).hexdigest()
    disk_before = disk_state()
    result = index_preview.preview_edit(files, [e for e in edits if isinstance(e, dict)], _is_test_fn(ctx))
    if "error" in result:
        return result
    result["verified_disk_unchanged"] = disk_state() == disk_before
    result["verified_index_unchanged"] = hashlib.sha256(
        "\n".join(sorted(str(s.get("id")) for s in ctx.symbols)).encode()).hexdigest() == index_before
    return _with(result, ctx, meta)


def _dataflow(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    files, meta = gather_files(ctx, args)
    sinks = args.get("sinks")
    if isinstance(sinks, list):
        sinks = {str(s): "custom" for s in sinks}
    if sinks is not None and not isinstance(sinks, dict):
        return {"error": "sinks must be a list of dotted call names or a {name: kind} map."}
    extra = {}
    if isinstance(args.get("sources"), list):
        extra["sources"] = [str(s) for s in args["sources"]]
    if isinstance(args.get("sanitizers"), list):
        extra["sanitizers"] = [str(s) for s in args["sanitizers"]]
    params = args.get("source_params") or []
    entry = str(args.get("entry") or args.get("symbol") or "").strip().rsplit(".", 1)[-1] or None
    result = index_dataflow.trace_dataflow(
        files, sinks=sinks, source_params=[str(p) for p in params] if isinstance(params, list) else [],
        entry=entry, max_depth=_int(args, "depth", 3, 0, 6), max_paths=_int(args, "limit", 50, 1, 200), **extra)
    return _with(result, ctx, meta)


def _plan_refactor(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    kind = str(args.get("kind") or "").strip()
    symbol = str(args.get("symbol") or "").strip().rsplit(".", 1)[-1]
    if kind not in ("move", "signature") or not symbol:
        return {"error": "Provide kind (move|signature) and symbol. move needs dest_file; signature needs new_params."}
    files, meta = gather_files(ctx, {})
    src = str(args.get("source_file") or "").strip() or None
    if kind == "move":
        dest = str(args.get("dest_file") or "").strip().replace("\\", "/")
        if not dest or dest.startswith("/") or ".." in dest.split("/"):
            return {"error": "dest_file must be a repo-relative path."}
        result = index_refactor_plan.plan_move(files, symbol, dest, src)
    else:
        if not isinstance(args.get("new_params"), str):
            return {"error": "new_params must be a parameter-list string such as `a, b=1, *, c`."}
        result = index_refactor_plan.plan_signature_change(files, symbol, args["new_params"], src)
    return _with(result, ctx, meta)


ACTIONS: dict[str, dict[str, Any]] = {
    "find_antipatterns": {"handler": _antipatterns, "readonly": True,
                          "doc": "Typed anti-pattern presets (swallowed_exception, eval_exec, hardcoded_secret [redacted], "
                                 "deep_nesting, god_function); args: presets, file_path, thresholds. Heuristic, Python-first."},
    "get_coupling_metrics": {"handler": _coupling, "readonly": True,
                             "doc": "Per-file afferent/efferent/instability, deterministic clusters, unresolved import counts; "
                                    "args: sort, limit, max_nodes, file_path."},
    "preview_edit": {"handler": _preview_edit, "readonly": True,
                     "doc": "Preview edits in memory (edits=[{file, content|old+new|delete}]): changed/removed symbols, newly "
                            "broken references/imports, affected tests. Never writes."},
    "trace_dataflow": {"handler": _dataflow, "readonly": True,
                       "doc": "Bounded Python taint/dataflow source->sink paths with line provenance and unresolved hops; "
                              "args: sources, sinks, sanitizers, source_params, entry, depth, limit. No path != safe."},
    "plan_refactor": {"handler": _plan_refactor, "readonly": True,
                      "doc": "Read-only refactor plan: kind=move (symbol, dest_file) or kind=signature (symbol, new_params); "
                             "lists call sites, import lines, collisions. Never applies; run check_edit_safe afterwards."},
}
