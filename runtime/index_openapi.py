"""Bounded local OpenAPI operation index (search first, hydrate exact operations on demand).

Nothing here executes endpoints or fetches network resources.  Only specification files
that sit inside the indexed repository are read (symlink escapes are rejected), only local
``#/...`` references are resolved, and every expansion is bounded by depth, node count and
output size.  Search results carry no schemas; ``get_openapi_operation`` returns the full
declaration for one operation with ``$ref`` expansion and a JSON-pointer source reference.

Specs are keyed by a content generation (SHA-256 prefix); a changed file produces a new
generation and the cached index is dropped.  Operation-level policy comes from the project
config table ``[openapi]`` (``deny_paths`` globs, ``deny_tags``); denied operations are never
listed or hydrated, and only their count is reported.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any

from runtime import index_core_ranking as ranking

METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
MAX_SPEC_BYTES = 4 * 1024 * 1024
MAX_SPEC_FILES = 40
MAX_WALK_ENTRIES = 6000
MAX_OPERATIONS = 5000
MAX_REF_DEPTH = 6
MAX_REF_NODES = 4000
MAX_HYDRATED_BYTES = 96 * 1024
_NAME_RE = re.compile(r"(openapi|swagger)", re.I)
_SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", "target", ".tox"}
_CACHE: "OrderedDict[tuple[str, str], dict[str, Any]]" = OrderedDict()
_CACHE_MAX = 8


def _load_bytes(raw: bytes, name: str) -> Any:
    text = raw.decode("utf-8", errors="replace")
    if name.lower().endswith(".json") or text.lstrip().startswith("{"):
        return json.loads(text)
    try:
        import yaml  # optional; YAML specs are reported as unavailable without it
    except ImportError:
        raise ValueError("yaml_unavailable")
    return yaml.safe_load(text)


def _confine(root: Path, rel: str) -> Path | None:
    from runtime.index_live import buffer_path

    safe = buffer_path(root, rel)
    if safe is None:
        return None
    return root / safe


def find_spec_files(root: Path, *, limit: int = MAX_SPEC_FILES) -> list[str]:
    """Repo-relative candidate spec files (name contains openapi/swagger), bounded walk."""
    found: list[str] = []
    seen = 0
    root = root.resolve()
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP and not d.startswith("."))
        for name in sorted(files):
            seen += 1
            if seen > MAX_WALK_ENTRIES or len(found) >= limit:
                return found
            if _NAME_RE.search(name) and name.lower().endswith((".json", ".yaml", ".yml")):
                found.append(Path(dirpath, name).relative_to(root).as_posix())
    return found


def _policy(root: Path) -> dict[str, list[str]]:
    try:
        from runtime import index_analysis

        cfg = index_analysis.project_config(root).get("openapi") or {}
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        return {"deny_paths": [], "deny_tags": []}
    return {k: [str(x) for x in (cfg.get(k) or []) if isinstance(x, str)] for k in ("deny_paths", "deny_tags")}


def _denied(op: dict[str, Any], policy: dict[str, list[str]]) -> bool:
    from runtime.index_analysis import glob_match

    if any(glob_match(op["path"].lstrip("/"), g.lstrip("/")) for g in policy["deny_paths"]):
        return True
    return bool(set(policy["deny_tags"]) & set(op.get("tags") or []))


def _pointer(path: str, method: str) -> str:
    return "#/paths/" + path.replace("~", "~0").replace("/", "~1") + "/" + method


def load_spec(root: Path, rel: str) -> dict[str, Any]:
    """Load and index one spec.  Returns ``{"error": ...}`` on any problem (never raises)."""
    full = _confine(root, rel)
    if full is None:
        return {"error": "spec path must be a repo-relative path inside the repository"}
    try:
        real = full.resolve()
        real.relative_to(root.resolve())
        st = real.stat()
        if st.st_size > MAX_SPEC_BYTES:
            return {"error": "spec_too_large", "bytes": st.st_size, "limit": MAX_SPEC_BYTES}
        raw = real.read_bytes()
    except (OSError, ValueError):
        return {"error": "spec_unreadable_or_outside_repo"}
    generation = hashlib.sha256(raw).hexdigest()[:16]
    key = (str(real), generation)
    if key in _CACHE:
        _CACHE.move_to_end(key)
        return _CACHE[key]
    try:
        doc = _load_bytes(raw, rel)
    except Exception as exc:  # JSON/YAML syntax errors, missing yaml
        return {"error": f"spec_parse_failed: {str(exc)[:120]}"}
    if not isinstance(doc, dict) or not (doc.get("openapi") or doc.get("swagger")) or not isinstance(doc.get("paths"), dict):
        return {"error": "not_an_openapi_document"}
    ops: list[dict[str, Any]] = []
    truncated = False
    for path in sorted(doc["paths"]):
        item = doc["paths"][path]
        if not isinstance(item, dict) or not isinstance(path, str):
            continue
        for method in METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            if len(ops) >= MAX_OPERATIONS:
                truncated = True
                break
            sec = op.get("security", doc.get("security", []))
            names = sorted({k for req in sec if isinstance(req, dict) for k in req}) if isinstance(sec, list) else []
            ops.append({"operation_id": str(op.get("operationId") or f"{method.upper()} {path}"),
                        "method": method.upper(), "path": path,
                        "tags": [str(t) for t in (op.get("tags") or []) if isinstance(t, str)],
                        "summary": str(op.get("summary") or "")[:200],
                        "security": names, "deprecated": bool(op.get("deprecated")),
                        "spec": rel, "pointer": _pointer(path, method)})
        if truncated:
            break
    index = {"spec": rel, "generation": generation, "bytes": len(raw), "version": str(doc.get("openapi") or doc.get("swagger")),
             "operations": ops, "truncated": truncated, "_doc": doc}
    _CACHE[key] = index
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)
    return index


def _op_row(op: dict[str, Any], idx: int) -> dict[str, Any]:
    return {"id": str(idx), "name": op["operation_id"], "qualified_name": f"{op['method']} {op['path']}",
            "signature": " ".join(op["tags"] + op["security"]), "file": op["path"], "doc": op["summary"],
            "start_line": idx}


def search_operations(root: Path, query: str, *, spec: str | None = None, method: str = "", tag: str = "",
                      security: str = "", limit: int = 10) -> dict[str, Any]:
    root = root.resolve()
    specs = [spec] if spec else find_spec_files(root)
    policy = _policy(root)
    rows: list[dict[str, Any]] = []
    ops: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    denied = 0
    generations: dict[str, str] = {}
    for rel in specs:
        idx = load_spec(root, rel)
        if "error" in idx:
            errors.append({"spec": rel, "error": idx["error"]})
            continue
        generations[rel] = idx["generation"]
        for op in idx["operations"]:
            if _denied(op, policy):
                denied += 1
                continue
            if method and op["method"] != method.upper():
                continue
            if tag and tag not in op["tags"]:
                continue
            if security and security not in op["security"]:
                continue
            rows.append(_op_row(op, len(ops)))
            ops.append(op)
    terms = [t for t in query.lower().split() if t]
    if terms:
        ranked = ranking.rank_rows(terms, rows, limit=max(1, min(limit, 50)), raw_query=query)
        chosen = [ops[int(r["id"])] for r in ranked["rows"]]
        meta = {"confidence": ranked["confidence"], "total_matches": ranked["total_matches"]}
    else:
        chosen, meta = ops[:max(1, min(limit, 50))], {"total_matches": len(ops)}
    return {"operations": chosen, "generation": generations, "specs_checked": specs, "spec_errors": errors,
            "denied_by_policy": denied, "ranking": meta,
            "truncated": bool(meta.get("total_matches", 0) > len(chosen)),
            "note": "Index entries are declarations only; no endpoint was called. Use get_openapi_operation for schemas."}


class _Expander:
    def __init__(self, doc: dict[str, Any]) -> None:
        self.doc = doc
        self.nodes = 0
        self.notes: set[str] = set()

    def resolve(self, pointer: str) -> Any:
        if not pointer.startswith("#/"):
            return None
        cur: Any = self.doc
        for part in pointer[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                cur = cur[int(part)]
            else:
                return None
        return cur

    def expand(self, node: Any, depth: int, stack: tuple[str, ...]) -> Any:
        self.nodes += 1
        if self.nodes > MAX_REF_NODES:
            self.notes.add("node_budget")
            return {"truncated": "node_budget"}
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                if not ref.startswith("#/"):
                    self.notes.add("external_ref_not_loaded")
                    return {"$ref": ref, "unresolved": "external_ref_not_loaded"}
                if ref in stack:
                    self.notes.add("cycle")
                    return {"$ref": ref, "cycle": True}
                if depth >= MAX_REF_DEPTH:
                    self.notes.add("depth_limit")
                    return {"$ref": ref, "truncated": "depth_limit"}
                target = self.resolve(ref)
                if target is None:
                    self.notes.add("invalid_ref")
                    return {"$ref": ref, "unresolved": "invalid_ref"}
                return {"$ref": ref, "resolved": self.expand(target, depth + 1, stack + (ref,))}
            return {k: self.expand(v, depth, stack) for k, v in node.items()}
        if isinstance(node, list):
            return [self.expand(v, depth, stack) for v in node]
        return node


def get_operation(root: Path, spec: str, *, operation_id: str = "", method: str = "", path: str = "",
                  expand_refs: bool = True) -> dict[str, Any]:
    root = root.resolve()
    idx = load_spec(root, spec)
    if "error" in idx:
        return idx
    policy = _policy(root)
    matches = [op for op in idx["operations"]
               if (operation_id and op["operation_id"] == operation_id)
               or (method and path and op["method"] == method.upper() and op["path"] == path)]
    if not matches:
        return {"error": "operation_not_found", "generation": idx["generation"]}
    if len(matches) > 1:
        return {"error": "ambiguous_operation", "candidates": [m["pointer"] for m in matches[:10]]}
    op = matches[0]
    if _denied(op, policy):
        return {"error": "denied_by_policy", "operation_id": op["operation_id"]}
    decl = idx["_doc"]["paths"][op["path"]][op["method"].lower()]
    params = idx["_doc"]["paths"][op["path"]].get("parameters")
    ex = _Expander(idx["_doc"])
    body = ex.expand(decl, 0, ()) if expand_refs else decl
    out: dict[str, Any] = {"operation": op, "declaration": body, "generation": idx["generation"],
                           "source": {"spec": spec, "pointer": op["pointer"]}}
    if params is not None:
        out["path_parameters"] = ex.expand(params, 0, ()) if expand_refs else params
    text = json.dumps(out, default=str)
    truncated = len(text.encode("utf-8")) > MAX_HYDRATED_BYTES
    if truncated:
        out["declaration"] = {"truncated": "output_budget", "keys": sorted(decl) if isinstance(decl, dict) else []}
        out.pop("path_parameters", None)
        ex.notes.add("output_budget")
    out["limitations"] = sorted(ex.notes)
    out["overhead"] = {"spec_bytes": idx["bytes"], "returned_bytes": min(len(text.encode("utf-8")), MAX_HYDRATED_BYTES)}
    out["note"] = "Declaration only; endpoints are never executed."
    return out


# --- index actions ----------------------------------------------------------------

def search_openapi_operations(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    spec = args.get("spec")
    res = search_operations(Path(ctx.root), str(args.get("query") or ""), spec=str(spec) if spec else None,
                            method=str(args.get("method") or ""), tag=str(args.get("tag") or ""),
                            security=str(args.get("security") or ""), limit=int(args.get("limit") or 10))
    res["repo"] = ctx.slug
    return res


def get_openapi_operation(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    spec = str(args.get("spec") or "")
    if not spec:
        found = find_spec_files(Path(ctx.root))
        if len(found) != 1:
            return {"error": "Provide `spec` (repo-relative path)." if not found else "Several specs found; provide `spec`.",
                    "candidates": found[:10]}
        spec = found[0]
    res = get_operation(Path(ctx.root), spec, operation_id=str(args.get("operation_id") or ""),
                        method=str(args.get("method") or ""), path=str(args.get("path") or ""),
                        expand_refs=args.get("expand_refs") is not False)
    res["repo"] = ctx.slug
    return res


ACTIONS = {
    "search_openapi_operations": {
        "handler": search_openapi_operations,
        "args": '{"repo": "<name>", "query": "<terms>", "method": "GET", "tag": "<tag>", "spec": "<optional path>", "limit": 10}',
        "desc": "Search OpenAPI operations by path, method, tag, summary and security without loading the whole spec",
    },
    "get_openapi_operation": {
        "handler": get_openapi_operation,
        "args": '{"repo": "<name>", "spec": "<path>", "operation_id": "<id>" or "method": "GET", "path": "/x"}',
        "desc": "Hydrate one OpenAPI operation with local $ref expansion, bounded; never executes the endpoint",
    },
}
