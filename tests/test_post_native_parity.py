"""Cross-process parity for successful Codex Read post-tool bookkeeping.

Build with `cargo build --manifest-path native/terser-fast/Cargo.toml` first.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
NATIVE = ROOT / "native" / "terser-fast" / "target" / "debug" / ("terser-fast.exe" if os.name == "nt" else "terser-fast")
SCRIPT = ROOT / "runtime" / "unified_hook.py"


@unittest.skipUnless(NATIVE.is_file(), "build debug terser-fast first")
class PostNativeParity(unittest.TestCase):
    def test_repeated_codex_reads(self):
        self._compare_reads("terser", {})

    def test_repeated_hybrid_reads_when_economizer_disabled(self):
        self._compare_reads("hybrid", {"TE_DISABLE": "1"})

    def test_zero_offset_and_limit(self):
        self._compare_reads("terser", {}, offset=0, limit=0)

    def test_search_loop_and_nudge_followthrough(self):
        payload = {"session_id": "search-parity", "tool_name": "Grep",
                   "tool_input": {"pattern": "alpha", "path": "src"},
                   "tool_response": {"content": "one match"}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            results = []
            for kind in ("python", "native"):
                home = root / kind
                home.mkdir()
                (home / "config.json").write_text(json.dumps({"loop_guard_mode": "terser", "nudge_cooldown_s": 0}), encoding="utf-8")
                env = {k: v for k, v in os.environ.items() if not k.startswith(("TERSER_", "TE_"))}
                env.update(TERSER_HOME=str(home), TERSER_PYTHON_WORKER="0", TERSER_LOOP_GUARD_MODE="terser")
                prefix = [sys.executable, str(SCRIPT)] if kind == "python" else [str(NATIVE), "--script", str(SCRIPT), "--python", str(root / "no-python")]
                outputs = []
                for _ in range(6):
                    proc = subprocess.run([*prefix, "--host", "codex", "--event", "PostToolUse"], input=json.dumps(payload), text=True, encoding="utf-8", capture_output=True, env=env, cwd=ROOT, timeout=15, check=True)
                    outputs.append(json.loads(proc.stdout) if proc.stdout.strip() else {})
                state = json.loads((home / "nudges" / "search-parity.json").read_text(encoding="utf-8"))
                for record in state.get("open", []):
                    record.pop("ts", None)
                aggregate = json.loads((home / "nudge-followthrough.json").read_text(encoding="utf-8"))
                results.append((outputs, state, aggregate))
            self.assertEqual(*results)
            self.assertEqual(results[0][2]["kinds"]["same_streak"]["repeated"], 1)

    def _compare_reads(self, mode, extra_env, offset=1, limit=20):
        payload = {"session_id": "read-parity", "tool_name": "Read", "tool_input": {"file_path": "src/demo.rs", "offset": offset, "limit": limit}, "tool_response": {"content": "value"}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outputs = []
            states = []
            for kind in ("python", "native"):
                home = root / kind
                home.mkdir()
                (home / "config.json").write_text(json.dumps({"loop_guard_mode": mode, "nudge_cooldown_s": 0}), encoding="utf-8")
                env = {key: value for key, value in os.environ.items() if not key.startswith(("TERSER_", "TE_"))}
                env.update(TERSER_HOME=str(home), TERSER_PYTHON_WORKER="0", TERSER_LOOP_GUARD_MODE=mode, **extra_env)
                # A nonexistent Python executable makes accidental delegation
                # fail the state/nudge assertions instead of masquerading as parity.
                prefix = [sys.executable, str(SCRIPT)] if kind == "python" else [str(NATIVE), "--script", str(SCRIPT), "--python", str(root / "no-python")]
                seen = []
                for _ in range(3):
                    proc = subprocess.run([*prefix, "--host", "codex", "--event", "PostToolUse"], input=json.dumps(payload), text=True, encoding="utf-8", capture_output=True, env=env, cwd=ROOT, timeout=15, check=True)
                    seen.append(json.loads(proc.stdout) if proc.stdout.strip() else {})
                outputs.append(seen)
                state = json.loads((home / "loop-state" / "read-parity.json").read_text(encoding="utf-8"))
                state.pop("last_ts", None)
                state.pop("last_nudge_ts", None)
                states.append(state)
            self.assertEqual(outputs[0], outputs[1])
            self.assertEqual(states[0], states[1])
            self.assertIn("ran 3x identically", json.dumps(outputs[0][-1]))


if __name__ == "__main__":
    unittest.main()
