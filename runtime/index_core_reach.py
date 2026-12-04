"""Entry-point reachability for dead-code and delete-safety (name-based, candidate not proof).

A root set (decorated handlers/framework routes, exported API, ``__all__``/re-exports, ``main``,
module-level references, optionally tests) seeds a name-resolved call/reference graph.  Symbols
unreachable from the roots are *candidates*; names that cannot be found by name search
(dunder/operator methods, trait impls, constructors, string-dispatched or registry-looked-up
names) are reported as ``unknown`` rather than dead or safe.  Homonyms resolve to every
same-named definition, so reachability is over-approximated (fewer false "dead" results).
"""
from __future__ import annotations

import re
from collections import deque
from typing import Any

_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
_STRING = re.compile(r"\"([^\"\n]{1,120})\"|'([^'\n]{1,120})'")
_DYNAMIC = re.compile(r"\b(?:getattr|setattr|importlib|__import__|globals\(\)|locals\(\)|eval|exec|Reflect\.|reflect\.|"
                      r"Class\.forName|dlopen|require\(\s*[A-Za-z_])")
_ALL = re.compile(r"__all__\s*=\s*[\[(]([^\])]*)[\])]", re.S)
_EXPORT_NAMES = re.compile(r"export\s*\{([^}]*)\}")
_EXPORT_DECL = re.compile(r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|let|var|interface|type|enum)\s+([A-Za-z_$][\w$]*)", re.M)
_ROOT_NAMES = {"main", "Main", "handler", "lambda_handler", "app", "run", "cli"}
_UNFINDABLE = {"new", "init", "constructor", "call", "apply", "toString", "valueOf", "iter", "next", "len",
               "drop", "deref", "default", "fmt", "from", "into", "clone", "eq", "hash", "index"}
_SKIP_KINDS = {"impl", "module"}


def _simple(name: str) -> str:
    base = str(name or "").split("<", 1)[0]
    parts = _IDENT.findall(base)
    return parts[-1] if parts else ""


def _unfindable_reason(sym: dict[str, Any], name: str) -> str | None:
    if name.startswith("__") and name.endswith("__"):
        return "dunder_or_protocol_method"
    if name in _UNFINDABLE or str(sym.get("kind", "")).lower() in ("operator", "indexer", "constructor"):
        return "dispatch_constructor_or_trait_method"
    if not _IDENT.fullmatch(name):
        return "operator_or_nonidentifier_name"
    return None


def _decorated(ctx: Any, sym: dict[str, Any], lines: list[str]) -> bool:
    decos = sym.get("decorators")
    if isinstance(decos, (list, tuple)) and decos:
        return True
    i = int(sym.get("start_line") or 1) - 2
    while 0 <= i < len(lines) and not lines[i].strip():
        i -= 1
    return 0 <= i < len(lines) and lines[i].strip().startswith(("@", "#["))


def _exported(sym: dict[str, Any], rel: str, text: str, lines: list[str], name: str, all_names: dict[str, set[str]]) -> str | None:
    if name in all_names.get(rel, ()):
        return "all_list"
    start = int(sym.get("start_line") or 1) - 1
    line = lines[start] if 0 <= start < len(lines) else ""
    if rel.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs")) and re.match(r"\s*export\b", line):
        return "js_export"
    if rel.endswith(".go") and name[:1].isupper():
        return "go_exported"
    if rel.endswith(".rs") and re.match(r"\s*pub\b", line):
        return "rust_pub"
    if rel.endswith((".java", ".kt", ".cs")) and re.match(r"\s*public\b", line):
        return "public_modifier"
    return None


def analyze(ctx: Any, *, include_tests: bool = False, is_test_path=None, max_symbols: int = 20000) -> dict[str, Any]:
    from runtime import index_mcp

    is_test_path = is_test_path or index_mcp._is_test_path
    syms = [s for s in ctx.symbols[:max_symbols] if str(s.get("kind", "")).lower() not in _SKIP_KINDS]
    texts: dict[str, str] = {}
    for rel in ctx.files:
        t = ctx.text(rel)
        if t:
            texts[rel] = t
    lines_by_file = {rel: t.splitlines() for rel, t in texts.items()}
    by_name: dict[str, list[int]] = {}
    for i, s in enumerate(syms):
        by_name.setdefault(_simple(s.get("name", "")), []).append(i)

    all_names: dict[str, set[str]] = {}
    for rel, t in texts.items():
        names: set[str] = set()
        for m in _ALL.finditer(t):
            names.update(a or b for a, b in _STRING.findall(m.group(1)))
        for m in _EXPORT_NAMES.finditer(t):
            names.update(x.strip().split(" as ")[0].strip() for x in m.group(1).split(","))
        if rel.endswith("__init__.py"):
            for m in re.finditer(r"from\s+[.\w]+\s+import\s+\(?([^)\n]+)", t):
                names.update(x.strip().split(" as ")[-1].strip() for x in m.group(1).split(","))
        all_names[rel] = {n for n in names if n}

    string_names: set[str] = set()
    for t in texts.values():
        for a, b in _STRING.findall(t):
            lit = a or b
            if _IDENT.fullmatch(lit):
                string_names.add(lit)

    # Per-file occupied line ranges, for module-level (outside any symbol) references.
    ranges: dict[str, list[tuple[int, int]]] = {}
    for s in syms:
        ranges.setdefault(str(s.get("file") or ""), []).append((int(s.get("start_line") or 0), int(s.get("end_line") or 0)))

    roots: dict[int, str] = {}
    bodies: list[set[str]] = []
    for i, s in enumerate(syms):
        rel = str(s.get("file") or "")
        lines = lines_by_file.get(rel, [])
        a, b = int(s.get("start_line") or 1), int(s.get("end_line") or 1)
        bodies.append(set(_IDENT.findall("\n".join(lines[a - 1:b]))) - {_simple(s.get("name", ""))})
        name = _simple(s.get("name", ""))
        if is_test_path(rel):
            if include_tests:
                roots[i] = "test"
            continue
        if _decorated(ctx, s, lines):
            roots[i] = "decorated_handler"
        elif name in _ROOT_NAMES:
            roots[i] = "entry_name"
        else:
            kind = _exported(s, rel, texts.get(rel, ""), lines, name, all_names)
            if kind:
                roots[i] = f"exported_api:{kind}"
    # Module-level references: identifiers on lines no symbol covers (registrations, __main__ guards).
    for rel, lines in lines_by_file.items():
        if is_test_path(rel) and not include_tests:
            continue
        occupied = ranges.get(rel, [])
        for n, line in enumerate(lines, 1):
            if any(a <= n <= b for a, b in occupied) or not line.strip() or line.lstrip().startswith(("#", "//", "import ", "from ")):
                continue
            for ident in _IDENT.findall(line):
                for j in by_name.get(ident, ()):
                    roots.setdefault(j, "module_level_reference")

    reached: set[int] = set(roots)
    queue = deque(roots)
    while queue:
        cur = queue.popleft()
        for ident in bodies[cur]:
            for j in by_name.get(ident, ()):
                if j not in reached:
                    reached.add(j)
                    queue.append(j)

    unreachable, unknown = [], []
    for i, s in enumerate(syms):
        if i in reached:
            continue
        name = _simple(s.get("name", ""))
        rel = str(s.get("file") or "")
        if len(name) < 2 or (not include_tests and is_test_path(rel)) or name.lower().startswith("test"):
            continue
        why = _unfindable_reason(s, name)
        if why:
            unknown.append({"id": s.get("id"), "reason": why})
            continue
        if name in string_names:
            unknown.append({"id": s.get("id"), "reason": "name_appears_in_string_literal (possible dispatch/registry)"})
            continue
        dynamic = bool(_DYNAMIC.search(texts.get(rel, "")))
        unreachable.append({"id": s.get("id"), "kind": s.get("kind"), "start_line": s.get("start_line"),
                            "end_line": s.get("end_line"), "evidence_class": "unreachable_from_roots",
                            "confidence": "low" if dynamic else "medium",
                            **({"caveat": "file uses dynamic lookup (getattr/importlib/eval)"} if dynamic else {})})
    kinds: dict[str, int] = {}
    for v in roots.values():
        k = v.split(":")[0]
        kinds[k] = kinds.get(k, 0) + 1
    unreachable.sort(key=lambda d: str(d["id"]))
    unknown.sort(key=lambda d: str(d["id"]))
    return {"roots": {"count": len(roots), "by_kind": dict(sorted(kinds.items()))}, "reachable": len(reached),
            "unreachable": unreachable, "unknown": unknown, "analyzed_symbols": len(syms),
            "truncated": len(ctx.symbols) > max_symbols,
            "limitations": "Candidates, not proof: reachability is name-based over an over-approximated graph. Dynamic dispatch, "
                           "reflection, registries, generated code and callers outside the index are not seen; names that "
                           "cannot be found by name are reported as unknown, never as dead or safe."}


def classify_symbol(ctx: Any, name: str) -> dict[str, Any]:
    """Cheap per-name check used by delete-safety: root kind or unknown reason for `name`'s definitions."""
    from runtime import index_mcp

    out: dict[str, Any] = {}
    defs = ctx.defs_named(name)
    for s in defs:
        rel = str(s.get("file") or "")
        lines = (ctx.text(rel) or "").splitlines()
        why = _unfindable_reason(s, name)
        if why:
            return {"class": "unknown", "reason": why}
        if index_mcp._is_test_path(rel):
            continue
        if _decorated(ctx, s, lines):
            out = {"class": "root", "reason": "decorated_handler"}
        elif name in _ROOT_NAMES and not out:
            out = {"class": "root", "reason": "entry_name"}
        else:
            text = ctx.text(rel) or ""
            all_names = {rel: {a or b for m in _ALL.finditer(text) for a, b in _STRING.findall(m.group(1))}}
            kind = _exported(s, rel, text, lines, name, all_names)
            if kind and not out:
                out = {"class": "root", "reason": f"exported_api:{kind}"}
    return out
