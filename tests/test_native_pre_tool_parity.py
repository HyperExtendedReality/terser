"""Native (terser-fast) vs Python parity for Claude PreToolUse, including delegation gates.

A case passes when native either delegates (probe marker written, Python stays authoritative)
or emits exactly what Python's dispatch emits. The advisory cases assert native MUST delegate,
because Python can attach a media or file-memory advisory that native cannot produce.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import unified_hook  # noqa: E402

_EXE = "terser-fast.exe" if os.name == "nt" else "terser-fast"


def _find_bin() -> Path | None:
    forced = os.environ.get("TERSER_FAST_TEST_BIN")
    if forced:
        return Path(forced)
    cands = [
        ROOT / "native" / "terser-fast" / "target" / "release" / _EXE,
        ROOT / "native" / "terser-fast" / "target" / "debug" / _EXE,
    ]
    built = [c for c in cands if c.is_file()]
    return max(built, key=lambda p: p.stat().st_mtime) if built else None


_BIN = _find_bin()


@unittest.skipUnless(_BIN, "terser-fast binary not built (cargo build in native/terser-fast)")
class PreToolParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.marker = self.tmp / "delegated.txt"
        self.probe = self.tmp / "probe.py"
        self.probe.write_text("open(%r, 'a').write('x')\n" % str(self.marker), encoding="utf-8")
        self._n = 0

    def tearDown(self) -> None:
        self._td.cleanup()

    def _homes(self, config: dict | None = None) -> tuple[dict, dict]:
        self._n += 1
        out = []
        for side in ("py", "native"):
            home = self.tmp / f"{side}-{self._n}"
            home.mkdir()
            if config is not None:
                (home / "config.json").write_text(json.dumps(config), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("TERSER_") and k != "CLAUDE_PROJECT_DIR"}
            env.update(TERSER_HOME=str(home), TOKENECONOMIZER_HOME=str(self.tmp / "te"), TERSER_PYTHON_WORKER="0")
            out.append(env)
        return out[0], out[1]

    def _python(self, payload: dict, env: dict) -> dict:
        res = unified_hook.dispatch("PreToolUse", payload, host_hint="claude", env=env)
        return res or {}

    def _native(self, payload: dict, env: dict) -> tuple[dict, bool]:
        if self.marker.exists():
            self.marker.unlink()
        proc = subprocess.run(
            [str(_BIN), "--python", sys.executable, "--script", str(self.probe), "--host", "claude", "--event", "PreToolUse"],
            input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60,
        )
        delegated = self.marker.exists()
        return (json.loads(proc.stdout) if proc.stdout.strip() else {}), delegated

    def _payload(self, tool: str, tool_input: dict, sid: str = "pt-1") -> dict:
        return {"session_id": sid, "cwd": str(self.ws), "hook_event_name": "PreToolUse",
                "tool_name": tool, "tool_input": tool_input}

    def _file(self, name: str, size: int) -> Path:
        p = self.ws / name
        p.write_bytes(b"a" * size)
        return p

    def test_matrix_native_equals_python_or_delegates(self) -> None:
        text = self._file("m.py", 400)
        cases = [
            ("read-small", self._payload("Read", {"file_path": str(text)})),
            ("read-missing", self._payload("Read", {"file_path": str(self.ws / "nope.py")})),
            ("read-empty-path", self._payload("Read", {})),
            ("mcp-readonly", self._payload("mcp__other__get_thing", {"id": 1})),
            ("mcp-write", self._payload("mcp__other__create_thing", {"id": 1})),
            ("agent-noop", self._payload("Agent", {"prompt": "", "subagent_type": "general-purpose"})),
            ("grep-short", self._payload("Grep", {"pattern": "ab"})),
            ("glob", self._payload("Glob", {"pattern": "*.py"})),
            ("edit", self._payload("Edit", {"file_path": str(text), "old_string": "a", "new_string": "b"})),
            ("write", self._payload("Write", {"file_path": str(text), "content": "x"})),
            ("webfetch", self._payload("WebFetch", {"url": "https://example.com", "prompt": "x"})),
            ("bash-plain", self._payload("Bash", {"command": "echo hi"})),
        ]
        for name, payload in cases:
            with self.subTest(case=name):
                penv, nenv = self._homes()
                native, delegated = self._native(payload, nenv)
                if delegated:
                    continue
                self.assertEqual(native, self._python(payload, penv))

    def test_archive_file_read_is_never_deduped_natively_or_in_python(self) -> None:
        penv, nenv = self._homes()
        for env in (penv, nenv):
            arch = Path(env["TERSER_HOME"]) / "raw-archives"
            arch.mkdir()
            (arch / "out.txt").write_text("".join(f"line {i}\n" for i in range(400)), encoding="utf-8")
        for env, side in ((penv, "py"), (nenv, "native")):
            fp = str(Path(env["TERSER_HOME"]) / "raw-archives" / "out.txt")
            payload = self._payload("Read", {"file_path": fp})
            for _ in range(2):  # a second identical read would be denied as a duplicate if not exempt
                got = self._python(payload, env) if side == "py" else self._native(payload, env)
                self.assertEqual(got if side == "py" else got[0], {}, side)

    def test_large_media_read_delegates_so_python_can_advise(self) -> None:
        pdf = self._file("big.pdf", 600_000)
        payload = self._payload("Read", {"file_path": str(pdf)})
        penv, nenv = self._homes()
        native, delegated = self._native(payload, nenv)
        self.assertTrue(delegated, "native must hand a large media Read to Python")
        py = self._python(payload, penv)
        self.assertIn("large pdf", py["hookSpecificOutput"]["additionalContext"])

    def test_small_media_and_disabled_advisory_stay_native(self) -> None:
        small = self._file("small.png", 1000)
        _, nenv = self._homes()
        native, delegated = self._native(self._payload("Read", {"file_path": str(small)}), nenv)
        self.assertFalse(delegated)
        self.assertEqual(native, {})
        big = self._file("big2.pdf", 600_000)
        _, off_env = self._homes({"media_advisory": False})
        _, delegated = self._native(self._payload("Read", {"file_path": str(big)}), off_env)
        self.assertFalse(delegated)

    def test_configured_lower_media_threshold_delegates(self) -> None:
        mid = self._file("mid.pdf", 50_000)
        _, nenv = self._homes({"media_advisory_bytes": {"pdf": 10_000}})
        _, delegated = self._native(self._payload("Read", {"file_path": str(mid)}), nenv)
        self.assertTrue(delegated)

    def test_memory_store_present_delegates_reads_and_absence_does_not(self) -> None:
        text = self._file("t.py", 500)
        payload = self._payload("Read", {"file_path": str(text)})
        _, nenv = self._homes()
        _, delegated = self._native(payload, nenv)
        self.assertFalse(delegated)
        mem = Path(nenv["TERSER_HOME"]) / "memory"
        mem.mkdir()
        (mem / "abc123.sqlite3").write_bytes(b"")
        _, delegated = self._native(payload, nenv)
        self.assertTrue(delegated)
        _, off = self._homes({"memory_file_context": False})
        shutil.copytree(mem, Path(off["TERSER_HOME"]) / "memory")
        _, delegated = self._native(payload, off)
        self.assertFalse(delegated)

    def test_terser_archive_recovery_mcp_is_exempt_from_refetch_guard(self) -> None:
        payload = self._payload("mcp__plugin_terser_terser-index__expand_sandbox", {"archive_id": "--last"})
        penv, nenv = self._homes()
        for _ in range(3):
            native, delegated = self._native(payload, nenv)
            self.assertFalse(delegated)
            self.assertEqual(native, {})
            self.assertEqual(self._python(payload, penv), {})


if __name__ == "__main__":
    unittest.main()
