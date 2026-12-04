"""Read-only refactor plans beyond rename: ``move`` and ``signature``. Backlog item 270.

Plans list exact call sites and import lines with collision checks. Nothing is ever
applied; every plan ends with a mandatory post-edit ``check_edit_safe`` step. Python-first;
other languages return ``unsupported`` rather than an empty plan. References are matched by
name (heuristic) and labelled as such.
"""
from __future__ import annotations

import ast
import builtins
from typing import Any

MAX_SITES = 200
_BUILTINS = set(dir(builtins))


def _mod(rel: str) -> str:
    return rel.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def _abs_module(rel: str, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    package = _mod(rel).split(".") if rel.endswith("/__init__.py") else _mod(rel).split(".")[:-1]
    if node.level > len(package) + 1:
        return ""
    base = package[:len(package) - node.level + 1]
    return ".".join(base + ([node.module] if node.module else []))


def _parse(files: dict[str, str]) -> tuple[dict[str, ast.Module], list[str]]:
    trees, skipped = {}, []
    for rel in sorted(files):
        if not rel.endswith(".py") or files[rel] is None:
            continue
        try:
            trees[rel] = ast.parse(files[rel])
        except (SyntaxError, ValueError, RecursionError):
            skipped.append(rel)
    return trees, skipped


def _line(files: dict[str, str], rel: str, no: int) -> str:
    lines = (files.get(rel) or "").splitlines()
    return lines[no - 1].strip()[:160] if 0 < no <= len(lines) else ""


def _top_level_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(n.name)
        elif isinstance(n, ast.Assign):
            names.update(t.id for t in n.targets if isinstance(t, ast.Name))
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name.split(".")[0]) for a in n.names)
    return names


def _find_top_def(trees: dict[str, ast.Module], name: str, in_file: str | None):
    hits = [(rel, n) for rel, t in trees.items() if in_file in (None, rel)
            for n in t.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name]
    return hits


def plan_move(files: dict[str, str], symbol: str, dest_file: str, source_file: str | None = None) -> dict[str, Any]:
    if not dest_file.endswith(".py") or (source_file and not source_file.endswith(".py")):
        return {"status": "unsupported", "error": "move planning is Python-only; no plan produced (not 'nothing to change')."}
    trees, skipped = _parse(files)
    hits = _find_top_def(trees, symbol, source_file)
    if not hits:
        return {"error": f"No top-level function/class `{symbol}` found (methods and nested defs are not supported)."}
    if len(hits) > 1:
        return {"error": f"Ambiguous `{symbol}`; pass source_file.", "candidates": [r for r, _ in hits][:20]}
    src_rel, node = hits[0]
    if src_rel == dest_file:
        return {"error": "Destination equals source file."}
    src_mod, dst_mod = _mod(src_rel), _mod(dest_file)
    collisions: list[str] = []
    dest_tree = trees.get(dest_file)
    dest_exists = dest_file in files
    if dest_exists and dest_tree is None:
        collisions.append(f"{dest_file} exists but does not parse; collisions unknown")
    if dest_tree is not None and symbol in _top_level_names(dest_tree):
        collisions.append(f"{dest_file} already defines or imports `{symbol}`")
    # names the moved body needs from the source module
    src_names = _top_level_names(trees[src_rel]) - {symbol}
    used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    local = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)} | \
            {a.arg for a in ast.walk(node) if isinstance(a, ast.arg)}
    deps = sorted((used & src_names) - local - _BUILTINS)
    missing_in_dest = [d for d in deps if dest_tree is None or d not in _top_level_names(dest_tree)]
    import_sites, attr_sites, same_file_uses = [], [], []
    for rel, tree in trees.items():
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and _abs_module(rel, n) == src_mod and any(a.name == symbol for a in n.names):
                import_sites.append({"file": rel, "line": n.lineno, "text": _line(files, rel, n.lineno),
                                     "action": f"import `{symbol}` from `{dst_mod}` instead of `{src_mod}`"})
            elif isinstance(n, ast.Attribute) and n.attr == symbol and isinstance(n.value, ast.Name) and n.value.id == src_mod.rsplit(".", 1)[-1]:
                attr_sites.append({"file": rel, "line": n.lineno, "text": _line(files, rel, n.lineno),
                                   "action": f"qualify via the `{dst_mod}` module (needs an import)",
                                   "confidence": "heuristic: alias by last module segment"})
        if rel == src_rel:
            for n in ast.walk(tree):
                if isinstance(n, ast.Name) and n.id == symbol and not (node.lineno <= n.lineno <= (node.end_lineno or node.lineno)):
                    same_file_uses.append({"file": rel, "line": n.lineno, "text": _line(files, rel, n.lineno)})
    risks = []
    if dest_tree is not None:
        for n in ast.walk(dest_tree):
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                m = _abs_module(dest_file, n) if isinstance(n, ast.ImportFrom) else ""
                names = [a.name for a in n.names] if isinstance(n, ast.Import) else []
                if m == src_mod or src_mod in names:
                    if same_file_uses or deps:
                        risks.append(f"circular import: {dest_file} already imports {src_mod}, which would import {dst_mod}")
                    break
    total = len(import_sites) + len(attr_sites) + len(same_file_uses)
    return {
        "kind": "move", "symbol": symbol, "from": src_rel, "to": dest_file, "dest_exists": dest_exists,
        "span": {"start_line": node.lineno, "end_line": node.end_lineno},
        "import_lines": import_sites[:MAX_SITES], "attribute_references": attr_sites[:MAX_SITES],
        "same_file_uses_needing_import": same_file_uses[:MAX_SITES],
        "needs_imports_in_destination": missing_in_dest, "collisions": collisions, "risks": risks,
        "truncated": total > MAX_SITES, "unparsable_files_unknown": skipped[:20],
        "steps": [f"cut lines {node.lineno}-{node.end_lineno} of {src_rel}",
                  f"add to {dest_file}" + ("" if dest_exists else " (new file)")]
                 + ([f"add imports in destination for: {', '.join(missing_in_dest)}"] if missing_in_dest else [])
                 + ["update the listed import lines and references",
                    "run check_edit_safe on every touched file after editing"],
        "applied": False, "ready": not collisions and not risks,
        "label": "heuristic plan: sites are found by import statements and name matches in parsed Python files; "
                 "dynamic imports, string references and non-Python files are unknown. Never applied automatically.",
    }


def _bind_check(call: ast.Call, params: dict[str, Any]) -> tuple[str, str]:
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return "unknown", "call uses *args/**kwargs"
    pos, names, vararg, kwarg = params["positional"], params["names"], params["vararg"], params["kwarg"]
    if len(call.args) > len(pos) and not vararg:
        return "breaks", f"{len(call.args)} positional args but new signature accepts {len(pos)}"
    given = set(pos[:len(call.args)])
    for k in call.keywords:
        if k.arg not in names and not kwarg:
            return "breaks", f"unknown keyword `{k.arg}`"
        if k.arg in given:
            return "breaks", f"`{k.arg}` given twice"
        given.add(k.arg)
    missing = [r for r in params["required"] if r not in given]
    if missing:
        return "breaks", "missing required: " + ", ".join(missing)
    return "ok", ""


def plan_signature_change(files: dict[str, str], symbol: str, new_params: str, source_file: str | None = None) -> dict[str, Any]:
    try:
        sig = ast.parse(f"def _f({new_params}):\n    pass").body[0].args  # type: ignore[attr-defined]
    except SyntaxError as exc:
        return {"error": f"new_params is not a valid parameter list: {exc.msg}"}
    pos = [a.arg for a in sig.posonlyargs + sig.args]
    defaults = len(sig.defaults)
    required = pos[:len(pos) - defaults] + [a.arg for a, d in zip(sig.kwonlyargs, sig.kw_defaults) if d is None]
    new = {"positional": pos, "required": required, "vararg": sig.vararg is not None, "kwarg": sig.kwarg is not None,
           "names": set(pos) | {a.arg for a in sig.kwonlyargs}}
    if len(new["names"]) != len(pos) + len(sig.kwonlyargs):
        return {"error": "new_params contains duplicate parameter names"}
    trees, skipped = _parse(files)
    defs: list[tuple[str, ast.AST, str | None]] = []
    for rel, tree in trees.items():
        if source_file and rel != source_file:
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.ClassDef):
                defs += [(rel, m, n.name) for m in n.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name == symbol]
        defs += [(rel, n, None) for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == symbol]
    if not defs:
        return {"error": f"No function or method `{symbol}` found."}
    if len(defs) > 1 and not source_file:
        return {"error": f"Ambiguous `{symbol}`; pass source_file.",
                "candidates": [f"{r}:{n.lineno}" + (f" ({c}.{symbol})" if c else "") for r, n, c in defs][:20]}
    rel0, fn, cls = defs[0]
    old_names = [a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs]
    if cls and pos and pos[0] in ("self", "cls"):
        call_new = {**new, "positional": pos[1:], "required": [r for r in required if r != pos[0]],
                    "names": new["names"] - {pos[0]}}
    else:
        call_new = new
    dropped = [p for p in old_names if p not in new["names"]]
    body_uses = sorted({n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id in dropped and isinstance(n.ctx, ast.Load)})
    sites, imports, overrides = [], [], []
    for rel, tree in trees.items():
        for n in ast.walk(tree):
            if isinstance(n, ast.Call):
                tail = n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id if isinstance(n.func, ast.Name) else ""
                if tail == symbol:
                    status, why = _bind_check(n, call_new)
                    sites.append({"file": rel, "line": n.lineno, "text": _line(files, rel, n.lineno), "status": status, "reason": why})
            elif isinstance(n, ast.ImportFrom) and any(a.name == symbol for a in n.names):
                imports.append({"file": rel, "line": n.lineno, "text": _line(files, rel, n.lineno)})
            elif isinstance(n, ast.ClassDef) and cls and n.name != cls:
                overrides += [{"file": rel, "line": m.lineno, "class": n.name} for m in n.body
                              if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name == symbol]
    sites.sort(key=lambda s: (s["file"], s["line"]))
    counts = {k: sum(1 for s in sites if s["status"] == k) for k in ("ok", "breaks", "unknown")}
    return {
        "kind": "signature", "symbol": symbol, "defined_in": f"{rel0}:{fn.lineno}", "class": cls,
        "old_params": ast.unparse(fn.args), "new_params": new_params,
        "call_sites": sites[:MAX_SITES], "call_site_counts": counts, "truncated": len(sites) > MAX_SITES,
        "import_lines": imports[:MAX_SITES], "override_candidates": overrides[:50],
        "removed_params_still_used_in_body": body_uses,
        "collisions": ([f"{len(overrides)} other class(es) define `{symbol}`; update overrides to match"] if overrides else []),
        "unparsable_files_unknown": skipped[:20],
        "steps": [f"edit signature at {rel0}:{fn.lineno}", "update each call site marked breaks/unknown",
                  "run check_edit_safe on every touched file after editing"],
        "applied": False,
        "label": "heuristic: call sites are matched by callee name only (any receiver), so unrelated same-named calls may be listed; "
                 "dynamic calls, getattr and non-Python callers are unknown. Never applied automatically.",
    }
