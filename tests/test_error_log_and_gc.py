"""Tests for unified error_log, state/index GC, telemetry fixes, and Rust parity."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from runtime import error_log, gc, read_funnel, tool_diagnostics, unified_hook

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_FAST_BIN = _PLUGIN_ROOT / "bin" / ("terser-fast.exe" if os.name == "nt" else "terser-fast")


class TestErrorLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="terser-errlog-")
        self.home = Path(self._tmp.name) / "state"
        self.env = {"TERSER_HOME": str(self.home)}
        error_log._reset_rate_limits()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_redacts_secrets_and_reads_recent(self) -> None:
        try:
            raise RuntimeError("boom Authorization: Bearer supersecret999 api_key=sk-proj-1234567890abcdefghij12345")
        except RuntimeError as exc:
            error_log.log_error("unified_hook", exc, event="PreToolUse", host="antigravity", env=self.env)

        rows = error_log.recent_errors(limit=10, env=self.env)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["component"], "unified_hook")
        self.assertEqual(row["exc_type"], "RuntimeError")
        self.assertIn("[REDACTED]", row["message"])
        self.assertNotIn("supersecret999", row["message"])
        self.assertNotIn("1234567890abcdefghij", row["message"])
        self.assertNotIn("supersecret999", row.get("traceback", ""))

    def test_rate_limit_caps_repeated_errors(self) -> None:
        for i in range(10):
            error_log.log_error("hot_comp", ValueError(f"err {i}"), env=self.env)
        rows = error_log.recent_errors(limit=20, env=self.env)
        self.assertEqual(len(rows), 5)

    def test_rotation_at_size_limit(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        log = self.home / "errors.jsonl"
        log.write_bytes(b"x" * error_log.MAX_LOG_BYTES)
        error_log.log_error("rot_comp", RuntimeError("after-rot"), env=self.env)
        self.assertTrue(log.with_suffix(".jsonl.1").is_file())
        rows = error_log.recent_errors(limit=5, env=self.env)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["component"], "rot_comp")

    def test_error_summary(self) -> None:
        error_log.log_error("comp_a", ValueError("a"), env=self.env)
        error_log.log_error("comp_b", KeyError("b"), env=self.env)
        summary = error_log.error_summary(since_s=3600, env=self.env)
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["by_component"]["comp_a"], 1)
        self.assertEqual(summary["by_component"]["comp_b"], 1)


class TestStateGC(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="terser-gc-")
        self.home = Path(self._tmp.name) / "state"
        self.home.mkdir(parents=True, exist_ok=True)
        self.env = {"TERSER_HOME": str(self.home)}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cleans_dead_workers_aged_caches_and_dead_indexes(self) -> None:
        # 1. Dead worker json + orphaned lease
        dead_worker = self.home / "hook-worker-deadbeef.json"
        dead_worker.write_text(json.dumps({"pid": 999999999, "port": 1, "token": "x"}), encoding="utf-8")
        old_lease = self.home / "hook-worker-deadbeef.lease"
        old_lease.write_text("", encoding="utf-8")
        old_ts = time.time() - 7200
        os.utime(old_lease, (old_ts, old_ts))

        # 2. Aged read-cache file
        rc_dir = self.home / "read-cache"
        rc_dir.mkdir(parents=True, exist_ok=True)
        aged_rc = rc_dir / "old-session.json"
        aged_rc.write_text("{}", encoding="utf-8")
        aged_ts = time.time() - 10 * 86400
        os.utime(aged_rc, (aged_ts, aged_ts))

        # 3. Dead-workspace code-index DB
        idx_dir = self.home / "code-index"
        idx_dir.mkdir(parents=True, exist_ok=True)
        dead_db = idx_dir / "gone-12345678.db"
        conn = sqlite3.connect(str(dead_db))
        conn.execute("CREATE TABLE t (x INT)")
        conn.close()
        (idx_dir / "gone-12345678.meta.json").write_text(
            json.dumps({"root": str(self.home / "does-not-exist-repo")}), encoding="utf-8"
        )

        # Dry run leaves everything intact
        dry = gc.run_gc(env=self.env, dry_run=True)
        self.assertGreaterEqual(dry["removed_files"], 4)
        self.assertEqual(dry["evicted_indexes"], 1)
        self.assertTrue(dead_worker.is_file())
        self.assertTrue(dead_db.is_file())

        # Real run removes them
        res = gc.run_gc(env=self.env, dry_run=False)
        self.assertGreaterEqual(res["removed_files"], 4)
        self.assertEqual(res["evicted_indexes"], 1)
        self.assertFalse(dead_worker.exists())
        self.assertFalse(old_lease.exists())
        self.assertFalse(aged_rc.exists())
        self.assertFalse(dead_db.exists())


class TestTelemetryFixes(unittest.TestCase):
    def test_shell_exit_code_handles_nested_and_claude_strings(self) -> None:
        self.assertEqual(tool_diagnostics.shell_exit_code({"metadata": {"exit_code": 2}}), 2)
        self.assertEqual(tool_diagnostics.shell_exit_code({"exitStatus": 127}), 127)
        self.assertEqual(tool_diagnostics.shell_exit_code("Command exited with non-zero status 1\nerr"), 1)
        self.assertEqual(tool_diagnostics.shell_exit_code("lots of output\nExit code 3"), 3)
        self.assertEqual(tool_diagnostics.shell_exit_code({"stderr": "returned non-zero exit status 5"}), 5)

    def test_seed_after_write_propagates_host_on_mismatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="terser-funnel-host-") as tmp:
            home = Path(tmp) / "state"
            target = Path(tmp) / "a.txt"
            target.write_text("formatted on disk\n", encoding="utf-8")
            env = {"TERSER_HOME": str(home)}
            read_funnel.seed_after_write(
                "sess-1", str(target), written="original\n", host="antigravity", env=env
            )
            lines = (home / "funnel.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["tier"], "write_seed")
            self.assertEqual(rec["ev"], "mismatch")
            self.assertEqual(rec["host"], "antigravity")


class TestRustContextIgnoreParity(unittest.TestCase):
    @unittest.skipUnless(_FAST_BIN.is_file(), "native terser-fast binary not built")
    def test_contextignore_parity_between_rust_and_python(self) -> None:
        with tempfile.TemporaryDirectory(prefix="terser-ci-parity-") as tmp:
            ws = Path(tmp) / "repo"
            ws.mkdir()
            state = Path(tmp) / "state"
            (ws / ".contextignore").write_text("*.secret\n!keep.secret\n", encoding="utf-8")
            blocked = ws / "db.secret"
            blocked.write_text("top-secret\n", encoding="utf-8")
            allowed = ws / "keep.secret"
            allowed.write_text("allowed-content\n", encoding="utf-8")

            env = {**os.environ, "TERSER_HOME": str(state), "TERSER_PYTHON_WORKER": "0"}
            payload_blocked = {
                "conversationId": "conv-ci-1",
                "workspacePaths": [str(ws)],
                "toolCall": {"name": "read_file", "args": {"Path": str(blocked)}},
            }
            py_res = unified_hook.dispatch("PreToolUse", payload_blocked, host_hint="antigravity", env=env)
            rs_proc = subprocess.run(
                [str(_FAST_BIN), "--host", "antigravity", "--event", "PreToolUse"],
                input=json.dumps(payload_blocked),
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=10,
            )
            self.assertEqual(rs_proc.returncode, 0)
            rs_res = json.loads(rs_proc.stdout)
            self.assertEqual(rs_res.get("decision"), "deny")
            self.assertEqual(py_res.get("decision"), "deny")
            self.assertIn(".contextignore", rs_res.get("reason", ""))

            # Negated pattern `!keep.secret` should be allowed by both
            payload_allowed = {
                "conversationId": "conv-ci-1",
                "workspacePaths": [str(ws)],
                "toolCall": {"name": "read_file", "args": {"Path": str(allowed)}},
            }
            rs_ok = subprocess.run(
                [str(_FAST_BIN), "--host", "antigravity", "--event", "PreToolUse"],
                input=json.dumps(payload_allowed),
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=10,
            )
            self.assertEqual(rs_ok.returncode, 0)
            self.assertEqual(rs_ok.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
