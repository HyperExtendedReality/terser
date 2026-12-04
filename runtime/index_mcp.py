#!/usr/bin/env python3
"""Terser — Self-Contained Stdlib AST & Symbol Code-Index MCP Server (`terser-index`).

Zero required dependencies (pure Python stdlib; `tree-sitter-language-pack` is used for exact
non-Python symbol spans when installed). Implements:
  - JSON-RPC 2.0 MCP over stdio (6-tool Counter front door: `menu`, `order`, `route`,
    `index_folder`, `search_symbols`, `get_symbol_source`)
  - Full AST parsing for Python (`ast`) + structural regex indexing for 25+ languages
    (JS/TS/Rust/Go/Java/Kotlin/C#/C++/Ruby/PHP/Swift/Lua/Zig/GDScript)
  - Persistent local index under `~/.terser/code-index/<repo>.json`
  - Incremental single-file reindex CLI: `python runtime/index_mcp.py index-file <path>`
  - Incremental folder re-index (stat-matched row reuse) and a lossless FTS5 trigram
    pre-filter for text search, both stored in the per-repo SQLite index
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from collections import defaultdict
from contextlib import closing
from io import StringIO
from functools import lru_cache
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _THIS_DIR.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from runtime import index_live
from runtime.config import atomic_write_json, normalize_workspace, state_home

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "terser-index"
SERVER_VERSION = "1.2.0"
_IDENTITY_URI = "terser://runtime/identity"
_IDENTITY_PID = os.getpid()
_IDENTITY_INSTANCE = uuid.uuid4().hex


def _runtime_identity() -> dict[str, Any]:
    """Return process-scoped, non-identifying diagnostic metadata.

    The OS process start time is intentionally unknown: module import time is
    not a reliable substitute. Regenerate the identifier after a fork.
    """
    global _IDENTITY_PID, _IDENTITY_INSTANCE
    if _IDENTITY_PID != os.getpid():
        _IDENTITY_PID = os.getpid()
        _IDENTITY_INSTANCE = uuid.uuid4().hex
    return {"schema_version": 1, "product": SERVER_NAME, "version": SERVER_VERSION,
            "transport": "stdio", "instance_id": _IDENTITY_INSTANCE, "started_at": None}

_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env",
    "__pycache__", "dist", "build", "target", ".next", ".nuxt",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "vendor",
})

_CODE_EXTS = index_live.SOURCE_EXTENSIONS

_MAX_FILE_BYTES = 512 * 1024

_GENERIC_SYM_RE = re.compile(
    r"^(?P<indent>[ \t]*)"
    r"(?:export\s+|default\s+|public\s+|private\s+|protected\s+|static\s+|async\s+|pub(?:\([^)]*\))?\s+|override\s+|virtual\s+|unsafe\s+)*"
    r"(?P<kind>class|interface|struct|enum|trait|impl|function|fn|func|def|type|module)\s+"
    r"(?P<name>[A-Za-z_][\w$.<>]*)"
)

_ACTIONS_MENU: dict[str, dict[str, str]] = {
    **index_live.ACTIONS,
    "index_folder": {"args": '{"path": "<abs-path>"}', "desc": "Index or refresh a local repository folder"},
    "jobs": {"args": '{"op": "start|status|cancel|result", "kind": "index", "params": {"path": "<rel-or-abs path inside cwd>"}, "id": "<job id>", "cwd": "<workspace>"}', "desc": "Bounded background jobs (kind index): start returns a job id; poll status/result instead of blocking"},
    "index_python_dependency": {"args": '{"site_packages": "<absolute site-packages>", "distribution": "<installed distribution>", "package": "<top-level package>"}', "desc": "Opt in to indexing an installed Python package's local source without importing it"},
    "list_repos": {"args": "{}", "desc": "List all indexed repositories"},
    "get_file_tree": {"args": '{"repo": "<name>"}', "desc": "List indexed source files in a repo"},
    "get_file_outline": {"args": '{"repo": "<name>", "file_path": "<rel-path>", "overlay_session": "<optional id>"}', "desc": "List symbols & line spans in a file"},
    "get_repo_outline": {"args": '{"repo": "<name>"}', "desc": "Compact top-level file/symbol overview"},
    "search_symbols": {"args": '{"repo": "<name>", "query": "<terms>"}', "desc": "Search functions, classes, structs, methods"},
    "get_symbol_source": {"args": '{"repo": "<name>", "symbol_id": "<id>", "start_line": 1, "end_line": 20}', "desc": "Fetch exact symbol source. In Codex order.args, reuse_visible_result=true permits reuse of a verified same-turn result"},
    "get_symbols": {"args": '{"repo": "<name>", "symbol_ids": ["<id>"]}', "desc": "Fetch exact source for multiple symbols"},
    "search_text": {"args": '{"repo": "<name>", "query": "<text>", "path": "<relative path>", "glob": "<pattern>", "limit": 40, "regex": false, "live": false, "case_sensitive": false, "auto_glob_correction": true, "overlay_session": "<optional id>"}', "desc": "Search indexed files, or use live ripgrep with regex/glob; common glob mistakes are retried once and reported"},
    "hud": {"args": '{"session_id": "<optional session ID>", "cwd": "<workspace>"}', "desc": "Show Terser session savings and context usage"},
    "get_blast_radius": {"args": '{"repo": "<name>", "symbol": "<name>"}', "desc": "Find files referencing a symbol"},
    "assemble_task_context": {"args": '{"repo": "<name>", "task": "<desc>", "token_budget": 4000}', "desc": "Assemble top matching symbols within a token budget"},
    "get_context_manifest": {"args": '{"repo": "<name>", "task": "<optional description>", "path": "<optional relative scope>", "limit": 12}', "desc": "List revisioned source slices relevant to a task or path"},
    "search_context": {"args": '{"repo": "<name>", "query": "<terms>", "path": "<optional relative scope>", "limit": 12}', "desc": "Rank matching symbols and source lines together"},
    "fetch_context": {"args": '{"repo": "<name>", "path": "<relative file>", "start_line": 1, "end_line": 40, "limit": 80, "if_revision": "<optional revision>"}', "desc": "Read a bounded source slice, optionally only when its revision has changed"},
    "recut_context": {"args": '{"cursor": "<next_cursor>", "limit": 80}', "desc": "Continue a pinned source slice or select another exact range"},
    "invalidate_cache": {"args": '{"repo": "<name>"}', "desc": "Delete stored index for a repository"},
    "search_sandbox": {"args": '{"archive_id": "--last", "query": "<terms>", "limit": 5}', "desc": "BM25 FTS5 search over an archived output or indexed doc"},
    "search_archives": {"args": '{"query": "<terms>", "session": "<optional>", "source": "<optional command>", "limit": 10, "cursor": "<optional>"}', "desc": "Search archived outputs across sessions/commands in this workspace with provenance; use expand_sandbox on an archive_id for full text"},
    "expand_sandbox": {"args": '{"archive_id": "--last", "start_line": 1, "end_line": 60}', "desc": "Read an exact line range from an archived output"},
    "index_sandbox_file": {"args": '{"path": "<abs-path>"}', "desc": "Index a large local doc or log into sandbox.db for BM25 search"},
    "execute_batch": {"args": '{"commands": ["git log --oneline -50", ["npm", "ls"]], "queries": ["<terms>"], "cwd": "<dir>"}', "desc": "Run several safe commands in one call; large outputs are indexed and only lines matching the queries come back"},
    "execute_filtered": {"args": '{"argv": ["<cmd>", "..."], "intent": "<terms>", "cwd": "<dir>"}', "desc": "Run a safe command; index >5KB stdout into FTS5 and return BM25 matches"},
    "purge_sandbox": {"args": '{"archive_id": "<id>"} | {"session": "<id>"} | {"all": true}', "desc": "Delete archived outputs by archive id, by session, or all"},
    "find_references": {"args": '{"repo": "<name>", "symbol": "<name>"}', "desc": "Every line where a name is used (definition lines excluded)"},
    "find_importers": {"args": '{"repo": "<name>", "module": "<dotted.name|rel/path>"}', "desc": "Files that import a module"},
    "get_call_hierarchy": {"args": '{"repo": "<name>", "symbol": "<name|id>", "depth": 2}', "desc": "Callers and callees of a symbol, up to 4 levels"},
    "check_edit_safe": {"args": '{"repo": "<name>", "symbol": "<name>"}', "desc": "SAFE/CAUTION/RISKY verdict for editing a symbol, with affected files"},
    "check_delete_safe": {"args": '{"repo": "<name>", "symbol": "<name>"}', "desc": "SAFE/UNSAFE verdict for deleting a symbol, with affected files"},
    "check_rename_safe": {"args": '{"repo": "<name>", "symbol": "<name>", "new_name": "<name>"}', "desc": "SAFE/REVIEW/CONFLICT verdict for a rename, with files to update"},
    "get_changed_symbols": {"args": '{"repo": "<name>", "ref": "HEAD", "staged": false}', "desc": "Map git diff hunks (and untracked files) to symbols"},
    "find_dead_code": {"args": '{"repo": "<name>", "limit": 50, "include_tests": false}', "desc": "Symbols whose name is never referenced"},
    "get_dependency_cycles": {"args": '{"repo": "<name>"}', "desc": "Import cycles between indexed files"},
    # Code Mode (runtime/code_mode.py): work runs locally, only results come back
    "run_script": {"args": '{"code": "for h in t.grep(r\\"TODO\\", \\"*.py\\"): print(h)", "language": "python", "apply": false, "intent": "<terms>"}', "desc": "Run a local python/node/bash/powershell script; only stdout returns. Python gets `t` helpers (files, grep, count, symbols, source, refs, read, json, toml, csv, replace, sub, write, edit_symbol); edits are a diff until apply=true"},
    "code_search": {"args": '{"all": ["<regex>"], "any": [], "none": ["<regex>"], "glob": "*.ts", "mode": "files|count|hits"}', "desc": "One-call multi-pattern search: files matching ALL/ANY/NONE of several regexes"},
    "code_search_batch": {"args": '{"queries": [{"action": "search_symbols", "args": {"query": "parse"}}, {"action": "search_text", "args": {"query": "TODO"}}]}', "desc": "Run up to 8 mixed code_search, search_symbols, and search_text requests with separate results"},
    "code_outline": {"args": '{"paths": ["src/main.py"], "slices": [{"path": "src/main.py", "start_line": 4, "end_line": 10}]}', "desc": "Get declaration outlines and exact source from inclusive line ranges in one call"},
    "run_checks": {"args": '{"profiles": [{"name": "tests", "argv": ["python", "-m", "unittest"], "timeout": 60}]}', "desc": "Run independent named checks concurrently and return their exit status and diagnostics"},
    "code_edit": {"args": '{"edits": [{"path": "a.py", "old": "x", "new": "y"}, {"glob": "*.py", "pattern": "re", "repl": "r"}, {"symbol_id": "<id>", "source": "<code>"}], "apply": true, "verify": [{"name": "tests", "argv": ["python", "-m", "unittest"]}]}', "desc": "Stage batch exact, regex, or symbol edits, then show a diff or apply and run optional verification checks"},
    "code_query": {"args": '{"path": "package.json", "select": "dependencies.*", "offset": 0, "limit": 20} | {"path": "pyproject.toml", "outline": true}', "desc": "Select and page values from JSON/JSONL/TOML/CSV/INI by dotted path, or outline the keys"},
    "slice_file": {"args": '{"path": "errors.jsonl", "group_by": "exc_type"} | {"path": "data.csv", "rows": "1:20", "cols": ["id","status"], "where": "status=err"}', "desc": "Slice/filter/group large JSONL, CSV, TSV, JSON, log, or Markdown files locally without loading the full file"},
    "fetch_and_index": {"args": '{"url": "https://...", "query": "<terms>"}', "desc": "Fetch a web page, archive it in sandbox.db, return its outline plus the sections matching query"},
    # Repository analysis (runtime/index_analysis.py); any graph/analysis action accepts path_prefix
    "get_hotspots": {"args": '{"repo": "<name>", "days": 90, "limit": 20}', "desc": "Files ranked by git churn x size"},
    "get_symbol_history": {"args": '{"repo": "<name>", "symbol": "<name|id>"}', "desc": "Commits that touched one symbol's lines"},
    "get_untested_symbols": {"args": '{"repo": "<name>", "include_private": false}', "desc": "Find functions/classes without a simple-name match in indexed test files (lexical evidence, not coverage)"},
    "get_class_hierarchy": {"args": '{"repo": "<name>", "symbol": "<class>"}', "desc": "Ancestors and descendants of a class, interface, or trait"},
    "find_implementations": {"args": '{"repo": "<name>", "symbol": "<interface|trait>"}', "desc": "Classes and impls that extend or implement a type"},
    "find_similar_symbols": {"args": '{"repo": "<name>", "threshold": 0.8, "symbol": "<optional name|id>", "structural": false}', "desc": "Near-duplicate functions (MinHash token shingles)"},
    "get_symbol_diff": {"args": '{"repo": "<name>", "symbol": "<name|id>", "ref": "HEAD"}', "desc": "One symbol's diff between a git ref and the working tree"},
    "get_pr_risk_profile": {"args": '{"repo": "<name>", "base": "origin/main"}', "desc": "Changed symbols scored by blast radius, tests, churn, and size"},
    "get_layer_violations": {"args": '{"repo": "<name>", "layers": [{"name": "ui", "paths": ["src/ui/**"]}, {"name": "core", "paths": ["src/core/**"]}]}', "desc": "Imports that break a declared layer order (or [[layers]] in .terser/config.toml)"},
    "list_workspaces": {"args": '{"repo": "<name>"}', "desc": "Monorepo members (npm/pnpm/yarn/lerna, Cargo, go.work, uv) with index counts"},
    "import_scip": {"args": '{"repo": "<name>", "path": "index.scip", "source_ref": "<optional compiler-input Git commit>", "position_encoding": "<optional utf-8|utf-16|utf-32 fallback>"}', "desc": "Load compiler occurrences and optionally associate them with the Git snapshot used to index"},
    "preview_rename": {"args": '{"repo": "<name>", "symbol": "<SCIP identity or indexed name>", "new_name": "<identifier>", "stage_session": "<optional unused overlay id>"}', "desc": "Plan a source-verified SCIP rename and optionally stage it in an overlay"},
    "get_framework_routes": {"args": '{"repo": "<name>", "framework": "<optional name>", "path_prefix": "<optional path>", "limit": 50}', "desc": "Identify framework route declarations with source and convention evidence"},
    "find_cross_repo_contracts": {"args": '{"repo": "<provider>", "repos": ["<consumer>"], "limit": 50}', "desc": "Find candidate HTTP consumers of declared routes across indexed repositories"},
    "get_code_graph": {"args": '{"repo": "<name>", "symbol": "<id or path>", "direction": "both", "depth": 2}', "desc": "Traverse typed dependency edges with source locations and provenance"},
    "get_test_impact": {"args": '{"repo": "<name>", "symbol": "<id>", "depth": 4}', "desc": "Trace indexed tests to a symbol, file, or Git changes when no symbol is supplied"},
    "get_symbol_coverage": {"args": '{"repo": "<name>", "path": "lcov.info", "symbol": "<id>"}', "desc": "Intersect a symbol with line coverage from LCOV or Cobertura"},
    "find_structural_matches": {"args": '{"repo": "<name>", "kind": "call", "name": "<callee>", "language": "<optional parser name>"}', "desc": "Find structural nodes using Python AST or installed tree-sitter grammars"},
    "find_cross_repo_references": {"args": '{"repo": "<name>", "symbol": "<id>", "repos": ["<other>"]}', "desc": "Find references to the same global SCIP identity in other indexed repositories"},
    "winnow_symbols": {"args": '{"repo": "<name>", "query": "<terms>", "is_test": false, "filters": [{"field": "kind", "op": "eq", "value": "function"}], "limit": 20}', "desc": "Rank symbols and apply conjunctive typed filters (kind, name, path, complexity, direct_call, decorator); missing call evidence is unknown"},
    # Cross-session Repo Atlas & Co-Change Graph (runtime/repo_atlas.py)
    "repo_atlas": {"args": '{"path": "<optional folder>", "force": false}', "desc": "L0 cached module DAG, file/symbol counts, inter-module import edges, and entrypoints"},
    "module_surface": {"args": '{"module": "<dir>", "path": "<optional folder>", "limit": 40}', "desc": "L1 public API surface plus inbound/outbound cross-module import edges"},
    "hot_neighbors": {"args": '{"files": ["path/a.py"], "path": "<optional folder>", "limit": 8}', "desc": "Top-K co-changed and cross-session co-accessed neighbor files"},
    "record_project_fact": {"args": '{"key": "<name>", "value": "<fact>", "kind": "invariant|command|gotcha"}', "desc": "Persist a concise project invariant/command/gotcha across sessions"},
}

_ATLAS_ACTIONS = frozenset({"repo_atlas", "module_surface", "hot_neighbors", "record_project_fact"})

_CODE_MODE_ACTIONS = frozenset({
    "run_script", "code_search", "code_edit", "code_query", "slice_file", "code_search_batch", "code_outline", "run_checks",
})
_ANALYSIS_ACTIONS = frozenset({
    "get_hotspots", "get_symbol_history", "get_untested_symbols", "get_class_hierarchy",
    "find_implementations", "find_similar_symbols", "get_symbol_diff", "get_pr_risk_profile",
    "get_layer_violations", "list_workspaces", "import_scip", "preview_rename", "get_framework_routes", "find_cross_repo_contracts",
    "get_code_graph", "get_test_impact", "get_symbol_coverage",
    "find_structural_matches", "find_cross_repo_references", "winnow_symbols",
})

# Extra actions (index_openapi, freshness, reach cache, and the optional `index_extra_actions` registry)
# are listed in the menu without shadowing any built-in action.  See docs/index-core.md.
_BUILTIN_ACTIONS = frozenset(_ACTIONS_MENU)
try:
    from runtime import index_core_actions as _extra_registry_mod

    _ACTIONS_MENU.update(_extra_registry_mod.menu_entries(_BUILTIN_ACTIONS))
except Exception:  # never block server start on an optional registry
    pass


def index_dir(env: dict[str, str] | None = None) -> Path:
    e = env if env is not None else os.environ
    raw = (e.get("TERSER_INDEX_PATH") or "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    return state_home(e) / "code-index"


def _repo_slug(root: Path) -> str:
    norm = normalize_workspace(str(root))
    base = re.sub(r"[^a-zA-Z0-9_-]+", "-", root.name).strip("-") or "repo"
    short_hash = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:8]
    return f"{base}-{short_hash}"


def _add_import_tokens(node: ast.AST, tokens: set[str]) -> None:
    if isinstance(node, ast.Import):
        for alias in node.names:
            for part in alias.name.split("."):
                if len(part) >= 2:
                    tokens.add(part)
    elif isinstance(node, ast.ImportFrom):
        if node.module:
            for part in node.module.split("."):
                if len(part) >= 2:
                    tokens.add(part)
        for alias in node.names:
            if alias.name != "*" and len(alias.name) >= 2:
                tokens.add(alias.name)


def _collect_stmt_imports(root: ast.AST, tokens: set[str]) -> None:
    """Collect imports reachable from `root` by visiting statements only.

    Import nodes are statements, and statements only live in body/orelse/finalbody,
    exception-handler bodies, and match-case bodies, so skipping expression nodes gives
    the same tokens as `ast.walk` at a fraction of the cost.
    """
    stack: list[ast.AST] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            _add_import_tokens(node, tokens)
            continue
        for field in ("body", "orelse", "finalbody"):
            val = getattr(node, field, None)
            if isinstance(val, list):
                stack.extend(x for x in val if isinstance(x, ast.stmt))
        for handler in getattr(node, "handlers", None) or ():
            stack.extend(handler.body)
        for case in getattr(node, "cases", None) or ():
            stack.extend(case.body)


def _extract_python_symbols_and_imports(rel_path: str, text: str) -> tuple[list[dict[str, Any]], set[str]]:
    """Single-pass Python AST extractor for both symbols and imported module/symbol tokens."""
    syms: list[dict[str, Any]] = []
    tokens: set[str] = set()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _extract_generic_symbols(rel_path, text), _extract_imports(rel_path, text)

    lines = text.splitlines()

    def _visit(node: ast.AST, prefix: str = "") -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "class" if isinstance(child, ast.ClassDef) else ("method" if prefix else "function")
                qual = f"{prefix}.{child.name}" if prefix else child.name
                start = getattr(child, "lineno", 1)
                end = getattr(child, "end_lineno", start) or start
                sig = lines[start - 1].strip() if 0 <= start - 1 < len(lines) else child.name
                doc_raw = ast.get_docstring(child)
                doc = doc_raw.splitlines()[0][:120] if doc_raw else ""
                syms.append({
                    "id": f"{rel_path}::{qual}",
                    "name": child.name,
                    "qualified_name": qual,
                    "kind": kind,
                    "file": rel_path,
                    "start_line": start,
                    "end_line": end,
                    "signature": sig[:160],
                    "doc": doc,
                })
                if isinstance(child, ast.ClassDef):
                    _visit(child, qual)
                else:
                    # Local imports inside functions/methods, collected in the same pass
                    _collect_stmt_imports(child, tokens)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                _add_import_tokens(child, tokens)
            elif isinstance(child, ast.stmt):
                _collect_stmt_imports(child, tokens)

    _visit(tree)
    return syms, tokens


def _extract_python_symbols(rel_path: str, text: str) -> list[dict[str, Any]]:
    syms, _ = _extract_python_symbols_and_imports(rel_path, text)
    return syms


_BRACE_EXTS = frozenset({
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs",
    ".java", ".kt", ".kts", ".cs", ".cpp", ".cc", ".cxx", ".c", ".h", ".hpp",
    ".php", ".swift", ".scala", ".dart", ".zig",
    ".sol", ".proto", ".graphql", ".gql", ".tf", ".hcl", ".groovy", ".gradle", ".hx", ".d",
    ".r", ".pl", ".pm", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".vue", ".svelte", ".mm",
    ".cu", ".cuh", ".hlsl", ".glsl", ".wgsl", ".odin", ".m",
})
_INDENT_EXTS = frozenset({".gd", ".nim", ".fs", ".fsx", ".elm", ".hs", ".mojo"})
_END_KW_EXTS = frozenset({".rb", ".lua", ".jl", ".cr"})
_DO_END_EXTS = frozenset({".ex", ".exs"})
_END_OPEN_RE = re.compile(r"\b(?:def|class|module|function|if|unless|for|while|until|begin|case|do)\b")
_END_CLOSE_RE = re.compile(r"\bend\b")
_DO_OPEN_RE = re.compile(r"\bdo\b(?!:)|\bfn\b")

# Per-language structural patterns for the extended extensions. Each regex names `name`
# (or `name2`) and optionally `kind`; a missing kind defaults to "function".
_I = re.IGNORECASE
_EXTRA_SYM_PATTERNS: dict[str, list[re.Pattern[str]]] = {}


def _extra(exts: str, *patterns: str, flags: int = 0) -> None:
    compiled = [re.compile(p, flags) for p in patterns]
    for ext in exts.split():
        _EXTRA_SYM_PATTERNS.setdefault(ext, []).extend(compiled)


_extra(".ex .exs", r"^\s*(?P<kind>defmodule|defprotocol|defimpl|defmacrop?|defp?|defstruct|defguardp?)\s+(?P<name>[A-Za-z_][\w.?!]*)")
_extra(".erl .hrl", r"^(?P<name>[a-z]\w*)\s*\(.*\)\s*(?:when\s.*)?->", r"^-(?P<kind>record|type|spec)\s*\(\s*(?P<name>[a-z]\w*)")
_extra(".hs", r"^(?P<kind>data|newtype|class|instance|type)\s+(?:\([^)]*\)\s*=>\s*)?(?P<name>[A-Z][\w']*)", r"^(?P<name>[a-z_][\w']*)\s*::")
_extra(".ml .mli", r"^\s*(?P<kind>let(?: rec)?|and|module(?: type)?|type|val|class|exception)\s+(?P<name>[A-Za-z_][\w']*)")
_extra(".fs .fsx", r"^\s*(?P<kind>let(?: rec| inline| private| mutable)*|member|type|module|exception)\s+(?:private\s+|internal\s+|this\.|_\.|__\.)?(?P<name>[A-Za-z_][\w']*)")
_extra(".clj .cljs .cljc", r"^\s*\((?P<kind>defn-?|defmacro|defprotocol|defrecord|deftype|defmulti|defmethod|defonce|def|ns)\s+(?:\^\S+\s+)?(?P<name>[^\s()\[\]{}]+)")
_extra(".lisp .el .scm", r"^\s*\((?P<kind>defun|defmacro|defvar|defparameter|defconst|defclass|defgeneric|defmethod|defstruct|define-syntax|define)\s+\(?(?P<name>[^\s()]+)")
_extra(".r", r"^\s*(?P<name>[A-Za-z_.][\w.]*)\s*(?:<-|<<-|=)\s*(?P<kind>function)\b", r"^\s*(?P<kind>setClass|setGeneric|R6Class)\s*\(\s*[\"'](?P<name>[\w.]+)")
_extra(".jl", r"^\s*(?:@\w+\s+)?(?P<kind>function|macro|struct|mutable struct|abstract type|primitive type|module|baremodule)\s+(?P<name>[A-Za-z_][\w!]*)",
       r"^\s*(?P<name>[A-Za-z_][\w!]*)\s*\([^)]*\)\s*=[^=]")
_extra(".nim", r"^\s*(?P<kind>proc|func|method|iterator|template|macro|converter)\s+`?(?P<name>[A-Za-z_]\w*)", r"^\s*(?P<name>[A-Z]\w*)\*?\s*(?:\[[^\]]*\])?\s*=\s*(?:ref\s+|ptr\s+)?(?P<kind>object|enum|tuple|concept|distinct)")
_extra(".cr", r"^\s*(?:private\s+|protected\s+|abstract\s+)*(?P<kind>def|class|struct|module|enum|macro|lib|annotation)\s+(?P<name>[A-Za-z_][\w.?!]*)")
_extra(".sol", r"^\s*(?:abstract\s+)?(?P<kind>contract|library|interface|function|modifier|event|struct|enum|error)\s+(?P<name>[A-Za-z_]\w*)")
_extra(".proto", r"^\s*(?P<kind>message|service|rpc|enum|extend)\s+(?P<name>[A-Za-z_][\w.]*)")
_extra(".graphql .gql", r"^\s*(?:extend\s+)?(?P<kind>type|input|interface|enum|union|scalar|query|mutation|subscription|fragment|directive)\s+@?(?P<name>[A-Za-z_]\w*)")
_extra(".tf .hcl", r'^\s*(?P<kind>resource|data|module|variable|output|provider)\s+"(?P<name>[^"]+)"(?:\s+"(?P<sub>[^"]+)")?')
_extra(".sh .bash .zsh", r"^\s*(?P<kind>function)\s+(?P<name>[A-Za-z_][\w:.-]*)", r"^\s*(?P<name>[A-Za-z_][\w:.-]*)\s*\(\)\s*(?:\{|$)")
_extra(".ps1 .psm1", r"^\s*(?P<kind>function|filter|class|enum|workflow|configuration)\s+(?P<name>[A-Za-z_][\w-]*)", flags=_I)
_extra(".pl .pm", r"^\s*(?P<kind>sub|package)\s+(?P<name>[A-Za-z_][\w:]*)")
_extra(".pas .pp", r"^\s*(?:class\s+)?(?P<kind>procedure|function|constructor|destructor|program|unit)\s+(?P<name>[A-Za-z_][\w.]*)", r"^\s*(?P<name>T[A-Za-z_]\w*)\s*=\s*(?P<kind>class|record|interface|object)\b", flags=_I)
_extra(".f90 .f95", r"^\s*(?:pure\s+|elemental\s+|recursive\s+|impure\s+|module\s+)*(?:(?:integer|real|logical|character|complex|double precision|type\([^)]*\))\s+)?(?P<kind>subroutine|function|module|program|submodule)\s+(?P<name>[A-Za-z_]\w*)", r"^\s*(?P<kind>type)\s*(?:,[^:]*)?::\s*(?P<name>[A-Za-z_]\w*)", flags=_I)
_extra(".mm .m", r"^\s*(?P<kind>@interface|@implementation|@protocol)\s+(?P<name>[A-Za-z_]\w*)", r"^[-+]\s*\([^)]*\)\s*(?P<name>[A-Za-z_]\w*)")
_extra(".elm", r"^(?P<kind>type alias|type|port module|port|module)\s+(?P<name>[A-Za-z][\w.]*)", r"^(?P<name>[a-z]\w*)\s*:")
_extra(".vb", r"^\s*(?:(?:Public|Private|Friend|Protected|Shared|Overrides|Overridable|MustOverride|NotOverridable|Async|Partial|ReadOnly|Static)\s+)*(?P<kind>Sub|Function|Class|Module|Structure|Interface|Enum|Property|Namespace)\s+(?P<name>[A-Za-z_]\w*)", flags=_I)
_extra(".cmake", r"^\s*(?P<kind>function|macro)\s*\(\s*(?P<name>[\w-]+)", flags=_I)
_extra(".cu .cuh .hlsl .glsl .wgsl", r"^\s*(?:(?:__global__|__device__|__host__|static|inline)\s+)*(?:[\w:<>]+\s+){1,3}\**(?!(?:if|for|while|switch|return|else|do|case)\b)(?P<name>[A-Za-z_]\w*)\s*\([^;]*$", r"^\s*(?P<kind>fn|struct)\s+(?P<name>[A-Za-z_]\w*)")
_extra(".v .sv", r"^\s*(?P<kind>module|interface|package|class|function|task|program)\s+(?:automatic\s+|static\s+)?(?:[\w\[\]:]+\s+)?(?P<name>[A-Za-z_]\w*)\s*[(#;]")
_extra(".vhd .vhdl", r"^\s*(?P<kind>entity|architecture|package|function|procedure|component)\s+(?:body\s+)?(?P<name>[A-Za-z_]\w*)", flags=_I)
_extra(".odin", r"^\s*(?P<name>[A-Za-z_]\w*)\s*::\s*(?P<kind>proc|struct|enum|union)\b")
_extra(".vue .svelte", r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?P<kind>function|class)\s+(?P<name>[A-Za-z_$][\w$]*)", r"^\s*(?:export\s+)?const\s+(?P<name>[A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>")


def _find_block_end_line(lines: list[str], start_idx: int, ext: str, max_scan: int = 400) -> int:
    """Compute accurate 1-based end_line for non-Python symbols using brace/indent/end scanning."""
    total = len(lines)
    limit = min(total, start_idx + max_scan)

    if ext in _BRACE_EXTS:
        depth = 0
        seen_open = False
        in_block_comment = False
        for i in range(start_idx, limit):
            ln = lines[i]
            j, n = 0, len(ln)
            quote: str | None = None
            while j < n:
                ch = ln[j]
                nxt = ln[j + 1] if j + 1 < n else ""
                if in_block_comment:
                    if ch == "*" and nxt == "/":
                        in_block_comment = False
                        j += 2
                        continue
                    j += 1
                    continue
                if quote is not None:
                    if ch == "\\":
                        j += 2
                        continue
                    if ch == quote:
                        quote = None
                    j += 1
                    continue
                if ch == "/" and nxt == "/":
                    break
                if ch == "/" and nxt == "*":
                    in_block_comment = True
                    j += 2
                    continue
                if ch in ("'", '"', "`"):
                    quote = ch
                    j += 1
                    continue
                if ch == "{":
                    depth += 1
                    seen_open = True
                elif ch == "}":
                    if seen_open:
                        depth -= 1
                        if depth <= 0:
                            return i + 1
                elif ch == ";" and not seen_open and i >= start_idx:
                    return i + 1
                j += 1
        return min(total, start_idx + 40)

    if ext in _INDENT_EXTS:
        base_indent = len(lines[start_idx]) - len(lines[start_idx].lstrip(" \t"))
        end_i = start_idx
        for i in range(start_idx + 1, limit):
            s = lines[i].strip()
            if not s or s.startswith("#"):
                continue
            ind = len(lines[i]) - len(lines[i].lstrip(" \t"))
            if ind <= base_indent:
                break
            end_i = i
        return end_i + 1

    if ext in _END_KW_EXTS or ext in _DO_END_EXTS:
        open_re = _DO_OPEN_RE if ext in _DO_END_EXTS else _END_OPEN_RE
        depth = 0
        for i in range(start_idx, limit):
            cleaned = re.sub(r"(['\"]).*?\1", "", lines[i])
            cleaned = re.sub(r"(?:#|--).*$", "", cleaned)
            if ext in _DO_END_EXTS and i == start_idx and not open_re.search(cleaned):
                return i + 1  # one-line `def x(a), do: ...`
            depth += len(open_re.findall(cleaned))
            depth -= len(_END_CLOSE_RE.findall(cleaned))
            if i > start_idx and depth <= 0:
                return i + 1
        return min(total, start_idx + 40)

    return min(total, start_idx + 25)


# Optional exact-span extraction via tree-sitter (`pip install tree-sitter-language-pack`).
# Falls back to the structural regex when the package or a grammar is unavailable.
_TS_LANG_BY_EXT = {
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "tsx", ".go": "go", ".rs": "rust", ".java": "java",
    ".kt": "kotlin", ".kts": "kotlin", ".cs": "csharp", ".c": "c", ".h": "c",
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".rb": "ruby", ".php": "php",
    ".swift": "swift", ".scala": "scala", ".lua": "lua",
}

# node type -> reported kind; containers are descended into, other symbols are not.
_TS_KINDS = {
    "function_declaration": "function", "generator_function_declaration": "function",
    "function_definition": "function", "function_item": "fn", "method_declaration": "method",
    "method_definition": "method", "method": "method", "singleton_method": "method",
    "constructor_declaration": "constructor", "class_declaration": "class", "class_definition": "class",
    "class_specifier": "class", "class": "class", "interface_declaration": "interface",
    "protocol_declaration": "interface", "struct_item": "struct", "struct_specifier": "struct",
    "struct_declaration": "struct", "enum_item": "enum", "enum_declaration": "enum",
    "enum_specifier": "enum", "trait_item": "trait", "trait_definition": "trait", "impl_item": "impl",
    "mod_item": "module", "module": "module", "namespace_definition": "namespace",
    "namespace_declaration": "namespace", "object_declaration": "object", "object_definition": "object",
    "type_alias_declaration": "type", "type_item": "type", "type_spec": "type",
}
_TS_CONTAINERS = frozenset({
    "class_declaration", "class_definition", "class_specifier", "class", "interface_declaration",
    "protocol_declaration", "struct_item", "trait_item", "trait_definition", "impl_item", "mod_item",
    "module", "namespace_definition", "namespace_declaration", "object_declaration", "object_definition",
    "struct_declaration", "enum_declaration",
})
_TS_NAME_NODES = frozenset({
    "identifier", "type_identifier", "field_identifier", "property_identifier", "constant",
    "simple_identifier", "name", "qualified_identifier", "scoped_identifier", "destructor_name",
    "operator_name",
})
_TS_PARSERS: dict[str, Any] = {}
_TS_DISABLED = object()
_TS_PARSER_TAG: str | None = None


class ParseBudget:
    """Dual-clock parse budget: C timeout_micros + Python thread_time cooperative checkpoints."""

    def __init__(self, max_thread_s: float = 1.5, timeout_micros: int = 2_000_000) -> None:
        self.max_thread_s = max_thread_s
        self.timeout_micros = timeout_micros
        self.start_thread = time.thread_time()
        self.steps = 0

    def checkpoint(self) -> bool:
        self.steps += 1
        if self.steps % 64 == 0:
            return (time.thread_time() - self.start_thread) <= self.max_thread_s
        return True


def _ts_parser(lang: str) -> Any:
    cached = _TS_PARSERS.get(lang)
    if cached is not None:
        return None if cached is _TS_DISABLED else cached
    parser: Any = _TS_DISABLED
    if not os.environ.get("TERSER_DISABLE_TREE_SITTER"):
        try:
            from tree_sitter_language_pack import get_parser  # type: ignore[import-not-found]

            parser = get_parser(lang)
            if hasattr(parser, "timeout_micros"):
                try:
                    parser.timeout_micros = 2_000_000
                except Exception:
                    pass
        except Exception:
            parser = _TS_DISABLED
    _TS_PARSERS[lang] = parser
    return None if parser is _TS_DISABLED else parser


def _ts_text(node: Any, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _ts_name(node: Any, src: bytes) -> str:
    field = "type" if node.type == "impl_item" else "name"
    target = node.child_by_field_name(field)
    if target is None:
        # C/C++ functions: follow the declarator chain to the identifier.
        decl = node.child_by_field_name("declarator")
        hops = 0
        while decl is not None and decl.type not in _TS_NAME_NODES and hops < 8:
            decl = decl.child_by_field_name("declarator") or (decl.named_children[0] if decl.named_children else None)
            hops += 1
        target = decl
    if target is None:
        for child in node.named_children:
            if child.type in _TS_NAME_NODES:
                target = child
                break
    if target is None:
        return ""
    return re.sub(r"\s+", "", _ts_text(target, src))[:120]


def _extract_treesitter_symbols(rel_path: str, text: str) -> list[dict[str, Any]] | None:
    lang = _TS_LANG_BY_EXT.get(Path(rel_path).suffix.lower())
    if not lang:
        return None
    parser = _ts_parser(lang)
    if parser is None:
        return None
    try:
        src = text.encode("utf-8")
        tree = parser.parse(src)
        lines = text.splitlines()
        syms: list[dict[str, Any]] = []
        stack: list[tuple[Any, str]] = [(tree.root_node, "")]
        budget_clock = ParseBudget()
        while stack:
            if not budget_clock.checkpoint():
                break
            node, prefix = stack.pop()
            for child in reversed(node.named_children):
                kind = _TS_KINDS.get(child.type)
                if kind is None:
                    if child.named_child_count and child.type not in ("block", "statement_block", "compound_statement"):
                        stack.append((child, prefix))
                    continue
                name = _ts_name(child, src)
                if not name:
                    continue
                start = child.start_point[0] + 1
                end = max(start, child.end_point[0] + 1)
                qual = f"{prefix}.{name}" if prefix else name
                sig = lines[start - 1].strip()[:160] if 0 < start <= len(lines) else ""
                syms.append({
                    "id": f"{rel_path}::{qual}@{start}",
                    "name": name.rsplit("::", 1)[-1].rsplit(".", 1)[-1],
                    "qualified_name": qual,
                    "kind": kind,
                    "file": rel_path,
                    "start_line": start,
                    "end_line": end,
                    "signature": sig,
                    "doc": "",
                })
                if child.type in _TS_CONTAINERS:
                    stack.append((child, qual))
        syms.sort(key=lambda x: (x["start_line"], x["end_line"]))
        return syms
    except Exception:
        return None


def _extract_generic_symbols(rel_path: str, text: str) -> list[dict[str, Any]]:
    ts_syms = _extract_treesitter_symbols(rel_path, text)
    if ts_syms is not None:
        return ts_syms
    syms: list[dict[str, Any]] = []
    lines = text.splitlines()
    ext = Path(rel_path).suffix.lower()
    extra = _EXTRA_SYM_PATTERNS.get(ext)
    for idx, line in enumerate(lines, start=1):
        kind = name = ""
        if extra:
            for rx in extra:
                em = rx.match(line)
                if em:
                    gd = em.groupdict()
                    name = gd.get("name") or gd.get("name2") or ""
                    if gd.get("sub"):
                        name = f"{name}.{gd['sub']}"
                    kind = (gd.get("kind") or "function").split()[-1].lstrip("@").lower()
                    break
        if not name:
            m = _GENERIC_SYM_RE.match(line)
            if not m:
                continue
            kind = m.group("kind")
            name = m.group("name")
        end_line = _find_block_end_line(lines, idx - 1, ext)
        syms.append({
            "id": f"{rel_path}::{name}@{idx}",
            "name": name,
            "qualified_name": name,
            "kind": kind,
            "file": rel_path,
            "start_line": idx,
            "end_line": end_line,
            "signature": line.strip()[:160],
            "doc": "",
        })
    return syms


_IMPORT_TOKEN_RE = re.compile(
    r"""(?m)^\s*(?:from\s+([\w.]+)\s+import\s+([\w,\s*]+)|import\s+([\w.,\s]+)|"""
    r"""(?:import|export).*?from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)|"""
    r"""use\s+([\w:]+)|using\s+([\w.]+))"""
)


def _extract_imports(rel_path: str, text: str) -> set[str]:
    """Extract normalized imported module/symbol tokens for import-graph blast-radius precision."""
    tokens: set[str] = set()
    if Path(rel_path).suffix.lower() == ".py":
        try:
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        for part in alias.name.split("."):
                            if len(part) >= 2:
                                tokens.add(part)
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        for part in node.module.split("."):
                            if len(part) >= 2:
                                tokens.add(part)
                    for alias in node.names:
                        if alias.name != "*" and len(alias.name) >= 2:
                            tokens.add(alias.name)
            return tokens
        except SyntaxError:
            pass
    for m in _IMPORT_TOKEN_RE.finditer(text):
        for g in m.groups():
            if not g:
                continue
            for tok in re.split(r"[/\\.:,\s]+", g):
                if tok and len(tok) >= 2 and tok not in (".", "..", "as"):
                    tokens.add(tok)
    return tokens


def _db_path(slug: str, env: dict[str, str] | None = None) -> Path:
    return index_dir(env) / f"{slug}.db"


def _meta_path(slug: str, env: dict[str, str] | None = None) -> Path:
    return index_dir(env) / f"{slug}.meta.json"


class AmbiguousRepositoryError(ValueError):
    """A repository selector matches more than one indexed checkout."""


def _resolve_repo_slug(repo: str, *, env: dict[str, str] | None = None) -> tuple[str, dict[str, Any]] | None:
    """Resolve `repo` name/prefix to `(slug, meta_dict)` using tiny `.meta.json` (O(1)).

    When `repo` is empty, auto-resolves from `cwd` (matching `source_root`) or the sole indexed repo.
    """
    idir = index_dir(env)
    if not idir.is_dir():
        return None
    if not repo:
        norm_cwd = normalize_workspace(os.getcwd())
        all_metas: list[tuple[str, dict[str, Any]]] = []
        for mp in sorted(idir.glob("*.meta.json")):
            try:
                m = json.loads(mp.read_text(encoding="utf-8"))
                if not isinstance(m, dict) or not m.get("source_root"):
                    continue
                slug = str(m.get("repo") or mp.name[:-10])
                sr = normalize_workspace(str(m.get("source_root") or ""))
                all_metas.append((slug, m))
            except Exception:
                continue
        containing = [(slug, m) for slug, m in all_metas if (sr := normalize_workspace(m["source_root"]))
                      and (norm_cwd == sr or norm_cwd.startswith(sr + "/"))]
        if containing:
            return max(containing, key=lambda item: len(item[1]["source_root"]))
        if len(all_metas) == 1:
            return all_metas[0]
        return None
    low = repo.lower()
    # 1. Exact or prefix match against tiny .meta.json files
    exact_meta = idir / f"{repo}.meta.json"
    candidates = [exact_meta] if exact_meta.is_file() else []
    if not candidates:
        exact_casefold = []
        for p in sorted(idir.glob("*.meta.json")):
            slug = p.name[:-10]  # strip ".meta.json"
            if slug.lower() == low:
                exact_casefold.append(p)
            elif slug.lower().startswith(low + "-"):
                candidates.append(p)
        if exact_casefold:
            candidates = exact_casefold
    valid = []
    for mp in candidates:
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
            if isinstance(m, dict) and m.get("source_root"):
                valid.append((str(m.get("repo") or mp.name[:-10]), m))
        except Exception:
            continue
    if len(valid) > 1:
        names = sorted(slug for slug, _ in valid)
        raise AmbiguousRepositoryError(f"Ambiguous repository `{repo}`; use an exact repository ID: "
                         + ", ".join(names[:20]) + (" (more omitted)" if len(names) > 20 else ""))
    return valid[0] if valid else None


def repo_slug_for_path(path: str, *, env: dict[str, str] | None = None) -> str:
    """Slug of the indexed repo whose source root contains (or equals) ``path``; '' if none."""
    idir = index_dir(env)
    target = normalize_workspace(path)
    if not target or not idir.is_dir():
        return ""
    best = ("", 0)
    for mp in idir.glob("*.meta.json"):
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            continue
        sr = normalize_workspace(str(m.get("source_root") or "")) if isinstance(m, dict) else ""
        if sr and (target == sr or target.startswith(sr + "/")) and len(sr) > best[1]:
            best = (str(m.get("repo") or mp.name[:-10]), len(sr))
    return best[0]


def _db_query_file_outline(slug: str, fp: str, *, env: dict[str, str] | None = None) -> list[dict[str, Any]] | None:
    dbp = _db_path(slug, env)
    if not dbp.is_file():
        return None
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, name, qualified_name, kind, file, start_line, end_line, signature, doc "
                "FROM symbols WHERE file = ? ORDER BY start_line ASC",
                (fp,),
            ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.Error:
        return None


def _db_query_search_symbols(slug: str, terms: list[str], limit: int, *, scope: str = "", env: dict[str, str] | None = None,
                             prior: bool = False, info: dict[str, Any] | None = None) -> list[dict[str, Any]] | None:
    """Identifier-aware BM25 symbol search (see `index_core_ranking`).

    ``TERSER_SYMBOL_RANKER=legacy`` restores the old LIKE 3/1 scorer.  When ``info`` is a dict it
    receives ``confidence``, ``gap``, ``fuzzy`` and ``total_matches`` for the ranked result.
    """
    dbp = _db_path(slug, env)
    if not dbp.is_file():
        return None
    from runtime import index_core_ranking as ranking

    legacy = str((env or os.environ).get("TERSER_SYMBOL_RANKER", "")).lower() == "legacy"
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            conn.row_factory = sqlite3.Row
            if not terms:
                return []
            cols = "id, name, qualified_name, kind, file, start_line, end_line, signature, doc"
            probes = list(terms) if legacy else ranking.split_terms_for_sql(terms)
            where = " OR ".join(
                "(lower(name) LIKE ? OR lower(qualified_name) LIKE ? OR lower(signature) LIKE ? OR lower(file) LIKE ?)"
                for _ in probes
            )
            params: list[str] = []
            for t in probes:
                like = f"%{t}%"
                params.extend([like, like, like, like])

            def in_scope(s: dict[str, Any]) -> bool:
                return not (scope and scope != "." and s["file"] != scope and not s["file"].startswith(scope + "/"))

            rows = [dict(r) for r in conn.execute(f"SELECT {cols} FROM symbols WHERE {where}", params).fetchall()]
            rows = [s for s in rows if in_scope(s)]
            if legacy:
                return ranking.legacy_rank(terms, rows, limit)
            n_docs = int(conn.execute("SELECT count(*) FROM symbols").fetchone()[0] or 0)
            qtoks = ranking.query_tokens(terms)
            df = {}
            for tok in qtoks:
                like = f"%{tok}%"
                df[tok] = int(conn.execute(
                    "SELECT count(*) FROM symbols WHERE lower(name) LIKE ? OR lower(qualified_name) LIKE ?",
                    (like, like)).fetchone()[0] or 0)
            pri = None
            if prior:
                st = dbp.stat()
                pri_files = ranking.file_prior(conn, (str(dbp), st.st_mtime_ns))
                if pri_files:
                    pri = {str(r["id"]): pri_files.get(str(r["file"]), 0.0) for r in rows}
            ranked = ranking.rank_rows(terms, rows, limit=limit, df=df, n_docs=max(n_docs, 1), prior=pri,
                                       raw_query=" ".join(terms))
            if not ranked["rows"]:
                # Typos / no substring candidate: bounded scan of the symbol table for a fuzzy pass.
                pool = [dict(r) for r in conn.execute(
                    f"SELECT {cols} FROM symbols LIMIT {ranking.MAX_FUZZY_VOCAB}").fetchall()]
                pool = [s for s in pool if in_scope(s)]
                ranked = ranking.rank_rows(terms, pool, limit=limit, df=None, n_docs=None, raw_query=" ".join(terms))
            if info is not None:
                info.update({k: ranked[k] for k in ("confidence", "gap", "fuzzy", "total_matches")})
            return ranked["rows"]
    except sqlite3.Error:
        return None


def _db_query_symbol_by_id(slug: str, sid: str, *, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    dbp = _db_path(slug, env)
    if not dbp.is_file():
        return None
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT id, name, qualified_name, kind, file, start_line, end_line, signature, doc "
                "FROM symbols WHERE id = ? OR qualified_name = ? LIMIT 1",
                (sid, sid),
            ).fetchone()
            return dict(row) if row else None
    except sqlite3.Error:
        return None


def _db_query_files(slug: str, *, env: dict[str, str] | None = None) -> list[str] | None:
    dbp = _db_path(slug, env)
    if not dbp.is_file():
        return None
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            rows = conn.execute("SELECT path FROM files ORDER BY path ASC").fetchall()
            return [str(r[0]) for r in rows]
    except sqlite3.Error:
        return None


def _db_query_symbols_by_ids(slug: str, ids: list[str], *, env: dict[str, str] | None = None) -> list[dict[str, Any]] | None:
    dbp = _db_path(slug, env)
    if not dbp.is_file():
        return None
    if not ids:
        return []
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            conn.row_factory = sqlite3.Row
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT id, name, qualified_name, kind, file, start_line, end_line, signature, doc "
                f"FROM symbols WHERE id IN ({placeholders}) ORDER BY file ASC, start_line ASC",
                ids,
            ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.Error:
        return None


def _db_query_repo_outline(slug: str, *, env: dict[str, str] | None = None) -> list[str] | None:
    dbp = _db_path(slug, env)
    if not dbp.is_file():
        return None
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            rows = conn.execute(
                "SELECT file, name FROM symbols ORDER BY file ASC, start_line ASC"
            ).fetchall()
            by_file: dict[str, list[str]] = {}
            for fp, name in rows:
                lst = by_file.setdefault(str(fp), [])
                if len(lst) < 8:
                    lst.append(str(name))
            return [f"{f}: {', '.join(names)}" for f, names in sorted(by_file.items())[:80]]
    except sqlite3.Error:
        return None


def _db_query_def_files(slug: str, sym_name: str, *, env: dict[str, str] | None = None) -> set[str] | None:
    dbp = _db_path(slug, env)
    if not dbp.is_file():
        return None
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            rows = conn.execute("SELECT DISTINCT file FROM symbols WHERE name = ?", (sym_name,)).fetchall()
            return {str(r[0]) for r in rows}
    except sqlite3.Error:
        return None


def _init_index_db(conn: sqlite3.Connection) -> None:
    from runtime.sqlite_store import configure_writer

    configure_writer(conn)
    try:
        conn.execute("PRAGMA mmap_size=67108864")
    except sqlite3.Error:
        pass
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE IF NOT EXISTS file_digests (path TEXT PRIMARY KEY, digest TEXT NOT NULL)")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS symbols (
            id TEXT PRIMARY KEY,
            name TEXT,
            qualified_name TEXT,
            kind TEXT,
            file TEXT,
            start_line INTEGER,
            end_line INTEGER,
            signature TEXT,
            doc TEXT
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sym_name ON symbols(name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sym_file ON symbols(file)")
    conn.execute("CREATE TABLE IF NOT EXISTS imports (src_file TEXT, token TEXT)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_imp_token ON imports(token)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_imp_src ON imports(src_file)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS file_stats (path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL)"
    )
    _ensure_content_fts(conn)


def _ensure_content_fts(conn: sqlite3.Connection) -> bool:
    """Create the trigram content table used to pre-filter text searches (SQLite >= 3.34).

    Bodies are stored lower-cased so `LIKE` candidates are a strict superset of the
    case-insensitive line matches `search_text` verifies against the files on disk.
    """
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS content_fts USING fts5(path UNINDEXED, body, tokenize='trigram')"
        )
        return True
    except sqlite3.Error:
        return False


def _content_fts_ready(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_fts'"
        ).fetchone()
        return bool(row)
    except sqlite3.Error:
        return False


def _write_index_db(
    slug: str,
    source_root: str,
    files: list[str],
    symbols: list[dict[str, Any]],
    import_edges: list[tuple[str, str]],
    file_digests: list[tuple[str, str]],
    *,
    observed_paths: set[str],
    file_stats: list[tuple[str, int, int]] | None = None,
    bodies: dict[str, str] | None = None,
    full_refresh: bool = True,
    missing_paths: set[str] | None = None,
    env: dict[str, str] | None = None,
    extractor_tag: str | None = None,
) -> tuple[int, int, set[str]]:
    """Write the repo index. `bodies` maps rel path -> lower-cased text for changed files only;
    unchanged files keep their existing trigram rows."""
    dbp = _db_path(slug, env)
    dbp.parent.mkdir(parents=True, exist_ok=True)
    target = str(dbp) if full_refresh else dbp.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(target, uri=not full_refresh, timeout=5.0)) as conn:
        _init_index_db(conn)
        fts = _content_fts_ready(conn)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if extractor_tag is not None and _extractor_tag() != extractor_tag:
                raise RuntimeError("Extractor changed during indexing; retry the refresh")
            if not full_refresh and extractor_tag is not None:
                stored = conn.execute("SELECT v FROM meta WHERE k='extractor'").fetchone()
                if stored != (extractor_tag,):
                    raise RuntimeError("Extractor changed since the full index; retry a full refresh")
            fresh_paths = set(files)
            if full_refresh:
                before = {r[0] for r in conn.execute("SELECT path FROM files")}
                # Paths added by another writer after our snapshot belong to its newer result.
                removed = (before & observed_paths) - fresh_paths
                changed = removed | (fresh_paths - before) | {rel for rel, _ in file_digests}
            else:
                changed = observed_paths.copy()
            # Do not publish a parse superseded by a same-size, same-timestamp edit.
            parsed_digests = dict(file_digests)
            for rel, mtime, size in file_stats or []:
                try:
                    current = (Path(source_root) / rel).stat()
                except OSError:
                    changed.discard(rel)
                    continue
                if ((current.st_mtime_ns, current.st_size) != (mtime, size)
                        or (rel in parsed_digests and _current_digest(Path(source_root) / rel) != parsed_digests[rel])):
                    changed.discard(rel)
            for rel in missing_paths or ():
                if (Path(source_root) / rel).is_file():
                    changed.discard(rel)
            previous_tag = conn.execute("SELECT v FROM meta WHERE k='extractor'").fetchone()
            if full_refresh and extractor_tag is not None and previous_tag != (extractor_tag,):
                # Do not publish a new global tag while retaining rows from the
                # previous extractor because a file changed during parsing.
                if any(rel not in changed for rel, _ in file_digests):
                    raise RuntimeError("Source changed during extractor refresh; retry indexing")
            if not changed and conn.execute("SELECT 1 FROM meta WHERE k='repo'").fetchone():
                return conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0], changed
            conn.execute("CREATE TEMP TABLE changed_paths (path TEXT PRIMARY KEY)")
            conn.executemany("INSERT INTO changed_paths VALUES (?)", ((rel,) for rel in changed))
            for table, col in (("files", "path"), ("file_digests", "path"), ("symbols", "file"),
                               ("imports", "src_file"), ("file_stats", "path"), ("content_fts", "path")):
                if table != "content_fts" or fts:
                    conn.execute(f"DELETE FROM {table} WHERE {col} IN (SELECT path FROM changed_paths)")
            if file_stats:
                conn.executemany("INSERT INTO file_stats VALUES (?,?,?)", (row for row in file_stats if row[0] in changed))
            if fts and bodies:
                conn.executemany("INSERT INTO content_fts(path, body) VALUES (?, ?)",
                                 ((rel, body) for rel, body in sorted(bodies.items()) if rel in changed))
            meta = [("indexed_at", str(round(time.time(), 1)))]
            if full_refresh:
                meta.extend([
                    ("repo", slug), ("source_root", source_root), ("extractor", extractor_tag or _extractor_tag()),
                    ("fts_engine", "trigram" if fts else f"unavailable:{sqlite3.sqlite_version}"),
                ])
            conn.executemany("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", meta)
            conn.executemany("INSERT INTO files(path) VALUES (?)", ((f,) for f in files if f in changed))
            conn.executemany("INSERT INTO file_digests VALUES (?,?)",
                             ((rel, digest) for rel, digest in file_digests if digest and rel in changed))
            conn.executemany(
                "INSERT OR REPLACE INTO symbols VALUES (?,?,?,?,?,?,?,?,?)",
                ((s["id"], s["name"], s["qualified_name"], s["kind"], s["file"], s["start_line"],
                  s["end_line"], s["signature"], s["doc"]) for s in symbols if s["file"] in changed),
            )
            conn.executemany("INSERT INTO imports(src_file, token) VALUES (?, ?)", (row for row in import_edges if row[0] in changed))
            return conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0], changed


def _update_index_db_file(
    slug: str,
    rel: str,
    exists: bool,
    syms: list[dict[str, Any]],
    imp_tokens: set[str],
    digest: str,
    *,
    stat: tuple[int, int] | None = None,
    body: str | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    dbp = _db_path(slug, env)
    if not dbp.is_file():
        return False
    try:
        with closing(sqlite3.connect(str(dbp), timeout=5.0)) as conn:
            _init_index_db(conn)
            fts = _content_fts_ready(conn)
            with conn:
                conn.execute("DELETE FROM symbols WHERE file = ?", (rel,))
                conn.execute("DELETE FROM imports WHERE src_file = ?", (rel,))
                conn.execute("DELETE FROM file_digests WHERE path = ?", (rel,))
                conn.execute("DELETE FROM file_stats WHERE path = ?", (rel,))
                if fts:
                    conn.execute("DELETE FROM content_fts WHERE path = ?", (rel,))
                if exists:
                    conn.execute("INSERT OR IGNORE INTO files(path) VALUES (?)", (rel,))
                    if digest:
                        conn.execute("INSERT INTO file_digests VALUES (?,?)", (rel, digest))
                    # Only record a stat when the body is stored too, so a stat match always
                    # implies the trigram row reflects that exact file version.
                    if stat is not None and (body is not None or not fts):
                        conn.execute("INSERT INTO file_stats VALUES (?,?,?)", (rel, stat[0], stat[1]))
                    if fts and body is not None:
                        conn.execute("INSERT INTO content_fts(path, body) VALUES (?, ?)", (rel, body))
                    conn.executemany(
                        "INSERT OR REPLACE INTO symbols VALUES (?,?,?,?,?,?,?,?,?)",
                        [
                            (
                                s.get("id", ""), s.get("name", ""), s.get("qualified_name", ""),
                                s.get("kind", ""), s.get("file", ""), int(s.get("start_line") or 1),
                                int(s.get("end_line") or 1), s.get("signature", ""), s.get("doc", ""),
                            )
                            for s in syms
                        ],
                    )
                    conn.executemany("INSERT INTO imports(src_file, token) VALUES (?, ?)", [(rel, t) for t in imp_tokens])
                else:
                    conn.execute("DELETE FROM files WHERE path = ?", (rel,))
        return True
    except sqlite3.Error:
        return False


def _query_db_importers(slug: str, tokens: set[str], *, env: dict[str, str] | None = None) -> set[str]:
    dbp = _db_path(slug, env)
    if not tokens or not dbp.is_file():
        return set()
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            qmarks = ",".join("?" for _ in tokens)
            rows = conn.execute(
                f"SELECT DISTINCT src_file FROM imports WHERE token IN ({qmarks})",
                list(tokens),
            ).fetchall()
            return {str(r[0]) for r in rows if r and r[0]}
    except sqlite3.Error:
        return set()


def _file_stats(root: Path, paths: list[str]) -> dict[str, os.stat_result | None]:
    """Read metadata once per file, reusing directory enumeration on dense Windows scopes."""
    grouped: dict[str, dict[str, str]] = defaultdict(dict)
    for rel in paths:
        parent, _, name = rel.rpartition("/")
        grouped[parent][name] = rel
    result: dict[str, os.stat_result | None] = {}
    for parent, names in grouped.items():
        if os.name == "nt" and len(names) >= 8:
            try:
                found = 0
                with os.scandir(root / parent) as entries:
                    for entry in entries:
                        rel = names.get(entry.name)
                        if rel is not None:
                            try:
                                result[rel] = entry.stat()
                            except OSError:
                                continue
                            found += 1
                            if found == len(names):
                                break
            except OSError:
                pass
        for rel in names.values():
            if rel not in result:
                try:
                    result[rel] = os.stat(os.path.join(root, rel))
                except OSError:
                    result[rel] = None
    return result


def _fingerprint(st: os.stat_result | None) -> tuple[int, int] | None:
    return (st.st_mtime_ns, st.st_size) if st is not None else None


def _text_candidates(
    slug: str, root: Path, files: list[str], needle: str, *, env: dict[str, str] | None = None,
) -> list[str]:
    """Return `files` (order kept) that may contain `needle` (case-insensitive).

    A non-matching file is skipped only when its current content digest matches
    the indexed version. This adds file reads but catches restored timestamps.
    Anything unindexed, changed, or unverifiable is always kept for a real scan.
    """
    low = needle.lower()
    if len(low) < 3 or not files:
        return files
    dbp = _db_path(slug, env)
    if not dbp.is_file():
        return files
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            conn.execute("BEGIN")
            if not _content_fts_ready(conn):
                return files
            digests = {str(path): str(digest) for path, digest in
                       conn.execute("SELECT path, digest FROM file_digests").fetchall()}
            phrase = '"' + low.replace('"', '""') + '"'
            matched = {str(r[0]) for r in conn.execute(
                "SELECT path FROM content_fts WHERE content_fts MATCH ?", (phrase,)
            ).fetchall()}
    except sqlite3.Error:
        return files
    return [rel for rel in files if rel in matched or rel not in digests
            or _current_digest(root / rel) != digests[rel]]


def _current_digest(file_path: Path) -> str | None:
    """Hash indexable content; uncertainty forces a scan or reparse."""
    try:
        return hashlib.sha256(_read_indexable_file(file_path)).hexdigest()
    except (OSError, ValueError):
        return None


def _read_indexable_file(file_path: Path) -> bytes:
    with file_path.open("rb") as handle:
        return _read_indexable_bytes(handle)


def _read_indexable_bytes(handle) -> bytes:
    raw = handle.read(_MAX_FILE_BYTES + 1)
    if len(raw) > _MAX_FILE_BYTES or b"\x00" in raw[:2048]:
        raise ValueError("File is oversized or binary")
    return raw


def _search_repo_text(slug: str, root: Path, files: list[str], args: dict[str, Any], env: dict[str, str] | None) -> dict:
    from runtime import user_filters

    q = str(args.get("query") or "")
    if not q:
        return {"matches": []}
    limit = max(1, min(100, int(args.get("limit") or 40)))
    scope = str(args.get("path") or "")
    if scope:
        try:
            scope = (root / scope).resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            return {"error": "Search path must stay within the indexed repo."}
    overlays = index_live.overlay_texts(slug, args, env)
    if args.get("regex") is True or args.get("glob") or args.get("live") is True:
        if overlays:
            return {"error": "Editor overlays support literal indexed search."}
        from runtime.grep_search import search

        return search(root, slug, q, scope, args, limit, env)
    if scope and scope != ".":
        files = [rel for rel in files if rel == scope or rel.startswith(scope + "/")]
        overlays = {rel: body for rel, body in overlays.items() if rel == scope or rel.startswith(scope + "/")}
    exact = args.get("case_sensitive") is True
    needle = q if exact else q.lower()
    hits: list[dict[str, Any]] = []
    has_ignore = user_filters.ignore_present(str(root), env)
    candidates = _text_candidates(slug, root, files, q, env=env)
    if overlays:
        candidates = sorted(set(candidates).union(overlays))
    for rel in candidates:
        if has_ignore and user_filters.ignored_by(str(root / rel), str(root), env=env):
            continue
        try:
            reader = (StringIO(overlays[rel], newline=None) if rel in overlays else
                      (root / rel).open(encoding="utf-8", errors="replace"))
            with reader as stream:
                for number, raw in enumerate(stream, 1):
                    line = raw.rstrip("\r\n")
                    found = (line if exact else line.lower()).find(needle)
                    if found < 0:
                        continue
                    if len(hits) == limit:
                        return {"repo": slug, "matches": hits, "truncated": True}
                    start = max(0, found - 48) if found >= 160 else 0
                    hits.append({"file": rel, "line": number, "text": line[start:start + 160]})
        except OSError:
            continue
    return {"repo": slug, "matches": hits}


def _index_single_file_with_imports(root: Path, file_path: Path) -> tuple[list[dict[str, Any]], set[str], str]:
    try:
        if not file_path.is_file():
            return [], set(), ""
        raw = _read_indexable_file(file_path)
    except (OSError, ValueError):
        return [], set(), ""
    rel = file_path.relative_to(root).as_posix()
    _, symbols, imports = _source_snapshot(rel, raw)
    return symbols, imports, hashlib.sha256(raw).hexdigest()


def _index_single_file(root: Path, file_path: Path) -> list[dict[str, Any]]:
    syms, _, _ = _index_single_file_with_imports(root, file_path)
    return syms


_PARALLEL_MIN_FILES = 48
_PREFETCH_MIN_FILES = 256
_PREFETCH_BATCH = 32
# Bump when symbol/import extraction output changes, so incremental re-index reparses everything.
_EXTRACTOR_VERSION = 1


def _parser_package_fingerprint(spec: Any) -> str:
    """Hash installed parser code and grammars, including same-version replacements."""
    roots = list(spec.submodule_search_locations or ())
    files: list[tuple[str, Path]] = []
    for root_name in sorted(roots):
        root = Path(root_name)
        try:
            files.extend((p.relative_to(root).as_posix(), p) for p in root.rglob('*')
                         if p.is_file() and '__pycache__' not in p.parts
                         and p.suffix.lower() not in ('.pyc', '.pyo'))
        except OSError:
            return 'unreadable'
    if not roots and spec.origin and spec.origin not in ('built-in', 'frozen'):
        files.append((Path(spec.origin).name, Path(spec.origin)))
    digest = hashlib.sha256()
    try:
        for name, path in sorted(files, key=lambda item: (item[0], str(item[1]))):
            digest.update(name.encode('utf-8', errors='surrogatepass'))
            digest.update(b'\0')
            digest.update(_parser_file_digest(path))
            digest.update(b'\0')
    except OSError:
        return 'unreadable'
    return digest.hexdigest()


_PARSER_FILE_MEMO: dict[tuple[str, int, int], bytes] = {}
_PARSER_MEMO_MIN_BYTES = 1024 * 1024


def _parser_file_digest(path: Path) -> bytes:
    """Content digest of one parser file; large grammar binaries are memoized per
    (path, size, mtime_ns) so repeated tag computations do not re-hash the language pack.
    Small files are always re-read, so same-size replacements are never missed."""
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    large = st.st_size >= _PARSER_MEMO_MIN_BYTES
    if large and key in _PARSER_FILE_MEMO:
        return _PARSER_FILE_MEMO[key]
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    out = h.digest()
    if large:
        if len(_PARSER_FILE_MEMO) > 512:
            _PARSER_FILE_MEMO.clear()
        _PARSER_FILE_MEMO[key] = out
    return out


def _extractor_tag() -> str:
    import importlib.metadata
    import importlib.util

    # Python's AST and the extractor implementation are parser inputs too.
    # Hash the installed module so source upgrades need not rely solely on a
    # manually bumped version, including editable installations.
    packages = [f"python:{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"]
    try:
        packages.append(f"implementation:{hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}")
    except OSError:
        packages.append("implementation:unreadable")
    if not os.environ.get("TERSER_DISABLE_TREE_SITTER"):
        for module, distribution in (("tree_sitter", "tree-sitter"),
                                     ("tree_sitter_language_pack", "tree-sitter-language-pack")):
            try:
                spec = importlib.util.find_spec(module)
                if spec is None:
                    packages.append(f"{distribution}:missing")
                else:
                    try:
                        version = importlib.metadata.version(distribution)
                    except importlib.metadata.PackageNotFoundError:
                        version = "unknown"
                    packages.append(f"{distribution}:{version}:{_parser_package_fingerprint(spec)}")
            except (ImportError, ValueError):
                packages.append(f"{distribution}:missing")
    else:
        packages.append("tree-sitter:disabled")
    # Native extraction can also populate the index. A changed binary must not
    # leave old records mixed with results produced by the new extractor.
    for name in (("terser-exec.exe", "terser-fast.exe") if os.name == "nt"
                 else ("terser-exec", "terser-fast")):
        binary = _PLUGIN_ROOT / "bin" / name
        try:
            if binary.is_file():
                packages.append(f"{name}:{hashlib.sha256(binary.read_bytes()).hexdigest()}")
                break
        except OSError:
            packages.append(f"{name}:unreadable")
            break
    return f"v{_EXTRACTOR_VERSION}-" + ";".join(packages)


def _load_parse_input(job: tuple[str, str]) -> tuple[str, str, str, tuple[int, int] | None]:
    root_s, rel = job
    fp = Path(root_s) / rel
    try:
        with fp.open("rb") as handle:
            st = os.fstat(handle.fileno())
            raw = _read_indexable_bytes(handle)
    except (OSError, ValueError):
        return rel, "", "", None
    return rel, raw.decode("utf-8", errors="replace"), hashlib.sha256(raw).hexdigest(), (st.st_mtime_ns, st.st_size)


def _parse_loaded_file(source: tuple[str, str, str, tuple[int, int] | None]) -> tuple:
    rel, text, digest, fingerprint = source
    if fingerprint is None:
        return rel, [], [], "", None, None
    symbols, imports = _extract_source(rel, text)
    return rel, symbols, sorted(imports), digest, fingerprint, text.lower()


def _parse_job(job: tuple[str, str]) -> tuple:
    """Parse one file (top-level so it can run in a worker process)."""
    return _parse_loaded_file(_load_parse_input(job))


def _index_workers(job_count: int, env: dict[str, str] | None) -> int:
    """Worker processes for parsing. Opt-in via TERSER_INDEX_WORKERS: measured on a
    1.5k-file repo, process start-up and result pickling cost more than parsing saves,
    and `spawn` re-imports the caller's __main__ module in every worker."""
    e = env if env is not None else os.environ
    raw = str(e.get("TERSER_INDEX_WORKERS") or "").strip()
    if raw.isdigit() and job_count >= _PARALLEL_MIN_FILES:
        from runtime.cpu_pressure import high_cpu_pressure
        if high_cpu_pressure(e):
            return 1
        return max(1, min(32, int(raw)))
    return 1


def _run_parse_jobs(root: Path, rels: list[str], env: dict[str, str] | None) -> list[tuple]:
    jobs = [(str(root), rel) for rel in rels]
    workers = _index_workers(len(jobs), env)
    if workers > 1 and len(jobs) > 1:
        try:
            from concurrent.futures import ProcessPoolExecutor

            with ProcessPoolExecutor(max_workers=workers) as pool:
                return list(pool.map(_parse_job, jobs, chunksize=16))
        except Exception:
            pass  # Spawn-restricted hosts fall back to serial parsing.
    elif os.name == "nt" and len(jobs) >= _PREFETCH_MIN_FILES and not (env if env is not None else os.environ).get("TERSER_INDEX_WORKERS"):
        from concurrent.futures import ThreadPoolExecutor

        # Overlap filesystem work while keeping parser objects on their owning thread.
        # Limit prefetched bodies so the executor cannot buffer an entire large repo.
        results = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            for start in range(0, len(jobs), _PREFETCH_BATCH):
                results.extend(_parse_loaded_file(source) for source in pool.map(
                    _load_parse_input, jobs[start:start + _PREFETCH_BATCH],
                ))
        return results
    return [_parse_job(j) for j in jobs]


def _skip_rel(rel: str) -> bool:
    parts = rel.split("/")
    return any(part in _SKIP_DIRS or part.startswith(".") for part in parts[:-1])


def _list_source_files(root: Path, _depth: int = 0, *, snapshot: dict | None = None) -> list[str]:
    """Source files under ``root`` minus project `[index] skip` globs and `.contextignore` matches."""
    files = _list_source_files_raw(root, _depth, snapshot=snapshot)
    if _depth:
        return files
    try:
        from runtime import index_analysis, user_filters

        skip, _ = index_analysis.index_rules(root)
        has_ignore = user_filters.ignore_present(str(root))
    except Exception:
        return files
    if not skip and not has_ignore:
        return files
    return [
        f for f in files
        if not any(index_analysis.glob_match(f, g) for g in skip)
        and not (has_ignore and user_filters.ignored_by(str(root / f), str(root)))
    ]


def _project_exts(root: Path) -> frozenset[str]:
    try:
        from runtime import index_analysis

        return frozenset(index_analysis.index_rules(root)[1])
    except Exception:
        return frozenset()


def _list_source_files_raw(root: Path, _depth: int = 0, *, snapshot: dict | None = None) -> list[str]:
    """List candidate source files, honoring .gitignore when `root` is inside a git work tree.

    Submodules / nested repos show up in `git ls-files` as a single directory entry; they are
    listed recursively so their code stays indexed exactly as the plain directory walk did.
    """
    extra_exts = _project_exts(root)
    try:
        import subprocess

        from runtime.config import no_window_kwargs

        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            **no_window_kwargs(),
        )
        if proc.returncode == 0:
            out: set[str] = set()
            rels = [item.rstrip("/") for item in proc.stdout.decode("utf-8", errors="replace").split("\0")
                    if item and not _skip_rel(item.rstrip("/") + "/x")]
            for rel, st in _file_stats(root, rels).items():
                if st is None:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if _depth < 4 and not Path(rel).name.startswith("."):
                        out.update(f"{rel}/{sub}" for sub in _list_source_files(root / rel, _depth + 1))
                    continue
                suffix = Path(rel).suffix.lower()
                if (suffix in _CODE_EXTS or suffix in extra_exts) and stat.S_ISREG(st.st_mode):
                    out.add(rel)
                    if snapshot is not None:
                        snapshot[rel] = st
            return sorted(out)
    except Exception:
        pass
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith("."))
        for fname in sorted(filenames):
            fp = Path(dirpath) / fname
            if fp.suffix.lower() in _CODE_EXTS or fp.suffix.lower() in extra_exts:
                files.append(fp.relative_to(root).as_posix())
    return sorted(files)


def _load_existing_rows(slug: str, env: dict[str, str] | None) -> dict[str, tuple[int, int, str]]:
    """Load fingerprints only. SQLite retains rows for unchanged files."""
    dbp = _db_path(slug, env)
    if not dbp.is_file():
        return {}
    try:
        with closing(sqlite3.connect(str(dbp), timeout=5.0)) as conn:
            tag = conn.execute("SELECT v FROM meta WHERE k = 'extractor'").fetchone()
            if not tag or tag[0] != _extractor_tag():
                return {}  # Different extractor -> reparse everything for consistent symbols.
            if not _content_fts_ready(conn):
                status = conn.execute("SELECT v FROM meta WHERE k = 'fts_engine'").fetchone()
                if status != (f"unavailable:{sqlite3.sqlite_version}",):
                    return {}  # Backfill when the SQLite build gains trigram support.
            return {path: (int(mtime), int(size), str(digest)) for path, mtime, size, digest in conn.execute(
                "SELECT s.path, s.mtime_ns, s.size, d.digest FROM file_stats s JOIN file_digests d ON d.path = s.path"
            )}
    except sqlite3.Error:
        return {}


def _native_scan_repo(root: Path, max_files: int = 5000) -> dict[str, dict[str, Any]] | None:
    """Use native Rust `terser-exec scan-index` for fast multi-language symbol & import extraction."""
    exec_bin = _PLUGIN_ROOT / "bin" / ("terser-exec.exe" if os.name == "nt" else "terser-exec")
    if not exec_bin.is_file():
        exec_bin = _PLUGIN_ROOT / "bin" / ("terser-fast.exe" if os.name == "nt" else "terser-fast")
    if not exec_bin.is_file():
        return None
    try:
        from runtime.config import no_window_kwargs

        proc = subprocess.run(
            [str(exec_bin), "scan-index", str(root), "--max-files", str(max(1, max_files))],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            **no_window_kwargs(),
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        out: dict[str, dict[str, Any]] = {}
        for line in proc.stdout.splitlines():
            if not line.startswith("{"):
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("file"), str):
                out[rec["file"]] = rec
        return out
    except (OSError, subprocess.SubprocessError):
        return None


def _refresh_parser_cache() -> None:
    global _TS_PARSER_TAG
    parser_tag = _extractor_tag()
    if parser_tag != _TS_PARSER_TAG:
        _TS_PARSERS.clear()
        _TS_PARSER_TAG = parser_tag


def _lockfile_pin_status(lockfile: str, distribution: str, installed: str) -> str:
    """Compare an installed version with a requirements-style ``name==version`` pin; read-only, bounded."""
    if not lockfile:
        return "not checked"
    path = Path(lockfile)
    try:
        if not path.is_absolute() or not path.is_file() or path.stat().st_size > 2_000_000:
            return "lockfile unreadable"
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "lockfile unreadable"
    norm = lambda value: re.sub(r"[-_.]+", "-", value).lower()
    for line in text.splitlines():
        m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9_.-]*)\s*(?:\[[^\]]*\])?\s*==\s*([^\s;#\\]+)", line)
        if m and norm(m.group(1)) == norm(distribution):
            return "match" if m.group(2) == installed else f"mismatch: lockfile pins {m.group(2)}, installed {installed}"
    return "not pinned"


def index_python_dependency(site_packages: str, distribution: str, package: str, *,
                            env: dict[str, str] | None = None, lockfile: str = "") -> dict[str, Any]:
    """Index one explicitly selected installed package without importing its code.

    RECORD establishes ownership, not integrity or lockfile compatibility. Refuse
    editable installs, namespace sharing and ambiguous or incomplete ownership.
    """
    from importlib.metadata import PathDistribution

    if not site_packages or not Path(site_packages).is_absolute():
        return {"error": "An absolute site-packages directory is required."}
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", package):
        return {"error": "Select a single top-level Python package name."}
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", distribution):
        return {"error": "Invalid distribution name."}
    site = Path(site_packages).resolve()
    if not site.is_dir():
        return {"error": "The site-packages directory does not exist."}
    normalize = lambda value: re.sub(r"[-_.]+", "-", value).lower()
    matches = []
    try:
        entries = list(site.glob("*.dist-info"))
        if len(entries) > 10000:
            return {"error": "Too many installed distributions to inspect."}
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            candidate = PathDistribution(entry)
            name = candidate.metadata.get("Name", "")
            if normalize(name) == normalize(distribution):
                matches.append(candidate)
        if len(matches) != 1:
            return {"error": "Distribution not found or ambiguous in the selected environment."}
        dist = matches[0]
        if dist.read_text("direct_url.json"):
            try:
                direct = json.loads(dist.read_text("direct_url.json") or "{}")
                if direct.get("dir_info", {}).get("editable"):
                    return {"error": "Editable installations require explicit source indexing."}
            except (ValueError, AttributeError):
                return {"error": "Invalid installation metadata."}
        records = dist.files
        if records is None or len(records) > 100000:
            return {"error": "Complete bounded RECORD metadata is required."}
        owned = {str(item).replace("\\", "/") for item in records}
        root = site / package
        if root.is_symlink() or not root.is_dir() or root.resolve().parent != site:
            return {"error": "Package is missing, binary-only, or resolves outside site-packages."}
        candidates = _list_source_files(root)
        if not candidates or len(candidates) > 5000:
            return {"error": "Package has no indexable sources or exceeds the 5000-file limit."}
        for rel in candidates:
            source = root / rel
            if source.is_symlink() or not source.resolve().is_relative_to(root.resolve()):
                return {"error": "Package source contains an unsafe symlink."}
            if f"{package}/{rel}" not in owned:
                return {"error": "Package contains source not owned by this distribution; namespace sharing is unsupported."}
        result = index_folder(str(root), env=env, max_files=5000)
        if "error" not in result and "skipped" not in result:
            result["dependency"] = {"distribution": dist.metadata.get("Name"), "version": dist.version,
                                    "origin": str(root), "site_packages": str(site),
                                    "ownership": "installed RECORD (not integrity-verified)",
                                    "lockfile_match": _lockfile_pin_status(lockfile, distribution, dist.version)}
        return result
    except (OSError, ValueError, KeyError) as exc:
        return {"error": f"Cannot inspect installation metadata: {type(exc).__name__}"}


def index_folder(path: str, *, env: dict[str, str] | None = None, max_files: int | None = None) -> dict[str, Any]:
    root = Path(os.path.expanduser(path)).resolve()
    if not root.is_dir():
        return {"error": f"Directory not found: {path}"}

    _refresh_parser_cache()
    extractor_tag = _extractor_tag()

    slug = _repo_slug(root)
    observed_paths = set(_db_query_files(slug, env=env) or [])
    existing = _load_existing_rows(slug, env)
    current: dict[str, os.stat_result | None] = {}
    rels = _list_source_files(root, snapshot=current)
    if max_files is not None and len(rels) > max_files:
        return {"repo": slug, "skipped": "file_limit", "files": len(rels)}

    # Incremental: verify bytes before reusing rows, even when timestamps match.
    reused: set[str] = set()
    to_parse: list[str] = []
    current.update(_file_stats(root, [rel for rel in rels if rel in existing and rel not in current]))
    for rel in rels:
        prev = existing.get(rel)
        if prev is not None:
            if current.get(rel) is None:
                continue
            if prev[:2] == _fingerprint(current[rel]) and _current_digest(root / rel) == prev[2]:
                reused.add(rel)
                continue
        to_parse.append(rel)

    parsed: dict[str, Any] = {}
    remaining_to_parse = list(to_parse)
    if len(to_parse) >= 20 and _ts_parser("rust") is None:
        native_map = _native_scan_repo(root, max_files=max_files or 5000)
        if native_map:
            still_needed: list[str] = []
            for rel in to_parse:
                rec = native_map.get(rel)
                if rec and not rec.get("py") and isinstance(rec.get("symbols"), list):
                    try:
                        body = (root / rel).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        still_needed.append(rel)
                        continue
                    parsed[rel] = (
                        rel,
                        rec["symbols"],
                        list(rec.get("imports") or ()),
                        str(rec.get("sha256") or ""),
                        (int(rec.get("mtime_ns") or 0), int(rec.get("size") or 0)),
                        body,
                    )
                else:
                    still_needed.append(rel)
            remaining_to_parse = still_needed
    if remaining_to_parse:
        for res in _run_parse_jobs(root, remaining_to_parse, env):
            parsed[res[0]] = res

    files: list[str] = []
    symbols: list[dict[str, Any]] = []
    import_edges: list[tuple[str, str]] = []
    file_digests: list[tuple[str, str]] = []
    file_stats: list[tuple[str, int, int]] = []
    bodies: dict[str, str] = {}
    for rel in rels:
        if rel in reused:
            files.append(rel)
            continue
        res = parsed.get(rel)
        if res is None or res[4] is None:
            continue
        _, f_syms, f_imps, digest, stat, body = res
        files.append(rel)
        symbols.extend(f_syms)
        import_edges.extend((rel, tok) for tok in f_imps)
        file_digests.append((rel, digest))
        if stat is not None and body is not None:
            file_stats.append((rel, stat[0], stat[1]))
            bodies[rel] = body

    if set(rels) != set(files):
        return {"error": "Some source files could not be indexed; retry the refresh"}

    try:
        file_count, symbol_count, _ = _write_index_db(
            slug, str(root), files, symbols, import_edges, file_digests,
            observed_paths=observed_paths, file_stats=file_stats, bodies=bodies, env=env,
            extractor_tag=extractor_tag,
        )
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        return {"error": f"Cannot update index for {root}: {exc}"}
    try:  # reparsed files may have changed: stop counting their served results as current
        from runtime import index_core_freshness as _fresh_idx

        _fresh_idx.LEDGER.edited([rel for rel in rels if rel not in reused])
    except Exception:
        pass
    meta = {
        "repo": slug,
        "source_root": str(root),
        "indexed_at": round(time.time(), 1),
        "file_count": file_count,
        "symbol_count": symbol_count,
    }
    try:
        head = (_git(root, ["rev-parse", "HEAD"]) or "").strip()
        meta["indexed_head"] = head if len(head) >= 7 else None
    except Exception:
        meta["indexed_head"] = None
    atomic_write_json(_meta_path(slug, env), meta)
    # Remove any legacy monolithic `<slug>.json` now superseded by `.db` + `.meta.json`
    try:
        (index_dir(env) / f"{slug}.json").unlink(missing_ok=True)
    except OSError:
        pass
    return {
        "repo": slug,
        "source_root": str(root),
        "files": file_count,
        "symbols": symbol_count,
        "reparsed": len(to_parse),
        "reused": len(reused),
    }


def _load_repo(repo: str, *, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    idir = index_dir(env)
    if not idir.is_dir():
        return None
    # Prefer SQLite + tiny .meta.json (fast, O(1) metadata)
    resolved = _resolve_repo_slug(repo, env=env)
    if resolved is not None:
        slug, meta = resolved
        dbp = _db_path(slug, env)
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    files = [str(r[0]) for r in conn.execute("SELECT path FROM files ORDER BY path ASC").fetchall()]
                    syms = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT id, name, qualified_name, kind, file, start_line, end_line, signature, doc FROM symbols"
                        ).fetchall()
                    ]
                return {
                    "repo": slug,
                    "source_root": meta.get("source_root", ""),
                    "indexed_at": meta.get("indexed_at", 0),
                    "file_count": len(files),
                    "symbol_count": len(syms),
                    "source_files": files,
                    "symbols": syms,
                }
            except sqlite3.Error:
                pass
    # Legacy .json fallback
    if not repo:
        norm_cwd = normalize_workspace(os.getcwd())
        legacy_docs: list[dict[str, Any]] = []
        for p in sorted(idir.glob("*.json")):
            if p.name.endswith(".meta.json"):
                continue
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(d, dict):
                    continue
                sr = normalize_workspace(str(d.get("source_root") or ""))
                if norm_cwd and sr and (norm_cwd == sr or norm_cwd.startswith(sr + "/") or sr.startswith(norm_cwd + "/")):
                    return d
                legacy_docs.append(d)
            except Exception:
                continue
        return legacy_docs[0] if len(legacy_docs) == 1 else None
    direct = idir / f"{repo}.json"
    if direct.is_file():
        try:
            return json.loads(direct.read_text(encoding="utf-8"))
        except Exception:
            return None
    low = repo.lower()
    for p in idir.glob("*.json"):
        if p.name.endswith(".meta.json"):
            continue
        if p.stem.lower() == low or p.stem.lower().startswith(low + "-"):
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
    return None


def reindex_files(repo: str, paths: list[str], *, env: dict[str, str] | None = None) -> set[str]:
    """Refresh the queued paths in one transaction, without walking the rest of the index."""
    from runtime import index_analysis, user_filters

    _refresh_parser_cache()
    extractor_tag = _extractor_tag()

    metadata_path = _meta_path(repo, env)
    try:
        meta = json.loads(metadata_path.read_text(encoding="utf-8"))
        root = Path(meta["source_root"]).resolve()
        if not _db_path(repo, env).is_file() or not root.is_dir():
            return set()
    except (OSError, KeyError, ValueError, TypeError):
        return set()

    try:
        with closing(sqlite3.connect(str(_db_path(repo, env)), timeout=5.0)) as conn:
            stored_tag = conn.execute("SELECT v FROM meta WHERE k='extractor'").fetchone()
    except sqlite3.Error:
        return set()
    if stored_tag != (extractor_tag,):
        # A per-file refresh cannot safely mix extraction generations. Rebuild
        # the repository before reporting the requested paths as refreshed.
        result = index_folder(str(root), env=env)
        if "error" in result or "skipped" in result:
            return set()
        refreshed = set()
        for path in paths:
            try:
                Path(path).resolve().relative_to(root)
                refreshed.add(path)
            except (OSError, RuntimeError, ValueError):
                continue
        return refreshed

    skip, ext = index_analysis.index_rules(root)
    has_ignore = user_filters.ignore_present(str(root), env)
    relative: dict[str, str] = {}
    jobs = []
    missing_paths: set[str] = set()
    for path in paths:
        try:
            file = Path(path).resolve()
            rel = file.relative_to(root).as_posix()
        except (OSError, RuntimeError, ValueError):
            continue
        relative[rel] = path
        if not file.is_file():
            missing_paths.add(rel)
            continue
        if (file.suffix.lower() in _CODE_EXTS or file.suffix.lower() in ext) and (
            not _skip_rel(rel) and not any(index_analysis.glob_match(rel, rule) for rule in skip)
            and not (has_ignore and user_filters.ignored_by(str(file), str(root), env=env))
        ):
            jobs.append(rel)

    files = []
    symbols = []
    import_edges = []
    file_digests = []
    file_stats = []
    bodies = {}
    for rel, entries, imports, digest, fingerprint, body in _run_parse_jobs(root, jobs, env):
        if fingerprint is None:
            if (root / rel).is_file():
                files.append(rel)
                file_digests.append((rel, ""))
            else:
                missing_paths.add(rel)
            continue
        files.append(rel)
        symbols.extend(entries)
        import_edges.extend((rel, token) for token in imports)
        file_digests.append((rel, digest))
        file_stats.append((rel, *fingerprint))
        bodies[rel] = body
    if not relative:
        return set()
    try:
        file_count, symbol_count, indexed = _write_index_db(
            repo, str(root), files, symbols, import_edges, file_digests,
            observed_paths=set(relative), file_stats=file_stats, bodies=bodies,
            full_refresh=False, missing_paths=missing_paths, env=env, extractor_tag=extractor_tag,
        )
    except (OSError, sqlite3.Error, RuntimeError):
        return set()
    meta.update(file_count=file_count, symbol_count=symbol_count, indexed_at=round(time.time(), 1))
    atomic_write_json(metadata_path, meta)
    for rel in indexed:
        _invalidate_symbol_dedup(repo, rel)
    try:
        from runtime import index_core_freshness as _fresh

        _fresh.LEDGER.edited(list(indexed))
    except Exception:
        pass
    return {relative[rel] for rel in indexed}


def reindex_file(file_path: str, *, env: dict[str, str] | None = None) -> bool:
    fp = Path(file_path).resolve()
    if fp.suffix.lower() not in _CODE_EXTS:
        return False
    norm_fp = normalize_workspace(str(fp))
    idir = index_dir(env)
    if not idir.is_dir():
        return False

    # Fast O(1) SQLite + .meta.json path (avoids reading/rewriting multi-MB repo JSON)
    for meta_file in idir.glob("*.meta.json"):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(meta, dict):
            continue
        sr = str(meta.get("source_root") or "")
        norm_sr = normalize_workspace(sr)
        if not norm_sr or not norm_fp.startswith(norm_sr + "/"):
            continue
        slug = str(meta.get("repo") or meta_file.name[:-10])
        dbp = _db_path(slug, env)
        if not dbp.is_file():
            continue
        return bool(reindex_files(slug, [str(fp)], env=env))

    # Legacy .json fallback
    for meta_file in idir.glob("*.json"):
        if meta_file.name.endswith(".meta.json"):
            continue
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        sr = str(data.get("source_root") or "")
        norm_sr = normalize_workspace(sr)
        if not norm_sr or not norm_fp.startswith(norm_sr + "/"):
            continue
        root = Path(sr)
        try:
            rel = fp.relative_to(root).as_posix()
        except ValueError:
            continue
        syms = [s for s in (data.get("symbols") or []) if s.get("file") != rel]
        files = set(data.get("source_files") or [])
        new_syms_leg: list[dict[str, Any]] = []
        new_imps_leg: set[str] = set()
        digest_leg = ""
        if fp.is_file():
            files.add(rel)
            new_syms_leg, new_imps_leg, digest_leg = _index_single_file_with_imports(root, fp)
            syms.extend(new_syms_leg)
        else:
            files.discard(rel)
        data["source_files"] = sorted(files)
        data["symbols"] = syms
        data["file_count"] = len(files)
        data["symbol_count"] = len(syms)
        data["indexed_at"] = round(time.time(), 1)
        atomic_write_json(meta_file, data)
        _update_index_db_file(str(data.get("repo") or meta_file.stem), rel, fp.is_file(), new_syms_leg, new_imps_leg, digest_leg, env=env)
        return True
    return False


def _extract_source(rel: str, text: str) -> tuple[list[dict[str, Any]], set[str]]:
    if Path(rel).suffix.lower() == ".py":
        return _extract_python_symbols_and_imports(rel, text)
    return _extract_generic_symbols(rel, text), _extract_imports(rel, text)


@lru_cache(maxsize=16)
def _source_snapshot(rel: str, raw: bytes) -> tuple[list[str], list[dict[str, Any]], set[str]]:
    text = raw.decode("utf-8", errors="replace")
    symbols, imports = _extract_source(rel, text)
    return text.splitlines(), symbols, imports


_SESSION_SYMBOL_DEDUP: dict[tuple[str, str, str], tuple[str, str, int]] = {}
_SESSION_CALL_SEQ = 0
_REFRESH_COOLDOWN: dict[str, tuple[float, str]] = {}
_WRR_WEIGHTS = {"identity": 2.0, "lexical": 1.0, "similarity": 0.8, "structural": 0.4}
_WRR_K = 60.0
_SHAPE_QUAL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*|\.[A-Za-z_][A-Za-z0-9_]*)+)\b")
_SHAPE_CAMEL_RE = re.compile(r"\b([a-z]+[A-Z][A-Za-z0-9]*|[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*)\b")
_SHAPE_SNAKE_RE = re.compile(r"\b([a-zA-Z0-9]+_[a-zA-Z0-9_]+)\b")
_EXT_SUFFIX_RE = re.compile(r"\.(?:py|ts|tsx|js|jsx|rs|go|java|cpp|c|h|md|json|toml|yaml|yml)$", re.I)


def _invalidate_symbol_dedup(repo_slug: str, rel_file: str | None = None) -> None:
    if not repo_slug:
        return
    if rel_file is None:
        for k in [k for k in _SESSION_SYMBOL_DEDUP if k[1] == repo_slug]:
            _SESSION_SYMBOL_DEDUP.pop(k, None)
        return
    norm = rel_file.replace("\\", "/")
    for k, v in list(_SESSION_SYMBOL_DEDUP.items()):
        if k[1] == repo_slug and v[1].replace("\\", "/") == norm:
            _SESSION_SYMBOL_DEDUP.pop(k, None)


def detect_query_shape(query: str) -> dict[str, Any]:
    """Extract up to 3 source-shaped tokens (qualified, camelCase, snake_case) for exact pinning."""
    q = str(query or "")
    qualified = [m for m in _SHAPE_QUAL_RE.findall(q) if not _EXT_SUFFIX_RE.search(m)]
    camel = _SHAPE_CAMEL_RE.findall(q)
    snake = _SHAPE_SNAKE_RE.findall(q)
    tokens = list(dict.fromkeys([*qualified, *camel, *snake]))[:3]
    return {"tokens": tokens, "has_shape": bool(tokens)}


def fused_score_ceiling(active_channels: tuple[str, ...] = ("identity", "lexical", "similarity", "structural")) -> float:
    return sum(_WRR_WEIGHTS[c] / (_WRR_K + 1.0) for c in active_channels if c in _WRR_WEIGHTS)


def wrr_fuse_channels(channels: dict[str, list[str]]) -> dict[str, float]:
    """Weighted Reciprocal Rank fusion across identity/lexical/similarity/structural lists."""
    scores: dict[str, float] = {}
    for ch, ranked_ids in channels.items():
        w = _WRR_WEIGHTS.get(ch, 1.0)
        for rank, sid in enumerate(ranked_ids, 1):
            scores[sid] = scores.get(sid, 0.0) + w / (_WRR_K + rank)
    return scores


def calibrated_confidence(
    top_scores: list[float],
    *,
    ceiling: float | None = None,
    identity_hit: bool = False,
    stale: bool = False,
) -> float:
    """Calibrated [0, 1] confidence from score gap, strength, identity hit, and freshness."""
    if not top_scores or top_scores[0] <= 0:
        return 0.0
    top1 = float(top_scores[0])
    top2 = float(top_scores[1]) if len(top_scores) > 1 else 0.0
    gap = max(0.0, (top1 - top2) / max(1e-9, top1))
    ceil = ceiling if ceiling and ceiling > 0 else max(top1, fused_score_ceiling(("identity", "lexical")))
    strength = 1.0 - math.exp(-3.0 * top1 / ceil)
    score = 0.50 * strength + 0.30 * gap + (0.20 if identity_hit else 0.0) - (0.15 if stale else 0.0)
    return round(max(0.0, min(1.0, score)), 3)


def compute_verdict(
    matches: list[Any],
    *,
    confidence: float = 1.0,
    truncated: bool = False,
    size_withheld: int = 0,
    stale: bool = False,
) -> dict[str, Any]:
    """Honesty verdict contract: refuses `absent` when index is truncated or has size-withheld files."""
    if not matches:
        if truncated or size_withheld > 0:
            v = "degraded"
        else:
            v = "absent"
    elif truncated or size_withheld > 0 or stale:
        v = "degraded" if confidence < 0.45 else "ok"
    elif confidence < 0.35:
        v = "low_confidence"
    else:
        v = "ok"
    return {
        "verdict": v,
        "confidence": confidence,
        "truncated": bool(truncated),
        "size_withheld": int(size_withheld),
    }


def refresh_on_read(slug: str, meta: dict[str, Any], *, env: dict[str, str] | None = None) -> str:
    """Bounded refresh-on-read: 30s cooldown, 2.0s wall budget, <=50 dirty files inline."""
    now = time.time()
    prev = _REFRESH_COOLDOWN.get(slug)
    if prev and (now - prev[0]) < 30.0:
        return prev[1]
    root = Path(str(meta.get("source_root") or ""))
    if not root.is_dir() or not (root / ".git").exists():
        _REFRESH_COOLDOWN[slug] = (now, "undetermined")
        return "undetermined"
    try:
        from runtime.config import no_window_kwargs

        proc = subprocess.run(
            ["git", "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=normal"],
            cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=1.5, check=False,
            **no_window_kwargs(),
        )
        if proc.returncode != 0:
            _REFRESH_COOLDOWN[slug] = (now, "undetermined")
            return "undetermined"
        dirty: list[str] = []
        for rec in proc.stdout.decode("utf-8", errors="replace").split("\0"):
            if len(rec) > 3:
                dirty.append(str(root / rec[3:]))
        if not dirty:
            _REFRESH_COOLDOWN[slug] = (now, "fresh")
            return "fresh"
        if len(dirty) > 50:
            _REFRESH_COOLDOWN[slug] = (now, "too_many_files")
            return "too_many_files"
        reindex_files(slug, dirty, env=env)
        _REFRESH_COOLDOWN[slug] = (now, "refreshed")
        return "refreshed"
    except Exception:
        _REFRESH_COOLDOWN[slug] = (now, "undetermined")
        return "undetermined"


def _read_symbol_code(
    repo_doc: dict[str, Any],
    sym: dict[str, Any],
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    env: dict[str, str] | None = None,
    snapshots: dict[Path, bytes] | None = None,
    if_revision: str | None = None,
    session_id: str = "",
    max_lines: int | None = None,
    raw_mode: bool = False,
) -> dict[str, Any]:
    root = Path(str(repo_doc.get("source_root") or ""))
    rel = str(sym.get("file") or "")
    fp = root / rel
    try:
        raw = snapshots.get(fp) if snapshots is not None else None
        if raw is None:
            raw = _read_indexable_file(fp)
            if snapshots is not None:
                snapshots[fp] = raw
    except OSError:
        return {"error": f"Cannot read {fp}"}
    except ValueError:
        return {"error": f"Cannot verify indexed source for {rel}. Read the file directly."}
    lines, symbols, imports = _source_snapshot(rel, raw)
    slug = str(repo_doc.get("repo") or "")
    digest = hashlib.sha256(raw).hexdigest()
    if fp.suffix.lower() == ".py":
        matches = [current for current in symbols if current["id"] == sym.get("id")]
    else:
        identity = ("qualified_name", "kind", "signature")
        matches = [current for current in symbols if all(current[key] == sym.get(key) for key in identity)]
        # Generic IDs use a line number. A moved declaration can be recovered
        # by a unique signature, but identical declarations are ambiguous.
    if len(matches) > 1:
        dbp = _db_path(slug, env)
        fingerprint = None
        if slug and dbp.is_file():
            try:
                with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
                    fingerprint = conn.execute("SELECT digest FROM file_digests WHERE path = ?", (rel,)).fetchone()
            except sqlite3.Error:
                pass  # Legacy databases have no recorded digest.
        matches = [m for m in matches if m == sym] if fingerprint == (digest,) else []
        if len(matches) != 1:
            return {"error": f"Ambiguous symbol in {rel}. Refresh the index or read the exact range."}
    if len(matches) != 1:
        return {"error": f"Symbol `{sym.get('id')}` changed in {rel}. Refresh the index or read the file directly."}
    current = matches[0]
    if current != sym and slug:
        try:
            cur_st = fp.stat()
            cur_stat: tuple[int, int] | None = (cur_st.st_mtime_ns, cur_st.st_size) if cur_st.st_size == len(raw) else None
        except OSError:
            cur_stat = None
        _update_index_db_file(
            slug, rel, True, symbols, imports, digest, stat=cur_stat,
            body=raw.decode("utf-8", errors="replace").lower() if cur_stat else None, env=env,
        )
    s = max(current["start_line"], start_line or 1)
    e = min(current["end_line"], end_line if end_line is not None else len(lines), len(lines))
    if e < s:
        return {"error": f"Requested range does not overlap `{current['id']}` (lines {current['start_line']}-{current['end_line']})."}
    payload = {"id": current["id"], "file": rel, "start_line": s, "end_line": e, "_revision": digest}
    if if_revision == digest:
        return {**payload, "unchanged": True}

    global _SESSION_CALL_SEQ
    if session_id and not raw_mode and start_line is None and end_line is None:
        dedup_key = (session_id, slug, current["id"])
        prev_dedup = _SESSION_SYMBOL_DEDUP.get(dedup_key)
        if prev_dedup and prev_dedup[0] == digest[:16] and prev_dedup[1] == rel:
            return {
                **payload,
                "deduped": True,
                "source": f"# [already in context: {current['id']} ({rel} L{s}-L{e}) @ {digest[:8]}]",
            }
        _SESSION_CALL_SEQ += 1
        _SESSION_SYMBOL_DEDUP[dedup_key] = (digest[:16], rel, _SESSION_CALL_SEQ)

    source_lines = [f"{ln}: {lines[ln - 1]}" for ln in range(s, e + 1)]
    if not raw_mode and max_lines and len(source_lines) > max_lines:
        from runtime import entropy_prune

        lang = _TS_LANG_BY_EXT.get(fp.suffix.lower(), "")
        body_only = "\n".join(lines[s - 1 : e])
        pruned_body = entropy_prune.salience_truncate(body_only, lang, max_lines)
        return {**payload, "pruned": True, "source": pruned_body}
    return {**payload, "source": "\n".join(source_lines)}


def _assemble_sources(
    repo_doc: dict[str, Any], matches: list[dict[str, Any]], budget: int,
    *, env: dict[str, str] | None = None, session_id: str = "", raw_mode: bool = False,
) -> dict[str, Any]:
    snapshots: dict[Path, bytes] = {}
    chunks: list[dict[str, Any]] = []
    used = 0
    deferred: list[dict[str, Any]] = []
    budget = max(1, min(16_000, budget))
    per_sym_max_lines = max(25, budget // max(1, len(matches) * 6)) if not raw_mode else None
    for symbol in matches:
        code = _read_symbol_code(
            repo_doc, symbol, snapshots=snapshots, env=env,
            session_id=session_id, max_lines=per_sym_max_lines, raw_mode=raw_mode,
        )
        tokens = max(1, len(str(code.get("source") or "")) // 4)
        if used + tokens > budget:
            deferred.append({k: code.get(k) for k in ("id", "file", "start_line", "end_line")})
            continue
        chunks.append(code)
        used += tokens
    from runtime import task_router

    res = {"repo": repo_doc["repo"], "approx_tokens": used, "symbols": chunks, "deferred": deferred}
    res["offloadable"] = task_router.classify_offloadable(res)
    return res


def _task_search_terms(task: str) -> list[str]:
    words = re.findall(r"[A-Za-z_][\w.]{1,79}", task[:12000], re.ASCII)
    common = {"the", "and", "for", "this", "with", "from", "when", "how", "what", "where", "fix",
              "use", "code", "repo", "implement", "add", "look", "find", "test", "make", "into", "does", "is", "to", "in"}
    quoted = re.findall(r"`([A-Za-z_][\w.]{1,79})`", task[:12000], re.ASCII)
    return list(dict.fromkeys(w.rstrip(".").lower() for w in quoted + words if w.lower() not in common))[:12]


def _exec_filtered(args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run a safe argv command without shell=True; index >5KB stdout into FTS5 when intent is set."""
    import shlex
    import subprocess
    from runtime import context_sandbox
    from runtime.config import no_window_kwargs, record_savings, telemetry_session_id
    from runtime.tool_diagnostics import record_failure

    raw_argv = args.get("argv")
    if isinstance(raw_argv, list) and raw_argv:
        if not all(isinstance(item, str) for item in raw_argv):
            return {"error": "Each argv entry must be a string."}
        argv = raw_argv
    elif isinstance(args.get("command"), str) and args["command"].strip():
        try:
            argv = shlex.split(args["command"])
        except ValueError as exc:
            return {"error": f"Invalid command syntax: {exc}"}
    else:
        return {"error": "Provide `argv` (list of strings) or `command`."}

    if not argv or not argv[0]:
        return {"error": "Empty command."}
    intent = str(args.get("intent") or "").strip()
    cwd = str(args.get("cwd") or "").strip() or None
    timeout = max(1, min(60, int(args.get("timeout") or 30)))
    limit = max(1, min(10, int(args.get("limit") or 5)))
    src = os.environ if env is None else env
    host = src.get("TERSER_CLIENT_ID", "mcp")
    sid = telemetry_session_id(env, host=host)

    try:
        proc = subprocess.run(
            argv,
            shell=False,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        record_failure(host, sid, "execute_filtered", "timeout", env=env)
        return {
            "error": f"Command timed out after {timeout}s", "argv": argv,
            "stdout": (exc.stdout or b"").decode("utf-8", errors="replace"),
            "stderr": (exc.stderr or b"").decode("utf-8", errors="replace"),
        }
    except OSError as exc:
        record_failure(host, sid, "execute_filtered", "spawn_error", env=env)
        return {"error": f"Failed to execute {argv[0]}: {exc}"}

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    cmd_label = " ".join(argv)[:160]

    raw_bytes = len(stdout.encode("utf-8"))
    # Preserve failure diagnostics without filtering or truncating either stream.
    if proc.returncode != 0:
        record_failure(host, sid, "execute_filtered", "command_error", exit_code=proc.returncode, env=env)
        result = {"returncode": proc.returncode, "filtered": False, "raw_bytes": raw_bytes,
                  "stdout": stdout, "stderr": stderr}
        if raw_bytes + len(stderr.encode("utf-8")) > 8192:
            archive = context_sandbox.store_output(stdout + "\n" + stderr, command=cmd_label, env=env)
            if archive:
                result["archive_id"] = archive
        return result

    # Intent-driven filtering when stdout > 5 KB
    if raw_bytes > 5120 and intent:
        aid = context_sandbox.store_output(stdout, command=cmd_label, env=env, require_exact=True)
        matched = context_sandbox.query_output(aid, intent, limit=limit, env=env, require_hit=True) if aid else None
        if matched and len(matched) < len(stdout):
            record_savings(
                "fts_sandbox",
                len(stdout),
                len(matched),
                host=host,
                detail=argv[0],
                env=env,
            )
            return {
                "returncode": 0,
                "filtered": True,
                "archive_id": aid,
                "raw_bytes": raw_bytes,
                "output": matched,
                "stderr": stderr,
            }

    return {
        "returncode": 0,
        "filtered": False,
        "raw_bytes": raw_bytes,
        "output": stdout,
        "stderr": stderr,
    }


_BATCH_MAX_COMMANDS = 8


def _exec_batch(args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run up to 8 commands through ``_exec_filtered`` with one shared intent.

    Each command's output over 5 KB is archived and replaced by its lines matching the
    queries; failures keep their full output. Returns one compact text block.
    """
    commands = args.get("commands")
    if not isinstance(commands, list) or not commands:
        return {"error": "Provide `commands`: a list of command strings or argv lists."}
    if len(commands) > _BATCH_MAX_COMMANDS:
        return {"error": f"At most {_BATCH_MAX_COMMANDS} commands per batch."}
    queries = args.get("queries") or []
    if isinstance(queries, str):
        queries = [queries]
    intent = " ".join(str(q) for q in queries if str(q).strip())
    default_timeout = args.get("timeout")
    blocks: list[str] = []
    failed = 0
    for cmd in commands:
        # Per-command override object: {argv|command, intent?, timeout?, label?}.
        sub = {"cwd": args.get("cwd"), "limit": args.get("limit")}
        sub["timeout"] = default_timeout
        sub["intent"] = intent
        if isinstance(cmd, dict):
            if isinstance(cmd.get("argv"), list) and cmd["argv"]:
                sub["argv"] = cmd["argv"]
            elif isinstance(cmd.get("command"), str) and cmd["command"].strip():
                sub["command"] = cmd["command"]
            else:
                failed += 1
                blocks.append(f"## {str(cmd.get('label') or cmd)[:80]}\nerror: each command needs argv or command")
                continue
            if isinstance(cmd.get("intent"), str) and cmd["intent"].strip():
                sub["intent"] = (intent + " " + cmd["intent"]).strip()
            if cmd.get("timeout") is not None:
                sub["timeout"] = cmd["timeout"]
            label = str(cmd.get("label") or (sub.get("argv") and " ".join(sub["argv"]))
                          or sub.get("command") or "")[:160]
        elif isinstance(cmd, list):
            sub["argv"] = cmd
            label = " ".join(str(c) for c in cmd)
        elif isinstance(cmd, str) and cmd.strip():
            sub["command"] = cmd
            label = cmd
        else:
            failed += 1
            blocks.append(f"## command {len(blocks) + 1}\nerror: commands must be strings, argv lists, or objects")
            continue
        res = _exec_filtered(sub, env=env)
        if "error" in res:
            failed += 1
            blocks.append(f"## {label}\n{format_mcp_response('execute_filtered', res)}")
            continue
        failed += int(res.get("returncode", 0) != 0)
        head = f"## {label} (exit {res.get('returncode', 0)}"
        head += f", {res.get('raw_bytes', 0)} B, filtered" if res.get("filtered") else ""
        head += f", archive {res['archive_id']}" if res.get("archive_id") else ""
        body = str(res.get("output", res.get("stdout", "")) or "").rstrip()
        err = str(res.get("stderr") or "").rstrip()
        stderr_block = f"--- stderr ---\n{err}" if err else ""
        blocks.append("\n".join(x for x in (head + ")", body, stderr_block) if x))
    return {"batch": "\n\n".join(blocks), "failed_commands": failed}


# ---------------------------------------------------------------------------
# Graph actions: references, importers, call hierarchy, safety verdicts,
# changed symbols, dead code, and import cycles. All are computed from the
# stored index (symbols + import tokens) plus a fresh read of the files.
# ---------------------------------------------------------------------------

_GRAPH_ACTIONS = frozenset({
    "find_references", "find_importers", "get_call_hierarchy",
    "check_edit_safe", "check_delete_safe", "check_rename_safe",
    "get_changed_symbols", "find_dead_code", "get_dependency_cycles",
})
_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*")
_CALL_RE = re.compile(r"([A-Za-z_$][\w$]*)\s*\(")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_GIT_REF_RE = re.compile(r"^[\w./~^@{}-]+$")
_GENERIC_STEMS = frozenset({"__init__", "index", "mod", "main", "lib"})
_DEAD_SKIP_NAMES = frozenset({"main", "setUp", "tearDown", "setUpClass", "tearDownClass", "setUpModule", "tearDownModule"})
_LANG_FAMILY = {
    ".py": "py", ".js": "js", ".jsx": "js", ".ts": "js", ".tsx": "js", ".mjs": "js", ".cjs": "js",
    ".c": "c", ".h": "c", ".cpp": "c", ".cc": "c", ".cxx": "c", ".hpp": "c", ".kt": "kt", ".kts": "kt",
}
_SAFE_CAUTION_FILES = 5


def _simple_name(name: str) -> str:
    """`Foo.bar` -> `bar`, `a::b` -> `b`, `Vec<T>` -> `Vec`."""
    base = str(name or "").split("<", 1)[0]
    parts = _IDENT_RE.findall(base)
    return parts[-1] if parts else ""


def _word_re(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")


def _is_test_path(rel: str) -> bool:
    low = rel.lower()
    parts = low.split("/")
    name = parts[-1]
    return (
        any(p in ("test", "tests", "__tests__", "spec") for p in parts[:-1])
        or name.startswith("test_")
        or Path(name).stem.endswith(("_test", "_spec"))
        or ".test." in name
        or ".spec." in name
    )


class _GraphCtx:
    """Lazy file reader + index views shared by one graph request."""

    def __init__(self, doc: dict[str, Any], env: dict[str, str] | None) -> None:
        self.doc = doc
        self.env = env
        self.slug = str(doc.get("repo") or "")
        self.root = Path(str(doc.get("source_root") or ""))
        self.files: list[str] = [str(f) for f in doc.get("source_files", [])]
        self.symbols: list[dict[str, Any]] = list(doc.get("symbols", []))
        self._texts: dict[str, str | None] = {}
        self._imports: dict[str, set[str]] | None = None

    def text(self, rel: str) -> str | None:
        if rel not in self._texts:
            try:
                self._texts[rel] = (self.root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                self._texts[rel] = None
        return self._texts[rel]

    def candidates(self, needle: str) -> list[str]:
        return _text_candidates(self.slug, self.root, self.files, needle, env=self.env)

    def defs_named(self, name: str) -> list[dict[str, Any]]:
        return [s for s in self.symbols if _simple_name(s.get("name", "")) == name]

    def imports(self) -> dict[str, set[str]]:
        """Import tokens per file, from the SQLite `imports` table or re-extracted."""
        if self._imports is not None:
            return self._imports
        out: dict[str, set[str]] = {}
        dbp = _db_path(self.slug, self.env)
        loaded = False
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
                    for src, tok in conn.execute("SELECT src_file, token FROM imports").fetchall():
                        out.setdefault(str(src), set()).add(str(tok))
                loaded = True
            except sqlite3.Error:
                out = {}
        if not loaded:
            for rel in self.files:
                text = self.text(rel)
                if text is not None:
                    out[rel] = _extract_imports(rel, text)
        self._imports = out
        return out


def _graph_ctx(args: dict[str, Any], env: dict[str, str] | None) -> _GraphCtx | dict[str, Any]:
    repo_name = str(args.get("repo") or "").strip()
    doc = _load_repo(repo_name, env=env)
    if doc is None:
        return {"error": f"Repository `{repo_name}` not indexed. Call `index_folder` first."}
    ctx = _GraphCtx(doc, env)
    prefix = str(args.get("path_prefix") or "").strip().strip("/")
    if prefix:
        # Monorepo scoping: restrict every graph/analysis view to one subtree.
        ctx.files = [f for f in ctx.files if f == prefix or f.startswith(prefix + "/")]
        ctx.symbols = [
            s for s in ctx.symbols
            if s.get("file") == prefix or str(s.get("file", "")).startswith(prefix + "/")
        ]
    return ctx


def _references(ctx: _GraphCtx, name: str) -> list[dict[str, Any]]:
    """Every line where `name` appears as a whole word, minus its own definition lines."""
    def_lines = {(s.get("file"), int(s.get("start_line") or 0)) for s in ctx.defs_named(name)}
    pat = _word_re(name)
    out: list[dict[str, Any]] = []
    for rel in ctx.candidates(name):
        text = ctx.text(rel)
        if not text or name not in text:
            continue
        lines = [
            idx for idx, ln in enumerate(text.splitlines(), start=1)
            if (rel, idx) not in def_lines and pat.search(ln)
        ]
        if lines:
            out.append({"file": rel, "lines": lines})
    out.sort(key=lambda r: (-len(r["lines"]), r["file"]))
    return out


def _action_find_references(ctx: _GraphCtx, args: dict[str, Any]) -> dict[str, Any]:
    ref = str(args.get("symbol") or args.get("symbol_id") or args.get("name") or args.get("query") or "").strip()
    if ref and args.get("precise") is not False:
        from runtime import index_analysis

        precise = index_analysis.scip_reference_result(ctx, ref, args)
        if precise is not None:
            return precise
    name = _simple_name(ref)
    if not name:
        return {"error": "Provide `symbol` name."}
    defs = [s.get("id") for s in ctx.defs_named(name)]
    refs = _references(ctx, name)
    return {"repo": ctx.slug, "symbol": name, "definitions": defs, "references": refs, "source": "text"}


def _module_parts(module: str) -> list[str]:
    raw = str(module or "").strip().replace("\\", "/")
    if Path(raw).suffix.lower() in _CODE_EXTS:
        raw = raw[: -len(Path(raw).suffix)]
    parts = [p for p in re.split(r"[/.:]+", raw) if p and p not in (".", "..", "@")]
    if len(parts) > 1 and parts[-1] in _GENERIC_STEMS:
        parts = parts[:-1]
    return parts


def _action_find_importers(ctx: _GraphCtx, args: dict[str, Any]) -> dict[str, Any]:
    module = str(args.get("module") or args.get("file_path") or args.get("symbol") or "").strip()
    parts = _module_parts(module)
    if not parts:
        return {"error": "Provide `module` (dotted name or repo-relative path)."}
    last = parts[-1]
    tail = "/".join(parts)
    targets = []
    for rel in ctx.files:
        stem_path = rel[: -len(Path(rel).suffix)] if Path(rel).suffix else rel
        if stem_path.endswith("/" + Path(stem_path).name) and Path(stem_path).name in _GENERIC_STEMS:
            stem_path = stem_path.rsplit("/", 1)[0]
        if stem_path == tail or stem_path.endswith("/" + tail):
            targets.append(rel)
    target_dirs = {str(Path(t).parent).replace("\\", "/") for t in targets}
    importers: list[dict[str, Any]] = []
    for rel, toks in sorted(ctx.imports().items()):
        if rel in targets or last not in toks:
            continue
        if all(p in toks for p in parts):
            match = "exact"
        elif str(Path(rel).parent).replace("\\", "/") in target_dirs:
            match = "relative"
        else:
            match = "name"
        importers.append({"file": rel, "match": match})
    rank = {"exact": 0, "relative": 1, "name": 2}
    importers.sort(key=lambda x: (rank[x["match"]], x["file"]))
    return {"repo": ctx.slug, "module": module, "targets": targets, "importers": importers}


def _call_graph(ctx: _GraphCtx) -> dict[str, set[str]]:
    """Map symbol id -> names it calls (names limited to indexed symbols)."""
    known = {_simple_name(s.get("name", "")) for s in ctx.symbols} - {""}
    by_file: dict[str, list[dict[str, Any]]] = {}
    for s in ctx.symbols:
        by_file.setdefault(str(s.get("file")), []).append(s)
    calls: dict[str, set[str]] = {}
    for rel, fsyms in by_file.items():
        text = ctx.text(rel)
        if not text:
            continue
        lines = text.splitlines()
        owner: list[dict[str, Any] | None] = [None] * (len(lines) + 2)
        # Largest spans first so nested symbols overwrite their containers.
        for s in sorted(fsyms, key=lambda x: -(int(x.get("end_line") or 0) - int(x.get("start_line") or 0))):
            lo = max(1, int(s.get("start_line") or 1))
            hi = min(len(lines), int(s.get("end_line") or lo))
            for i in range(lo, hi + 1):
                owner[i] = s
        def_starts = {(int(s.get("start_line") or 0), _simple_name(s.get("name", ""))) for s in fsyms}
        for idx, ln in enumerate(lines, start=1):
            sym = owner[idx]
            if sym is None or "(" not in ln:
                continue
            for m in _CALL_RE.finditer(ln):
                name = m.group(1)
                if name in known and (idx, name) not in def_starts:
                    calls.setdefault(str(sym.get("id")), set()).add(name)
    return calls


def _action_get_call_hierarchy(ctx: _GraphCtx, args: dict[str, Any]) -> dict[str, Any]:
    raw = str(args.get("symbol") or args.get("symbol_id") or "").strip()
    if not raw:
        return {"error": "Provide `symbol` (name or symbol id)."}
    try:
        depth = max(1, min(4, int(args.get("depth") or 2)))
    except (TypeError, ValueError):
        return {"error": "`depth` must be an integer."}
    roots = [s for s in ctx.symbols if s.get("id") == raw or s.get("qualified_name") == raw]
    if not roots:
        roots = ctx.defs_named(_simple_name(raw))
    if not roots:
        return {"error": f"Symbol `{raw}` not found in `{ctx.slug}`."}
    calls = _call_graph(ctx)
    by_id = {str(s.get("id")): s for s in ctx.symbols}
    by_name: dict[str, list[str]] = {}
    for s in ctx.symbols:
        by_name.setdefault(_simple_name(s.get("name", "")), []).append(str(s.get("id")))
    callers_of: dict[str, list[str]] = {}
    for sid, names in calls.items():
        for n in names:
            callers_of.setdefault(n, []).append(sid)
    budget = [80]
    imports = ctx.imports()

    def file_key(rel: str) -> str:
        fp = Path(rel)
        return fp.parent.name if fp.stem in _GENERIC_STEMS and fp.parent.name else fp.stem

    def linked(caller_id: str, callee_id: str) -> bool:
        """A name-based edge is kept when the name is unique, or the files are the same or import-linked."""
        callee = by_id.get(callee_id, {})
        if len(by_name.get(_simple_name(callee.get("name", "")), [])) <= 1:
            return True
        c_file = str(by_id.get(caller_id, {}).get("file"))
        d_file = str(callee.get("file"))
        return c_file == d_file or file_key(d_file) in imports.get(c_file, set())

    def node(sid: str, children: list[dict[str, Any]]) -> dict[str, Any]:
        s = by_id.get(sid, {})
        return {"id": sid, "line": s.get("start_line"), "children": children}

    def walk_up(sid: str, level: int, seen: set[str]) -> list[dict[str, Any]]:
        if level > depth:
            return []
        out = []
        for caller in sorted(set(callers_of.get(_simple_name(by_id.get(sid, {}).get("name", "")), []))):
            if caller in seen or budget[0] <= 0 or not linked(caller, sid):
                continue
            budget[0] -= 1
            out.append(node(caller, walk_up(caller, level + 1, seen | {caller})))
        return out

    def walk_down(sid: str, level: int, seen: set[str]) -> list[dict[str, Any]]:
        if level > depth:
            return []
        out = []
        for name in sorted(calls.get(sid, ())):
            cands = by_name.get(name, [])
            plausible = [c for c in cands if linked(sid, c)] or cands
            for callee in plausible:
                if callee in seen or budget[0] <= 0:
                    continue
                budget[0] -= 1
                out.append(node(callee, walk_down(callee, level + 1, seen | {callee})))
        return out

    root = roots[0]
    rid = str(root.get("id"))
    return {
        "repo": ctx.slug,
        "symbol": rid,
        "also": [str(s.get("id")) for s in roots[1:]],
        "depth": depth,
        "callers": walk_up(rid, 1, {rid}),
        "callees": walk_down(rid, 1, {rid}),
        "truncated": budget[0] <= 0,
    }


def _action_check_safe(ctx: _GraphCtx, action: str, args: dict[str, Any]) -> dict[str, Any]:
    name = _simple_name(str(args.get("symbol") or args.get("name") or ""))
    if not name:
        return {"error": "Provide `symbol` name."}
    blast = dispatch_action("get_blast_radius", {"repo": ctx.slug, "symbol": name}, env=ctx.env)
    impacted = {str(i["file"]): i for i in blast.get("impacted_files", []) if isinstance(i, dict)}
    refs = _references(ctx, name)
    defs = ctx.defs_named(name)
    def_files = {str(s.get("file")) for s in defs}
    ref_files = {r["file"]: len(r["lines"]) for r in refs}
    affected: list[dict[str, Any]] = []
    for rel in sorted(set(impacted) | set(ref_files) | def_files):
        item = impacted.get(rel, {})
        affected.append({
            "file": rel,
            "refs": ref_files.get(rel, 0),
            "defines": rel in def_files,
            "importer": bool(item.get("importer")),
        })
    affected.sort(key=lambda a: (not a["defines"], -a["refs"], a["file"]))
    external = [a for a in affected if not a["defines"] and a["refs"]]
    total_refs = sum(ref_files.values())
    result: dict[str, Any] = {"repo": ctx.slug, "symbol": name, "definitions": [s.get("id") for s in defs]}
    if not defs:
        result.update(verdict="UNKNOWN", reason=f"`{name}` is not an indexed symbol; {total_refs} textual refs.")
    elif action == "check_edit_safe":
        if not external:
            result.update(verdict="SAFE", reason="No references outside the defining file(s).")
        elif len(external) <= _SAFE_CAUTION_FILES:
            result.update(verdict="CAUTION", reason=f"Signature changes must update {len(external)} other file(s).")
        else:
            result.update(verdict="RISKY", reason=f"{len(external)} other files reference it; keep the signature stable.")
    elif action == "check_delete_safe":
        from runtime import index_core_reach

        cls = index_core_reach.classify_symbol(ctx, name)
        if total_refs == 0 and cls:
            result.update(verdict="UNKNOWN", reachability=cls,
                          reason=f"No textual references, but `{name}` is {cls['class']} ({cls['reason']}): "
                                 "it may be invoked from outside the index or by name lookup; candidate, not proof.")
        elif total_refs == 0:
            result.update(verdict="SAFE", reason="No references anywhere besides the definition.")
        else:
            result.update(verdict="UNSAFE", reason=f"{total_refs} reference(s) in {len(ref_files)} file(s) would break.")
    else:
        new_name = _simple_name(str(args.get("new_name") or ""))
        result["new_name"] = new_name
        clash = [s.get("id") for s in ctx.defs_named(new_name)] if new_name else []
        if clash:
            result.update(verdict="CONFLICT", reason=f"`{new_name}` is already defined: {', '.join(map(str, clash[:5]))}.")
        elif not external:
            result.update(verdict="SAFE", reason="Only the defining file(s) need the rename.")
        else:
            result.update(verdict="REVIEW", reason=f"Rename touches {len(external) + len(def_files)} file(s), {total_refs} reference(s).")
    result["affected_files"] = affected[:40]
    verdict = str(result.get("verdict") or "")
    terminal = verdict in ("SAFE", "UNSAFE", "CONFLICT")
    result["stop_rule"] = {
        "terminal": terminal,
        "reason": (
            f"Verdict {verdict} is definitive for the indexed corpus; no extra verification query needed."
            if terminal
            else f"Verdict {verdict} requires inspecting affected files or refreshing the index."
        ),
    }
    return result


def _git(root: Path, argv: list[str]) -> str | None:
    import subprocess
    from runtime.config import no_window_kwargs

    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *argv],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _action_get_changed_symbols(ctx: _GraphCtx, args: dict[str, Any]) -> dict[str, Any]:
    ref = str(args.get("ref") or args.get("base") or "").strip()
    if ref and (ref.startswith("-") or not _GIT_REF_RE.match(ref)):
        return {"error": f"Invalid git ref `{ref}`."}
    argv = ["diff", "--no-color", "--no-ext-diff", "--relative", "-U0"]
    if args.get("staged") is True:
        argv.append("--cached")
    if ref:
        argv.append(ref)
    out = _git(ctx.root, argv)
    if out is None:
        return {"error": "`git diff` failed (not a git repo, or bad ref)."}
    ranges: dict[str, list[tuple[int, int]]] = {}
    deleted: list[str] = []
    old_path = ""
    cur: str | None = None
    for line in out.splitlines():
        if line.startswith("--- "):
            old_path = line[6:] if line.startswith("--- a/") else ""
        elif line.startswith("+++ "):
            if line.startswith("+++ b/"):
                cur = line[6:]
                ranges.setdefault(cur, [])
            else:
                cur = None
                if old_path:
                    deleted.append(old_path)
        elif cur is not None and line.startswith("@@"):
            m = _HUNK_RE.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                lo = max(1, start)
                ranges[cur].append((lo, lo + count - 1 if count else lo))
    added: list[str] = []
    if args.get("include_untracked", True) is not False and args.get("staged") is not True:
        untracked = _git(ctx.root, ["ls-files", "--others", "--exclude-standard"]) or ""
        for rel in untracked.splitlines():
            rel = rel.strip()
            if rel and Path(rel).suffix.lower() in _CODE_EXTS:
                added.append(rel)
                ranges[rel] = [(1, 10**9)]
    files: list[dict[str, Any]] = []
    for rel, hunks in sorted(ranges.items()):
        if Path(rel).suffix.lower() not in _CODE_EXTS or not hunks:
            continue
        syms = _index_single_file(ctx.root, ctx.root / rel)
        hit = [
            s for s in syms
            if any(int(s["start_line"]) <= hi and int(s["end_line"]) >= lo for lo, hi in hunks)
        ]
        # Report the innermost symbols: drop a container when a nested symbol also matched.
        inner = [
            s for s in hit
            if not any(
                o is not s and int(o["start_line"]) >= int(s["start_line"]) and int(o["end_line"]) <= int(s["end_line"])
                and (o["start_line"], o["end_line"]) != (s["start_line"], s["end_line"])
                for o in hit
            )
        ]
        outside = [
            (lo, hi) for lo, hi in hunks
            if not any(int(s["start_line"]) <= hi and int(s["end_line"]) >= lo for s in syms)
        ]
        files.append({
            "file": rel,
            "status": "added" if rel in added else "modified",
            "symbols": [
                {"id": s["id"], "start_line": s["start_line"], "end_line": s["end_line"],
                 "hunks": sum(1 for lo, hi in hunks if int(s["start_line"]) <= hi and int(s["end_line"]) >= lo)}
                for s in inner
            ],
            "module_level": [[lo, min(hi, 10**6)] for lo, hi in outside if rel not in added],
        })
    for rel in deleted:
        if Path(rel).suffix.lower() in _CODE_EXTS:
            files.append({
                "file": rel, "status": "deleted",
                "symbols": [{"id": s.get("id"), "start_line": s.get("start_line"), "end_line": s.get("end_line"), "hunks": 1}
                            for s in ctx.symbols if s.get("file") == rel],
                "module_level": [],
            })
    return {"repo": ctx.slug, "ref": ref or "worktree", "files": files}


def _is_marked(ctx: _GraphCtx, sym: dict[str, Any]) -> bool:
    """True when a decorator/attribute (`@x`, `#[test]`) sits above the symbol: likely registered dynamically."""
    text = ctx.text(str(sym.get("file") or "")) or ""
    lines = text.splitlines()
    i = int(sym.get("start_line") or 1) - 2
    while 0 <= i < len(lines) and not lines[i].strip():
        i -= 1
    if not (0 <= i < len(lines)):
        return False
    prev = lines[i].strip()
    return prev.startswith("@") or prev.startswith("#[")


def _action_find_dead_code(ctx: _GraphCtx, args: dict[str, Any]) -> dict[str, Any]:
    from collections import Counter

    include_tests = args.get("include_tests") is True
    limit = max(1, min(200, int(args.get("limit") or 50)))
    counts: Counter[str] = Counter()
    for rel in ctx.files:
        text = ctx.text(rel)
        if text:
            counts.update(_IDENT_RE.findall(text))
    def_counts: Counter[str] = Counter(_simple_name(s.get("name", "")) for s in ctx.symbols)
    dead: list[dict[str, Any]] = []
    for s in ctx.symbols:
        name = _simple_name(s.get("name", ""))
        rel = str(s.get("file") or "")
        if (
            len(name) < 2
            or (name.startswith("__") and name.endswith("__"))
            or name in _DEAD_SKIP_NAMES
            or name.lower().startswith("test")
            or s.get("kind") in ("impl", "module")
            or (not include_tests and _is_test_path(rel))
        ):
            continue
        if counts[name] <= def_counts[name] and not _is_marked(ctx, s):
            dead.append({"id": s.get("id"), "kind": s.get("kind"), "start_line": s.get("start_line"), "end_line": s.get("end_line")})
    dead.sort(key=lambda d: (str(d["id"]),))
    out: dict[str, Any] = {"repo": ctx.slug, "candidates": dead[:limit], "total": len(dead)}
    if args.get("reachability") is not False:
        from runtime import index_core_reach

        try:
            reach = index_core_reach.analyze(ctx, include_tests=include_tests)
            out["reachability"] = {**{k: v for k, v in reach.items() if k not in ("unreachable", "unknown")},
                                   "unreachable_from_roots": reach["unreachable"][:limit],
                                   "unreachable_total": len(reach["unreachable"]),
                                   "unknown": reach["unknown"][:limit], "unknown_total": len(reach["unknown"])}
        except Exception as exc:  # advisory addition must not break the legacy answer
            out["reachability"] = {"error": type(exc).__name__}
    return out


def _file_graph(ctx: _GraphCtx) -> dict[str, set[str]]:
    """Resolve import tokens to indexed files (same language family, ambiguity dropped)."""
    keys: dict[str, list[str]] = {}
    for rel in ctx.files:
        p = Path(rel)
        key = p.parent.name if p.stem in _GENERIC_STEMS and p.parent.name else p.stem
        keys.setdefault(key, []).append(rel)
    graph: dict[str, set[str]] = {}
    for src, toks in ctx.imports().items():
        fam = _LANG_FAMILY.get(Path(src).suffix.lower(), Path(src).suffix.lower())
        src_dir = str(Path(src).parent)
        for tok in toks:
            cands = [
                c for c in keys.get(tok, [])
                if c != src and _LANG_FAMILY.get(Path(c).suffix.lower(), Path(c).suffix.lower()) == fam
            ]
            if len(cands) > 1:
                narrowed = [
                    c for c in cands
                    if str(Path(c).parent) == src_dir
                    or (Path(c).stem not in _GENERIC_STEMS and Path(c).parent.name in toks)
                ]
                cands = narrowed if len(narrowed) == 1 else []
            if cands:
                graph.setdefault(src, set()).add(cands[0])
    return graph


def _strongly_connected(graph: dict[str, set[str]]) -> list[list[str]]:
    """Iterative Tarjan; returns components with more than one node."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    comps: list[list[str]] = []
    counter = 0
    nodes = sorted(set(graph) | {d for ds in graph.values() for d in ds})
    for start in nodes:
        if start in index:
            continue
        work = [(start, iter(sorted(graph.get(start, ()))))]
        index[start] = low[start] = counter
        counter += 1
        stack.append(start)
        on_stack.add(start)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(sorted(graph.get(w, ())))))
                    advanced = True
                    break
                if w in on_stack:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) > 1:
                    comps.append(sorted(comp))
    return comps


def _cycle_path(graph: dict[str, set[str]], comp: list[str]) -> list[str]:
    """Shortest cycle through the component's first node (BFS inside the component)."""
    members = set(comp)
    start = comp[0]
    prev: dict[str, str] = {}
    queue = [start]
    seen = {start}
    while queue:
        v = queue.pop(0)
        for w in sorted(graph.get(v, ())):
            if w not in members:
                continue
            if w == start:
                path = [v]
                while path[-1] != start:
                    path.append(prev[path[-1]])
                return list(reversed(path)) + [start]
            if w not in seen:
                seen.add(w)
                prev[w] = v
                queue.append(w)
    return comp + [start]


def _action_get_dependency_cycles(ctx: _GraphCtx, args: dict[str, Any]) -> dict[str, Any]:
    graph = _file_graph(ctx)
    comps = _strongly_connected(graph)
    comps.sort(key=lambda c: (-len(c), c[0]))
    cycles = [{"files": len(c), "cycle": _cycle_path(graph, c), "members": c[:30]} for c in comps[:20]]
    return {"repo": ctx.slug, "edges": sum(len(v) for v in graph.values()), "cycles": cycles}


def _graph_action(action: str, args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    ctx = _graph_ctx(args, env)
    if isinstance(ctx, dict):
        return ctx
    if action == "find_references":
        return _action_find_references(ctx, args)
    if action == "find_importers":
        return _action_find_importers(ctx, args)
    if action == "get_call_hierarchy":
        return _action_get_call_hierarchy(ctx, args)
    if action in ("check_edit_safe", "check_delete_safe", "check_rename_safe"):
        return _action_check_safe(ctx, action, args)
    if action == "get_changed_symbols":
        return _action_get_changed_symbols(ctx, args)
    if action == "find_dead_code":
        return _action_find_dead_code(ctx, args)
    return _action_get_dependency_cycles(ctx, args)


def _fmt_lines(lines: list[int], cap: int = 20) -> str:
    shown = ",".join(str(n) for n in lines[:cap])
    return shown + (f",+{len(lines) - cap}" if len(lines) > cap else "")


def _fmt_tree(nodes: list[dict[str, Any]], indent: int = 1) -> list[str]:
    out: list[str] = []
    for n in nodes:
        out.append(f"{'  ' * indent}{n.get('id')} L{n.get('line')}")
        out.extend(_fmt_tree(n.get("children") or [], indent + 1))
    return out


def format_graph_response(action: str, p: dict[str, Any]) -> str | None:
    """Compact plain-text rendering for graph actions and `purge_sandbox`."""
    repo = p.get("repo", "")
    if action == "find_references" and isinstance(p.get("references"), list):
        refs = p["references"]
        total = sum(len(r["lines"]) for r in refs)
        defs = ", ".join(str(d) for d in p.get("definitions", [])[:5]) or "none indexed"
        lines = [f"repo={repo} symbol={p.get('symbol')} ({total} refs in {len(refs)} files; def: {defs}):"]
        if p.get("scip_symbol"):
            lines.append(f"  SCIP: {p['scip_symbol']}")
        lines.extend(f"  {r['file']}: {_fmt_lines(r['lines'])}" for r in refs[:60])
        if len(refs) > 60:
            lines.append(f"  ... +{len(refs) - 60} files")
        return "\n".join(lines)
    if action == "find_importers" and isinstance(p.get("importers"), list):
        imp = p["importers"]
        tgt = ", ".join(p.get("targets", [])[:5]) or "no indexed file"
        lines = [f"repo={repo} module={p.get('module')} -> {tgt} ({len(imp)} importers):"]
        lines.extend(f"  {i['file']}" + ("" if i["match"] == "exact" else f" [{i['match']}]") for i in imp[:80])
        return "\n".join(lines)
    if action == "get_call_hierarchy" and "callers" in p:
        lines = [f"repo={repo} symbol={p.get('symbol')} depth={p.get('depth')}" + (" (truncated)" if p.get("truncated") else "")]
        if p.get("also"):
            lines.append(f"also named: {', '.join(p['also'][:5])}")
        lines.append(f"callers ({len(p['callers'])}):" if p["callers"] else "callers: none")
        lines.extend(_fmt_tree(p["callers"]))
        lines.append(f"callees ({len(p['callees'])}):" if p["callees"] else "callees: none")
        lines.extend(_fmt_tree(p["callees"]))
        return "\n".join(lines)
    if action in ("check_edit_safe", "check_delete_safe", "check_rename_safe") and "verdict" in p:
        target = p.get("symbol", "")
        if p.get("new_name"):
            target += f" -> {p['new_name']}"
        lines = [f"{p['verdict']}: {action[6:-5]} {target} — {p.get('reason', '')}"]
        for a in p.get("affected_files", []):
            tags = [t for t, on in (("def", a["defines"]), ("imp", a["importer"])) if on]
            lines.append(f"  {a['file']} ({a['refs']} refs)" + (f" [{','.join(tags)}]" if tags else ""))
        return "\n".join(lines)
    if action == "get_changed_symbols" and isinstance(p.get("files"), list):
        files = p["files"]
        n_syms = sum(len(f["symbols"]) for f in files)
        lines = [f"repo={repo} diff={p.get('ref')} ({len(files)} files, {n_syms} symbols):"]
        for f in files:
            lines.append(f"{f['file']}" + ("" if f["status"] == "modified" else f" [{f['status']}]") + ":")
            for s in f["symbols"]:
                extra = f" ({s['hunks']} hunks)" if s.get("hunks", 1) > 1 else ""
                lines.append(f"  {s['id']} L{s['start_line']}-{s['end_line']}{extra}")
            for lo, hi in f.get("module_level", []):
                lines.append(f"  module-level L{lo}" + (f"-{hi}" if hi != lo else ""))
        return "\n".join(lines)
    if action == "find_dead_code" and isinstance(p.get("candidates"), list):
        c = p["candidates"]
        lines = [f"repo={repo} ({p.get('total', len(c))} unreferenced symbols; name-based, dynamic use not seen):"]
        lines.extend(f"  {d['id']} L{d['start_line']}-{d['end_line']} {d['kind']}" for d in c)
        if p.get("total", 0) > len(c):
            lines.append(f"  ... +{p['total'] - len(c)} more (raise `limit`)")
        return "\n".join(lines)
    if action == "get_dependency_cycles" and isinstance(p.get("cycles"), list):
        cyc = p["cycles"]
        if not cyc:
            return f"repo={repo} no import cycles ({p.get('edges', 0)} resolved edges)."
        lines = [f"repo={repo} {len(cyc)} import cycle(s) ({p.get('edges', 0)} resolved edges):"]
        for c in cyc:
            lines.append(f"  [{c['files']} files] " + " -> ".join(c["cycle"]))
        return "\n".join(lines)
    if action == "purge_sandbox" and "deleted" in p:
        ids = ", ".join(p.get("ids", [])[:10])
        return f"Purged {p['deleted']} archive(s), {p.get('raw_deleted', 0)} raw sidecar(s)" + (f": {ids}" if ids else ".")
    return None


def _extra_action_names() -> set[str]:
    """Names of registered extra actions (guarded: a failing registry yields no actions)."""
    try:
        from runtime import index_core_actions

        return {n for n in index_core_actions.registry() if n not in _BUILTIN_ACTIONS}
    except Exception:
        return set()


def dispatch_action(action: str, args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        result = _dispatch_action(action, args, env=env)
    except AmbiguousRepositoryError as exc:
        return {"error": str(exc)}
    return _account_retrieval(action, args, result, env)


def _account_retrieval(action: str, args: dict[str, Any], result: Any, env: dict[str, str] | None) -> Any:
    """Opt-in advisory budget accounting (never blocks, never alters content beyond `_meta`)."""
    session = str(args.get("session_id") or "").strip() if isinstance(args, dict) else ""
    if not session or not isinstance(result, dict) or "error" in result:
        return result
    try:
        from runtime import retrieval_plan_calibration as rpc

        if not rpc.budget_tokens(env):
            return result
        est = len(json.dumps(result, default=str)) // 4
        rpc.record(session, action, est, env)
        if action == "assemble_task_context" and isinstance(args.get("token_budget"), int):
            rpc.record_plan(session, action, int(args["token_budget"]), est, env)
        status = rpc.status(session, env)
        if status:
            meta = result.setdefault("_meta", {}) if isinstance(result.get("_meta", {}), dict) else None
            if meta is not None:
                meta["session_budget"] = status
    except Exception:
        pass
    return result


def _dispatch_action(action: str, args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    from runtime import index_context

    if action in index_context.ACTIONS:
        return index_context.dispatch(action, args, env=env)
    if action in index_live.ACTIONS:
        return index_live.dispatch(action, args, env=env)
    if action in _extra_action_names():
        from runtime import index_core_actions

        return index_core_actions.call(action, args, env)
    if action == "hud":
        from runtime import hud

        return hud.snapshot(session_id=str(args.get("session_id") or ""), cwd=str(args.get("cwd") or os.getcwd()))
    if action in _ATLAS_ACTIONS:
        from runtime import repo_atlas

        root = str(args.get("path") or args.get("folder") or args.get("cwd") or os.getcwd())
        if action == "repo_atlas":
            return repo_atlas.build_repo_atlas(root, force=bool(args.get("force", False)))
        if action == "module_surface":
            return repo_atlas.build_module_surface(
                root,
                str(args.get("module") or ""),
                max_symbols=max(1, min(int(args.get("limit") or 40), 100)),
            )
        if action == "hot_neighbors":
            files = args.get("files") if isinstance(args.get("files"), list) else []
            if not files and args.get("file"):
                files = [str(args.get("file"))]
            neighbors = repo_atlas.query_hot_neighbors(
                root,
                [str(f) for f in files],
                limit=max(1, min(int(args.get("limit") or 8), 30)),
            )
            return {"repo": Path(root).resolve().name, "targets": [str(f) for f in files], "neighbors": neighbors}
        if action == "record_project_fact":
            ok = repo_atlas.record_project_fact(
                root,
                str(args.get("key") or ""),
                str(args.get("value") or ""),
                kind=str(args.get("kind") or "invariant"),
            )
            return {"ok": ok, "key": str(args.get("key") or "")}
    if action in _GRAPH_ACTIONS:
        return _graph_action(action, args, env=env)
    if action in _CODE_MODE_ACTIONS:
        from runtime import code_mode

        return code_mode.dispatch(action, args, env=env) or {"error": f"Unknown action `{action}`."}
    if action in _ANALYSIS_ACTIONS:
        from runtime import index_analysis

        return index_analysis.dispatch(action, args, env=env)

    if action == "purge_sandbox":
        from runtime import context_sandbox

        aid = str(args.get("archive_id") or "").strip() or None
        sess = str(args.get("session") or args.get("session_id") or "").strip() or None
        return context_sandbox.purge_archives(
            archive_id=aid, session_id=sess, everything=args.get("all") is True, env=env
        )

    if action == "search_sandbox":
        from runtime import context_sandbox

        aid = str(args.get("archive_id") or "--last")
        query = str(args.get("query") or "").strip()
        limit = max(1, min(15, int(args.get("limit") or 5)))
        res = context_sandbox.query_output(aid, query, limit=limit, env=env)
        if res is None:
            return {"error": f"Archive `{aid}` not found or query empty."}
        return {"archive_id": aid, "result": res}

    if action == "search_archives":
        from runtime import context_sandbox

        workspace = str(args.get("workspace") or os.getcwd())
        # Host-supplied authorization: TERSER_ALLOWED_WORKSPACES (os.pathsep list). Default: this
        # server's working directory only, so a model cannot widen the search by naming another path.
        allowed_raw = (env or os.environ).get("TERSER_ALLOWED_WORKSPACES") or os.environ.get("TERSER_ALLOWED_WORKSPACES") or ""
        allowed = [p for p in allowed_raw.split(os.pathsep) if p.strip()] or [os.getcwd()]
        return context_sandbox.search_archives(
            str(args.get("query") or ""), workspace=workspace,
            session_id=str(args.get("session") or args.get("session_id") or "").strip() or None,
            source=str(args.get("source") or "").strip() or None,
            limit=max(1, min(50, int(args.get("limit") or 10))), cursor=args.get("cursor") or None,
            allowed_workspaces=allowed, env=env)

    if action == "expand_sandbox":
        from runtime import context_sandbox

        aid = str(args.get("archive_id") or "--last")
        s_ln = int(args["start_line"]) if args.get("start_line") is not None else None
        e_ln = int(args["end_line"]) if args.get("end_line") is not None else None
        res = context_sandbox.expand_output(aid, start_line=s_ln, end_line=e_ln, env=env)
        if res is None:
            return {"error": f"Archive `{aid}` not found."}
        return {"archive_id": aid, "content": res}

    if action == "index_sandbox_file":
        from runtime import context_sandbox

        path = str(args.get("path") or "").strip()
        if not path:
            return {"error": "Missing `path`."}
        return context_sandbox.index_file(path, env=env)

    if action == "execute_filtered":
        return _exec_filtered(args, env=env)

    if action == "fetch_and_index":
        from runtime import web_fetch

        return web_fetch.fetch_and_index(args, env=env)

    if action == "execute_batch":
        return _exec_batch(args, env=env)

    if action == "index_folder":
        return index_folder(str(args.get("path") or os.getcwd()), env=env)

    if action == "jobs":
        from runtime import job_manager

        ws = str(args.get("cwd") or os.getcwd())
        op = str(args.get("op") or "status")
        jid = str(args.get("id") or "")
        if op == "start":
            return job_manager.submit(str(args.get("kind") or "index"), args.get("params") if isinstance(args.get("params"), dict) else {},
                                      workspace=ws, env=env)
        if op in ("status", "result") and jid:
            return job_manager.get(jid, workspace=ws, env=env, with_result=op == "result") or {"error": "unknown job"}
        if op == "cancel" and jid:
            return job_manager.cancel(jid, workspace=ws, env=env)
        if op == "status":
            return {"kinds": job_manager.kinds(), "jobs": job_manager.list_jobs(workspace=ws, env=env)}
        return {"error": "jobs needs op=start|status|cancel|result (and id for cancel/result)"}

    if action == "index_python_dependency":
        return index_python_dependency(str(args.get("site_packages") or ""),
                                       str(args.get("distribution") or ""),
                                       str(args.get("package") or ""), env=env,
                                       lockfile=str(args.get("lockfile") or ""))

    if action == "list_repos":
        idir = index_dir(env)
        repos = []
        seen_slugs: set[str] = set()
        if idir.is_dir():
            for p in sorted(idir.glob("*.meta.json")):
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    slug = str(d.get("repo") or p.name[:-10])
                    seen_slugs.add(slug)
                    repos.append({
                        "repo": slug,
                        "source_root": d.get("source_root", ""),
                        "files": d.get("file_count", 0),
                        "symbols": d.get("symbol_count", 0),
                    })
                except Exception:
                    continue
            for p in sorted(idir.glob("*.json")):
                if p.name.endswith(".meta.json") or p.stem in seen_slugs:
                    continue
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    repos.append({
                        "repo": d.get("repo", p.stem),
                        "source_root": d.get("source_root", ""),
                        "files": d.get("file_count", 0),
                        "symbols": d.get("symbol_count", 0),
                    })
                except Exception:
                    continue
        return {"repos": repos}

    repo_name = str(args.get("repo") or "").strip()
    source_range = {}
    if action == "get_symbol_source":
        source_range = {key: args[key] for key in ("start_line", "end_line") if args.get(key) is not None}
        if any(type(n) is not int or n < 1 for n in source_range.values()):
            return {"error": "start_line and end_line must be positive integers."}
        if source_range.get("end_line", float("inf")) < source_range.get("start_line", 1):
            return {"error": "end_line must be at least start_line."}
        if args.get("if_revision") is not None:
            source_range["if_revision"] = args["if_revision"]
    if action == "invalidate_cache" and not repo_name:
        return {"error": "Provide explicit `repo` name to invalidate."}
    # Fast SQLite-first paths (avoid loading entire repo into memory for targeted queries)
    resolved = _resolve_repo_slug(repo_name, env=env)
    if resolved is not None:
        r_slug, r_meta = resolved
        if action == "get_file_outline" and args.get("overlay_session"):
            rel = index_live.buffer_path(Path(r_meta["source_root"]), args.get("file_path"))
            overlays = index_live.overlay_texts(r_slug, args, env)
            if rel in overlays:
                symbols, _ = _extract_source(rel, overlays[rel])
                return {"file": rel, "symbols": symbols, "overlay": True}
        if action == "search_text":
            files = _db_query_files(r_slug, env=env)
            if files is not None:
                return _search_repo_text(r_slug, Path(r_meta["source_root"]), files, args, env)
        if action == "invalidate_cache":
            index_live.forget_repo(r_slug, env)
            for ext in (".meta.json", ".json", ".db", ".db-wal", ".db-shm"):
                try:
                    (index_dir(env) / f"{r_slug}{ext}").unlink(missing_ok=True)
                except OSError:
                    pass
            return {"invalidated": r_slug}
        if action == "get_file_tree":
            db_files = _db_query_files(r_slug, env=env)
            if db_files is not None:
                return {"repo": r_slug, "files": db_files}
        if action == "get_file_outline":
            fp = str(args.get("file_path") or "").replace("\\", "/")
            db_syms = _db_query_file_outline(r_slug, fp, env=env)
            if db_syms is not None:
                return {"file": fp, "symbols": db_syms}
        if action == "search_symbols":
            q_raw = str(args.get("query") or "").strip()
            q = q_raw.lower()
            terms = [t for t in re.split(r"\s+", q) if t]
            limit = int(args.get("limit") or 20)
            fresh_state = refresh_on_read(r_slug, r_meta, env=env) if args.get("refresh") else "cached"
            rank_info: dict[str, Any] = {}
            db_matches = _db_query_search_symbols(r_slug, terms, limit, scope=str(args.get("path") or ""), env=env,
                                                  prior=args.get("importance_prior") is True, info=rank_info)
            if db_matches is not None:
                shape = detect_query_shape(q_raw)
                id_hits: list[str] = []
                lex_hits: list[str] = [str(m.get("id")) for m in db_matches]
                if shape["has_shape"]:
                    shape_low = {t.lower() for t in shape["tokens"]}
                    for m in db_matches:
                        if str(m.get("name") or "").lower() in shape_low or str(m.get("qualified_name") or "").lower() in shape_low:
                            id_hits.append(str(m.get("id")))
                fused = wrr_fuse_channels({"identity": id_hits, "lexical": lex_hits})
                by_id = {str(m.get("id")): m for m in db_matches}
                ordered = [by_id[sid] for sid in sorted(by_id, key=lambda sid: -fused.get(sid, 0.0))]
                top_scores = sorted((fused.get(str(m.get("id")), 0.0) for m in ordered), reverse=True)
                conf = calibrated_confidence(top_scores, identity_hit=bool(id_hits), stale=(fresh_state == "too_many_files"))
                verdict = compute_verdict(
                    ordered,
                    confidence=conf,
                    truncated=bool(r_meta.get("truncated")),
                    size_withheld=int(r_meta.get("size_withheld") or 0),
                    stale=(fresh_state == "too_many_files"),
                )
                meta_out = {**verdict, "freshness": fresh_state}
                if rank_info:
                    meta_out["ranking"] = {"confidence": rank_info.get("confidence"), "gap": rank_info.get("gap"),
                                           "total_matches": rank_info.get("total_matches")}
                    if rank_info.get("fuzzy"):
                        meta_out["ranking"]["fuzzy_expanded"] = rank_info["fuzzy"]
                out_payload: dict[str, Any] = {"repo": r_slug, "matches": ordered, "_meta": meta_out}
                try:
                    from runtime import index_core_freshness as fresh

                    fresh.annotate(out_payload, fresh.coverage_contract(r_slug, env, meta=r_meta), empty=not ordered)
                    sess = str(args.get("session_id") or "default")
                    fresh.LEDGER.served(sess, hashlib.sha1(q.encode()).hexdigest()[:10], ordered,
                                        fresh.revisions_for(r_slug, [str(m.get("file") or "") for m in ordered], env), env=env)
                except Exception:  # advisory evidence must never fail a search
                    pass
                return out_payload
        if action == "get_symbol_source":
            sid = str(args.get("symbol_id") or "")
            db_sym = _db_query_symbol_by_id(r_slug, sid, env=env)
            if db_sym is not None:
                try:
                    from runtime import index_core_freshness as _fresh

                    _fresh.LEDGER.fetched(str(args.get("session_id") or "default"), sid, env=env)
                except Exception:
                    pass
                return _read_symbol_code(
                    r_meta, db_sym, **source_range,
                    session_id=str(args.get("session_id") or ""),
                    max_lines=int(args["max_lines"]) if args.get("max_lines") else None,
                    raw_mode=bool(args.get("raw")),
                    env=env,
                )
            if _db_path(r_slug, env).is_file():
                return {"error": f"Symbol `{sid}` not found in `{r_slug}`."}
        if action == "get_symbols":
            ids = [str(x) for x in (args.get("symbol_ids") or []) if x]
            db_syms = _db_query_symbols_by_ids(r_slug, ids, env=env)
            if db_syms is not None:
                snapshots: dict[Path, bytes] = {}
                return {"symbols": [_read_symbol_code(r_meta, s, snapshots=snapshots, env=env) for s in db_syms]}
        if action == "get_repo_outline":
            db_outline = _db_query_repo_outline(r_slug, env=env)
            if db_outline is not None:
                return {
                    "repo": r_slug,
                    "files": r_meta.get("file_count", 0),
                    "symbols": r_meta.get("symbol_count", 0),
                    "outline": db_outline,
                }
        if action == "assemble_task_context":
            terms = _task_search_terms(str(args.get("task") or ""))
            budget = int(args.get("token_budget") or 4000)
            db_matches = _db_query_search_symbols(r_slug, terms, 12, env=env)
            if db_matches is not None:
                return _assemble_sources(
                    r_meta, db_matches, budget, env=env,
                    session_id=str(args.get("session_id") or ""),
                    raw_mode=bool(args.get("raw")),
                )
        if action == "get_blast_radius":
            sym_name = str(args.get("symbol") or args.get("query") or "").strip()
            if not sym_name:
                return {"error": "Provide `symbol` name."}
            db_files = _db_query_files(r_slug, env=env)
            db_defs = _db_query_def_files(r_slug, sym_name, env=env)
            if db_files is not None and db_defs is not None:
                pat = re.compile(rf"\b{re.escape(sym_name)}\b")
                call_pat = re.compile(rf"(?:\.|::|\b){re.escape(sym_name)}\s*\(")
                root = Path(r_meta.get("source_root", ""))
                imp_tokens: set[str] = {sym_name}
                for df in db_defs:
                    stem = Path(df).stem
                    if stem not in ("__init__", "index", "mod", "main"):
                        imp_tokens.add(stem)
                importers = _query_db_importers(r_slug, imp_tokens, env=env)
                has_graph = bool(importers)
                impacted: list[dict[str, Any]] = []
                for rel in _text_candidates(r_slug, root, list(db_files), sym_name, env=env):
                    is_def = rel in db_defs
                    is_imp = rel in importers
                    try:
                        text = (root / rel).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    count = len(pat.findall(text))
                    if not count:
                        continue
                    if has_graph and not is_def and not is_imp and not call_pat.search(text):
                        continue
                    entry: dict[str, Any] = {"file": rel, "references": count}
                    if is_def:
                        entry["defines"] = True
                    if is_imp:
                        entry["importer"] = True
                    impacted.append(entry)
                impacted.sort(key=lambda x: (not x.get("defines", False), not x.get("importer", False), -x["references"]))
                return {"repo": r_slug, "symbol": sym_name, "impacted_files": impacted[:30]}

    doc = _load_repo(repo_name, env=env)
    if doc is None:
        return {"error": f"Repository `{repo_name}` not indexed. Call `index_folder` first."}

    if action == "invalidate_cache":
        index_live.forget_repo(doc["repo"], env)
        for ext in (".meta.json", ".json", ".db", ".db-wal", ".db-shm"):
            p = index_dir(env) / f"{doc['repo']}{ext}"
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        return {"invalidated": doc["repo"]}

    if action == "get_file_tree":
        return {"repo": doc["repo"], "files": doc.get("source_files", [])}

    if action == "get_repo_outline":
        by_file: dict[str, list[str]] = {}
        for s in doc.get("symbols", []):
            by_file.setdefault(s["file"], []).append(s["name"])
        outline = [f"{f}: {', '.join(names[:8])}" for f, names in sorted(by_file.items())[:80]]
        return {"repo": doc["repo"], "files": doc.get("file_count", 0), "symbols": doc.get("symbol_count", 0), "outline": outline}

    if action == "get_file_outline":
        fp = str(args.get("file_path") or "").replace("\\", "/")
        syms = [s for s in doc.get("symbols", []) if s.get("file") == fp]
        return {"file": fp, "symbols": syms}

    if action == "search_symbols":
        q = str(args.get("query") or "").strip().lower()
        terms = [t for t in re.split(r"\s+", q) if t]
        scored: list[tuple[int, dict[str, Any]]] = []
        scope = str(args.get("path") or "")
        for s in doc.get("symbols", []):
            if scope and scope != "." and s["file"] != scope and not s["file"].startswith(scope + "/"):
                continue
            hay = f"{s.get('qualified_name','')} {s.get('signature','')} {s.get('file','')}".lower()
            score = sum(3 if t in s.get("name", "").lower() else (1 if t in hay else 0) for t in terms)
            if score > 0:
                scored.append((score, s))
        scored.sort(key=lambda x: (-x[0], x[1].get("file", ""), x[1].get("start_line", 0)))
        limit = int(args.get("limit") or 20)
        return {"repo": doc["repo"], "matches": [s for _, s in scored[:limit]]}

    if action == "get_symbol_source":
        sid = str(args.get("symbol_id") or "")
        for s in doc.get("symbols", []):
            if s.get("id") == sid or s.get("qualified_name") == sid:
                return _read_symbol_code(doc, s, **source_range, env=env)
        return {"error": f"Symbol `{sid}` not found in `{doc['repo']}`."}

    if action == "get_symbols":
        ids = set(args.get("symbol_ids") or [])
        snapshots = {}
        found = [_read_symbol_code(doc, s, snapshots=snapshots, env=env) for s in doc.get("symbols", []) if s.get("id") in ids]
        return {"symbols": found}

    if action == "search_text":
        return _search_repo_text(doc["repo"], Path(doc["source_root"]), list(doc.get("source_files", [])), args, env)

    if action == "get_blast_radius":
        sym_name = str(args.get("symbol") or args.get("query") or "").strip()
        if not sym_name:
            return {"error": "Provide `symbol` name."}
        pat = re.compile(rf"\b{re.escape(sym_name)}\b")
        call_pat = re.compile(rf"(?:\.|::|\b){re.escape(sym_name)}\s*\(")
        root = Path(doc["source_root"])

        # Use SQLite import-edge graph to prioritize true importers and suppress incidental word-match noise
        def_files = {str(s.get("file")) for s in doc.get("symbols", []) if s.get("name") == sym_name}
        imp_tokens: set[str] = {sym_name}
        for df in def_files:
            stem = Path(df).stem
            if stem not in ("__init__", "index", "mod", "main"):
                imp_tokens.add(stem)
        importers = _query_db_importers(doc["repo"], imp_tokens, env=env)
        has_graph = bool(importers)

        impacted: list[dict[str, Any]] = []
        for rel in _text_candidates(doc["repo"], root, list(doc.get("source_files", [])), sym_name, env=env):
            is_def = rel in def_files
            is_imp = rel in importers
            try:
                text = (root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            count = len(pat.findall(text))
            if not count:
                continue
            # When import-graph edges exist, skip non-importing files unless they explicitly invoke the symbol
            if has_graph and not is_def and not is_imp and not call_pat.search(text):
                continue
            entry: dict[str, Any] = {"file": rel, "references": count}
            if is_def:
                entry["defines"] = True
            if is_imp:
                entry["importer"] = True
            impacted.append(entry)
        impacted.sort(key=lambda x: (not x.get("defines", False), not x.get("importer", False), -x["references"]))
        return {"repo": doc["repo"], "symbol": sym_name, "impacted_files": impacted[:30]}

    if action == "assemble_task_context":
        task = " ".join(_task_search_terms(str(args.get("task") or "")))
        budget = int(args.get("token_budget") or 4000)
        res = dispatch_action("search_symbols", {"repo": doc["repo"], "query": task, "limit": 12}, env=env)
        return _assemble_sources(doc, res.get("matches", []), budget, env=env)

    return {"error": f"Unknown action `{action}`. Call `menu` to list actions."}


# ---------------------------------------------------------------------------
# 6-Tool Counter Front Door MCP Schema
# ---------------------------------------------------------------------------

from runtime.index_schemas import (
    _ANTIGRAVITY_APP_TOOLS,
    _HUD_APP_META,
    _HUD_APP_MIME,
    _HUD_APP_URI,
    _HUD_CONFIG_BOOL_KEYS,
    _HUD_CONFIG_FLOAT_KEYS,
    _HUD_CONFIG_STR_KEYS,
    _MCP_TOOLS,
)


def _mcp_apps_enabled() -> bool:
    client = (os.environ.get("TERSER_CLIENT_ID") or "").strip().lower()
    flag = (os.environ.get("TERSER_MCP_APP") or "").strip().lower()
    return client == "antigravity" or flag in ("1", "true", "yes")


_CLIENT_COMPAT: dict[str, Any] = {}
_SCHEMA_COMPAT_MINIMAL = False


def _active_mcp_tools() -> list[dict[str, Any]]:
    tools = [*_MCP_TOOLS, *_ANTIGRAVITY_APP_TOOLS] if _mcp_apps_enabled() else list(_MCP_TOOLS)
    minimal = _SCHEMA_COMPAT_MINIMAL or bool(_CLIENT_COMPAT.get("minimal_schema")) or (
        str(os.environ.get("TERSER_SCHEMA_COMPAT") or "").strip().lower() == "minimal"
    )
    if not minimal:
        return tools
    from runtime import host_compat

    return [
        {**t, "inputSchema": host_compat.strip_schema_for_minimal_compat(t.get("inputSchema", {}))}
        for t in tools
    ]


def _read_hud_app_html() -> str:
    override = (os.environ.get("TERSER_HUD_APP_HTML") or "").strip()
    path = Path(os.path.expanduser(override)) if override else (_PLUGIN_ROOT / "assets" / "hud_app.html")
    return path.read_text(encoding="utf-8")


def _hud_summary_text(data: dict[str, Any]) -> str:
    def _t(n: Any) -> str:
        v = int(n or 0)
        return f"{v / 1e6:.1f}M" if v >= 1e6 else f"{v / 1e3:.1f}k" if v >= 1e3 else str(v)

    def _u(n: Any) -> str:
        v = float(n or 0.0)
        return f"${v:.0f}" if v >= 100 else f"${v:.2f}" if v >= 1 else f"${v:.3f}"

    s = data.get("session") or {}
    lt = data.get("lifetime") or {}
    parts = [f"Terser HUD (v{data.get('version', SERVER_VERSION)}):"]
    if s.get("session_id"):
        cost = f" ({_u(s['saved_usd'])} est.)" if s.get("saved_usd") is not None else ""
        parts.append(f"saved {_t(s.get('saved_tok'))}{cost} this session")
    if s.get("cost_usd") is not None:
        parts.append(f"est. cost {_u(s.get('cost_usd'))}")
    if s.get("ctx_fill") is not None:
        parts.append(f"ctx {round(float(s['ctx_fill']) * 100)}%")
    if isinstance(s.get("grade"), dict):
        parts.append(f"grade {s['grade'].get('letter', '-')}")
    parts.append(f"{_t(lt.get('saved_tok'))} saved in retained records")
    return " · ".join(parts)


def _handle_hud_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    import math

    from runtime import config as _cfg_mod
    from runtime import hud as _hud_mod
    from runtime import subagent_verify

    cwd = str(arguments.get("cwd") or os.getcwd())
    session_id = str(arguments.get("session_id") or "")
    if name == "terser_hud_set_config":
        updates = arguments.get("updates")
        if not isinstance(updates, dict):
            raise ValueError("updates must be an object")
        cfg = _cfg_mod.load_config()
        changed: dict[str, Any] = {}
        for k, v in updates.items():
            if k in _HUD_CONFIG_BOOL_KEYS:
                if not isinstance(v, bool):
                    raise ValueError(f"{k} must be a boolean")
                cfg[k] = v
                changed[k] = v
            elif k in _HUD_CONFIG_STR_KEYS:
                if not isinstance(v, str):
                    raise ValueError(f"{k} must be a string")
                sv_val = v.strip()[:64]
                if k == "subagent_cheap_model_antigravity":
                    from runtime import model_catalog as _mc

                    norm_id, parsed_eff = _mc.normalize_ag_model(sv_val)
                    valid_ids = {m["id"] for m in _mc.ag_subagent_models()}
                    if norm_id and norm_id in valid_ids:
                        sv_val = norm_id
                    elif sv_val not in valid_ids:
                        raise ValueError(f"{k} must be one of {tuple(sorted(valid_ids))}")
                    if parsed_eff and "subagent_cheap_effort_antigravity" not in updates:
                        cfg["subagent_cheap_effort_antigravity"] = parsed_eff
                        changed["subagent_cheap_effort_antigravity"] = parsed_eff
                else:
                    allowed = {
                        "subagent_cheap_model": (*subagent_verify.CLAUDE_SUBAGENT_MODELS, "flash", "flash_lite", "pro"),
                        "subagent_cheap_effort_antigravity": ("", *subagent_verify.AGY_EFFORT_LEVELS),
                        "subagent_cheap_effort": ("", *subagent_verify.EFFORT_LEVELS),
                        "toolprune": ("propose", "auto", "off"),
                        "code_discipline": ("minimal", "off"),
                    }.get(k)
                    if allowed is not None and sv_val not in allowed:
                        raise ValueError(f"{k} must be one of {allowed}")
                cfg[k] = sv_val
                changed[k] = sv_val
            elif k in _HUD_CONFIG_FLOAT_KEYS:
                try:
                    fv = float(v)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{k} must be a number") from exc
                if not math.isfinite(fv) or fv < 0 or fv > 10000:
                    raise ValueError(f"{k} out of range")
                cfg[k] = fv
                changed[k] = fv
            else:
                raise ValueError(f"Unsupported HUD setting: {k}")
        if changed:
            _cfg_mod.save_config(cfg)
    snap = _hud_mod.snapshot(session_id=session_id, cwd=cwd, host=os.environ.get("TERSER_CLIENT_ID") or "antigravity")
    _hud_mod._touch_heartbeat((snap.get("session") or {}).get("session_id", ""))
    if name == "terser_hud" and arguments.get("view"):
        snap["initial_view"] = str(arguments["view"])
    return {
        "content": [{"type": "text", "text": _hud_summary_text(snap)}],
        "structuredContent": snap,
    }


def _compact_source_batch(symbols: list[dict[str, Any]]) -> list[str]:
    """Group exact source by file revision and preserve symbol order in a range map."""
    files: dict[tuple[str, str], dict[int, str]] = {}
    mapping: list[str] = []
    for symbol in symbols:
        if not isinstance(symbol, dict):
            return []
        if symbol.get("error"):
            mapping.append(f"Error: {symbol['error']}")
            continue
        if not symbol.get("_revision") or not isinstance(symbol.get("source"), str):
            return []
        file, start, end = symbol["file"], symbol["start_line"], symbol["end_line"]
        lines = files.setdefault((file, symbol["_revision"]), {})
        source = symbol["source"].split("\n")
        if len(source) != end - start + 1:
            return []
        for number, line in enumerate(source, start):
            prefix = f"{number}: "
            if not line.startswith(prefix):
                return []
            body = line[len(prefix):]
            if lines.setdefault(number, body) != body:
                return []
        mapping.append(f"{symbol['id']} ({file} L{start}-{end})")

    # Multiple snapshots for a single path must remain distinguishable.
    if not files or len({file for file, _ in files}) != len(files):
        return []
    blocks = ["Symbols (file and inclusive line range):", *mapping]
    for (file, _), lines in files.items():
        start = end = 0
        body_lines: list[str] = []
        for number, line in sorted(lines.items()):
            if number != end + 1 or not body_lines:
                if body_lines:
                    blocks.append(f"--- {file} L{start}-{end} ---\n" + "\n".join(body_lines))
                start, body_lines = number, []
            end = number
            body_lines.append(line)
        if body_lines:
            blocks.append(f"--- {file} L{start}-{end} ---\n" + "\n".join(body_lines))
    return blocks


def format_mcp_response(action: str, payload: dict[str, Any], *, revision: bool = False, fmt: str = "auto") -> str:
    """Serialize MCP tool responses into compact, lossless text (~40-60% fewer tokens than indented JSON)."""
    if not isinstance(payload, dict) or "error" in payload:
        return json.dumps(payload, separators=(",", ":"))
    mode = (fmt or "auto").strip().lower()
    if mode == "json":
        return json.dumps(payload, separators=(",", ":"))
    if mode in ("munch", "gcx1"):
        from runtime import wire_format

        return wire_format.encode_wire(action, payload, fmt=mode)

    if action in _ATLAS_ACTIONS and action != "record_project_fact":
        from runtime import repo_atlas

        return repo_atlas.format_graph_dsl(action, payload)
    if action == "get_code_graph" and isinstance(payload.get("edges"), list):
        from runtime import repo_atlas

        return repo_atlas.format_graph_dsl(action, payload)
    graph_text = format_graph_response(action, payload)
    if graph_text is not None:
        return graph_text
    if action in _CODE_MODE_ACTIONS:
        from runtime import code_mode

        cm_text = code_mode.format_response(action, payload)
        if cm_text is not None:
            return cm_text
    if action in _ANALYSIS_ACTIONS:
        from runtime import index_analysis

        an_text = index_analysis.format_response(action, payload)
        if an_text is not None:
            return an_text

    if action == "search_symbols" and isinstance(payload.get("matches"), list):
        matches = payload["matches"]
        meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
        verdict = str(meta.get("verdict") or "")
        warn = ""
        if verdict in ("degraded", "low_confidence") or meta.get("truncated") or meta.get("size_withheld"):
            warn = f" [verdict={verdict or 'degraded'}, conf={meta.get('confidence', 0)}]"
        if not matches:
            return f"repo={payload.get('repo','')} matches=0{warn}"
        lines = [f"repo={payload.get('repo','')} ({len(matches)} matches{warn}):"]
        for s in matches:
            doc = f" # {s['doc']}" if s.get("doc") else ""
            lines.append(f"{s.get('id')} | L{s.get('start_line')}-{s.get('end_line')} | {s.get('signature','')}{doc}")
        return "\n".join(lines)

    if action == "get_file_outline" and isinstance(payload.get("symbols"), list):
        syms = payload["symbols"]
        lines = [f"file={payload.get('file','')} ({len(syms)} symbols):"]
        for s in syms:
            doc = f" # {s['doc']}" if s.get("doc") else ""
            lines.append(f"{s.get('id')} | L{s.get('start_line')}-{s.get('end_line')} | {s.get('signature','')}{doc}")
        return "\n".join(lines)

    if action == "search_text" and isinstance(payload.get("matches"), list):
        matches = payload["matches"]
        if not matches:
            return f"repo={payload.get('repo','')} matches=0"
        grouped: dict[str, list[str]] = {}
        for m in matches:
            grouped.setdefault(str(m.get("file", "")), []).append(f"  {m.get('line')}: {m.get('text','')}")
        lines = [f"repo={payload.get('repo','')} ({len(matches)} hits{' truncated' if payload.get('truncated') else ''}):"]
        for fpath, hits in grouped.items():
            lines.append(f"{fpath}:")
            lines.extend(hits)
        if payload.get("truncated"):
            lines.append("Narrow with `path` or `glob`, or raise `limit` up to 100.")
        return "\n".join(lines)
    if action == "hud":
        return _hud_summary_text(payload)

    if action == "get_blast_radius" and isinstance(payload.get("impacted_files"), list):
        imp = payload["impacted_files"]
        lines = [f"repo={payload.get('repo','')} symbol={payload.get('symbol','')} ({len(imp)} files):"]
        for item in imp:
            tags = []
            if item.get("defines"):
                tags.append("def")
            if item.get("importer"):
                tags.append("imp")
            tag_s = f" [{','.join(tags)}]" if tags else ""
            lines.append(f"  {item.get('file')} ({item.get('references')} refs){tag_s}")
        return "\n".join(lines)

    if action == "get_file_tree" and isinstance(payload.get("files"), list):
        from runtime import output_compressor

        files = [str(f) for f in payload["files"]]
        body = output_compressor.compact_file_list(files)
        return f"repo={payload.get('repo','')} ({len(files)} files):\n{body}"

    if action == "get_symbol_source" and isinstance(payload.get("source"), str):
        stamp = f" [rev={payload['_revision']}]" if revision and payload.get("_revision") else ""
        return f"{payload.get('id')} ({payload.get('file')} L{payload.get('start_line')}-{payload.get('end_line')}){stamp}:\n{payload['source']}"

    if action in ("get_symbols", "assemble_task_context") and isinstance(payload.get("symbols"), list):
        blocks: list[str] = []
        if action == "assemble_task_context":
            blocks.append(f"repo={payload.get('repo','')} (~{payload.get('approx_tokens', 0)} tok, {len(payload['symbols'])} symbols):")
            for record in payload.get("deferred", []):
                blocks.append(f"  Use ranged source for {record['id']} ({record['file']} L{record['start_line']}-{record['end_line']}).")
        for s in payload["symbols"]:
            if isinstance(s, dict) and isinstance(s.get("source"), str):
                blocks.append(f"--- {s.get('id')} ({s.get('file')} L{s.get('start_line')}-{s.get('end_line')}) ---\n{s['source']}")
            elif isinstance(s, dict) and s.get("error"):
                blocks.append(str(s["error"]))
        if blocks:
            full = "\n".join(blocks)
            packed = _compact_source_batch(payload["symbols"]) if payload["symbols"] else []
            if packed:
                if action == "assemble_task_context":
                    packed.insert(0, f"repo={payload.get('repo','')} ({len(payload['symbols'])} symbols):")
                compact = "\n".join(packed)
                if len(compact) < len(full):
                    return compact
            return full

    if action == "search_sandbox" and isinstance(payload.get("result"), str):
        return payload["result"]

    if action == "expand_sandbox" and isinstance(payload.get("content"), str):
        return f"[Terser Sandbox `{payload.get('archive_id', '')}`]\n{payload['content']}"

    if action == "get_repo_outline" and isinstance(payload.get("outline"), list):
        outline = payload["outline"]
        header = f"repo={payload.get('repo','')} ({payload.get('files', 0)} files, {payload.get('symbols', 0)} symbols):"
        return header + ("\n" + "\n".join(str(x) for x in outline) if outline else " (empty)")

    if action == "list_repos" and isinstance(payload.get("repos"), list):
        repos = payload["repos"]
        if not repos:
            return "No indexed repositories."
        lines = [f"Indexed repositories ({len(repos)}):"]
        for r in repos:
            if isinstance(r, dict):
                lines.append(f"  {r.get('repo','')} ({r.get('files',0)} files, {r.get('symbols',0)} symbols) -> {r.get('source_root','')}")
        return "\n".join(lines)

    if action == "menu" and isinstance(payload.get("actions"), dict):
        actions = payload["actions"]
        lines = [f"Terser index actions ({len(actions)}):"]
        for k, v in actions.items():
            if isinstance(v, dict):
                lines.append(f"  {k} {v.get('args', '{}')} — {v.get('desc', '')}")
        if payload.get("more"):
            lines.append(f"{payload['more']} more matches. Narrow `query` or use `offset`.")
        return "\n".join(lines)

    if action == "execute_batch" and "batch" in payload:
        return str(payload["batch"])

    if action == "fetch_and_index" and "outline" in payload:
        from runtime import web_fetch

        return web_fetch.format_response(payload)

    if action == "execute_filtered" and "returncode" in payload:
        parts = [
            f"exit={payload.get('returncode', 0)} filtered={payload.get('filtered', False)} raw_bytes={payload.get('raw_bytes', 0)}"
            + (f" archive_id={payload['archive_id']}" if payload.get("archive_id") else "")
        ]
        stdout = payload.get("output", payload.get("stdout", ""))
        if stdout:
            parts.append(stdout)
        if payload.get("stderr"):
            parts.append(f"--- stderr ---\n{payload['stderr']}")
        return "\n".join(parts)

    from runtime import wire_format

    return wire_format.encode_wire(action, payload, fmt="auto")


def _coerce_arg(value: Any, kind: str) -> Any:
    """Undo common model slips: stringified objects/arrays, numeric strings, integral floats, "true"."""
    if kind == "object" and isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else value
        except ValueError:
            return value
    if kind == "integer":
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
            return int(value)
    if kind == "boolean" and isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    if kind == "array" and isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                return parsed if isinstance(parsed, list) else value
            except ValueError:
                return value
        return [part.strip() for part in text.split(",") if part.strip()]
    return value


def _coerce_order_args(args: dict[str, Any]) -> dict[str, Any]:
    out = dict(args)
    for key in ("limit", "token_budget", "start_line", "end_line", "depth", "offset"):
        if key in out:
            out[key] = _coerce_arg(out[key], "integer")
    for key in ("symbol_ids", "argv"):
        if key in out:
            out[key] = _coerce_arg(out[key], "array")
    return out


def _handle_tool_call(name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if name == "menu":
        q = str(arguments.get("query") or "").strip().lower()
        if q in _ACTIONS_MENU:
            return "menu", {"actions": {q: _ACTIONS_MENU[q]}}
        if not q and "offset" not in arguments:
            return "menu", {"actions": _ACTIONS_MENU}
        from runtime.mcp_deferred import ranked_names

        names = ranked_names({k: v["desc"] for k, v in _ACTIONS_MENU.items()}, q)
        offset = _coerce_arg(arguments.get("offset"), "integer")
        offset = max(0, offset) if type(offset) is int else 0
        page = names[offset:offset + 8]
        return "menu", {"actions": {k: _ACTIONS_MENU[k] for k in page}, "more": max(0, len(names) - offset - len(page))}
    if name == "route":
        task = str(arguments.get("task") or "").lower()
        if task in _ACTIONS_MENU:
            rec = task
        elif "context manifest" in task:
            rec = "get_context_manifest"
        elif "hybrid search" in task or "search context" in task:
            rec = "search_context"
        elif "continue source" in task or "recut context" in task:
            rec = "recut_context"
        elif "fetch context" in task or "conditional source" in task:
            rec = "fetch_context"
        elif any(k in task for k in ("purge", "clear archive", "delete archive")):
            rec = "purge_sandbox"
        elif any(k in task for k in ("script", "codemod", "code mode", "parse every", "for each file")):
            rec = "run_script"
        elif any(k in task for k in ("mixed search", "batch search", "search batch")):
            rec = "code_search_batch"
        elif any(k in task for k in ("exact slice", "line slice", "outline and slice", "batch outline")):
            rec = "code_outline"
        elif any(k in task for k in ("check profile", "parallel checks", "concurrent checks")):
            rec = "run_checks"
        elif any(k in task for k in ("batch edit", "edit several", "edit many", "multiple edits", "replace across", "bulk replace")):
            rec = "code_edit"
        elif any(k in task for k in ("files that contain", "but not", "files containing", "multi-pattern")):
            rec = "code_search"
        elif any(k in task for k in ("json value", "toml value", "config value", "dependencies of", "read key", "query json")):
            rec = "code_query"
        elif any(k in task for k in ("fetch url", "web page", "docs page", "fetch and index", "http://", "https://")):
            rec = "fetch_and_index"
        elif any(k in task for k in ("hotspot", "churn", "most changed")):
            rec = "get_hotspots"
        elif any(k in task for k in ("history of", "who changed", "when did", "blame")):
            rec = "get_symbol_history"
        elif any(k in task for k in ("cross-repo references", "cross-repository references", "references across repos")):
            rec = "find_cross_repo_references"
        elif "typed dependency" in task or "code graph" in task:
            rec = "get_code_graph"
        elif "test impact" in task or "impacted tests" in task:
            rec = "get_test_impact"
        elif any(k in task for k in ("lcov", "cobertura", "symbol coverage", "coverage report")):
            rec = "get_symbol_coverage"
        elif "ast pattern" in task or "structural match" in task:
            rec = "find_structural_matches"
        elif "index status" in task or "index freshness" in task:
            rec = "index_status"
        elif any(k in task for k in ("untested", "no tests", "test coverage", "missing tests")):
            rec = "get_untested_symbols"
        elif any(k in task for k in ("implementations", "implements", "subclasses of", "implementers")):
            rec = "find_implementations"
        elif any(k in task for k in ("hierarchy", "inherit", "base class", "superclass")):
            rec = "get_class_hierarchy"
        elif any(k in task for k in ("duplicate", "similar code", "copy-paste", "clone")):
            rec = "find_similar_symbols"
        elif any(k in task for k in ("symbol diff", "how did", "changed since")):
            rec = "get_symbol_diff"
        elif any(k in task for k in ("pr risk", "risk of", "review risk", "risky change")):
            rec = "get_pr_risk_profile"
        elif any(k in task for k in ("layer", "architecture rule", "boundary violation")):
            rec = "get_layer_violations"
        elif "rename" in task and any(k in task for k in ("scip", "compiler", "preview")):
            rec = "preview_rename"
        elif any(k in task for k in ("framework routes", "api routes", "route declarations")):
            rec = "get_framework_routes"
        elif "overlay" in task and any(k in task for k in ("fork", "branch")):
            rec = "overlay_fork"
        elif any(k in task for k in ("workspace", "monorepo", "packages in")):
            rec = "list_workspaces"
        elif any(k in task for k in ("scip",)):
            rec = "import_scip"
        elif any(k in task for k in ("sandbox", "archive", "log output")):
            rec = "search_sandbox"
        elif any(k in task for k in ("execute", "run command", "filter output")):
            rec = "execute_filtered"
        elif "rename" in task:
            rec = "check_rename_safe"
        elif any(k in task for k in ("delete", "remove symbol")):
            rec = "check_delete_safe"
        elif any(k in task for k in ("safe to edit", "edit safe", "safe to change")):
            rec = "check_edit_safe"
        elif any(k in task for k in ("dead code", "unused", "unreferenced")):
            rec = "find_dead_code"
        elif any(k in task for k in ("cycle", "circular")):
            rec = "get_dependency_cycles"
        elif any(k in task for k in ("diff", "changed", "uncommitted")):
            rec = "get_changed_symbols"
        elif any(k in task for k in ("importer", "imports", "who imports")):
            rec = "find_importers"
        elif any(k in task for k in ("caller", "callee", "call hierarchy", "call graph")):
            rec = "get_call_hierarchy"
        elif any(k in task for k in ("usage", "used", "reference")):
            rec = "find_references"
        elif any(k in task for k in ("blast", "impact")):
            rec = "get_blast_radius"
        elif any(k in task for k in ("outline", "structure", "map")):
            rec = "get_repo_outline"
        elif any(k in task for k in ("index", "scan")):
            rec = "index_folder"
        else:
            rec = "search_symbols"
        return "route", {"recommended_action": rec, "args_hint": _ACTIONS_MENU[rec]["args"]}
    if name == "order":
        act = str(arguments.get("action") or "")
        args = _coerce_arg(arguments.get("args", {}), "object")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise ValueError("order.args must be an object")
        args = _coerce_order_args(args)
        if act == "menu":
            return _handle_tool_call("menu", args)
        if act not in _ACTIONS_MENU and act not in ("menu",):
            import difflib

            close = difflib.get_close_matches(act, list(_ACTIONS_MENU), n=3, cutoff=0.5)
            hint = f" Did you mean: {', '.join(close)}?" if close else ""
            return act, {"error": f"Unknown action `{act}`.{hint} Call `menu` to list actions."}
        if any(type(args[key]) is not int for key in ("limit", "token_budget", "start_line", "end_line", "depth") if key in args):
            raise ValueError("limit, token_budget, start_line, end_line and depth must be integers")
        for key in ("symbol_ids", "argv"):
            if key in args and (not isinstance(args[key], list) or any(not isinstance(item, str) for item in args[key])):
                raise ValueError(f"{key} must be an array of strings")
        return act, dispatch_action(act, args)
    return name, dispatch_action(name, arguments)


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _handle_request(req: Any) -> dict[str, Any] | None:
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
        return _rpc_error(None, -32600, "Invalid request")
    if "id" not in req:
        return None  # JSON-RPC notifications never receive a response.
    req_id = req["id"]
    if req_id is not None and type(req_id) not in (str, int):
        return _rpc_error(None, -32600, "Invalid request id")
    method = req["method"]
    params = req.get("params", {})
    if not isinstance(params, dict):
        return _rpc_error(req_id, -32602, "params must be an object")

    if method == "initialize":
        from runtime import host_compat

        _CLIENT_COMPAT.clear()
        _CLIENT_COMPAT.update(host_compat.detect_client_compat(params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else None))
        requested = params.get("protocolVersion")
        caps: dict[str, Any] = {"tools": {}, "resources": {}}
        result = {
            "protocolVersion": requested if requested in ("2025-11-25", "2025-06-18", "2025-03-26") else PROTOCOL_VERSION,
            "capabilities": caps,
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }
    elif method == "tools/list":
        result = {"tools": _active_mcp_tools()}
    elif method == "resources/list":
        resources = []
        if _mcp_apps_enabled():
            resources.extend([
                    {
                        "uri": _HUD_APP_URI,
                        "name": "Terser HUD",
                        "description": "Live Terser token savings, API usage, costs, quality grade, router, and engine controls.",
                        "mimeType": _HUD_APP_MIME,
                        "_meta": _HUD_APP_META,
                    }
                ])
        resources.append({"uri": _IDENTITY_URI, "name": "Terser runtime identity",
                          "description": "Privacy-preserving process identity for diagnosing restarts.",
                          "mimeType": "application/json"})
        result = {"resources": resources}
    elif method == "resources/read":
        uri = params.get("uri")
        if uri == _IDENTITY_URI:
            result = {"contents": [{"uri": uri, "mimeType": "application/json",
                                    "text": json.dumps(_runtime_identity())}]}
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        if uri != _HUD_APP_URI or not _mcp_apps_enabled():
            return _rpc_error(req_id, -32602, f"Unknown resource URI: {uri}")
        try:
            html_doc = _read_hud_app_html()
        except OSError as exc:
            return _rpc_error(req_id, -32603, f"HUD UI asset unavailable: {exc}")
        result = {
            "contents": [
                {
                    "uri": _HUD_APP_URI,
                    "mimeType": _HUD_APP_MIME,
                    "text": html_doc,
                    "_meta": _HUD_APP_META,
                }
            ]
        }
    elif method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments", {})
        tool = next((entry for entry in _active_mcp_tools() if entry["name"] == name), None)
        if tool is None or not isinstance(arguments, dict):
            return _rpc_error(req_id, -32602, "Expected a known tool name and an arguments object")
        from runtime import host_compat

        corrupt_msg = host_compat.detect_corrupted_mcp_args(str(name), arguments)
        if corrupt_msg:
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": corrupt_msg}], "isError": True}}
        schema = tool["inputSchema"]
        types = {"string": str, "integer": int, "object": dict, "boolean": bool}
        for key in schema.get("required", []):
            if key not in arguments:
                return _rpc_error(req_id, -32602, f"Missing required argument: {key}")
        arguments = dict(arguments)
        for key, field in schema["properties"].items():
            if key in arguments:
                arguments[key] = _coerce_arg(arguments[key], field["type"])
            if key in arguments and type(arguments[key]) is not types[field["type"]]:
                return _rpc_error(req_id, -32602, f"{key} must be of type {field['type']}")
        if name in ("terser_hud", "terser_hud_snapshot", "terser_hud_set_config"):
            try:
                result = _handle_hud_tool(name, arguments)
            except ValueError as exc:
                return _rpc_error(req_id, -32602, str(exc))
        else:
            try:
                inner = arguments.get("args") if name == "order" else arguments
                budget = inner.get("session_retrieval_budget") if isinstance(inner, dict) else None
                if budget is not None:
                    from runtime import retrieval_budget
                    retrieval_budget.validate(inner.get("session_id"), budget, inner.get("reset_retrieval_budget", False))
                action, payload = _handle_tool_call(name, arguments)
                use_revision = isinstance(inner, dict) and inner.get("reuse_visible_result") is True
                wire_fmt = str(inner.get("format") or "auto") if isinstance(inner, dict) else "auto"
                message = format_mcp_response(action, payload, revision=use_revision, fmt=wire_fmt)
                if budget is not None:
                    advisory = retrieval_budget.record(inner["session_id"], action, message, budget,
                                                       reset=inner.get("reset_retrieval_budget", False))
                    message += "\n\nRetrieval budget advisory: " + json.dumps(advisory, sort_keys=True)
            except ValueError as exc:
                return _rpc_error(req_id, -32602, str(exc))
            result = {"content": [{"type": "text", "text": message}]}
            if "error" in payload or payload.get("returncode", 0) != 0 or payload.get("failed_commands", 0):
                result["isError"] = True
    elif method == "ping":
        result = {}
    else:
        return _rpc_error(req_id, -32601, f"Method not found: {method}")
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _serve_stdio() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            resp = _rpc_error(None, -32700, "Parse error")
        else:
            try:
                resp = _handle_request(req)
            except Exception as exc:
                from runtime.error_log import log_error
                from runtime.tool_diagnostics import record_failure

                client_id = os.environ.get("TERSER_CLIENT_ID", "mcp")
                sess_id = os.environ.get("TERSER_SESSION_ID", "")
                method_name = str(req.get("method") or "") if isinstance(req, dict) else ""
                record_failure(client_id, sess_id, "terser-index", "mcp_internal_error")
                log_error("index_mcp", exc, event=method_name, host=client_id, session_id=sess_id)
                print(f"{SERVER_NAME} request failed ({type(exc).__name__})", file=sys.stderr)
                resp = _rpc_error(req["id"], -32603, "Internal index error") if isinstance(req, dict) and "id" in req else None
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    global _SCHEMA_COMPAT_MINIMAL
    args = list(sys.argv[1:] if argv is None else argv)
    if "--schema-compat=minimal" in args:
        _SCHEMA_COMPAT_MINIMAL = True
        args = [a for a in args if a != "--schema-compat=minimal"]
    if len(args) == 3 and args[0] == "index-dirty":
        from runtime.error_log import log_error
        from runtime.tool_diagnostics import record_failure

        try:
            completed = index_live.run_worker(args[1], args[2])
        except (OSError, ValueError, sqlite3.Error) as exc:
            log_error("index_mcp.index_dirty", exc, event="index-dirty")
            completed = False
        if not completed:
            record_failure("index", "", "index-dirty", "index_write_error")
        return 0
    if len(args) >= 2 and args[0] == "index-file":
        if not reindex_file(args[1]):
            from runtime.tool_diagnostics import record_failure

            record_failure("index", "", "index-file", "index_write_error")
        return 0
    if len(args) >= 2 and args[0] == "index-folder":
        print(json.dumps(index_folder(args[1]), indent=2))
        return 0
    if len(args) >= 2 and args[0] == "auto-index":
        # Background indexing preserves the existing snapshot if the checkout exceeds the cap.
        root = Path(os.path.expanduser(args[1])).resolve()
        cap = int(args[2]) if len(args) >= 3 and args[2].isdigit() else 5000
        if root.is_dir():
            from runtime.error_log import log_error
            from runtime.tool_diagnostics import record_failure

            try:
                completed = index_live.run_auto_index(root, cap)
            except (OSError, ValueError, sqlite3.Error) as exc:
                log_error("index_mcp.auto_index", exc, event="auto-index")
                completed = False
            if not completed:
                record_failure("index", "", "auto-index", "index_write_error")
        return 0
    native = _native_binary()
    if native:
        import subprocess

        try:
            from runtime.config import no_window_kwargs
            # Without a console the child only sees the MCP pipes if they are passed explicitly.
            return subprocess.call([native, *sys.argv[1:]], stdin=0, stdout=1, stderr=2, **no_window_kwargs())
        except OSError:
            pass
    return _serve_stdio()


def _native_binary() -> str | None:
    """Locate the Rust MCP front door; None means serve from Python."""
    if os.environ.get("TERSER_MCP_NATIVE", "1") == "0":
        return None
    exe = "terser-mcp.exe" if os.name == "nt" else "terser-mcp"
    root = Path(__file__).resolve().parent.parent
    candidates = [os.environ.get("TERSER_MCP_BIN", ""), str(root / "bin" / exe),
                  str(root / "native" / "terser-mcp" / "target" / "release" / exe)]
    return next((c for c in candidates if c and os.path.isfile(c)), None)


if __name__ == "__main__":
    sys.exit(main())
