"""End-to-end wiring: handoff records from hooks, worker-lane SessionStart, jobs CLI, sandbox backup/restore,
and native-vs-Python parity for the new hook behavior."""
from __future__ import annotations

import gzip
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from contextlib import closing
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import context_sandbox, handoff_store, job_manager, sandbox_backup  # noqa: E402

_EXE = ".exe" if os.name == "nt" else ""
_FAST = Path(os.environ.get("TERSER_FAST_BIN") or ROOT / "target-wire" / "release" / f"terser-fast{_EXE}")
_SNAP = _FAST.parent / f"terser-snapshot{_EXE}"
HOOK = ROOT / "runtime" / "unified_hook.py"
CLI = ROOT / "runtime" / "cli.py"


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        (self.ws / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("TERSER_") and k != "CLAUDE_PROJECT_DIR"}
        self.env.update(TERSER_HOME=str(self.home), TOKENECONOMIZER_HOME=str(self.tmp / "te"),
                        TERSER_PYTHON_WORKER="0", PYTHONUTF8="1")

    def tearDown(self) -> None:
        self._td.cleanup()

    def hook(self, event: str, payload: dict, host: str = "claude") -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(HOOK), "--host", host, "--event", event], input=json.dumps(payload),
                              capture_output=True, text=True, env=self.env, timeout=60)

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(CLI), "--cwd", str(self.ws), *args],
                              capture_output=True, text=True, env=self.env, timeout=120)

    def records(self) -> list[dict]:
        return handoff_store.load(env=self.env)

    def transcript(self) -> Path:
        p = self.tmp / "agent.jsonl"
        lines = [{"message": {"id": "m1", "usage": {"input_tokens": 10, "output_tokens": 5,
                                                    "cache_read_input_tokens": 100, "cache_creation_input_tokens": 7}}},
                 {"message": {"id": "m1", "usage": {"input_tokens": 10, "output_tokens": 5,
                                                    "cache_read_input_tokens": 100, "cache_creation_input_tokens": 7}}},
                 {"message": {"id": "m2", "usage": {"input_tokens": 3, "output_tokens": 4}}}]
        p.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
        return p

    def stop_payload(self, **extra) -> dict:
        return dict({"session_id": "sess-1", "cwd": str(self.ws), "agent_id": "agent-7", "agent_type": "Explore",
                     "hook_event_name": "SubagentStop", "last_assistant_message": "Found it in a.py"}, **extra)


class HandoffHookTests(_Base):
    def test_subagent_stop_records_provider_usage(self) -> None:
        r = self.hook("SubagentStop", self.stop_payload(agent_transcript_path=str(self.transcript())))
        self.assertEqual(r.returncode, 0, r.stderr)
        (rec,) = self.records()
        self.assertEqual(rec["worker_id"], "agent-7")
        self.assertEqual(rec["scope"], "Explore")
        self.assertEqual(rec["host"], "claude")
        self.assertEqual(rec["parent_link"], "incomplete")  # session never started in this home
        self.assertEqual(rec["usage"]["input_tokens"], {"value": 13, "source": "provider"})
        self.assertEqual(rec["usage"]["cache_read_tokens"]["value"], 100)

    def test_estimate_fallback_and_provenance_stay_separate(self) -> None:
        self.hook("SubagentStop", self.stop_payload())
        self.hook("SubagentStop", self.stop_payload(agent_id="agent-8", agent_transcript_path=str(self.transcript())))
        recs = self.records()
        est = recs[0]["usage"]["output_tokens"]
        self.assertEqual(est["source"], "estimate")
        self.assertGreater(est["value"], 0)
        self.assertEqual(recs[0]["usage"]["input_tokens"], {"value": None, "source": "unknown"})
        tot = handoff_store.summarize(recs)["usage"]["output_tokens"]
        self.assertEqual((tot["estimate"], tot["provider"]), (est["value"], 9))

    def test_no_record_without_agent_or_in_shadow(self) -> None:
        self.hook("SubagentStop", {"session_id": "sess-1", "cwd": str(self.ws)})
        (self.home / "config.json").write_text(json.dumps({"shadow": True}), encoding="utf-8")
        self.hook("SubagentStop", self.stop_payload())
        self.assertEqual(self.records(), [])

    def test_codex_host_and_secret_redaction(self) -> None:
        self.hook("SubagentStop", self.stop_payload(last_assistant_message="token=abcd1234secret done"), host="codex")
        (rec,) = self.records()
        self.assertEqual(rec["host"], "codex")
        self.assertNotIn("abcd1234secret", rec["result"])

    def test_cli_handoff_and_analytics_report(self) -> None:
        self.hook("SubagentStop", self.stop_payload(agent_transcript_path=str(self.transcript())))
        out = json.loads(self.cli("--host", "claude", "handoff", "--json").stdout)
        self.assertEqual(out["summary"]["count"], 1)
        self.assertEqual(out["summary"]["usage"]["input_tokens"]["provider"], 13)
        from runtime import analytics

        lines = analytics.handoff_usage_lines("claude", 7, env=self.env)
        self.assertTrue(any("provider 13" in x for x in lines), lines)
        self.assertEqual(analytics.handoff_usage_lines("antigravity", 7, env=self.env), [])


class WorkerLaneTests(_Base):
    def test_worker_lane_session_start_emits_nothing_but_primary_does_not(self) -> None:
        base = {"session_id": "s-lane", "cwd": str(self.ws), "source": "startup", "hook_event_name": "SessionStart"}
        worker = self.hook("SessionStart", dict(base, agent_id="a1"))
        self.assertEqual(json.loads(worker.stdout), {})
        env_worker = subprocess.run([sys.executable, str(HOOK), "--host", "claude", "--event", "SessionStart"],
                                    input=json.dumps(base), capture_output=True, text=True, timeout=60,
                                    env=dict(self.env, TERSER_WORKER_LANE="1"))
        self.assertEqual(json.loads(env_worker.stdout), {})
        self.assertFalse(any((self.home / "session-flags").glob("s-lane*")) if (self.home / "session-flags").exists() else False)
        primary = json.loads(self.hook("SessionStart", base).stdout)
        self.assertIsInstance(primary, dict)
        self.assertTrue(any((self.home / "session-flags").glob("s-lane*")), "primary lane runs the full handler")

    def test_lane_detection(self) -> None:
        self.assertIsNone(handoff_store.detect_lane({}, {}))
        self.assertIsNone(handoff_store.detect_lane({"agent_id": " "}, {"TERSER_WORKER_LANE": "0"}))
        self.assertEqual(handoff_store.detect_lane({"agent_type": "x"}, {}), "payload:agent_type")


@unittest.skipUnless(_FAST.is_file(), "terser-fast binary not built (set TERSER_FAST_BIN)")
class NativeParityTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.marker = self.tmp / "delegated.txt"
        self.probe = self.tmp / "probe.py"
        self.probe.write_text("open(%r, 'a').write('x')\n" % str(self.marker), encoding="utf-8")

    def native(self, event: str, payload: dict, script: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([str(_FAST), "--python", sys.executable, "--script", str(script or self.probe),
                               "--host", "claude", "--event", event], input=json.dumps(payload),
                              capture_output=True, text=True, env=self.env, timeout=60)

    def test_native_subagent_stop_cleans_up_then_delegates_with_agent_id(self) -> None:
        cache = self.home / "read-cache"
        cache.mkdir()
        (cache / "sess-1--agent-7.json").write_text("{}", encoding="utf-8")
        self.native("SubagentStop", self.stop_payload(session_id="sess-1"))
        self.assertTrue(self.marker.exists(), "agent_id present: Python must record the handoff")
        self.assertFalse((cache / "sess-1--agent-7.json").exists())

    def test_native_delegated_record_equals_python_record(self) -> None:
        payload = self.stop_payload(agent_transcript_path=str(self.transcript()))
        self.native("SubagentStop", payload, script=HOOK)
        native_rec = self.records()
        self.assertEqual(len(native_rec), 1)
        (self.home / "handoffs.jsonl").unlink()
        self.hook("SubagentStop", payload)
        py_rec = self.records()
        strip = lambda r: {k: v for k, v in r.items() if k != "ts"}  # noqa: E731
        self.assertEqual(strip(native_rec[0]), strip(py_rec[0]))

    def test_native_skips_python_when_nothing_to_record(self) -> None:
        self.native("SubagentStop", {"session_id": "sess-1", "cwd": str(self.ws)})
        self.assertFalse(self.marker.exists())
        (self.home / "config.json").write_text(json.dumps({"shadow": True}), encoding="utf-8")
        self.native("SubagentStop", self.stop_payload())
        self.assertFalse(self.marker.exists())

    def test_native_worker_lane_session_start_is_noop_matching_python(self) -> None:
        base = {"session_id": "s-lane", "cwd": str(self.ws), "source": "startup", "hook_event_name": "SessionStart"}
        for payload in (dict(base, agent_id="a1"), dict(base, agent_type="Explore")):
            self.assertEqual(self.native("SessionStart", payload).stdout.strip(), "")
            self.assertFalse(self.marker.exists())
            self.assertEqual(json.loads(self.hook("SessionStart", payload).stdout), {})
        self.native("SessionStart", base)
        self.assertTrue(self.marker.exists(), "primary lane must still reach Python")


class JobsCliTests(_Base):
    def test_start_wait_status_result_and_dedup_detached(self) -> None:
        done = json.loads(self.cli("jobs", "start", "index", "--wait", "--params", '{"max_files": 50}').stdout)
        self.assertEqual(done["state"], "succeeded", done)
        res = json.loads(self.cli("jobs", "result", done["id"]).stdout)
        self.assertEqual(res["state"], "succeeded")
        self.assertIsNotNone(res.get("result"))
        listing = json.loads(self.cli("jobs", "status", "--json").stdout)
        self.assertEqual([j["id"] for j in listing["jobs"]], [done["id"]])
        self.assertIn("index", listing["kinds"])

    def test_detached_worker_finishes_and_unknown_kind_rejected(self) -> None:
        started = json.loads(self.cli("jobs", "start", "index", "--params", '{"max_files": 20}').stdout)
        self.assertFalse(started["duplicate"])
        deadline = time.time() + 60
        state = ""
        while time.time() < deadline:
            state = json.loads(self.cli("jobs", "status", started["id"]).stdout)["state"]
            if state in job_manager.TERMINAL:
                break
            time.sleep(0.3)
        self.assertEqual(state, "succeeded")
        bad = self.cli("jobs", "start", "rm-rf")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("unknown job kind", bad.stdout)

    def test_cancel_queued_and_workspace_isolation(self) -> None:
        sub = job_manager.submit("index", {}, workspace=str(self.ws), env=self.env, start=False)
        self.assertIsNone(job_manager.get(sub["id"], workspace=str(self.tmp), env=self.env))
        out = json.loads(self.cli("jobs", "cancel", sub["id"]).stdout)
        self.assertEqual(out["state"], "cancelled")

    def test_index_mcp_jobs_action(self) -> None:
        from runtime import index_mcp

        started = index_mcp._dispatch_action("jobs", {"op": "start", "kind": "index", "cwd": str(self.ws)}, env=self.env)
        self.assertNotIn("error", started)
        info = job_manager.wait(started["id"], workspace=str(self.ws), timeout=60, env=self.env)
        self.assertEqual(info["state"], "succeeded")


class BackupRestoreTests(_Base):
    def make_db(self) -> Path:
        conn = context_sandbox._connect(self.env)
        conn.execute("CREATE TABLE IF NOT EXISTS marker (v TEXT)")
        conn.execute("INSERT INTO marker VALUES ('original')")
        conn.commit()
        conn.close()
        return context_sandbox._db_path(self.env)

    def value(self, db: Path) -> list[str]:
        with closing(sqlite3.connect(db)) as c:
            return [r[0] for r in c.execute("SELECT v FROM marker")]

    def mutate(self, db: Path, v: str) -> None:
        with closing(sqlite3.connect(db)) as c:
            c.execute("UPDATE marker SET v=?", (v,))
            c.commit()

    def _roundtrip(self, native: bool) -> None:
        db = self.make_db()
        res = sandbox_backup.create(self.env, native=native)
        self.assertNotIn("error", res, res)
        self.assertEqual(res["engine"], "rust" if native else "python")
        self.assertTrue(Path(res["path"]).name.endswith(".zst" if native else ".gz"))
        self.mutate(db, "mutated")
        refused = sandbox_backup.restore(res["path"], self.env)
        self.assertIn("--force", refused["error"])
        done = sandbox_backup.restore(res["path"], self.env, force=True)
        self.assertNotIn("error", done, done)
        self.assertEqual(self.value(db), ["original"])
        self.assertEqual(self.value(Path(done["safety_copy"])), ["mutated"])
        self.assertFalse(Path(f"{db}-wal").exists())
        self.assertEqual([p for p in db.parent.iterdir() if ".tmp" in p.name or ".snap" in p.name], [])

    def test_python_fallback_roundtrip(self) -> None:
        with mock.patch.dict(os.environ, {"TERSER_HOME": str(self.home)}):
            self._roundtrip(native=False)

    @unittest.skipUnless(_SNAP.is_file(), "terser-snapshot not built (cargo build --features snapshot)")
    def test_rust_roundtrip_and_cross_engine_restore(self) -> None:
        env = dict(self.env, TERSER_SNAPSHOT_BIN=str(_SNAP))
        self.env = env
        with mock.patch.dict(os.environ, {"TERSER_HOME": str(self.home), "TERSER_SNAPSHOT_BIN": str(_SNAP)}):
            self._roundtrip(native=True)

    def test_preflight_blocks_on_low_space_and_corrupt_backup_is_safe(self) -> None:
        with mock.patch.dict(os.environ, {"TERSER_HOME": str(self.home)}):
            db = self.make_db()
            with mock.patch.object(sandbox_backup, "_free", return_value=10):
                res = sandbox_backup.create(self.env, native=False)
            self.assertTrue(res.get("preflight"), res)
            self.assertEqual(list(sandbox_backup.backup_dir(self.env).glob("sandbox-*")), [])
            bad = self.tmp / "sandbox-bad.sqlite.gz"
            bad.write_bytes(gzip.compress(b"not a database" * 100))
            out = sandbox_backup.restore(str(bad), self.env, force=True)
            self.assertIn("error", out)
            self.assertEqual(self.value(db), ["original"])

    def test_cli_backup_list_and_restore_latest(self) -> None:
        self.env["TERSER_SNAPSHOT_BIN"] = ""
        with mock.patch.dict(os.environ, {"TERSER_HOME": str(self.home)}):
            db = self.make_db()
        made = json.loads(self.cli("backup", "--no-native").stdout)
        self.assertEqual(made["engine"], "python", made)
        self.assertEqual(len(json.loads(self.cli("backup", "--list").stdout)), 1)
        self.mutate(db, "x")
        self.assertEqual(self.cli("restore", "--latest").returncode, 1)  # no --force
        self.assertEqual(self.cli("restore", "--latest", "--force").returncode, 0)
        self.assertEqual(self.value(db), ["original"])


if __name__ == "__main__":
    unittest.main()
