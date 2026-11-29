"""Keystone-protected Shannon-entropy pruning and AST salience truncation."""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

_KEYSTONE_RE = re.compile(
    r"(?:"
    r"^\s*(?:async\s+)?(?:def|class|fn|pub\s+fn|func|function|export\s+(?:async\s+)?function|interface|struct|enum|trait|impl)\b"
    r"|^\s*@"
    r"|^\s*(?:if|elif|else|for|while|switch|match|case|try|except|catch|finally|with|defer|loop)\b"
    r"|^\s*(?:return|raise|throw|yield|break|continue)\b"
    r"|\b(?:must|never|unless|require|assert|invariant|panic!)\b"
    r"|(?:==|!=|<=|>=|&&|\|\||->|=>)"
    r")"
)
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+|[^\s\w]")


def is_keystone_line(line: str) -> bool:
    """True for signatures, decorators, control flow, returns/raises, operators, and constraints."""
    return bool(_KEYSTONE_RE.search(line or ""))


def shannon_line_score(line: str) -> float:
    """Normalized Shannon token entropy * log2(len(stripped) + 2)."""
    stripped = (line or "").strip()
    if not stripped:
        return 0.0
    toks = _TOKEN_RE.findall(stripped)
    if not toks:
        return 0.0
    n = len(toks)
    if n == 1:
        return math.log2(len(stripped) + 2) * 0.25
    counts = Counter(toks)
    ent = -sum((c / n) * math.log2(c / n) for c in counts.values())
    max_ent = math.log2(n) if n > 1 else 1.0
    norm_ent = ent / max(1e-9, max_ent)
    return norm_ent * math.log2(len(stripped) + 2)


def _collapse_lines(lines: list[str], keep_mask: list[bool]) -> str:
    out: list[str] = []
    elided = 0
    for ln, keep in zip(lines, keep_mask):
        if keep:
            if elided:
                out.append(f"# … {elided} low-signal line(s) elided …")
                elided = 0
            out.append(ln)
        else:
            elided += 1
    if elided:
        out.append(f"# … {elided} low-signal line(s) elided …")
    return "\n".join(out)


def entropy_prune(source: str, max_lines: int) -> str:
    """Deterministically prune oversized symbol bodies while never eliding keystone lines."""
    if not source or max_lines <= 0:
        return source
    lines = source.splitlines()
    if len(lines) <= max_lines:
        return source

    keystone = [is_keystone_line(ln) for ln in lines]
    keep = list(keystone)
    kept_count = sum(1 for k in keep if k)

    # Always keep the first and last non-empty lines for closure
    if lines and not keep[0]:
        keep[0] = True
        kept_count += 1
    if len(lines) > 1 and not keep[-1]:
        keep[-1] = True
        kept_count += 1

    remaining = max(0, max_lines - kept_count)
    if remaining > 0:
        candidates = [
            (shannon_line_score(lines[i]), i)
            for i in range(len(lines))
            if not keep[i] and lines[i].strip()
        ]
        candidates.sort(key=lambda x: (-x[0], x[1]))
        for _, idx in candidates[:remaining]:
            keep[idx] = True

    return _collapse_lines(lines, keep)


_CONTROL_FLOW_NODES = frozenset({
    "if_statement", "elif_clause", "else_clause", "for_statement", "while_statement",
    "match_statement", "case_clause", "switch_statement", "try_statement", "except_clause",
    "catch_clause", "finally_clause", "with_statement", "return_statement", "raise_statement",
    "throw_statement", "yield", "function_definition", "function_declaration",
    "class_definition", "class_declaration", "method_definition", "import_statement",
    "import_from_statement", "comment",
})


def salience_truncate(source: str, language: str, max_lines: int) -> str:
    """Protect AST declarations/control-flow via tree-sitter when available, falling back to entropy_prune."""
    if not source or max_lines <= 0:
        return source
    lines = source.splitlines()
    if len(lines) <= max_lines:
        return source
    try:
        from runtime import index_mcp

        parser = index_mcp._ts_parser(language)
        if parser is not None:
            tree = parser.parse(source.encode("utf-8", errors="replace"))
            protected: set[int] = set()
            stack = [tree.root_node]
            while stack:
                node = stack.pop()
                if node.type in _CONTROL_FLOW_NODES:
                    protected.add(node.start_point[0])
                stack.extend(node.children)
            if protected:
                keep = [
                    (i in protected) or is_keystone_line(lines[i])
                    for i in range(len(lines))
                ]
                kept_count = sum(1 for k in keep if k)
                remaining = max(0, max_lines - kept_count)
                if remaining > 0:
                    candidates = [
                        (shannon_line_score(lines[i]), i)
                        for i in range(len(lines))
                        if not keep[i] and lines[i].strip()
                    ]
                    candidates.sort(key=lambda x: (-x[0], x[1]))
                    for _, idx in candidates[:remaining]:
                        keep[idx] = True
                return _collapse_lines(lines, keep)
    except Exception:
        pass
    return entropy_prune(source, max_lines)
