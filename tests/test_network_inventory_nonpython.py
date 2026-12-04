"""Flag network APIs in Rust and JS/TS sources that are not in the reviewed inventory."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUST_NET = re.compile(r"\b(TcpStream|TcpListener|UdpSocket|reqwest|ureq|hyper)\b")
JS_NET = re.compile(r"\b(fetch\(|XMLHttpRequest|WebSocket\(|net\.connect|dgram|require\(['\"](node:)?https?['\"]\)|from ['\"](node:)?https?['\"])")
# Reviewed: loopback-only connection to the local hook worker (docs/network-activity.md).
REVIEWED_RUST = {"native/terser-fast/src/worker.rs"}
SKIP = {"target", "target-v5", "target-wire", "node_modules", "dist", ".git"}


def scan(root, suffixes, pattern):
    found = set()
    for path in root.rglob("*"):
        if path.suffix in suffixes and path.is_file() and not (SKIP & set(path.relative_to(ROOT).parts)):
            text = path.read_text(encoding="utf-8", errors="replace")
            if pattern.search(re.sub(r"//.*", "", text)):
                found.add(path.relative_to(ROOT).as_posix())
    return found


class NonPythonNetworkInventoryTests(unittest.TestCase):
    def test_rust_network_apis_are_reviewed(self):
        self.assertEqual(scan(ROOT / "native", {".rs"}, RUST_NET), REVIEWED_RUST)

    def test_js_network_apis_absent(self):
        found = scan(ROOT / "mods", {".js", ".mjs", ".cjs", ".ts", ".tsx"}, JS_NET)
        found |= scan(ROOT / "scripts", {".js", ".mjs", ".cjs", ".ts"}, JS_NET)
        self.assertEqual(found, set())

    def test_worker_connects_loopback_only(self):
        src = (ROOT / "native/terser-fast/src/worker.rs").read_text(encoding="utf-8")
        self.assertIn("SocketAddr::from(([127, 0, 0, 1]", src)

    def test_scanner_detects(self):
        self.assertTrue(RUST_NET.search("let s = TcpStream::connect(a);"))
        self.assertTrue(JS_NET.search("await fetch(url)"))


if __name__ == "__main__":
    unittest.main()
