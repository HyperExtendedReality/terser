"""Static inventory of Terser-owned network call sites, for regression tests.

``scan_tree`` walks ``runtime/`` and ``scripts/`` with ``ast`` and reports (a) direct
imports of network libraries and (b) call sites that start network-capable processes
(``curl``/``wget``/``git clone|fetch|pull``/``pip|npm install``/``yt-dlp``...). Each
finding is compared with ``ALLOWED``, which also records the trigger class:

* ``user`` : only runs when the user or agent explicitly asks (fetch_and_index, installer,
  transcript request, benchmarks);
* ``auto`` : may run without a direct request (none are allowed except loopback IPC).

This is a heuristic review aid, not a sandbox: it cannot see dynamic imports, native
code, JavaScript, or what spawned programs do. Local code mode and installation are
not network-free. Diagnostics built from URLs must go through redaction (tested elsewhere).
"""
from __future__ import annotations

import ast
import ntpath
from pathlib import Path

NETWORK_MODULES = {"socket", "http.client", "urllib.request", "requests", "httpx", "aiohttp", "websocket", "websockets"}
NETWORK_COMMANDS = {"curl", "wget", "yt-dlp", "scp", "ssh", "ftp"}
NETWORK_SUBCOMMANDS = {("git", "clone"), ("git", "fetch"), ("git", "pull"), ("git", "push"),
                       ("pip", "install"), ("npm", "install"), ("cargo", "install")}

# (relative path, kind, name) -> (trigger, purpose)
ALLOWED: "dict[tuple[str, str, str], tuple[str, str]]" = {
    ("runtime/code_sandbox.py", "import", "socket"): ("user", "confinement probe: binds a loopback listener to prove a confined child cannot connect"),
    ("runtime/firecrawl_local.py", "import", "urllib.request"): ("user", "loopback-only Firecrawl Local calls during fetch_and_index/doctor"),
    ("runtime/hook_worker.py", "import", "socket"): ("auto", "loopback IPC to the warm hook worker (authenticated, local only)"),
    ("runtime/memory.py", "import", "urllib.request"): ("auto", "url2pathname only: local path conversion, no network"),
    ("runtime/web_fetch.py", "import", "urllib.request"): ("user", "fetch_and_index error types only"),
    ("runtime/web_fetch_policy.py", "import", "socket"): ("user", "validated, pinned fetch_and_index connections"),
    ("runtime/web_fetch_policy.py", "import", "http.client"): ("user", "validated, pinned fetch_and_index connections"),
    ("runtime/web_fetch_policy.py", "import", "urllib.request"): ("user", "per-hop redirect handling for fetch_and_index"),
    ("scripts/benchmark_codex.py", "import", "socket"): ("user", "benchmark readiness probe on a loopback port"),
    ("scripts/install.py", "import", "urllib.request"): ("user", "installer release download"),
}


def _imports(tree: ast.AST) -> "set[str]":
    found: "set[str]" = set()
    for node in ast.walk(tree):
        names: "list[str]" = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
        for name in names:
            found.update(m for m in NETWORK_MODULES if name == m or name.startswith(m + "."))
    return found


def _literal_argv_prefixes(tree: ast.AST) -> "list[list[str]]":
    """Read literal argv prefixes even when later arguments are computed."""
    out: "list[list[str]]" = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple)):
            continue
        prefix: "list[str]" = []
        for element in node.elts:
            if not isinstance(element, ast.Constant) or not isinstance(element.value, str):
                break
            prefix.append(element.value)
        if prefix:
            out.append(prefix)
    return out


def command_sites(source: str) -> "set[str]":
    """Names of network-capable programs appearing as argv literals (``["curl", ...]``)."""
    found: "set[str]" = set()
    for argv in _literal_argv_prefixes(ast.parse(source)):
        # Understand both Windows and POSIX paths regardless of the scanning host.
        head = ntpath.basename(argv[0].replace("/", "\\")).lower().removesuffix(".exe")
        if head in NETWORK_COMMANDS:
            found.add(head)
        elif len(argv) > 1 and (head, argv[1]) in NETWORK_SUBCOMMANDS:
            found.add(f"{head} {argv[1]}")
    return found


def scan_source(source: str) -> "set[tuple[str, str]]":
    tree = ast.parse(source)
    return {("import", n) for n in _imports(tree)} | {("command", c) for c in command_sites(source)}


def scan_tree(root: Path) -> "set[tuple[str, str, str]]":
    found: "set[tuple[str, str, str]]" = set()
    for directory in ("runtime", "scripts"):
        for path in sorted((root / directory).rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if rel == "runtime/network_inventory.py":
                continue  # its own pattern tables are not call sites
            try:
                for kind, name in scan_source(path.read_text(encoding="utf-8")):
                    found.add((rel, kind, name))
            except (OSError, SyntaxError, UnicodeError) as exc:
                raise ValueError(f"Cannot inventory {rel}") from exc
    return found


def unreviewed(root: Path) -> "set[tuple[str, str, str]]":
    return scan_tree(root) - set(ALLOWED)


def automatic_sites() -> "list[tuple[str, str, str]]":
    return sorted(k for k, (trigger, _) in ALLOWED.items() if trigger == "auto")
