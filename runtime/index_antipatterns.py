"""Typed anti-pattern presets (Python-first, ``ast`` based). Backlog item 242.

Pure functions over ``{rel: source_text}``. Results are *heuristic*: every finding
carries ``heuristic: True``, a severity and the preset name. Hardcoded-secret
findings never include the secret value (``REDACTED`` plus the value length).
Non-Python files are reported as ``skipped_unsupported`` rather than "clean".
"""
from __future__ import annotations

import ast
import re
from typing import Any, Iterable

PRESETS: dict[str, str] = {
    "swallowed_exception": "except blocks that silently discard the error (pass/continue/return None)",
    "eval_exec": "eval()/exec() calls; severity is higher when the argument is not a literal",
    "hardcoded_secret": "string literals assigned to secret-like names or matching known token shapes (value redacted)",
    "deep_nesting": "functions whose control-flow nesting exceeds a threshold",
    "god_function": "functions that are very long, branch-heavy or take many parameters",
}
DEFAULTS = {"max_files": 400, "max_file_bytes": 400_000, "max_findings": 200, "nesting_threshold": 5,
            "god_lines": 100, "god_branches": 25, "god_params": 8}
_SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
_SECRET_NAME = re.compile(r"(pass(word|wd)?|secret|api[_-]?key|apikey|token|private[_-]?key|access[_-]?key|auth[_-]?key)", re.I)
_PLACEHOLDER = re.compile(r"(example|changeme|change_me|xxx|dummy|placeholder|your[_-]|<.*>|\$\{|%\(|\{\{|todo|test|fake|none|null)", re.I)
_TOKEN_SHAPES = (
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
)
_NESTING = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith)
_BRANCH = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.BoolOp, ast.IfExp, ast.comprehension)


def _finding(rel: str, line: int, preset: str, severity: str, message: str, **extra: Any) -> dict[str, Any]:
    out = {"file": rel, "line": line, "preset": preset, "severity": severity,
           "message": message, "heuristic": True}
    out.update(extra)
    return out


def _is_swallow(handler: ast.ExceptHandler) -> bool:
    body = [n for n in handler.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                                            and isinstance(n.value.value, str))]
    if not body:
        return True
    if len(body) != 1:
        return False
    node = body[0]
    if isinstance(node, (ast.Pass, ast.Continue)):
        return True
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and node.value.value is Ellipsis:
        return True
    return isinstance(node, ast.Return) and (node.value is None or (
        isinstance(node.value, ast.Constant) and node.value.value is None))


def _max_depth(node: ast.AST, depth: int = 0) -> int:
    best = depth
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        best = max(best, _max_depth(child, depth + (1 if isinstance(child, _NESTING) else 0)))
    return best


def _secret_literal(value: str) -> bool:
    v = value.strip()
    return len(v) >= 8 and not _PLACEHOLDER.search(v) and " " not in v


def _secret_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
        return node.slice.value
    return ""


def scan_python(rel: str, text: str, presets: Iterable[str], opts: dict[str, int]) -> list[dict[str, Any]]:
    """Findings for one Python source. Raises SyntaxError for unparsable input."""
    tree = ast.parse(text)
    want = set(presets)
    out: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if "swallowed_exception" in want and isinstance(node, ast.ExceptHandler) and _is_swallow(node):
            bare = node.type is None
            broad = isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")
            out.append(_finding(rel, node.lineno, "swallowed_exception", "high" if bare else "medium" if broad else "low",
                                "bare except discards the error" if bare else "except block discards the error",
                                exception="" if bare else ast.unparse(node.type)[:60]))
        if "eval_exec" in want and isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id in ("eval", "exec"):
            literal = bool(node.args) and isinstance(node.args[0], ast.Constant)
            out.append(_finding(rel, node.lineno, "eval_exec", "low" if literal else "high",
                                f"{node.func.id}() with {'a literal' if literal else 'a non-literal'} argument"))
        if "hardcoded_secret" in want:
            pairs: list[tuple[str, ast.AST | None]] = []
            if isinstance(node, ast.Assign):
                pairs = [(_secret_name(t), node.value) for t in node.targets]
            elif isinstance(node, ast.AnnAssign):
                pairs = [(_secret_name(node.target), node.value)]
            elif isinstance(node, ast.Dict):
                pairs = [(_secret_name(k) if isinstance(k, ast.Constant) is False else str(k.value), v)
                         for k, v in zip(node.keys, node.values) if k is not None]
            elif isinstance(node, ast.keyword) and node.arg:
                pairs = [(node.arg, node.value)]
            for name, value in pairs:
                if name and _SECRET_NAME.search(name) and isinstance(value, ast.Constant) \
                        and isinstance(value.value, str) and _secret_literal(value.value):
                    out.append(_finding(rel, getattr(value, "lineno", getattr(node, "lineno", 0)), "hardcoded_secret", "high",
                                        f"literal assigned to secret-like name `{name[:40]}`",
                                        value="REDACTED", value_length=len(value.value)))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if "deep_nesting" in want:
                depth = _max_depth(node)
                if depth > opts["nesting_threshold"]:
                    out.append(_finding(rel, node.lineno, "deep_nesting", "high" if depth > opts["nesting_threshold"] + 2 else "medium",
                                        f"nesting depth {depth} in `{node.name}`", symbol=node.name, depth=depth))
            if "god_function" in want:
                lines = (node.end_lineno or node.lineno) - node.lineno + 1
                branches = sum(isinstance(n, _BRANCH) for n in ast.walk(node))
                params = len(node.args.args) + len(node.args.kwonlyargs) + len(node.args.posonlyargs)
                reasons = []
                if lines > opts["god_lines"]:
                    reasons.append(f"{lines} lines")
                if branches > opts["god_branches"]:
                    reasons.append(f"{branches} branches")
                if params > opts["god_params"]:
                    reasons.append(f"{params} parameters")
                if reasons:
                    out.append(_finding(rel, node.lineno, "god_function", "medium" if len(reasons) == 1 else "high",
                                        f"`{node.name}`: " + ", ".join(reasons), symbol=node.name,
                                        lines=lines, branches=branches, params=params))
    if "hardcoded_secret" in want:
        seen = {(f["line"]) for f in out if f["preset"] == "hardcoded_secret"}
        for no, line in enumerate(text.splitlines(), start=1):
            if no not in seen and any(p.search(line) for p in _TOKEN_SHAPES):
                out.append(_finding(rel, no, "hardcoded_secret", "high", "text matches a known credential shape",
                                    value="REDACTED"))
    return out


def find_antipatterns(files: dict[str, str], presets: list[str] | None = None, **limits: int) -> dict[str, Any]:
    """Scan ``files`` (rel -> text). Deterministic, bounded, labelled heuristic."""
    chosen = [p for p in (presets or list(PRESETS)) if p in PRESETS]
    unknown = [p for p in (presets or []) if p not in PRESETS]
    if presets and not chosen:
        return {"error": f"Unknown preset(s) {unknown}. Available: {sorted(PRESETS)}"}
    opts = {**DEFAULTS, **{k: int(v) for k, v in limits.items() if k in DEFAULTS and v is not None}}
    findings: list[dict[str, Any]] = []
    scanned = unparsable = oversized = unsupported = 0
    capped_files = False
    for rel in sorted(files):
        if not rel.endswith(".py"):
            unsupported += 1
            continue
        if scanned >= opts["max_files"]:
            capped_files = True
            break
        text = files[rel]
        if text is None:
            unparsable += 1
            continue
        if len(text.encode("utf-8", "replace")) > opts["max_file_bytes"]:
            oversized += 1
            continue
        scanned += 1
        try:
            findings.extend(scan_python(rel, text, chosen, opts))
        except (SyntaxError, ValueError, RecursionError):
            unparsable += 1
    findings.sort(key=lambda f: (_SEVERITY_ORDER[f["severity"]], f["file"], f["line"], f["preset"]))
    truncated = len(findings) > opts["max_findings"]
    by_preset: dict[str, int] = {}
    for f in findings:
        by_preset[f["preset"]] = by_preset.get(f["preset"], 0) + 1
    return {
        "presets": chosen, "unknown_presets": unknown, "findings": findings[:opts["max_findings"]],
        "counts": by_preset, "truncated": truncated or capped_files,
        "coverage": {"files_scanned": scanned, "skipped_unsupported_language": unsupported,
                     "skipped_unparsable": unparsable, "skipped_oversized": oversized,
                     "file_cap_hit": capped_files},
        "label": "heuristic: pattern presets over the Python AST; not a security audit. "
                 "Zero findings means none matched in scanned files, and non-Python/unparsable files are unknown.",
    }
