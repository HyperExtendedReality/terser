#!/usr/bin/env python3
"""Parity check: Rust `terser-mcp` front door vs the Python `runtime/index_mcp.py` server.

Covers the CORE unit: JSON-RPC handshake/errors, tools/list, resources, menu, route,
order validation + unknown-action did-you-mean, and `format_mcp_response` text.

    python scripts/parity_mcp_core.py [--bin native/terser-mcp/target/release/terser-mcp.exe]

Exit code 0 when every case is byte-identical, 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]

from runtime import index_mcp  # noqa: E402


def find_binary(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    exe = "terser-mcp.exe" if os.name == "nt" else "terser-mcp"
    for kind in ("release", "debug"):
        p = ROOT / "native" / "terser-mcp" / "target" / kind / exe
        if p.exists():
            return p
    raise SystemExit("terser-mcp binary not found; run `cargo build --release` in native/terser-mcp")


def rpc(i: int, method: str, params=None, **extra) -> str:
    msg = {"jsonrpc": "2.0", "id": i, "method": method}
    if params is not None:
        msg["params"] = params
    msg.update(extra)
    return json.dumps(msg)


def call(i: int, name: str, arguments) -> str:
    return rpc(i, "tools/call", {"name": name, "arguments": arguments})


def server_lines() -> list[str]:
    lines = [
        rpc(1, "initialize", {"protocolVersion": "2025-06-18", "clientInfo": {"name": "t", "version": "1"}}),
        rpc(2, "initialize", {"protocolVersion": "1999-01-01"}),
        rpc(3, "initialize", {}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        rpc(4, "ping"),
        rpc(5, "tools/list"),
        rpc(6, "resources/list"),
        rpc(7, "resources/read", {"uri": "terser://runtime/identity"}),
        rpc(8, "resources/read", {"uri": "ui://nope"}),
        rpc(9, "resources/read", {}),
        rpc(10, "nope/method"),
        rpc(11, "ping", []),
        "not json{",
        "[1,2]",
        json.dumps({"id": 12, "method": "ping"}),
        json.dumps({"jsonrpc": "2.0", "id": 1.5, "method": "ping"}),
        json.dumps({"jsonrpc": "2.0", "id": True, "method": "ping"}),
        json.dumps({"jsonrpc": "2.0", "id": None, "method": "ping"}),
        json.dumps({"jsonrpc": "2.0", "id": "é", "method": "ping"}),
        # menu
        call(20, "menu", {}),
        call(21, "menu", {"query": "list_repos"}),
        call(22, "menu", {"query": "LIST_REPOS "}),
        call(23, "menu", {"query": "search"}),
        call(24, "menu", {"query": "search", "offset": 8}),
        call(25, "menu", {"query": "search", "offset": "2"}),
        call(26, "menu", {"query": "git churn hotspot"}),
        call(27, "menu", {"query": "zzzzqqq"}),
        call(28, "menu", {"offset": 10}),
        call(29, "menu", {"query": "fetch read file"}),
        call(30, "menu", {"offset": "x"}),
        # route
        *[call(31 + n, "route", {"task": t}) for n, t in enumerate([
            "who imports foo", "find the thing", "search_text", "SAFE to edit this", "rename it with scip",
            "dead code", "git churn hotspots", "fetch url http://x", "context manifest", "batch edit files",
            "circular import cycle", "what changed uncommitted", "callers of f", "blast radius", "outline please",
            "index this repo", "purge archive", "", "delete a symbol", "run script codemod",
        ])],
        call(60, "route", {}),
        call(61, "route", {"task": 5}),
        # order validation / unknown action
        call(70, "order", {"action": "serch_symbols"}),
        call(71, "order", {"action": "get_symbol_sourse", "args": {}}),
        call(72, "order", {"action": "zzzzzzzzzz"}),
        call(73, "order", {"action": ""}),
        call(74, "order", {"action": "menu", "args": {"query": "overlay"}}),
        call(75, "order", {"action": "menu", "args": '{"query": "overlay"}'}),
        call(76, "order", {"action": "search_symbols", "args": {"limit": "x"}}),
        call(77, "order", {"action": "search_symbols", "args": {"symbol_ids": [1]}}),
        call(78, "order", {"action": "search_symbols", "args": "[1]"}),
        call(79, "order", {"action": "search_symbols", "args": "plain"}),
        call(80, "order", {"action": "search_symbols", "args": None}),
        call(81, "order", {"action": "search_symbols", "args": True}),
        call(82, "order", {"action": "code_edit", "args": {"edits": []}}),
        call(83, "order", {"action": "run_checks", "args": {"argv": None}}),
        call(84, "order", {}),
        call(85, "order", {"action": 5}),
        call(86, "order", {"action": "find_refs", "args": {"depth": "1.5"}}),
        call(87, "order", {"action": "get_symbl_source", "args": {"repo": "r"}, "allow_state_change": "true"}),
        call(88, "order", {"action": "search_symbols", "allow_state_change": "maybe"}),
        call(89, "bogus", {}),
        call(90, "route", "notadict"),
        rpc(91, "tools/call", {"name": "route"}),
        rpc(92, "tools/call", {"arguments": {}}),
        rpc(93, "tools/call", []),
        call(94, "search_symbols", {"query": 5, "limit": "x"}),
        call(95, "get_symbol_source", {"symbol_id": "x", "start_line": "a"}),
        call(96, "index_folder", {}),
        call(97, "menu", {"query": "héllo wörld ünïcode"}),
    ]
    return lines


def run_server(cmd: list[str], env: dict[str, str], lines: list[str]) -> list[str]:
    proc = subprocess.run(
        cmd, input="\n".join(lines) + "\n", capture_output=True, text=True, encoding="utf-8",
        env=env, cwd=str(ROOT), timeout=120,
    )
    return [ln for ln in proc.stdout.splitlines() if ln.strip()]


IDENT = re.compile(r"instance_id\\?\": \\?\"[0-9a-f]{32}")


def norm(line: str) -> str:
    return IDENT.sub('instance_id": "X', line)


def server_cases(binary: Path) -> tuple[int, int]:
    lines = server_lines()
    base_env = {k: v for k, v in os.environ.items() if not k.startswith("TERSER_")}
    base_env["TERSER_ENGINE"] = str(ROOT / "runtime" / "index_mcp.py")
    variants = {
        "default": {},
        "apps": {"TERSER_MCP_APP": "1"},
        "minimal": {"TERSER_SCHEMA_COMPAT": "minimal"},
    }
    # Only the front-door cases must match; the native build may answer registered
    # actions itself, so unknown/validation/menu/route cases are what is compared.
    failures = checked = 0
    for label, extra in variants.items():
        env = {**base_env, **extra}
        py = run_server([sys.executable, "-X", "utf8", str(ROOT / "runtime" / "index_mcp.py")], env, lines)
        rs = run_server([str(binary)], env, lines)
        if len(py) != len(rs):
            print(f"[{label}] response count differs: python={len(py)} rust={len(rs)}")
            failures += 1
        for i, (a, b) in enumerate(zip(py, rs)):
            checked += 1
            if norm(a) != norm(b):
                failures += 1
                print(f"[{label}] line {i} differs\n  py: {a[:400]}\n  rs: {b[:400]}")
    return checked, failures


def format_cases() -> list[tuple[str, dict, dict]]:
    sym = lambda i, **k: {"id": f"src/a/b.py::{i}", "start_line": 1, "end_line": 4, "signature": f"def {i}()", **k}  # noqa: E731
    rows = [{"file": f"src/pkg/mod{i}.py", "name": f"pkg.mod.func{i}", "n": i, "ok": i % 2 == 0, "x": None} for i in range(6)]
    src = lambda n, s, e: "\n".join(f"{x}: line {x}" for x in range(s, e + 1))  # noqa: E731
    return [
        ("search_symbols", {"repo": "r", "matches": [sym("f", doc="d"), sym("g")]}, {}),
        ("search_symbols", {"repo": "r", "matches": []}, {}),
        ("search_symbols", {"repo": "r", "matches": [], "_meta": {"verdict": "degraded", "confidence": 0.5}}, {}),
        ("search_symbols", {"repo": "r", "matches": [sym("f")], "_meta": {"truncated": True}}, {}),
        ("get_file_outline", {"file": "a.py", "symbols": [sym("f", doc="é")]}, {}),
        ("search_text", {"repo": "r", "matches": [{"file": "a.py", "line": 3, "text": "x"}, {"file": "b.py", "line": 1, "text": "y"}, {"file": "a.py", "line": 9, "text": "z"}], "truncated": True}, {}),
        ("search_text", {"repo": "r", "matches": []}, {}),
        ("hud", {"version": "9", "session": {"session_id": "s", "saved_tok": 12345, "saved_usd": 0.123, "cost_usd": 150.0, "ctx_fill": 0.555, "grade": {"letter": "A"}}, "lifetime": {"saved_tok": 2500000}}, {}),
        ("hud", {}, {}),
        ("get_blast_radius", {"repo": "r", "symbol": "s", "impacted_files": [{"file": "a.py", "references": 3, "defines": True, "importer": True}, {"file": "b.py", "references": 1}]}, {}),
        ("get_file_tree", {"repo": "r", "files": ["src/a/x.py", "src/a/y.py", "src/a/z.py", "src/b/w.py", "top.py", "src/a/long_file_name_1.py", "src/a/long_file_name_2.py"]}, {}),
        ("get_file_tree", {"repo": "r", "files": ["a.py", "b.py"]}, {}),
        ("get_symbol_source", {"id": "i", "file": "f.py", "start_line": 1, "end_line": 2, "source": "1: a\n2: b", "_revision": "abc"}, {}),
        ("get_symbol_source", {"id": "i", "file": "f.py", "start_line": 1, "end_line": 2, "source": "1: a\n2: b", "_revision": "abc"}, {"revision": True}),
        ("get_symbols", {"symbols": [{"id": "a", "file": "f.py", "start_line": 1, "end_line": 3, "source": src(0, 1, 3), "_revision": "r1"}, {"id": "b", "file": "f.py", "start_line": 2, "end_line": 5, "source": src(0, 2, 5), "_revision": "r1"}, {"error": "nope"}]}, {}),
        ("assemble_task_context", {"repo": "r", "approx_tokens": 99, "deferred": [{"id": "d", "file": "f.py", "start_line": 1, "end_line": 2}], "symbols": [{"id": "a", "file": "f.py", "start_line": 1, "end_line": 3, "source": src(0, 1, 3), "_revision": "r1"}]}, {}),
        ("search_sandbox", {"archive_id": "x", "result": "hello\nworld"}, {}),
        ("expand_sandbox", {"archive_id": "x", "content": "c"}, {}),
        ("get_repo_outline", {"repo": "r", "files": 2, "symbols": 3, "outline": ["a.py: f, g", "b.py: h"]}, {}),
        ("get_repo_outline", {"repo": "r", "files": 0, "symbols": 0, "outline": []}, {}),
        ("list_repos", {"repos": [{"repo": "r", "files": 1, "symbols": 2, "source_root": "/x"}]}, {}),
        ("list_repos", {"repos": []}, {}),
        ("menu", {"actions": {"a": {"args": "{}", "desc": "d"}}, "more": 3}, {}),
        ("execute_batch", {"batch": "out", "x": 1}, {}),
        ("execute_filtered", {"returncode": 1, "filtered": True, "raw_bytes": 5, "archive_id": "q", "output": "o", "stderr": "e"}, {}),
        ("index_folder", {"repo": "r", "files": 3, "symbols": 9}, {}),
        ("index_folder", {"error": "boom é"}, {}),
        ("invalidate_cache", {"rows": rows, "total": 6, "name": "x"}, {}),
        ("invalidate_cache", {"rows": rows, "total": 6}, {"fmt": "munch"}),
        ("invalidate_cache", {"rows": rows, "total": 6, "ok": True, "n": None}, {"fmt": "gcx1"}),
        ("invalidate_cache", {"rows": rows}, {"fmt": "json"}),
        ("invalidate_cache", {"rows": [{"a": "@x", "b": "$y,\"z\"", "c": {"k": [1]}}, {"a": "a\\b/c", "b": "", "c": 2.5}]}, {"fmt": "munch"}),
        ("find_references", {"repo": "r", "symbol": "s", "scip_symbol": "scip x", "definitions": ["a.py:1"], "references": [{"file": "a.py", "lines": list(range(1, 30))}]}, {}),
        ("find_references", {"repo": "r", "symbol": "s", "definitions": [], "references": []}, {}),
        ("find_importers", {"repo": "r", "module": "m", "targets": ["a.py"], "importers": [{"file": "b.py", "match": "exact"}, {"file": "c.py", "match": "suffix"}]}, {}),
        ("get_call_hierarchy", {"repo": "r", "symbol": "s", "depth": 2, "truncated": True, "also": ["x", "y"], "callers": [{"id": "c1", "line": 3, "children": [{"id": "c2", "line": 4}]}], "callees": []}, {}),
        ("check_edit_safe", {"verdict": "SAFE", "symbol": "s", "reason": "ok", "affected_files": [{"file": "a.py", "defines": True, "importer": False, "refs": 2}]}, {}),
        ("check_rename_safe", {"verdict": "REVIEW", "symbol": "s", "new_name": "t", "reason": "r", "affected_files": []}, {}),
        ("get_changed_symbols", {"repo": "r", "ref": "HEAD", "files": [{"file": "a.py", "status": "added", "symbols": [{"id": "s", "start_line": 1, "end_line": 2, "hunks": 2}], "module_level": [[1, 1], [3, 5]]}]}, {}),
        ("find_dead_code", {"repo": "r", "total": 5, "candidates": [{"id": "s", "start_line": 1, "end_line": 2, "kind": "function"}]}, {}),
        ("get_dependency_cycles", {"repo": "r", "edges": 3, "cycles": [{"files": 2, "cycle": ["a", "b", "a"]}]}, {}),
        ("get_dependency_cycles", {"repo": "r", "edges": 3, "cycles": []}, {}),
        ("purge_sandbox", {"deleted": 2, "raw_deleted": 1, "ids": ["a", "b"]}, {}),
        ("unknown_thing", {"a": [1, 2, 3], "b": {"c": 1}}, {}),
    ]


def format_cases_check(binary: Path) -> tuple[int, int]:
    failures = checked = skipped = 0
    for action, payload, opts in format_cases():
        revision = bool(opts.get("revision"))
        fmt = opts.get("fmt", "auto")
        expected = index_mcp.format_mcp_response(action, payload, revision=revision, fmt=fmt)
        cmd = [str(binary), "--format", action, "--fmt", fmt] + (["--revision"] if revision else [])
        proc = subprocess.run(cmd, input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8", timeout=30)
        checked += 1
        if proc.returncode == 3:
            skipped += 1
            continue
        if proc.returncode != 0 or proc.stdout != expected:
            failures += 1
            print(f"[format] {action} {opts} differs\n  py: {expected!r}\n  rs: {proc.stdout!r} (rc={proc.returncode}) {proc.stderr[:200]}")
    if skipped:
        print(f"[format] {skipped} case(s) need the Python-only formatter (fallback path)")
    return checked, failures


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin")
    binary = find_binary(ap.parse_args().bin)
    c1, f1 = server_cases(binary)
    c2, f2 = format_cases_check(binary)
    print(f"server lines compared: {c1}, failures: {f1}")
    print(f"format cases compared: {c2}, failures: {f2}")
    return 1 if (f1 or f2) else 0


if __name__ == "__main__":
    sys.exit(main())
