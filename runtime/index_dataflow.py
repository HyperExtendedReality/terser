"""Bounded Python-first dataflow / taint queries with line provenance. Backlog item 269.

A conservative, name-based approximation (no alias analysis, no real call graph):

* sources: configurable dotted calls/attributes (``input``, ``os.environ``, ``request.*`` ...)
  or explicit tainted parameters (``source_params``),
* propagation: assignments, augmented assignments, loops, ``with``, attribute stores,
  expression composition, and calls into uniquely resolvable repo functions (argument -> parameter,
  return -> result) up to ``max_depth``,
* unresolved hops: calls the analysis cannot follow (unknown/ambiguous callee, depth cap) are recorded
  as ``kind="unresolved"`` hops and propagate taint conservatively,
* sinks: configurable dotted call names; sanitizers (``int``, ``shlex.quote`` ...) stop propagation.

A result with no paths is NEVER proof of safety: ``status`` is ``unknown`` whenever coverage was
incomplete (unresolved hops, non-Python files, parse failures, caps hit).
"""
from __future__ import annotations

import ast
from typing import Any

DEFAULT_SOURCES = ("input", "os.getenv", "os.environ", "os.environ.get", "sys.argv", "sys.stdin.read",
                   "sys.stdin.readline", "request.args", "request.form", "request.json", "request.data",
                   "request.values", "request.GET", "request.POST", "request.headers", "request.cookies")
DEFAULT_SINKS = {
    "eval": "code-exec", "exec": "code-exec", "compile": "code-exec", "os.system": "shell", "os.popen": "shell",
    "subprocess.run": "shell", "subprocess.call": "shell", "subprocess.check_output": "shell",
    "subprocess.Popen": "shell", "pickle.loads": "deserialize", "yaml.load": "deserialize",
    "marshal.loads": "deserialize", "open": "file-path", "execute": "sql", "executemany": "sql",
}
DEFAULT_SANITIZERS = ("int", "float", "bool", "len", "shlex.quote", "html.escape", "re.escape", "os.path.basename",
                      "uuid.UUID")
MAX_FILES = 300
MAX_FILE_BYTES = 400_000
MAX_STEPS = 200_000
MAX_PATH_HOPS = 40


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else ""
    return ""


class _Analyzer:
    def __init__(self, files: dict[str, str], sources, sinks, sanitizers, source_params, max_depth, max_paths):
        self.sources = tuple(sources)
        self.sinks = dict(sinks)
        self.sanitizers = set(sanitizers)
        self.source_params = set(source_params)
        self.max_depth = max_depth
        self.max_paths = max_paths
        self.funcs: dict[str, list[tuple[str, ast.AST]]] = {}
        self.trees: dict[str, ast.Module] = {}
        self.cov = {"files_parsed": 0, "skipped_unsupported_language": 0, "skipped_unparsable": 0,
                    "skipped_oversized": 0, "file_cap_hit": False, "unresolved_hops": 0,
                    "depth_limit_hits": 0, "step_cap_hit": False, "nested_defs_not_followed": 0}
        self.findings: dict[tuple, dict[str, Any]] = {}
        self.steps = 0
        self.stack: list[tuple[str, int]] = []
        self.full = False
        for rel in sorted(files):
            if not rel.endswith(".py"):
                self.cov["skipped_unsupported_language"] += 1
                continue
            if self.cov["files_parsed"] >= MAX_FILES:
                self.cov["file_cap_hit"] = True
                break
            text = files[rel]
            if text is None or len(text) > MAX_FILE_BYTES:
                self.cov["skipped_oversized"] += 1
                continue
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError, RecursionError):
                self.cov["skipped_unparsable"] += 1
                continue
            self.trees[rel] = tree
            self.cov["files_parsed"] += 1
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.funcs.setdefault(node.name, []).append((rel, node))

    # -- helpers
    def _is_source(self, name: str) -> bool:
        return bool(name) and any(name == s or name.startswith(s + ".") for s in self.sources)

    def _sink_kind(self, name: str) -> str | None:
        if name in self.sinks:
            return self.sinks[name]
        tail = name.rsplit(".", 1)[-1]
        if "." in name and tail in self.sinks and tail in ("execute", "executemany"):
            return self.sinks[tail]
        return None

    @staticmethod
    def _hop(rel: str, line: int, kind: str, detail: str) -> dict[str, Any]:
        return {"file": rel, "line": line, "kind": kind, "detail": detail[:80]}

    def _extend(self, path: list[dict], hop: dict) -> list[dict]:
        return (path + [hop])[-MAX_PATH_HOPS:]

    # -- expression evaluation: returns taint path (list of hops) or None
    def ev(self, node: ast.AST | None, env: dict[str, list], rel: str, depth: int) -> list | None:
        if node is None:
            return None
        self.steps += 1
        if self.steps > MAX_STEPS:
            self.cov["step_cap_hit"] = True
            return None
        if isinstance(node, ast.Constant):
            return None
        if isinstance(node, ast.Name):
            return env.get(node.id) or (
                [self._hop(rel, node.lineno, "source", node.id)] if self._is_source(node.id) else None)
        if isinstance(node, (ast.Attribute, ast.Subscript)):
            name = _dotted(node.value if isinstance(node, ast.Subscript) else node)
            if name in env:
                return env[name]
            if self._is_source(name):
                return [self._hop(rel, node.lineno, "source", name)]
            return self.ev(node.value, env, rel, depth)
        if isinstance(node, ast.Call):
            return self._call(node, env, rel, depth)
        if isinstance(node, (ast.Lambda, ast.FunctionDef)):
            return None
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.expr_context, ast.operator, ast.boolop, ast.unaryop, ast.cmpop)):
                continue
            p = self.ev(child, env, rel, depth)
            if p:
                return p
        return None

    def _call(self, node: ast.Call, env: dict, rel: str, depth: int) -> list | None:
        name = _dotted(node.func)
        arg_paths = [self.ev(a.value if isinstance(a, ast.Starred) else a, env, rel, depth) for a in node.args]
        kw_paths = {k.arg: self.ev(k.value, env, rel, depth) for k in node.keywords}
        base = self.ev(node.func.value, env, rel, depth) if isinstance(node.func, ast.Attribute) else None
        if self._is_source(name):
            return [self._hop(rel, node.lineno, "source", name + "()")]
        if name in self.sanitizers:
            return None
        tainted = [p for p in arg_paths if p] + [p for p in kw_paths.values() if p] + ([base] if base else [])
        if not tainted:
            return None
        first = tainted[0]
        kind = self._sink_kind(name)
        if kind:
            sink = self._hop(rel, node.lineno, "sink", f"{name} ({kind})")
            origin = first[0]
            key = (origin["file"], origin["line"], rel, node.lineno)
            if key not in self.findings and len(self.findings) < self.max_paths:
                self.findings[key] = {"source": origin, "sink": sink, "sink_kind": kind,
                                      "path": self._extend(first, sink),
                                      "unresolved_hops": sum(1 for h in first if h["kind"] == "unresolved")}
            return first
        simple = name.rsplit(".", 1)[-1] if name else ""
        cands = self.funcs.get(simple, []) if simple else []
        if len(cands) == 1 and depth < self.max_depth:
            crel, fn = cands[0]
            params = [a.arg for a in fn.args.posonlyargs + fn.args.args]
            if params and params[0] in ("self", "cls") and isinstance(node.func, ast.Attribute):
                params = params[1:]
            seed: dict[str, list] = {}
            for i, p in enumerate(arg_paths):
                if p and i < len(params):
                    seed[params[i]] = self._extend(p, self._hop(rel, node.lineno, "call-arg", f"{simple}({params[i]})"))
            for k, p in kw_paths.items():
                if p and k:
                    seed[k] = self._extend(p, self._hop(rel, node.lineno, "call-arg", f"{simple}({k}=)"))
            if not seed:  # taint reached only via *args/**kwargs/receiver
                return self._unresolved(first, rel, node, f"{name}: tainted receiver or variadic argument")
            ret = self.analyze(crel, fn, seed, depth + 1)
            return self._extend(ret, self._hop(rel, node.lineno, "call-return", f"{simple}() result")) if ret else None
        if len(cands) == 1:
            self.cov["depth_limit_hits"] += 1
            return self._unresolved(first, rel, node, f"{name}: depth limit {self.max_depth}")
        reason = "ambiguous callee" if cands else "callee not in index"
        return self._unresolved(first, rel, node, f"{name or '<dynamic call>'}: {reason}")

    def _unresolved(self, path: list, rel: str, node: ast.AST, detail: str) -> list:
        self.cov["unresolved_hops"] += 1
        return self._extend(path, self._hop(rel, getattr(node, "lineno", 0), "unresolved", detail))

    # -- statements
    def analyze(self, rel: str, fn: ast.AST, seed: dict[str, list], depth: int) -> list | None:
        key = (rel, fn.lineno)
        if key in self.stack:
            self.cov["unresolved_hops"] += 1  # recursion not followed
            return None
        self.stack.append(key)
        env = dict(seed)
        for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs:
            if a.arg in self.source_params and a.arg not in env:
                env[a.arg] = [self._hop(rel, fn.lineno, "source", f"parameter {a.arg}")]
        returns: list[list] = []
        try:
            self._block(fn.body, env, rel, depth, returns, True)
        finally:
            self.stack.pop()
        return returns[0] if returns else None

    def _bind(self, target: ast.AST, path: list | None, env: dict, rel: str, top: bool, label: str) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            for t in target.elts:
                self._bind(t, path, env, rel, top, label)
            return
        if isinstance(target, ast.Starred):
            target = target.value
        name = _dotted(target.value if isinstance(target, ast.Subscript) else target)
        if not name:
            return
        if path:
            env[name] = self._extend(path, self._hop(rel, getattr(target, "lineno", 0), label, name))
        elif top and name in env:
            del env[name]

    def _block(self, body, env, rel, depth, returns, top) -> None:
        for st in body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if self.stack:  # module-level defs are analysed as entries; only nested ones are skipped
                    self.cov["nested_defs_not_followed"] += 1
                continue
            if isinstance(st, ast.Assign):
                p = self.ev(st.value, env, rel, depth)
                for t in st.targets:
                    self._bind(t, p, env, rel, top, "assign")
            elif isinstance(st, ast.AnnAssign):
                self._bind(st.target, self.ev(st.value, env, rel, depth), env, rel, top, "assign")
            elif isinstance(st, ast.AugAssign):
                p = self.ev(st.value, env, rel, depth) or self.ev(st.target, env, rel, depth)
                self._bind(st.target, p, env, rel, False, "assign")
            elif isinstance(st, (ast.For, ast.AsyncFor)):
                self._bind(st.target, self.ev(st.iter, env, rel, depth), env, rel, False, "iterate")
                self._block(st.body + st.orelse, env, rel, depth, returns, False)
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                for item in st.items:
                    p = self.ev(item.context_expr, env, rel, depth)
                    if item.optional_vars is not None:
                        self._bind(item.optional_vars, p, env, rel, False, "with")
                self._block(st.body, env, rel, depth, returns, False)
            elif isinstance(st, (ast.If, ast.While)):
                self.ev(st.test, env, rel, depth)
                self._block(st.body + st.orelse, env, rel, depth, returns, False)
            elif isinstance(st, ast.Try):
                self._block(st.body, env, rel, depth, returns, False)
                for h in st.handlers:
                    self._block(h.body, env, rel, depth, returns, False)
                self._block(st.orelse + st.finalbody, env, rel, depth, returns, False)
            elif isinstance(st, ast.Return):
                p = self.ev(st.value, env, rel, depth)
                if p:
                    returns.append(p)
            elif isinstance(st, ast.Expr):
                p = self.ev(st.value, env, rel, depth)
                if p and isinstance(st.value, (ast.Yield, ast.YieldFrom)):
                    returns.append(p)
            else:
                for child in ast.iter_child_nodes(st):
                    if isinstance(child, ast.expr):
                        self.ev(child, env, rel, depth)


def trace_dataflow(files: dict[str, str], *, sources=DEFAULT_SOURCES, sinks: dict[str, str] | None = None,
                   sanitizers=DEFAULT_SANITIZERS, source_params=(), entry: str | None = None,
                   max_depth: int = 3, max_paths: int = 50) -> dict[str, Any]:
    """Find source->sink flows. ``entry`` restricts the analysis to functions with that simple name."""
    max_depth = max(0, min(6, int(max_depth)))
    max_paths = max(1, min(200, int(max_paths)))
    an = _Analyzer(files, sources, sinks or DEFAULT_SINKS, sanitizers, source_params, max_depth, max_paths)
    entries = [(rel, fn) for name, defs in sorted(an.funcs.items()) if entry in (None, name) for rel, fn in sorted(defs, key=lambda d: (d[0], d[1].lineno))]
    if entry and not entries:
        return {"error": f"No Python function named `{entry}` in the indexed files."}
    for rel, fn in entries:
        an.analyze(rel, fn, {}, 0)
    # module-level code of each file
    if entry is None:
        for rel, tree in sorted(an.trees.items()):
            an._block(tree.body, {}, rel, 0, [], True)
    paths = sorted(an.findings.values(), key=lambda f: (f["sink"]["file"], f["sink"]["line"], f["source"]["file"], f["source"]["line"]))
    cov = an.cov
    incomplete = [k for k in ("skipped_unsupported_language", "skipped_unparsable", "skipped_oversized",
                              "unresolved_hops", "depth_limit_hits", "nested_defs_not_followed")
                  if cov[k]] + [k for k in ("file_cap_hit", "step_cap_hit") if cov[k]]
    if len(an.findings) >= max_paths:
        incomplete.append("max_paths_hit")
    status = "paths_found" if paths else ("unknown" if incomplete else "no_path_found_in_scanned_code")
    return {
        "status": status, "paths": paths, "coverage": cov, "incomplete_because": incomplete,
        "proof_of_safety": False,
        "label": "heuristic: name-based taint approximation over the Python AST; unresolved hops propagate taint "
                 "conservatively. A missing path is not proof of safety, and `unknown` means coverage was incomplete.",
    }
