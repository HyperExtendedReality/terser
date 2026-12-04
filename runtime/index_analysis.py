"""Repository analysis actions for ``terser-index`` (reached through ``order``).

Every action reads the stored index plus the files on disk (and git, where noted) and
returns a compact text answer, so the agent gets a conclusion instead of raw files.

get_hotspots            Files ranked by recent churn x size (git log), the usual bug nests
get_symbol_history      Commits that touched one symbol's lines (git log -L)
get_untested_symbols    Functions/classes without a lexical name match in indexed test files
get_class_hierarchy     Ancestors and descendants of a class/interface/trait
find_implementations    Every class or impl that extends/implements a type
find_similar_symbols    Near-duplicate functions (MinHash over token shingles)
get_symbol_diff         One symbol's change between a git ref and the working tree
get_pr_risk_profile     Changed symbols scored by blast radius, test coverage, churn, size
get_layer_violations    Imports that break a declared layer order
list_workspaces         Monorepo members (npm/pnpm/yarn, Cargo, go.work, uv) with index counts
import_scip             Load a SCIP index (protobuf) for compiler-precise references

Project config: ``<repo>/.terser/config.toml`` may set

    [index]
    skip = ["generated/**", "*.pb.go"]   # never index these paths
    extensions = [".foo"]                # extra extensions (generic symbol regex)
    [analysis]
    test_globs = ["spec/**"]             # extra test-file patterns
    [[layers]]                           # top layer first; lower layers must not import higher
    name = "ui"
    paths = ["src/ui/**"]

Stdlib only. SCIP is decoded with a minimal protobuf wire reader.
"""
from __future__ import annotations

import fnmatch
import ast
import hashlib
import keyword
import math
import re
import sqlite3
from contextlib import closing
from pathlib import Path, PurePosixPath
from typing import Any

from runtime import index_graph
from runtime.index_frameworks import get_framework_routes, find_cross_repo_contracts

ANALYSIS_ACTIONS = frozenset({
    "get_hotspots", "get_symbol_history", "get_untested_symbols", "get_class_hierarchy",
    "find_implementations", "find_similar_symbols", "get_symbol_diff", "get_pr_risk_profile",
    "get_layer_violations", "list_workspaces", "import_scip", "preview_rename", "get_framework_routes", "find_cross_repo_contracts",
}) | index_graph.ACTIONS.keys()

_CALLABLE_KINDS = frozenset({
    "function", "def", "fn", "func", "method", "class", "struct", "interface", "trait", "enum",
    "defp", "proc", "sub", "subroutine", "procedure", "contract", "macro",
})
_CLASS_KINDS = frozenset({"class", "interface", "struct", "trait", "impl", "protocol", "record", "object", "contract", "type"})
_TOKEN_RE = re.compile(r"[A-Za-z_$][\w$]*|\d+(?:\.\d+)?|\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|==|!=|<=|>=|->|=>|&&|\|\||[^\s\w]")
_STR_TOKEN_RE = re.compile(r"^[\"']")
_NUM_TOKEN_RE = re.compile(r"^\d")
_MINHASH_N = 32
_BANDS = 8
_ROWS = _MINHASH_N // _BANDS
_MERSENNE = (1 << 61) - 1

_cfg_cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


def _python_decorators(root: Path, rel: str) -> dict[tuple[int, str], tuple[list[str], bool]] | None:
    """Read bounded Python decorator syntax; None means evidence is unavailable."""
    if not rel.endswith('.py'):
        return None
    try:
        base = root.resolve()
        path = (base / rel).resolve()
        if not path.is_relative_to(base) or path.stat().st_size > 1_000_000:
            return None
        with path.open('rb') as stream:
            data = stream.read(1_000_001)
        if len(data) > 1_000_000:
            return None
        tree = ast.parse(data)
    except (OSError, ValueError, SyntaxError, UnicodeError, RecursionError, MemoryError):
        return None
    result = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        names = []
        complete = True
        for dec in node.decorator_list:
            expr = dec.func if isinstance(dec, ast.Call) else dec
            parts = []
            while isinstance(expr, ast.Attribute):
                parts.append(expr.attr)
                expr = expr.value
            if isinstance(expr, ast.Name):
                names.append('.'.join([expr.id, *reversed(parts)]))
            else:
                complete = False
        result[(node.lineno, node.name)] = (names, complete)
    return result


_ANNOTATION_EXTS = {'.js': 'at', '.jsx': 'at', '.ts': 'at', '.tsx': 'at', '.mjs': 'at', '.java': 'at',
                    '.kt': 'at', '.scala': 'at', '.swift': 'at', '.rs': 'rust', '.cs': 'cs'}
_AT_RE = re.compile(r"^@([A-Za-z_$][\w$.]*)")
_RUST_ATTR_RE = re.compile(r"^#!?\[\s*([A-Za-z_][\w:]*)")
_CS_ATTR_RE = re.compile(r"^\[\s*([A-Za-z_][\w.]*)")


def _source_decorators(root: Path, rel: str, start_line: Any) -> tuple[list[str], bool] | None:
    """Bounded line scan for annotation-style decorators above a symbol (JS/TS, Java, Kotlin, Rust, C#...).

    Returns (names, complete) or None when evidence is unavailable. Complete is False when the
    declaration line itself carries an inline annotation or a line could not be parsed.
    """
    kind = _ANNOTATION_EXTS.get(Path(rel).suffix.lower())
    if kind is None or not isinstance(start_line, int) or start_line < 1:
        return None
    try:
        base = root.resolve()
        path = (base / rel).resolve()
        if not path.is_relative_to(base) or path.stat().st_size > 1_000_000:
            return None
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
    except (OSError, ValueError):
        return None
    if start_line > len(lines):
        return None
    rx = {'at': _AT_RE, 'rust': _RUST_ATTR_RE, 'cs': _CS_ATTR_RE}[kind]
    names: list[str] = []
    complete = rx.match(lines[start_line - 1].strip()) is None
    i = start_line - 2
    scanned = 0
    while i >= 0 and scanned < 32:
        text = lines[i].strip()
        scanned += 1
        i -= 1
        if not text or text.startswith(('//', '/*', '*', '#!')) and not rx.match(text):
            if not text:
                break
            continue
        m = rx.match(text)
        if m is None:
            if text.startswith((')', ',', '}', ']')) or text.endswith(('(', ',')):
                complete = False  # multi-line annotation arguments: names above may be missed
                continue
            break
        names.append(m.group(1))
    names.reverse()
    return names, complete


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def project_config(root: str | Path) -> dict[str, Any]:
    """Parsed ``<root>/.terser/config.toml`` (empty dict when absent or invalid)."""
    p = Path(root) / ".terser" / "config.toml"
    try:
        st = p.stat()
    except OSError:
        return {}
    key = (st.st_mtime_ns, st.st_size)
    hit = _cfg_cache.get(str(p))
    if hit and hit[0] == key:
        return hit[1]
    try:
        from runtime import user_filters

        data = user_filters.parse_toml(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    _cfg_cache[str(p)] = (key, data)
    return data


def index_rules(root: str | Path) -> tuple[list[str], set[str]]:
    """(skip globs, extra extensions) from the project config."""
    idx = project_config(root).get("index") or {}
    if not isinstance(idx, dict):
        return [], set()
    skip = [str(g) for g in idx.get("skip") or [] if str(g).strip()]
    exts = {e if str(e).startswith(".") else "." + str(e) for e in idx.get("extensions") or [] if str(e).strip()}
    return skip, {e.lower() for e in exts}


def glob_match(rel: str, pattern: str) -> bool:
    pat = pattern.lstrip("/")
    if fnmatch.fnmatchcase(rel, pat):
        return True
    if pat.endswith("/**") and (rel == pat[:-3] or rel.startswith(pat[:-3] + "/")):
        return True
    if pat.startswith("**/") and fnmatch.fnmatchcase(rel, pat[3:]):
        return True
    return "/" not in pat and fnmatch.fnmatchcase(rel.rsplit("/", 1)[-1], pat)


def _ctx(args: dict[str, Any], env: dict[str, str] | None) -> Any:
    from runtime import index_mcp

    return index_mcp._graph_ctx(args, env)


def _is_test(rel: str, extra_globs: list[str]) -> bool:
    from runtime import index_mcp

    return index_mcp._is_test_path(rel) or any(glob_match(rel, g) for g in extra_globs)


def _test_globs(ctx: Any) -> list[str]:
    an = project_config(ctx.root).get("analysis") or {}
    return [str(g) for g in (an.get("test_globs") or [])] if isinstance(an, dict) else []


def _body(ctx: Any, sym: dict[str, Any]) -> str:
    text = ctx.text(str(sym.get("file") or "")) or ""
    lines = text.splitlines()
    s, e = int(sym.get("start_line") or 1), int(sym.get("end_line") or 1)
    return "\n".join(lines[s - 1:e])


def _git(root: Path, argv: list[str], timeout: int = 20) -> str | None:
    import subprocess

    from runtime.config import no_window_kwargs

    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *argv], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, stdin=subprocess.DEVNULL, **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _find_symbol(ctx: Any, ref: str) -> dict[str, Any] | None:
    from runtime import index_mcp

    exact_id = [s for s in ctx.symbols if s.get("id") == ref]
    if len(exact_id) == 1:
        return exact_id[0]
    qualified = [s for s in ctx.symbols if s.get("qualified_name") == ref]
    name = index_mcp._simple_name(ref)
    named = exact_id or qualified or (ctx.defs_named(name) if name else [])
    if len(named) > 1:
        candidates = sorted(str(s.get("id") or s.get("qualified_name") or s.get("file")) for s in named)
        raise ValueError(f"Ambiguous symbol `{ref}`; use an exact symbol ID: "
                         + ", ".join(candidates[:20]) + (" (more omitted)" if len(candidates) > 20 else ""))
    return named[0] if named else None


def _churn(ctx: Any, days: int) -> dict[str, int]:
    out = _git(ctx.root, ["log", f"--since={int(days)}.days", "--no-merges", "--name-only", "--format=%x00", "--relative"])
    counts: dict[str, int] = {}
    if not out:
        return counts
    for chunk in out.split("\0"):
        for rel in {ln.strip() for ln in chunk.splitlines() if ln.strip()}:
            counts[rel] = counts.get(rel, 0) + 1
    return counts


def _test_words(ctx: Any) -> set[str]:
    from runtime import index_mcp

    globs = _test_globs(ctx)
    words: set[str] = set()
    for rel in ctx.files:
        if _is_test(rel, globs):
            words.update(index_mcp._IDENT_RE.findall(ctx.text(rel) or ""))
    return words


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def get_hotspots(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    days = max(1, min(3650, int(args.get("days") or 90)))
    limit = max(1, min(100, int(args.get("limit") or 20)))
    churn = _churn(ctx, days)
    if not churn:
        return {"error": "No git history in the window (not a git repo, or no commits)."}
    sym_count: dict[str, int] = {}
    for s in ctx.symbols:
        sym_count[str(s.get("file"))] = sym_count.get(str(s.get("file")), 0) + 1
    rows = []
    indexed = set(ctx.files)
    for rel, n in churn.items():
        if rel not in indexed:
            continue
        loc = len((ctx.text(rel) or "").splitlines())
        score = n * (1 + math.log2(1 + loc)) * (1 + math.log2(1 + sym_count.get(rel, 0)) / 4)
        rows.append({"file": rel, "commits": n, "lines": loc, "symbols": sym_count.get(rel, 0), "score": round(score, 1)})
    rows.sort(key=lambda r: (-r["score"], r["file"]))
    return {"hotspots": rows[:limit], "days": days}


def get_symbol_history(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    sym = _find_symbol(ctx, str(args.get("symbol") or args.get("symbol_id") or ""))
    if sym is None:
        return {"error": "Symbol not found; pass `symbol` (name or id)."}
    limit = max(1, min(50, int(args.get("limit") or 10)))
    rng = f"{int(sym['start_line'])},{int(sym['end_line'])}:{sym['file']}"
    out = _git(ctx.root, ["log", f"-L{rng}", "--no-patch", f"-n{limit}", "--format=%h %ad %an: %s", "--date=short"], timeout=30)
    if out is None:
        return {"error": "`git log -L` failed (not a git repo, or the file is untracked)."}
    commits = [ln for ln in out.splitlines() if re.match(r"^[0-9a-f]{6,} ", ln)]
    return {"symbol": sym["id"], "commits": commits}


def _code_identifiers(rel: str, text: str) -> set[str]:
    """Identifiers in code positions only (Python via tokenize; others by stripping comments/strings)."""
    if rel.endswith(".py"):
        import io
        import tokenize

        try:
            return {t.string for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type == tokenize.NAME}
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
    pattern = r"/\*.*?\*/|//[^\n]*|#[^\n]*|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'"
    return set(re.findall(r"[A-Za-z_$][\w$]*", re.sub(pattern, " ", text, flags=re.S)))


def _coverage_lookup(ctx: Any, raw: Any) -> dict[str, Any] | None:
    """Optional LCOV/Cobertura import (never runs tests).  Returns per-file line hits or an error."""
    if not raw:
        return None
    path = Path(str(raw))
    if not path.is_absolute():
        path = Path(ctx.root) / path
    try:
        root = Path(ctx.root).resolve()
        hits: dict[str, dict[int, int]] = {}
        for source, number, count in index_graph._coverage_rows(path):
            sp = Path(source.replace("\\", "/"))
            try:
                key = sp.resolve().relative_to(root).as_posix() if sp.is_absolute() else sp.as_posix()
            except ValueError:
                continue
            per = hits.setdefault(key, {})
            per[number] = max(count, per.get(number, 0))
        report_mtime = path.stat().st_mtime
        stale = any((root / f).is_file() and (root / f).stat().st_mtime > report_mtime for f in hits)
        return {"path": str(path), "hits": hits, "stale": stale}
    except Exception as exc:
        return {"error": f"could not read coverage report: {type(exc).__name__}"}


def _coverage_verdict(cov: dict[str, Any], rel: str, sym: dict[str, Any]) -> str:
    per = cov["hits"].get(rel)
    if not per:
        return "no_data"
    lo = int(sym.get("start_line") or 0)
    hi = int(sym.get("end_line") or lo)
    lines = [n for n in per if lo <= n <= hi]
    if not lines:
        return "no_data"
    return ("covered" if any(per[n] > 0 for n in lines) else "uncovered") + ("_stale_report" if cov["stale"] else "")


def get_untested_symbols(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from runtime import index_mcp

    include_private = args.get("include_private") is True
    limit = max(1, min(500, int(args.get("limit") or 80)))
    globs = _test_globs(ctx)
    test_files = sorted(rel for rel in ctx.files if _is_test(rel, globs))
    if not test_files:
        return {"error": "No test files found in the index (test_*.py, *_test.go, *.spec.ts, tests/ ...)."}
    words: set[str] = set()
    unavailable: list[str] = []
    for rel in test_files:
        content = ctx.text(rel)
        if content is None:
            unavailable.append(rel)
        else:
            words.update(index_mcp._IDENT_RE.findall(content))
    code_words: set[str] = set()
    for rel in test_files:
        content = ctx.text(rel)
        if content is not None:
            code_words.update(_code_identifiers(rel, content))
    name_counts: dict[str, int] = {}
    for s in ctx.symbols:
        n = index_mcp._simple_name(str(s.get("name") or ""))
        name_counts[n] = name_counts.get(n, 0) + 1
    cov = _coverage_lookup(ctx, args.get("coverage_path"))
    mention_only: list[str] = []
    cov_rows: list[str] = []
    total = untested = 0
    by_file: dict[str, list[str]] = {}
    for s in ctx.symbols:
        rel = str(s.get("file") or "")
        if _is_test(rel, globs) or str(s.get("kind", "")).lower() not in _CALLABLE_KINDS:
            continue
        name = index_mcp._simple_name(str(s.get("name") or ""))
        if not name or name in index_mcp._DEAD_SKIP_NAMES or (name.startswith("_") and not include_private) or name.startswith("__"):
            continue
        total += 1
        if cov is not None and not cov.get("error"):
            verdict = _coverage_verdict(cov, rel, s)
            if verdict != "no_data":
                cov_rows.append(f"{name}:{verdict}")
        if name in words:
            if name not in code_words and len(mention_only) < 50:
                mention_only.append(f"{name} L{s.get('start_line')}")
            continue
        untested += 1
        by_file.setdefault(rel, []).append(f"{name} L{s.get('start_line')}")
    rows = []
    remaining = limit
    for rel, names in sorted(by_file.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        selected = names[:remaining]
        rows.append({"file": rel, "symbols": selected})
        remaining -= len(selected)
        if not remaining:
            break
    return {"untested": rows, "checked": total, "untested_count": untested,
            "truncated": untested > limit,
            "lexical_mentions_only_in_comments_or_strings": mention_only,
            "ambiguous_symbol_names": sum(1 for n, c in name_counts.items() if c > 1 and n in words),
            **({"coverage_report": ({"error": cov["error"]} if cov.get("error") else
                                    {"path": cov["path"], "stale_vs_source": cov["stale"], "classified": cov_rows[:100],
                                     "note": "Measured line hits from an imported report; not run by Terser and "
                                             "only as current as the report."})} if cov is not None else {}),
            "evidence": {"type": "lexical_simple_name", "test_files": test_files,
                         "classes": {"no_lexical_evidence": "name absent from test identifiers (not proof of untested)",
                                     "lexical_reference": "name present in test code (not coverage)",
                                     "mention_only": "name only in comments/strings"},
                         "unavailable_test_files": unavailable,
                         "limitations": "Names in comments, strings, or unrelated symbols count as matches. "
                         "Aliases, indirect calls, dynamic dispatch, and unindexed tests may be missed. "
                         "This is not execution or coverage data; absence of a match does not prove a symbol is untested."}}


_PY_BASES_RE = re.compile(r"^\s*class\s+(\w+)\s*\(([^)]*)\)")
_EXTENDS_RE = re.compile(r"\bclass\s+(\w+)(?:<[^>]*>)?[^{]*?\bextends\s+([\w.$<>, ()]+?)(?:\s+implements\s+([\w.$<>, ]+))?\s*(?:\{|$)")
_IMPLEMENTS_RE = re.compile(r"\b(?:class|struct|enum|record)\s+(\w+)(?:<[^>]*>)?[^{]*?\bimplements\s+([\w.$<>, ]+?)\s*(?:\{|$)")
_IFACE_EXTENDS_RE = re.compile(r"\binterface\s+(\w+)(?:<[^>]*>)?\s+extends\s+([\w.$<>, ]+?)\s*(?:\{|$)")
_COLON_BASES_RE = re.compile(r"\b(?:class|struct|interface|protocol|record|object|enum)\s+(\w+)(?:<[^>]*>)?(?:\([^)]*\))?\s*:\s*([^{=]+?)\s*(?:\{|where\b|$)")
_RUST_IMPL_RE = re.compile(r"\bimpl(?:<[^>]*>)?\s+([\w:]+)(?:<[^>]*>)?\s+for\s+([\w:]+)")
_RUST_TRAIT_RE = re.compile(r"\btrait\s+(\w+)(?:<[^>]*>)?\s*:\s*([^{]+)")


def _split_bases(raw: str) -> list[str]:
    out = []
    depth = 0
    cur = ""
    for ch in raw:
        if ch in "<([":
            depth += 1
        elif ch in ">)]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    names = []
    for b in out:
        b = re.sub(r"[<(].*", "", b.strip())  # generics and constructor/mixin calls: `Base()`, `mixin(Base)`
        b = re.sub(r"^(?:public|private|protected|virtual|open)\s+", "", b)
        if not b or "=" in b:
            continue  # metaclass=..., keyword args
        names.append(b.split(".")[-1].split("::")[-1].strip())
    return [n for n in names if re.fullmatch(r"[A-Za-z_]\w*", n) and n not in ("object", "Any")]


def _edges(ctx: Any) -> list[tuple[str, str, str]]:
    """(child, parent, file) edges from class headers (first 3 lines of each class-like symbol)."""
    out: list[tuple[str, str, str]] = []
    for s in ctx.symbols:
        if str(s.get("kind", "")).lower() not in _CLASS_KINDS:
            continue
        rel = str(s.get("file") or "")
        lines = (ctx.text(rel) or "").splitlines()
        start = int(s.get("start_line") or 1)
        head = " ".join(ln.strip() for ln in lines[start - 1:start + 2])
        head = head.split("{", 1)[0] + ("{" if "{" in head else "")
        found = False
        if rel.endswith(".py"):
            m = _PY_BASES_RE.match(lines[start - 1] if start - 1 < len(lines) else "")
            if m:
                out.extend((m.group(1), b, rel) for b in _split_bases(m.group(2)))
            continue
        for rx in (_EXTENDS_RE,):
            m = rx.search(head)
            if m:
                found = True
                out.extend((m.group(1), b, rel) for b in _split_bases(m.group(2)))
                if m.group(3):
                    out.extend((m.group(1), b, rel) for b in _split_bases(m.group(3)))
        if not found:
            for rx in (_IMPLEMENTS_RE, _IFACE_EXTENDS_RE, _COLON_BASES_RE, _RUST_TRAIT_RE):
                m = rx.search(head)
                if m:
                    out.extend((m.group(1), b, rel) for b in _split_bases(m.group(2).replace("+", ",")))
                    break
        m = _RUST_IMPL_RE.search(head)
        if m:
            out.append((m.group(2).split("::")[-1], m.group(1).split("::")[-1], rel))
    return out


def _class_defs(ctx: Any) -> dict[str, list[dict[str, Any]]]:
    from runtime import index_mcp

    defs: dict[str, list[dict[str, Any]]] = {}
    for s in ctx.symbols:
        # An `impl` block is a use of a type/trait, not a definition a base name can resolve to.
        if str(s.get("kind", "")).lower() in _CLASS_KINDS and str(s.get("kind", "")).lower() != "impl":
            defs.setdefault(index_mcp._simple_name(str(s.get("name") or "")), []).append(s)
    return defs


def _ident(sym: dict[str, Any]) -> str:
    return str(sym.get("id") or f"{sym.get('file')}::{sym.get('name')}")


def _resolve_base(ctx: Any, child_file: str, base: str, defs: dict[str, list[dict[str, Any]]]) -> tuple[str, Any]:
    """Resolve a base name to a definition using explicit channels, never by first match.

    Returns (channel, symbol) when resolved, ("ambiguous", [symbols]) or ("unresolved", None).
    Channels: same_file, import (candidate module stem imported by the child file), same_dir, unique_name.
    """
    cands = defs.get(base, [])
    if not cands:
        return "unresolved", None
    if len(cands) == 1:
        return "unique_name", cands[0]
    same = [c for c in cands if c.get("file") == child_file]
    if len(same) == 1:
        return "same_file", same[0]
    try:
        tokens = ctx.imports().get(child_file, set())
    except Exception:
        tokens = set()
    by_import = [c for c in cands if PurePosixPath(str(c.get("file"))).stem in tokens]
    if len(by_import) == 1:
        return "import", by_import[0]
    here = PurePosixPath(child_file).parent
    near = [c for c in cands if PurePosixPath(str(c.get("file"))).parent == here]
    if len(near) == 1:
        return "same_dir", near[0]
    return "ambiguous", cands


def _hierarchy_graph(ctx: Any):
    defs = _class_defs(ctx)
    parents: dict[str, list[tuple[str, str]]] = {}
    children: dict[str, list[tuple[str, str]]] = {}
    ambiguous: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    nodes: dict[str, dict[str, Any]] = {_ident(s): s for ss in defs.values() for s in ss}
    for child, base, rel in _edges(ctx):
        kids = [c for c in defs.get(child, []) if c.get("file") == rel] or defs.get(child, [])[:1]
        if not kids:
            continue
        kid = kids[0]
        channel, target = _resolve_base(ctx, rel, base, defs)
        if channel == "unresolved":
            unresolved.append({"child": _ident(kid), "base": base, "file": rel})
        elif channel == "ambiguous":
            ambiguous.append({"child": _ident(kid), "base": base, "file": rel,
                              "candidates": sorted(_ident(c) for c in target)[:10]})
        else:
            parents.setdefault(_ident(kid), []).append((_ident(target), channel))
            children.setdefault(_ident(target), []).append((_ident(kid), channel))
    return defs, nodes, parents, children, ambiguous, unresolved


def get_class_hierarchy(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Ancestors/descendants over qualified identities (file + name), not simple names.

    Homonymous queries need `symbol_id` or `file`; bases that match several definitions without a
    deciding channel are reported under `ambiguous_edges` rather than linked.  Bases with no
    indexed definition are `unresolved_bases` (external or generated); coverage is class headers only.
    """
    from runtime import index_mcp

    ref = str(args.get("symbol_id") or args.get("symbol") or args.get("name") or "")
    name = index_mcp._simple_name(ref)
    if not name:
        return {"error": "Provide `symbol` (class, interface, or trait name)."}
    depth = max(1, min(6, int(args.get("depth") or 3)))
    defs, nodes, parents, children, ambiguous, unresolved = _hierarchy_graph(ctx)
    cands = [s for s in defs.get(name, []) if _ident(s) == ref] or defs.get(name, [])
    want_file = str(args.get("file") or "").replace("\\", "/")
    if want_file:
        cands = [s for s in cands if s.get("file") == want_file]
    if len(cands) > 1:
        return {"symbol": name, "ambiguous": True, "file": "",
                "candidates": sorted(_ident(c) for c in cands)[:20],
                "error": f"Ambiguous class `{name}`; pass `symbol_id` or `file`."}
    root = _ident(cands[0]) if cands else None

    def label(node_id: str) -> tuple[str, str]:
        sym = nodes.get(node_id)
        return (index_mcp._simple_name(str(sym.get("name") or "")), str(sym.get("file") or "")) if sym else (node_id, "(external)")

    def walk(n: str, graph: dict[str, list[tuple[str, str]]], d: int, seen: frozenset) -> list[dict[str, Any]]:
        if d > depth:
            return []
        out = []
        for m, channel in sorted(set(graph.get(n, ()))):
            if m in seen:
                continue
            nm, fl = label(m)
            out.append({"name": nm, "file": fl, "id": m, "resolution": channel, "source": "class_header",
                        "children": walk(m, graph, d + 1, seen | {m})})
        return out

    mine = (lambda items: [x for x in items if root and x["child"] == root])
    return {
        "symbol": name, "file": label(root)[1] if root else "", "id": root,
        "ancestors": walk(root, parents, 1, frozenset({root})) if root else [],
        "descendants": walk(root, children, 1, frozenset({root})) if root else [],
        "unresolved_bases": [{k: v for k, v in x.items() if k != "child"} for x in mine(unresolved)][:20],
        "ambiguous_edges": mine(ambiguous)[:20],
        "ambiguous_edges_elsewhere": len(ambiguous) - len(mine(ambiguous)),
        "coverage": "Class-header text only (extends/implements/bases); decorators, dynamic bases, aliases and "
                    "generated classes are not resolved. A missing relation is unknown, not absent.",
    }


def find_implementations(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    res = get_class_hierarchy(ctx, dict(args, depth=args.get("depth") or 6))
    if "error" in res:
        return res
    flat: list[str] = []

    def collect(nodes: list[dict[str, Any]], indent: int) -> None:
        for n in nodes:
            flat.append(f"{'  ' * indent}{n['name']} ({n['file']})")
            collect(n["children"], indent + 1)

    collect(res["descendants"], 0)
    return {"symbol": res["symbol"], "implementations": flat, "id": res.get("id"),
            "ambiguous_edges": res.get("ambiguous_edges", []), "unresolved_bases": res.get("unresolved_bases", []),
            "coverage": res["coverage"]}


def _shingles(body: str, structural: bool, k: int = 5) -> set[int]:
    toks = []
    for t in _TOKEN_RE.findall(body):
        if _STR_TOKEN_RE.match(t):
            toks.append("S")
        elif _NUM_TOKEN_RE.match(t):
            toks.append("0")
        elif structural and (t[0].isalpha() or t[0] in "_$"):
            toks.append("v")
        else:
            toks.append(t)
    if len(toks) < k:
        return set()
    return {
        int.from_bytes(hashlib.blake2b(" ".join(toks[i:i + k]).encode(), digest_size=8).digest(), "big")
        for i in range(len(toks) - k + 1)
    }


_PERMS = [
    (int.from_bytes(hashlib.blake2b(f"a{i}".encode(), digest_size=8).digest(), "big") | 1,
     int.from_bytes(hashlib.blake2b(f"b{i}".encode(), digest_size=8).digest(), "big"))
    for i in range(_MINHASH_N)
]


def _minhash(sh: set[int]) -> tuple[int, ...]:
    return tuple(min((a * x + b) % _MERSENNE for x in sh) for a, b in _PERMS)


def find_similar_symbols(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    threshold = float(args.get("threshold") or 0.8)
    min_lines = max(3, int(args.get("min_lines") or 6))
    limit = max(1, min(100, int(args.get("limit") or 20)))
    structural = args.get("structural") is True
    target_ref = str(args.get("symbol") or args.get("symbol_id") or "")
    globs = _test_globs(ctx)
    include_tests = args.get("include_tests") is True
    cands = []
    for s in ctx.symbols:
        if str(s.get("kind", "")).lower() not in _CALLABLE_KINDS - {"class", "struct", "interface", "trait", "enum", "contract"}:
            continue
        if int(s.get("end_line") or 0) - int(s.get("start_line") or 0) + 1 < min_lines:
            continue
        if not include_tests and _is_test(str(s.get("file") or ""), globs):
            continue
        cands.append(s)
        if len(cands) >= 6000:
            break
    sh = {s["id"]: _shingles(_body(ctx, s), structural) for s in cands}
    sh = {k: v for k, v in sh.items() if len(v) >= 8}
    by_id = {s["id"]: s for s in cands}
    pairs: list[tuple[float, str, str]] = []
    if target_ref:
        tgt = _find_symbol(ctx, target_ref)
        if tgt is None:
            return {"error": f"Symbol `{target_ref}` not found."}
        tsh = sh.get(tgt["id"]) or _shingles(_body(ctx, tgt), structural)
        for sid, other in sh.items():
            if sid == tgt["id"] or not other:
                continue
            j = len(tsh & other) / len(tsh | other)
            if j >= threshold:
                pairs.append((j, tgt["id"], sid))
    elif len(sh) <= 400:
        ids = sorted(sh)
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                j = len(sh[a] & sh[b]) / len(sh[a] | sh[b])
                if j >= threshold:
                    pairs.append((j, a, b))
    else:
        sigs = {sid: _minhash(v) for sid, v in sh.items()}
        buckets: dict[tuple[int, tuple[int, ...]], list[str]] = {}
        for sid, sig in sigs.items():
            for b in range(_BANDS):
                buckets.setdefault((b, sig[b * _ROWS:(b + 1) * _ROWS]), []).append(sid)
        seen: set[tuple[str, str]] = set()
        for ids in buckets.values():
            if len(ids) < 2 or len(ids) > 200:
                continue
            for i in range(len(ids)):
                for k in range(i + 1, len(ids)):
                    a, b = sorted((ids[i], ids[k]))
                    if (a, b) in seen:
                        continue
                    seen.add((a, b))
                    j = len(sh[a] & sh[b]) / len(sh[a] | sh[b])
                    if j >= threshold:
                        pairs.append((j, a, b))
    pairs.sort(key=lambda p: (-p[0], p[1], p[2]))
    rows = []
    for j, a, b in pairs[:limit]:
        sa, sb = by_id.get(a) or _find_symbol(ctx, a), by_id.get(b)
        rows.append({
            "similarity": round(j, 2),
            "a": f"{sa['id']} ({sa['file']} L{sa['start_line']}-{sa['end_line']})" if sa else a,
            "b": f"{sb['id']} ({sb['file']} L{sb['start_line']}-{sb['end_line']})" if sb else b,
        })
    return {"pairs": rows, "compared": len(sh), "threshold": threshold}


def get_symbol_diff(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    import difflib

    from runtime import index_mcp

    ref = str(args.get("ref") or "HEAD").strip()
    if ref.startswith("-") or not index_mcp._GIT_REF_RE.match(ref):
        return {"error": f"Invalid git ref `{ref}`."}
    sym = _find_symbol(ctx, str(args.get("symbol") or args.get("symbol_id") or ""))
    if sym is None:
        return {"error": "Symbol not found; pass `symbol` (name or id)."}
    rel = str(sym["file"])
    new_body = _body(ctx, sym)
    old_text = _git(ctx.root, ["show", f"{ref}:{rel}"])
    if old_text is None:
        return {"symbol": sym["id"], "status": "new file (not in ref)", "diff": ""}
    if rel.endswith(".py"):
        old_syms = index_mcp._extract_python_symbols(rel, old_text)
    else:
        old_syms = index_mcp._extract_generic_symbols(rel, old_text)
    qn = sym.get("qualified_name") or sym.get("name")
    match = next((o for o in old_syms if o.get("qualified_name") == qn), None) or next(
        (o for o in old_syms if o.get("name") == sym.get("name") and o.get("kind") == sym.get("kind")), None
    )
    if match is None:
        return {"symbol": sym["id"], "status": f"new symbol (absent at {ref})", "diff": ""}
    old_lines = old_text.splitlines()[int(match["start_line"]) - 1:int(match["end_line"])]
    diff = list(difflib.unified_diff(
        old_lines, new_body.splitlines(), f"{ref}:{rel} L{match['start_line']}", f"working:{rel} L{sym['start_line']}", n=2, lineterm="",
    ))
    return {"symbol": sym["id"], "status": "unchanged" if not diff else "changed", "diff": "\n".join(diff)}


def get_pr_risk_profile(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from runtime import index_mcp

    base = str(args.get("base") or args.get("ref") or "").strip()
    changed = index_mcp._action_get_changed_symbols(ctx, {"ref": base, "staged": args.get("staged") is True})
    if "error" in changed:
        return changed
    churn = _churn(ctx, 90)
    words = _test_words(ctx)
    globs = _test_globs(ctx)
    by_id = {s["id"]: s for s in ctx.symbols}
    rows = []
    for f in changed.get("files", []):
        rel = f["file"]
        for s in f.get("symbols", [])[:40]:
            full = by_id.get(s["id"]) or s
            name = index_mcp._simple_name(str(full.get("name") or s["id"].split("::")[-1].split("@")[0]))
            ref_files = len(index_mcp._references(ctx, name)) if name and len(name) > 2 else 0
            tested = _is_test(rel, globs) or (name in words)
            size = int(s["end_line"]) - int(s["start_line"]) + 1
            score = 2 * math.log2(1 + ref_files) + (0 if tested else 2) + min(3.0, churn.get(rel, 0) / 5) + min(2.0, size / 80)
            reasons = []
            if ref_files:
                reasons.append(f"{ref_files} referencing file(s)")
            if not tested:
                reasons.append("no test mentions it")
            if churn.get(rel, 0) >= 5:
                reasons.append(f"file changed {churn[rel]}x in 90d")
            if size >= 80:
                reasons.append(f"{size} lines")
            rows.append({"symbol": s["id"], "score": round(score, 1), "reasons": reasons})
    rows.sort(key=lambda r: (-r["score"], r["symbol"]))
    top = rows[0]["score"] if rows else 0.0
    verdict = "HIGH" if top >= 8 else "MEDIUM" if top >= 4.5 else "LOW"
    return {"base": base or "working tree vs HEAD", "verdict": verdict, "symbols": rows[:30], "changed_files": len(changed.get("files", []))}


def _layers(ctx: Any, args: dict[str, Any]) -> list[dict[str, Any]]:
    raw = args.get("layers")
    if not isinstance(raw, list):
        raw = project_config(ctx.root).get("layers") or []
    out = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and item.get("name") and item.get("paths"):
            paths = item["paths"] if isinstance(item["paths"], list) else [item["paths"]]
            out.append({"name": str(item["name"]), "paths": [str(p) for p in paths]})
    return out


def get_layer_violations(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from runtime import index_mcp

    layers = _layers(ctx, args)
    if len(layers) < 2:
        return {"error": "Declare at least two layers (top first): `layers: [{name, paths: [globs]}]` or [[layers]] in .terser/config.toml."}

    def layer_of(rel: str) -> int | None:
        for i, layer in enumerate(layers):
            if any(glob_match(rel, g) for g in layer["paths"]):
                return i
        return None

    violations = []
    for src, targets in sorted(index_mcp._file_graph(ctx).items()):
        ls = layer_of(src)
        if ls is None:
            continue
        for dst in sorted(targets):
            ld = layer_of(dst)
            if ld is not None and ld < ls:
                violations.append({"file": src, "layer": layers[ls]["name"], "imports": dst, "upper_layer": layers[ld]["name"]})
    return {"layers": [layer["name"] for layer in layers], "violations": violations[:200], "count": len(violations)}


def _workspace_globs(root: Path) -> list[tuple[str, str]]:
    import json

    from runtime import user_filters

    out: list[tuple[str, str]] = []
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
            ws = data.get("workspaces")
            ws = ws.get("packages") if isinstance(ws, dict) else ws
            out.extend(("npm", str(g)) for g in ws or [] if isinstance(g, str))
        except (ValueError, OSError):
            pass
    pnpm = root / "pnpm-workspace.yaml"
    if pnpm.is_file():
        in_pk = False
        for line in pnpm.read_text(encoding="utf-8", errors="replace").splitlines():
            if re.match(r"^packages\s*:", line):
                in_pk = True
                continue
            if in_pk:
                m = re.match(r"^\s*-\s*['\"]?([^'\"#]+?)['\"]?\s*$", line)
                if m:
                    if not m.group(1).startswith("!"):
                        out.append(("pnpm", m.group(1)))
                elif line.strip() and not line.startswith(" "):
                    in_pk = False
    for name, keys, tool in (("Cargo.toml", ("workspace",), "cargo"), ("pyproject.toml", ("tool", "uv", "workspace"), "uv")):
        p = root / name
        if not p.is_file():
            continue
        try:
            node: Any = user_filters.parse_toml(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        for k in keys:
            node = node.get(k) if isinstance(node, dict) else None
        members = node.get("members") if isinstance(node, dict) else None
        out.extend((tool, str(g)) for g in members or [] if isinstance(g, str))
    gowork = root / "go.work"
    if gowork.is_file():
        text = gowork.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"^\s*use\s+(?:\(\s*([^)]*)\)|(\S+))", text, re.M):
            block = m.group(1) or m.group(2) or ""
            out.extend(("go", d.strip()) for d in block.split() if d.strip() and not d.startswith("//"))
    lerna = root / "lerna.json"
    if lerna.is_file() and not any(t == "npm" for t, _ in out):
        try:
            out.extend(("lerna", str(g)) for g in json.loads(lerna.read_text(encoding="utf-8")).get("packages") or [])
        except (ValueError, OSError):
            pass
    return out


def list_workspaces(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    root = ctx.root
    members: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tool, pattern in _workspace_globs(root):
        pat = pattern.strip().rstrip("/").lstrip("./")
        try:
            dirs = [d for d in root.glob(pat) if d.is_dir()] if any(c in pat for c in "*?[") else [root / pat]
        except (ValueError, OSError):
            continue
        for d in dirs:
            try:
                rel = d.relative_to(root).as_posix()
            except ValueError:
                continue
            if rel in seen or not d.is_dir():
                continue
            seen.add(rel)
            nfiles = sum(1 for f in ctx.files if f.startswith(rel + "/"))
            nsyms = sum(1 for s in ctx.symbols if str(s.get("file", "")).startswith(rel + "/"))
            members.append({"path": rel, "tool": tool, "files": nfiles, "symbols": nsyms})
    members.sort(key=lambda m: m["path"])
    return {"workspaces": members, "hint": "Scope any action to one member with args.path_prefix=\"<path>\"."}


# ---------------------------------------------------------------------------
# SCIP import (minimal protobuf wire decoding)
# ---------------------------------------------------------------------------

def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = val = 0
    while True:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _fields(buf: bytes):
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 7
        if field == 0:
            raise ValueError("invalid field number")
        if wire == 0:
            val, i = _varint(buf, i)
            yield field, wire, val
        elif wire == 2:
            ln, i = _varint(buf, i)
            if ln > n - i:
                raise ValueError("truncated length-delimited field")
            yield field, wire, buf[i:i + ln]
            i += ln
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            if size > n - i:
                raise ValueError("truncated fixed-width field")
            yield field, wire, buf[i:i + size]
            i += size
        else:
            raise ValueError(f"unsupported wire type {wire}")


def _packed(buf: bytes) -> list[int]:
    out, i = [], 0
    while i < len(buf):
        v, i = _varint(buf, i)
        out.append(v)
    return out


def scip_symbol_name(symbol: str) -> str:
    """Simple name from a SCIP symbol string (`... pkg/Foo#bar().` -> `bar`)."""
    if symbol.startswith("local "):
        return ""
    descriptors = _scip_descriptors(symbol)
    return descriptors[-1] if descriptors else ""


def _scip_descriptors(symbol: str) -> list[str]:
    # The first four fields are scheme, manager, package, and version.
    # Spaces inside package fields are escaped as doubled spaces.
    header = re.match(r"(?:[^ ]+(?:  [^ ]+)* ){4}", symbol)
    if header is None:
        return []
    body = symbol[header.end():]
    parts = re.findall(r"`(?:[^`]|\x60\x60)*`|[^/#.:`()[\]!]+|\([^)]*\)", body)
    return [p[1:-1].replace("``", "`") if p.startswith("`") else p
            for p in parts if not p.startswith("(")]


def _scip_rows(data: bytes):
    for field, wire, val in _fields(data):
        if field != 2 or wire != 2:
            continue
        rel, occs, digest, encoding = "", [], None, 0
        for f2, w2, v2 in _fields(val):
            if f2 == 1 and w2 == 2:
                rel = v2.decode("utf-8", "replace").replace("\\", "/")
            elif f2 == 2 and w2 == 2:
                occs.append(v2)
            elif f2 == 5 and w2 == 2 and v2:
                digest = hashlib.sha256(v2).hexdigest()
            elif f2 == 6 and w2 == 0:
                encoding = v2
        for occ in occs:
            rng: list[int] = []
            typed = None
            sym, roles = "", 0
            for f3, w3, v3 in _fields(occ):
                if f3 == 1 and w3 in (0, 2):
                    rng.extend(_packed(v3) if w3 == 2 else [v3])
                elif f3 == 2 and w3 == 2:
                    sym = v3.decode("utf-8", "replace")
                elif f3 == 3 and w3 == 0:
                    roles = v3
                elif f3 in (8, 9) and w3 == 2:
                    positions = {number: value for number, wire, value in _fields(v3) if wire == 0}
                    typed = [positions.get(i, 0) for i in range(1, f3 - 4)]
            if typed is not None:
                rng = typed
            name = scip_symbol_name(sym)
            if rel and ":" not in rel and not {"", ".", ".."}.intersection(rel.split("/")) and sym and name:
                if len(rng) not in (3, 4) or not all(v < 2**31 for v in rng):
                    yield sym, name, rel, None, roles, digest, encoding, None, None
                    continue
                line, start, *end = rng
                end_line, stop = (line, end[0]) if len(end) == 1 else end
                yield sym, name, rel, line + 1, roles, digest, encoding, start, stop if end_line == line else None


def parse_scip(data: bytes) -> list[tuple[str, str, str, int, int]]:
    """(symbol, simple name, relative path, 1-based line, is_definition) occurrences."""
    return [(sid, name, rel, line, roles & 1)
            for sid, name, rel, line, roles, *_ in _scip_rows(data) if line is not None]


def _scip_db(ctx: Any) -> Path:
    from runtime import index_mcp

    return index_mcp._db_path(ctx.slug, ctx.env)


def import_scip(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    path = Path(str(args.get("path") or "index.scip")).expanduser()
    if not path.is_absolute():
        path = ctx.root / path
    if not path.is_file():
        return {"error": f"SCIP file not found: {path} (generate one with scip-python, scip-typescript, rust-analyzer scip, ...)."}
    source_ref = args.get("source_ref")
    commit = None
    if source_ref is not None:
        if not isinstance(source_ref, str) or not source_ref.strip() or "\x00" in source_ref:
            return {"error": "Provide the Git revision used to generate SCIP."}
        commit = (_git(ctx.root, ["rev-parse", "--verify", "--end-of-options", f"{source_ref}^{{commit}}"]) or "").strip()
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
            return {"error": "source_ref does not resolve to a Git commit in this checkout."}
    fallback = args.get("position_encoding")
    encodings = {"utf-8": 1, "utf-16": 2, "utf-32": 3}
    if fallback is not None and (not isinstance(fallback, str) or fallback not in encodings):
        return {"error": "position_encoding must be utf-8, utf-16, or utf-32."}
    try:
        occurrences = list(_scip_rows(path.read_bytes()))
        rows = [(sid, name, rel, line, roles & 1)
                for sid, name, rel, line, roles, *_ in occurrences if line is not None]
    except (OSError, ValueError, IndexError) as exc:
        return {"error": f"Could not decode SCIP index: {exc}"}
    dbp = _scip_db(ctx)
    try:
        with closing(sqlite3.connect(str(dbp), timeout=5.0)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS scip_occ (symbol TEXT, name TEXT, file TEXT, line INTEGER, is_def INTEGER)")
            conn.execute("CREATE INDEX IF NOT EXISTS scip_occ_name ON scip_occ(name)")
            conn.execute("CREATE INDEX IF NOT EXISTS scip_occ_identity ON scip_occ(symbol, is_def)")
            conn.execute("DELETE FROM scip_occ")
            conn.executemany("INSERT INTO scip_occ VALUES (?, ?, ?, ?, ?)", rows)
            conn.execute("""CREATE TABLE IF NOT EXISTS scip_rename (
                symbol TEXT, file TEXT, line INTEGER, roles INTEGER, digest TEXT,
                encoding INTEGER, start INTEGER, stop INTEGER)""")
            conn.execute("CREATE INDEX IF NOT EXISTS scip_rename_identity ON scip_rename(symbol)")
            conn.execute("DELETE FROM scip_rename")
            conn.executemany("INSERT INTO scip_rename VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             ((sid, rel, line, roles, digest, encoding or encodings.get(fallback, 0), start, stop)
                              for sid, _, rel, line, roles, digest, encoding, start, stop in occurrences))
            conn.execute("CREATE TABLE IF NOT EXISTS scip_rename_source (commit_id TEXT)")
            conn.execute("DELETE FROM scip_rename_source")
            if commit:
                conn.execute("INSERT INTO scip_rename_source VALUES (?)", (commit,))
    except sqlite3.Error as exc:
        return {"error": f"Could not store SCIP data: {exc}"}
    return {"imported": len(rows), "symbols": len({r[0] for r in rows}), "files": len({r[2] for r in rows}), "source": str(path)}


def preview_rename(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Plan exact identifier replacements from an imported compiler index."""
    from runtime import index_live, index_mcp, user_filters

    ref, replacement = args.get("symbol"), args.get("new_name")
    if not isinstance(ref, str) or not ref.strip():
        return {"error": "Provide a SCIP symbol or an unambiguous indexed symbol."}
    if not isinstance(replacement, str) or not replacement.isidentifier():
        return {"error": "Provide a plain identifier as new_name."}
    resolved = scip_reference_result(ctx, ref, args)
    if not resolved or "error" in resolved:
        return resolved or {"error": "No SCIP match. Import a compiler index first."}
    sid, name = resolved["scip_symbol"], resolved["symbol"]
    if replacement == name:
        return {"error": "The new name matches the current name."}
    try:
        with closing(sqlite3.connect(str(_scip_db(ctx)), timeout=3.0)) as conn:
            conn.execute("BEGIN")
            rows = conn.execute("""SELECT DISTINCT file, line, roles, digest, encoding, start, stop
                FROM scip_rename WHERE symbol = ? ORDER BY file, line, start, stop LIMIT 501""", (sid,)).fetchall()
            source = conn.execute("SELECT commit_id FROM scip_rename_source").fetchone()
    except sqlite3.Error:
        return {"error": "Reimport SCIP to capture rename ranges."}
    if len(rows) > 500 or not any(row[2] & 1 for row in rows):
        return {"error": "Rename requires a workspace definition and at most 500 SCIP occurrences."}
    overlays = index_live.overlay_texts(ctx.slug, args, ctx.env)
    if overlays:
        return {"error": "Save the overlay and regenerate SCIP before previewing a rename."}
    files = {}
    indexed = set(ctx.files)
    commit = source[0] if source else None
    encodings = {1: ("utf-8", 1), 2: ("utf-16-le", 2), 3: ("utf-32-le", 4)}
    for rel, line, roles, digest, encoding, start, stop in rows:
        if rel not in indexed or user_filters.ignored_by(str(ctx.root / rel), str(ctx.root), env=ctx.env):
            return {"error": f"An occurrence in {rel} is outside the active index scope."}
        if rel.endswith(".py") and (keyword.iskeyword(replacement) or replacement == "__debug__"):
            return {"error": f"{replacement!r} is reserved in Python."}
        if (line is None or start is None or stop is None or stop <= start or not (digest or commit)
                or encoding not in encodings or roles & 16 or index_live.buffer_path(ctx.root, rel) != rel):
            return {"error": f"SCIP lacks a verifiable identifier range for {rel}."}
        if rel not in files:
            try:
                raw = index_mcp._read_indexable_file(ctx.root / rel)
                lines = raw.decode("utf-8").split("\n")
            except (OSError, ValueError):
                return {"error": f"Cannot read UTF-8 source for {rel}."}
            matches_git = False
            if commit:
                blob = (_git(ctx.root, ["rev-parse", "--verify", f"{commit}:./{rel}"]) or "").strip()
                algorithm = "sha1" if len(commit) == 40 else "sha256"
                content = hashlib.new(algorithm, f"blob {len(raw)}\0".encode("ascii"))
                content.update(raw)
                matches_git = blob == content.hexdigest()
            files[rel] = (hashlib.sha256(raw).hexdigest(), lines, {}, matches_git)
        revision, lines, edits, matches_git = files[rel]
        if (digest != revision if digest else not matches_git) or line > len(lines):
            return {"error": f"SCIP source differs from {rel}. Regenerate and reimport SCIP."}
        codec, width = encodings[encoding]
        encoded = lines[line - 1].removesuffix("\r").encode(codec)
        try:
            if stop * width > len(encoded) or encoded[start * width:stop * width].decode(codec) != name:
                return {"error": f"SCIP range in {rel}:{line} does not match {name!r}."}
            left = len(encoded[:start * width].decode(codec))
        except UnicodeError:
            return {"error": f"SCIP range splits a character in {rel}:{line}."}
        right = left + len(name)
        edits[(line, left, right)] = {"line": line, "start_column": left, "end_column": right, "text": replacement}
    result, candidates = [], {}
    stage = args.get("stage_session")
    for rel, (revision, lines, edits, _) in files.items():
        previous = (0, 0)
        for line, start, stop in sorted(edits):
            if (line, start) < previous:
                return {"error": f"Overlapping SCIP ranges in {rel}:{line}."}
            previous = (line, stop)
        ordered = sorted(edits, reverse=True)
        result.append({"file": rel, "sha256": revision, "edits": [edits[key] for key in ordered]})
        if stage is not None:
            for line, left, right in ordered:
                source = lines[line - 1]
                lines[line - 1] = source[:left] + replacement + source[right:]
            candidates[rel] = "\n".join(lines)
    response = {"repo": ctx.slug, "source": "scip", "scip_symbol": sid, "old_name": name,
                "new_name": replacement, "files": result}
    if stage is not None:
        if error := index_live.stage_overlay(ctx.slug, stage, candidates, ctx.env):
            return {"error": error}
        response["overlay_session"] = stage
    return response


def _scip_occurrences(ctx: Any, column: str, value: str) -> list[tuple[str, str, int, int]]:
    dbp = _scip_db(ctx)
    if not dbp.is_file():
        return []
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            rows = conn.execute(
                f"SELECT symbol, file, line, is_def FROM scip_occ WHERE {column} = ?", (value,)
            ).fetchall()
    except sqlite3.Error:
        return []
    return rows


def scip_reference_result(ctx: Any, ref: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve one SCIP identifier before looking up its occurrences."""
    from runtime import index_mcp

    exact = _scip_occurrences(ctx, "symbol", ref)
    if not exact and len(ref.split()) >= 5:
        return {"error": f"SCIP symbol not found: {ref}"}
    name = scip_symbol_name(ref) if exact else index_mcp._simple_name(ref)
    rows = exact or _scip_occurrences(ctx, "name", name)
    files = set(ctx.files)
    definitions = [s for s in ctx.symbols if ref in (s.get("id"), s.get("qualified_name"))]
    file = str(args.get("file_path") or "").replace("\\", "/")
    if file:
        definitions = [s for s in (definitions or ctx.defs_named(name)) if s.get("file") == file]
    if rows and not exact and (file or "::" in ref or "." in ref):
        locations = {(s["file"], s["start_line"]) for s in definitions}
        identities = {sid for sid, rel, line, is_def in rows if is_def and (rel, line) in locations}
        if len(identities) != 1 and definitions:
            qualified = {tuple(str(s["qualified_name"]).split(".")) for s in definitions}
            identities = {sid for sid in identities if any(
                tuple(_scip_descriptors(sid)[-len(q):]) == q for q in qualified if len(q) > 1
            )} or identities
        if not identities:
            return {"error": f"No SCIP definition matches `{ref}`. Pass a full SCIP symbol or use precise=false."}
        rows = [row for row in rows if row[0] in identities]
    elif rows and not exact and args.get("path_prefix"):
        scoped_defs = {sid for sid, rel, _, is_def in rows if is_def and rel in files}
        scoped_refs = {sid for sid, rel, _, _ in rows if rel in files}
        rows = [row for row in rows if row[0] in (scoped_defs or scoped_refs)]
    if not rows:
        return None
    identities = sorted({row[0] for row in rows})
    if len(identities) != 1:
        return {"error": f"Ambiguous SCIP symbol `{ref}`. Pass a full SCIP symbol or indexed symbol ID.",
                "candidates": identities[:30]}
    by_file: dict[str, list[int]] = {}
    definition_sites = []
    for _, rel, line, is_def in sorted(set(rows)):
        if rel not in files:
            continue
        if is_def:
            definition_sites.append({"file": rel, "line": line})
        else:
            by_file.setdefault(rel, []).append(line)
    out = [{"file": f, "lines": sorted(set(ls))} for f, ls in by_file.items()]
    out.sort(key=lambda r: (-len(r["lines"]), r["file"]))
    def_locations = {(site["file"], site["line"]) for site in definition_sites}
    defs = definitions or ctx.defs_named(name)
    return {"repo": ctx.slug, "symbol": name, "scip_symbol": identities[0], "source": "scip",
            "definitions": [s["id"] for s in defs if (s["file"], s["start_line"]) in def_locations],
            "definition_sites": definition_sites, "references": out}


def scip_references(ctx: Any, name: str) -> list[dict[str, Any]] | None:
    result = scip_reference_result(ctx, name, {})
    return result.get("references") if result else None


# ---------------------------------------------------------------------------
# Dispatch + formatting
# ---------------------------------------------------------------------------

def winnow_symbols(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Multi-axis constrained symbol winnowing (text_match, fan_in, churn, fan_out, is_test)."""
    # Predicates are deliberately restricted to indexed values. Missing values are
    # unknown, not negative evidence, and are counted separately in the result.
    predicates = args.get("filters", [])
    if not isinstance(predicates, list) or len(predicates) > 20:
        return {"error": "filters must be a list of at most 20 predicates"}
    numeric_ops = {"eq", "neq", "gt", "gte", "lt", "lte"}
    text_ops = {"eq", "neq", "contains", "not_contains"}
    numeric_fields = {"complexity", "fan_in", "fan_out", "churn", "lines"}
    allowed = {"kind": text_ops, "name": text_ops, "path": text_ops | {"prefix"},
               "complexity": numeric_ops, "fan_in": numeric_ops, "fan_out": numeric_ops,
               "churn": numeric_ops, "lines": numeric_ops,
               "direct_call": {"eq"}, "decorator": {"eq", "contains"}}
    for predicate in predicates:
        if not isinstance(predicate, dict):
            return {"error": "each filter must be an object with field, op and value"}
        field, op, value = predicate.get("field"), predicate.get("op"), predicate.get("value")
        if not isinstance(field, str) or not isinstance(op, str) or field not in allowed or op not in allowed[field]:
            return {"error": "unsupported filter field or operator"}
        if field in numeric_fields:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return {"error": f"{field} filter value must be numeric"}
        elif not isinstance(value, str) or not value or len(value) > 256:
            return {"error": "text filter value must be a nonempty string of at most 256 characters"}
    query = str(args.get("query") or "").strip().lower()
    terms = [t for t in re.split(r"\s+", query) if t]
    is_test_filter = args.get("is_test")  # True | False | None
    limit = max(1, min(100, int(args.get("limit") or 20)))
    prefix = str(args.get("path_prefix") or "").replace("\\", "/").lstrip("./")
    max_scan = max(1, min(200000, int(args.get("max_scan") or 50000)))

    churn_map = _churn(ctx, int(args.get("days") or 90))
    max_churn = max(churn_map.values(), default=1) or 1
    extra_globs = _test_globs(ctx)
    edges, _ = index_graph._evidence(ctx)
    fan_in: dict[str, int] = {}
    fan_out: dict[str, int] = {}
    for e in edges:
        fan_out[e.source] = fan_out.get(e.source, 0) + 1
        fan_in[e.target] = fan_in.get(e.target, 0) + 1
    max_fi = max(fan_in.values(), default=1) or 1
    max_fo = max(fan_out.values(), default=1) or 1

    # A call edge is positive evidence, but its absence is not proof: graph
    # extraction omits unresolved and dynamic calls. Decorator metadata is
    # similarly optional and must not be guessed from a signature.
    by_id = {str(sym.get("id") or ""): sym for sym in ctx.symbols}
    calls: dict[str, list[Any]] = {}
    for edge in edges:
        if edge.kind == "calls":
            calls.setdefault(edge.source, []).append(edge)

    scored: list[tuple[float, dict[str, Any]]] = []
    unknown = 0
    decorator_cache: dict[str, Any] = {}
    decorator_scan_limited = False
    scan_truncated = len(ctx.symbols) > max_scan
    for sym in ctx.symbols[:max_scan]:
        rel = str(sym.get("file") or "")
        if prefix and not rel.startswith(prefix):
            continue
        is_t = _is_test(rel, extra_globs)
        if is_test_filter is True and not is_t:
            continue
        if is_test_filter is False and is_t:
            continue
        matched = True
        missing = False
        filter_evidence: list[dict[str, Any]] = []
        for predicate in predicates:
            field, op, value = predicate["field"], predicate["op"], predicate["value"]
            if field == "direct_call":
                candidates = calls.get(str(sym.get("id") or ""), [])
                matching_edges = [edge for edge in candidates if value.casefold() in {
                    str(edge.target).casefold(),
                    str(by_id.get(edge.target, {}).get("name") or "").casefold(),
                    str(by_id.get(edge.target, {}).get("qualified_name") or "").casefold()}]
                if matching_edges:
                    filter_evidence.extend({"field": "direct_call", "target": edge.target,
                                            "file": edge.file, "line": edge.line,
                                            "source": edge.provenance}
                                           for edge in sorted(matching_edges)[:10])
                    continue
                missing = True
                matched = False
                break
            if field == "decorator":
                decorators = sym.get("decorators")
                complete = True
                live = False
                live_source = "live-python-ast"
                if decorators is None and rel.endswith('.py'):
                    if rel not in decorator_cache:
                        if len(decorator_cache) >= 32:
                            decorator_scan_limited = True
                            decorator_cache[rel] = None
                        else:
                            decorator_cache[rel] = _python_decorators(Path(ctx.root), rel)
                    source = decorator_cache[rel]
                    item = source.get((sym.get('start_line'), sym.get('name'))) if source is not None else None
                    if item is not None:
                        decorators, complete = item
                        live = True
                elif decorators is None and Path(rel).suffix.lower() in _ANNOTATION_EXTS:
                    item = _source_decorators(Path(ctx.root), rel, sym.get('start_line'))
                    if item is not None:
                        decorators, complete = item
                        live = True
                        live_source = "live-source-scan"
                if not isinstance(decorators, (list, tuple)) or any(not isinstance(x, str) for x in decorators):
                    missing = True
                    matched = False
                    break
                folded = {x.casefold() for x in decorators}
                if not (value.casefold() in folded if op == "eq" else any(value.casefold() in x for x in folded)):
                    if not complete:
                        missing = True
                    matched = False
                    break
                if live:
                    filter_evidence.append({"field": "decorator", "file": rel,
                                            "line": sym.get("start_line"), "source": live_source})
                continue
            if field == "fan_in":
                actual = fan_in.get(str(sym.get("id") or ""), 0)  # inferred edges: a floor, not a proof
            elif field == "fan_out":
                actual = fan_out.get(str(sym.get("id") or ""), 0)
            elif field == "churn":
                actual = churn_map.get(rel) if churn_map else None  # no git history -> unknown
            elif field == "lines":
                lo, hi = sym.get("start_line"), sym.get("end_line")
                actual = (int(hi) - int(lo) + 1) if isinstance(lo, int) and isinstance(hi, int) else None
            else:
                actual = rel if field == "path" else sym.get(field)
            if actual is None or (field in numeric_fields and (isinstance(actual, bool) or not isinstance(actual, (int, float)))):
                missing = True
                matched = False
                break
            if field in numeric_fields:
                ok = {"eq": actual == value, "neq": actual != value, "gt": actual > value, "gte": actual >= value,
                      "lt": actual < value, "lte": actual <= value}[op]
            else:
                actual, value = str(actual).casefold(), value.casefold()
                ok = {"eq": actual == value, "neq": actual != value, "prefix": actual.startswith(value),
                      "contains": value in actual, "not_contains": value not in actual}[op]
            if not ok:
                matched = False
                break
        if not matched:
            unknown += int(missing)
            continue
        hay = f"{sym.get('name', '')} {sym.get('qualified_name', '')} {sym.get('signature', '')} {rel}".lower()
        if terms:
            hits = sum(2 if t in str(sym.get("name") or "").lower() else (1 if t in hay else 0) for t in terms)
            if hits == 0:
                continue
            text_score = min(1.0, hits / max(1, len(terms) * 2))
        else:
            text_score = 0.0
        sid = str(sym.get("id") or "")
        fi_score = fan_in.get(sid, 0) / max_fi
        fo_score = fan_out.get(sid, 0) / max_fo
        ch_score = churn_map.get(rel, 0) / max_churn
        total = 1.0 * text_score + 0.7 * fi_score + 0.5 * ch_score + 0.3 * fo_score
        scored.append((
            round(total, 4),
            {
                "id": sid,
                "name": sym.get("name"),
                "kind": sym.get("kind"),
                "file": rel,
                "start_line": sym.get("start_line"),
                "end_line": sym.get("end_line"),
                "is_test": is_t,
                "score": round(total, 4),
                "fan_in": fan_in.get(sid, 0),
                "fan_out": fan_out.get(sid, 0),
                "churn": churn_map.get(rel, 0),
                "filter_evidence": filter_evidence,
            },
        ))
    scored.sort(key=lambda x: (-x[0], str(x[1].get("file") or ""), int(x[1].get("start_line") or 0)))
    return {"repo": ctx.slug, "symbols": [r for _, r in scored[:limit]],
            "matched_count": len(scored), "truncated": len(scored) > limit,
            "unknown_filter_values": unknown, "scan_truncated": scan_truncated, "scanned_symbols": min(len(ctx.symbols), max_scan),
            "decorator_scan_limited": decorator_scan_limited,
            "evidence": "Filters are conjunctive over indexed fields (kind, name, path, complexity, lines, decorator) and inferred ones: direct_call, fan_in, fan_out come from inferred graph edges and are floors that may be incomplete (missing call edges are unknown, not absent); churn needs git history and is unknown without it. Decorators may come from bounded live Python syntax; live source may differ from the index. Symbols with an unavailable value never match a filter and are counted in unknown_filter_values."}


_HANDLERS = {
    "get_hotspots": get_hotspots, "get_symbol_history": get_symbol_history,
    "get_untested_symbols": get_untested_symbols, "get_class_hierarchy": get_class_hierarchy,
    "find_implementations": find_implementations, "find_similar_symbols": find_similar_symbols,
    "get_symbol_diff": get_symbol_diff, "get_pr_risk_profile": get_pr_risk_profile,
    "get_layer_violations": get_layer_violations, "list_workspaces": list_workspaces,
    "import_scip": import_scip, "preview_rename": preview_rename,
    "get_framework_routes": get_framework_routes, "find_cross_repo_contracts": find_cross_repo_contracts, "winnow_symbols": winnow_symbols,
    **index_graph.ACTIONS,
}


def dispatch(action: str, args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        ctx = _ctx(args, env)
        if isinstance(ctx, dict):
            return ctx
        return _HANDLERS[action](ctx, args)
    except (ValueError, TypeError) as exc:
        return {"error": f"{action}: {exc}"}


def _tree(nodes: list[dict[str, Any]], indent: int = 1) -> list[str]:
    out = []
    for n in nodes:
        out.append(f"{'  ' * indent}{n['name']} ({n['file']})")
        out.extend(_tree(n.get("children") or [], indent + 1))
    return out


def format_response(action: str, p: dict[str, Any]) -> str | None:
    if "error" in p:
        return None
    if action == "get_hotspots":
        rows = [f"{r['score']:>7}  {r['file']} ({r['commits']} commits, {r['lines']} lines, {r['symbols']} symbols)" for r in p["hotspots"]]
        return f"Hotspots, last {p['days']} days (score = churn x size):\n" + "\n".join(rows or ["(none)"])
    if action == "get_symbol_history":
        return f"{p['symbol']} history:\n" + "\n".join(p["commits"] or ["(no commits found)"])
    if action == "get_untested_symbols":
        lines = [f"{p['untested_count']} of {p['checked']} symbols have no simple-name match in readable indexed test files (lexical evidence, not test coverage):"]
        for r in p["untested"]:
            lines.append(f"{r['file']}: " + ", ".join(r["symbols"]))
        lines.append(p["evidence"]["limitations"])
        if p["evidence"]["unavailable_test_files"]:
            lines.append("Unavailable test files: " + ", ".join(p["evidence"]["unavailable_test_files"]))
        return "\n".join(lines)
    if action == "get_class_hierarchy":
        lines = [f"{p['symbol']} ({p['file'] or 'not indexed'})", "ancestors:"]
        lines += _tree(p["ancestors"]) or ["  (none)"]
        lines.append("descendants:")
        lines += _tree(p["descendants"]) or ["  (none)"]
        for u in p.get("unresolved_bases") or []:
            lines.append(f"unresolved base: {u['base']} ({u['file']})")
        for a in p.get("ambiguous_edges") or []:
            lines.append(f"ambiguous base: {a['base']} -> {', '.join(a['candidates'])}")
        if p.get("candidates"):
            lines.append("candidates: " + ", ".join(p["candidates"]))
        return "\n".join(lines)
    if action == "find_implementations":
        extra = [f"ambiguous base: {a['base']} -> {', '.join(a['candidates'])}" for a in p.get("ambiguous_edges") or []]
        return f"Implementations of {p['symbol']} ({len(p['implementations'])}):\n" + "\n".join((p["implementations"] or ["(none)"]) + extra)
    if action == "find_similar_symbols":
        rows = [f"{r['similarity']:.2f}  {r['a']}\n      {r['b']}" for r in p["pairs"]]
        return f"Similar symbols (Jaccard >= {p['threshold']}, {p['compared']} compared):\n" + "\n".join(rows or ["(none)"])
    if action == "get_symbol_diff":
        return f"{p['symbol']}: {p['status']}" + (f"\n{p['diff']}" if p.get("diff") else "")
    if action == "get_pr_risk_profile":
        lines = [f"Risk {p['verdict']} ({p['changed_files']} changed files, base: {p['base']}):"]
        for r in p["symbols"]:
            lines.append(f"  {r['score']:>4}  {r['symbol']}" + (f" - {'; '.join(r['reasons'])}" if r["reasons"] else ""))
        return "\n".join(lines)
    if action == "get_layer_violations":
        lines = [f"Layers (top first): {' > '.join(p['layers'])}; {p['count']} violation(s):"]
        lines += [f"  {v['file']} [{v['layer']}] imports {v['imports']} [{v['upper_layer']}]" for v in p["violations"]]
        return "\n".join(lines)
    if action == "list_workspaces":
        rows = [f"  {w['path']} ({w['tool']}, {w['files']} files, {w['symbols']} symbols)" for w in p["workspaces"]]
        return f"Workspace members ({len(rows)}):\n" + "\n".join(rows or ["  (none detected)"]) + f"\n{p['hint']}"
    if action == "import_scip":
        return f"Imported {p['imported']} SCIP occurrences ({p['symbols']} symbols, {p['files']} files) from {p['source']}; find_references now uses them."
    if action == "winnow_symbols":
        rows = [
            f"  {r['score']:>5.2f}  {r['id']} ({r['file']} L{r['start_line']}-{r['end_line']}) fi={r['fan_in']} churn={r['churn']}"
            for r in p.get("symbols", [])
        ]
        return f"Winnowed symbols ({len(rows)}):\n" + "\n".join(rows or ["  (none)"])
    return None
