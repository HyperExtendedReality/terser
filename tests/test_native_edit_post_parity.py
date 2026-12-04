"""Cross-process parity for native Claude Edit/Write/MultiEdit PostToolUse.

The Rust hook seeds the read cache and bumps the lost-bet counter itself (the session event and the
AST reindex run in a detached Python helper, covered by test_post_edit_bg). The resulting state
documents must equal what the Python handler writes. `TE_DISABLE=1` makes the hybrid loop mode
native-eligible. Build with `cargo build --manifest-path native/terser-fast/Cargo.toml` first.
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
sys.path.insert(0, str(ROOT))
NATIVE = ROOT / "native" / "terser-fast" / "target" / "debug" / ("terser-fast.exe" if os.name == "nt" else "terser-fast")
SCRIPT = ROOT / "runtime" / "unified_hook.py"
VOLATILE = {"ts", "mtime_ns", "created", "updated"}


def _mask(value):
    if isinstance(value, dict):
        return {re.sub(r"[\\/](python|native)[\\/]work", "/KIND/work", k): _mask(v)
                for k, v in value.items() if k not in VOLATILE and not k.endswith("_ts")}
    if isinstance(value, list):
        return [_mask(v) for v in value]
    return value


def _docs(root: Path) -> dict[str, object]:
    out: dict[str, object] = {}
    if not root.is_dir():
        return out
    for p in sorted(root.rglob("*.json")):
        rel = p.relative_to(root).as_posix()
        try:
            out[rel] = _mask(json.loads(p.read_text(encoding="utf-8")))
        except ValueError:
            out[rel] = "<unparseable>"
    return out


@unittest.skipUnless(NATIVE.is_file(), "build debug terser-fast first")
class NativeEditPostParity(unittest.TestCase):
    def _env(self, base: Path) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TERSER_", "TE_", "TOKENECONOMIZER_"))}
        env.update(TERSER_HOME=str(base / "terser"), TOKENECONOMIZER_HOME=str(base / "te"),
                   TERSER_PYTHON_WORKER="0", TE_DISABLE="1", TERSER_AUTO_REINDEX="0")
        return env

    def _run(self, kind: str, base: Path, payload: dict, native_python_ok: bool = False) -> None:
        if kind == "python":
            prefix = [sys.executable, str(SCRIPT)]
        else:
            py = sys.executable if native_python_ok else str(base / "no-python")
            prefix = [str(NATIVE), "--script", str(SCRIPT), "--python", py]
        subprocess.run([*prefix, "--host", "claude", "--event", "PostToolUse"], input=json.dumps(payload), text=True,
                       encoding="utf-8", capture_output=True, env=self._env(base), cwd=base, timeout=60, check=True)

    def _scenario(self, steps, *, native_python_ok: bool = False):
        """steps: (tool_name, tool_input, file text written to disk before the event)."""
        results = {}
        with tempfile.TemporaryDirectory() as d:
            for kind in ("python", "native"):
                base = Path(d) / kind
                work = base / "work"
                work.mkdir(parents=True)
                target = work / "a.txt"
                for tool, tool_input, disk in steps:
                    if disk is not None:
                        target.write_text(disk, encoding="utf-8", newline="")
                    payload = {"session_id": "sess-edit", "cwd": str(work), "tool_name": tool, "tool_response": {"ok": True},
                               "tool_input": dict(tool_input, file_path=str(target) if tool != "relative" else "a.txt")}
                    self._run(kind, base, payload, native_python_ok)
                results[kind] = {"read-cache": _docs(base / "terser" / "read-cache"), "lostbet": _docs(base / "terser" / "lostbet")}
        self.assertEqual(results["python"], results["native"])
        return results["native"]

    def test_write_then_edit_then_multiedit_match_python(self):
        res = self._scenario([
            ("Write", {"content": "alpha\nbeta\ngamma\n"}, "alpha\nbeta\ngamma\n"),
            ("Edit", {"old_string": "beta", "new_string": "BETA"}, "alpha\nBETA\ngamma\n"),
            ("MultiEdit", {"edits": [{"old_string": "alpha", "new_string": "A"},
                                     {"old_string": "gamma", "new_string": "G", "replace_all": True}]}, "A\nBETA\nG\n"),
        ])
        self.assertEqual(res["lostbet"], {"sess-edit.json": {"cmds": {}, "edit_seq": 3}})
        entry = next(iter(res["read-cache"].values()))["reads"]
        import hashlib
        self.assertEqual(next(iter(entry.values()))["sha"], hashlib.sha256(b"A\nBETA\nG\n").hexdigest())

    def test_formatter_mismatch_records_expected_text_like_python(self):
        self._scenario([
            ("Write", {"content": "x = 1\n"}, "x = 1\n"),
            ("Edit", {"old_string": "x = 1", "new_string": "x = 2"}, "x  =  3\n"),
        ])

    def test_write_content_mismatch_and_crlf_match_python(self):
        self._scenario([("Write", {"content": "a\nb\n"}, "a\r\nb\r\n")])

    def test_malformed_multiedit_and_missing_strings_match_python(self):
        self._scenario([
            ("Write", {"content": "one two\n"}, "one two\n"),
            ("MultiEdit", {"edits": [{"old_string": "one", "new_string": "1"}, {"old_string": 2, "new_string": "x"}]}, "1 two\n"),
            ("Edit", {"old_string": "two"}, "1 two\n"),
        ])

    def test_edit_without_prior_read_only_counts_the_edit(self):
        res = self._scenario([("Edit", {"old_string": "a", "new_string": "b"}, "b\n")])
        self.assertEqual(res["read-cache"], {})
        self.assertEqual(res["lostbet"]["sess-edit.json"]["edit_seq"], 1)

    def test_invalid_utf8_file_falls_back_to_python(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            work = base / "work"
            work.mkdir()
            (work / "a.txt").write_bytes(b"caf\xe9\n")
            payload = {"session_id": "sess-edit", "cwd": str(work), "tool_name": "Write",
                       "tool_input": {"file_path": str(work / "a.txt"), "content": "x"}, "tool_response": {"ok": True}}
            subprocess.run([str(NATIVE), "--script", str(SCRIPT), "--python", str(base / "no-python"), "--host", "claude", "--event", "PostToolUse"],
                           input=json.dumps(payload), text=True, encoding="utf-8", capture_output=True,
                           env=self._env(base), cwd=base, timeout=60)
            # Delegating to a missing interpreter handles nothing, so the native path wrote no state.
            self.assertFalse((base / "terser" / "lostbet").exists())


if __name__ == "__main__":
    unittest.main()
