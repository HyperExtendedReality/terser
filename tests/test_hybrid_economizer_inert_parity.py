"""Cross-process parity for the hybrid PostToolUse events TokenEconomizer provably ignores.

Default hybrid mode still delegates every other successful event to Python (TurnGuard folds,
session documents, hookqueue). Only these run natively, and must match Python exactly:
  * an event whose session id fails Terser's id check (the economizer call returns early);
  * a sub-agent event of a session TokenEconomizer already pinned, with a fresh prune marker
    and an empty queue (`LiveController.post_tool` answers `{}` before touching the session).
Build with `cargo build --manifest-path native/terser-fast/Cargo.toml` first.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NATIVE = ROOT / "native" / "terser-fast" / "target" / "debug" / ("terser-fast.exe" if os.name == "nt" else "terser-fast")
SCRIPT = ROOT / "runtime" / "unified_hook.py"


def _tree(root: Path, state: bool = False) -> dict[str, object]:
    """Relative file layout (repo keys hash the checkout path, so they are masked); for the
    loop-guard state dir also the documents, minus wall-clock fields."""
    out: dict[str, object] = {}
    for p in sorted(root.rglob("*")):
        rel = re.sub(r"work-[0-9a-f]{10}", "work-KEY", p.relative_to(root).as_posix())
        if p.is_dir():
            out[rel] = None
        elif state:
            doc = json.loads(p.read_text(encoding="utf-8"))
            out[rel] = {k: v for k, v in doc.items() if not k.endswith("_ts")}
        else:
            out[rel] = ""
    return out


@unittest.skipUnless(NATIVE.is_file(), "build debug terser-fast first")
class HybridEconomizerInertParity(unittest.TestCase):
    def _env(self, base: Path) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TERSER_", "TE_", "TOKENECONOMIZER_"))}
        env.update(TERSER_HOME=str(base / "terser"), TOKENECONOMIZER_HOME=str(base / "te"), TERSER_PYTHON_WORKER="0")
        return env

    def _run(self, kind: str, base: Path, payload: dict, python_ok: bool = False) -> dict:
        if kind == "python":
            prefix = [sys.executable, str(SCRIPT)]
        else:
            py = sys.executable if python_ok else str(base / "no-python")
            prefix = [str(NATIVE), "--script", str(SCRIPT), "--python", py]
        proc = subprocess.run([*prefix, "--host", "claude", "--event", "PostToolUse"], input=json.dumps(payload), text=True,
                              encoding="utf-8", capture_output=True, env=self._env(base), cwd=base, timeout=60, check=True)
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def _scenario(self, events: list[tuple[dict, bool]]):
        with tempfile.TemporaryDirectory() as d:
            results = {}
            for kind in ("python", "native"):
                base = Path(d) / kind
                work = base / "work"  # same leaf name: TokenEconomizer keys the repository by it
                work.mkdir(parents=True)
                outs = [self._run(kind, base, dict(p, cwd=str(work)), python_ok=ok) for p, ok in events]
                tree = _tree(base / "te")
                # Native must also have taken no path that needs a Python process.
                results[kind] = (outs, tree, _tree(base / "terser" / "loop-state", state=True))
            self.assertEqual(results["python"], results["native"])
            return results["native"]

    def _read(self, sid, **extra):
        return dict({"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": "a.txt"},
                     "tool_response": {"content": "x"}, "transcript_path": "t.jsonl"}, **extra)

    def test_subagent_event_of_pinned_session_runs_natively(self):
        main = self._read("sess-pinned")
        sub = self._read("sess-pinned", agent_id="agent-1")
        outs, tree, _ = self._scenario([(main, True), (sub, False), (sub, False)])
        self.assertTrue(any(k.startswith("sessions/claude/sess-pinned") for k in tree))
        self.assertIn("locks/claude/.sess-pinned.lock", tree)

    def test_unpinned_subagent_event_still_delegates(self):
        sub = self._read("sess-new", agent_id="agent-1")
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            subprocess.run([str(NATIVE), "--script", str(SCRIPT), "--python", str(base / "no-python"), "--host", "claude", "--event", "PostToolUse"],
                           input=json.dumps(dict(sub, cwd=str(base))), text=True, encoding="utf-8", capture_output=True,
                           env=self._env(base), cwd=base, timeout=60)
            # Delegation to a missing interpreter cannot succeed: nothing was handled natively.
            self.assertFalse((base / "te" / "sessions").exists())

    def test_unusable_session_id_runs_natively(self):
        self._scenario([(self._read("bad id with spaces"), False), (self._read(""), False)])


if __name__ == "__main__":
    unittest.main()
