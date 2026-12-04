"""Flag newly introduced direct Python network-library imports for review."""
import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
NETWORK_MODULES = {"socket", "http.client", "urllib.request", "requests", "httpx", "aiohttp", "websocket", "websockets"}
# Every entry must be explained in docs/network-activity.md or be a non-network
# helper; a new import requires a deliberate inventory review.
REVIEWED = {
    ("runtime/code_sandbox.py", "socket"),  # loopback-only confinement probe
    ("runtime/firecrawl_local.py", "urllib.request"),  # loopback-only calls to a local firecrawl-local server
    ("runtime/hook_worker.py", "socket"),
    ("runtime/memory.py", "urllib.request"),  # local URL-to-path conversion
    ("runtime/web_fetch.py", "urllib.request"),
    ("runtime/web_fetch_policy.py", "http.client"),  # per-hop validated, pinned fetch connections
    ("runtime/web_fetch_policy.py", "socket"),
    ("runtime/web_fetch_policy.py", "urllib.request"),
    ("scripts/benchmark_codex.py", "socket"),
    ("scripts/install.py", "urllib.request"),
}


def network_imports(source: str) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(source)):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
        for name in names:
            found.update(module for module in NETWORK_MODULES if name == module or name.startswith(module + "."))
    return found


class NetworkInventoryTests(unittest.TestCase):
    def test_direct_python_network_imports_are_reviewed(self):
        found = set()
        for directory in (ROOT / "runtime", ROOT / "scripts"):
            for path in directory.rglob("*.py"):
                rel = path.relative_to(ROOT).as_posix()
                found.update((rel, name) for name in network_imports(path.read_text(encoding="utf-8")))
        self.assertEqual(found, REVIEWED, "Review network changes and update docs/network-activity.md and REVIEWED")

    def test_detects_aliased_and_from_imports(self):
        self.assertEqual(network_imports("import requests as r\nfrom urllib import request as req\n"), {"requests", "urllib.request"})


if __name__ == "__main__":
    unittest.main()
