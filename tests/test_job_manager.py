import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

from runtime import job_manager as jm


class JobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.env = {"TERSER_HOME": str(Path(self.tmp.name) / "home")}
        self.ws = str(Path(self.tmp.name) / "ws")
        self.ws2 = str(Path(self.tmp.name) / "ws2")
        Path(self.ws).mkdir()
        Path(self.ws2).mkdir()
        self.gate = threading.Event()
        jm.register_kind("t_ok", lambda ctx: {"x": ctx.params.get("x")})
        jm.register_kind("t_fail", self._boom)
        jm.register_kind("t_block", self._block)
        jm.register_kind("t_coop", self._coop)
        jm.register_kind("t_big", lambda ctx: {"blob": "z" * 100_000})
        jm.register_kind("t_secret", lambda ctx: {"k": "OPENAI_API_KEY=sk-" + "Abcdefghijklmnop1234567890"})
        self.addCleanup(self.gate.set)
        self.addCleanup(self.tmp.cleanup)

    @staticmethod
    def _boom(ctx):
        raise RuntimeError("boom")

    def _block(self, ctx):
        self.gate.wait(10)
        return "late"

    @staticmethod
    def _coop(ctx):
        for i in range(500):
            if ctx.cancelled():
                return {"stopped_at": i}
            ctx.progress(i / 500, "step")
            time.sleep(0.02)
        return {"done": True}

    def sub(self, kind, params=None, ws=None, **kw):
        return jm.submit(kind, params or {}, workspace=ws or self.ws, env=self.env, **kw)

    def test_success_progress_and_result(self):
        j = self.sub("t_ok", {"x": 5})
        info = jm.wait(j["id"], workspace=self.ws, env=self.env)
        self.assertEqual((info["state"], info["progress"], info["result"]), ("succeeded", 1.0, {"x": 5}))

    def test_failure_is_contained(self):
        info = jm.wait(self.sub("t_fail")["id"], workspace=self.ws, env=self.env)
        self.assertEqual(info["state"], "failed")
        self.assertIn("boom", info["error"])

    def test_workspace_isolation(self):
        j = self.sub("t_ok")
        jm.wait(j["id"], workspace=self.ws, env=self.env)
        self.assertIsNone(jm.get(j["id"], workspace=self.ws2, env=self.env))
        self.assertEqual(jm.cancel(j["id"], workspace=self.ws2, env=self.env), {"error": "unknown job"})
        self.assertEqual(jm.list_jobs(workspace=self.ws2, env=self.env), [])

    def test_duplicate_requests_share_one_job_and_limits_hold(self):
        a = self.sub("t_block", {"n": 1})
        b = self.sub("t_block", {"n": 1})
        self.assertTrue(b["duplicate"])
        self.assertEqual(a["id"], b["id"])
        self.sub("t_block", {"n": 2})
        over = self.sub("t_block", {"n": 3})
        self.assertIn("too many", over["error"])
        other = self.sub("t_block", {"n": 1}, ws=self.ws2)  # different workspace is independent
        self.assertFalse(other["duplicate"])

    def test_cooperative_cancel_and_race_has_one_winner(self):
        j = self.sub("t_coop")
        time.sleep(0.15)
        res = jm.cancel(j["id"], workspace=self.ws, env=self.env)
        self.assertTrue(res["cancelled"])
        info = jm.wait(j["id"], workspace=self.ws, env=self.env)
        self.assertEqual(info["state"], "cancelled")
        time.sleep(0.2)  # a late handler result must not overwrite the terminal state
        self.assertEqual(jm.get(j["id"], workspace=self.ws, env=self.env)["state"], "cancelled")
        self.assertFalse(jm.cancel(j["id"], workspace=self.ws, env=self.env)["cancelled"])

    def test_non_cooperative_cancel_detaches_and_discards_late_result(self):
        j = self.sub("t_block")
        time.sleep(0.1)
        self.assertEqual(jm.cancel(j["id"], workspace=self.ws, env=self.env)["state"], "cancelled")
        self.gate.set()
        time.sleep(0.2)
        info = jm.get(j["id"], workspace=self.ws, env=self.env, with_result=True)
        self.assertEqual(info["state"], "cancelled")
        self.assertNotIn("result", info)

    def test_deadline_fails_job(self):
        jm.register_kind("t_slow", lambda ctx: time.sleep(0.4))
        info = jm.wait(self.sub("t_slow", deadline_s=0.1)["id"], workspace=self.ws, env=self.env)
        self.assertEqual((info["state"], info["error"]), ("failed", "deadline exceeded"))

    def test_restart_recovery_marks_dead_owner_interrupted(self):
        j = self.sub("t_block", start=False)
        with closing(jm._db(self.env)) as conn, conn:
            conn.execute("UPDATE jobs SET state='running', owner_pid=? WHERE id=?", (2_000_000_000, j["id"]))
        self.assertEqual(jm.recover(env=self.env), [j["id"]])
        info = jm.get(j["id"], workspace=self.ws, env=self.env)
        self.assertEqual(info["state"], "interrupted")
        # slot is freed and the same request can be submitted again as a new job
        again = self.sub("t_ok")
        self.assertFalse(again["duplicate"])

    def test_result_bounded_and_redacted(self):
        big = jm.wait(self.sub("t_big")["id"], workspace=self.ws, env=self.env)
        self.assertTrue(big["result"]["truncated"])
        sec = jm.wait(self.sub("t_secret")["id"], workspace=self.ws, env=self.env)
        self.assertNotIn("Abcdefghijklmnop1234567890", json.dumps(sec))

    def test_params_validation_and_secret_rejection(self):
        self.assertIn("error", self.sub("t_ok", {"nested": {"a": 1}}))
        self.assertIn("error", self.sub("nope"))
        self.assertIn("error", self.sub("t_ok", deadline_s=10**6))
        j = self.sub("t_ok", {"note": "token=sk-" + "Zzzzzzzzzzzzzzzzzzzzzzzz1"})
        with closing(jm._db(self.env)) as conn:
            stored = conn.execute("SELECT params FROM jobs WHERE id=?", (j["id"],)).fetchone()[0]
        self.assertNotIn("Zzzzzzzzzzzzzzzzzzzzzzzz1", stored)

    def test_cleanup_retention_and_cap(self):
        for i in range(3):
            jm.wait(self.sub("t_ok", {"i": i})["id"], workspace=self.ws, env=self.env)
        self.assertEqual(jm.cleanup(env=self.env, now=time.time() + jm.RETENTION_S + 10), 3)
        self.assertEqual(jm.list_jobs(workspace=self.ws, env=self.env), [])

    def test_index_kind_stays_inside_workspace(self):
        (Path(self.ws) / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        ok = jm.wait(self.sub("index", {"path": "."})["id"], workspace=self.ws, env=self.env, timeout=60)
        self.assertEqual(ok["state"], "succeeded", ok)
        bad = jm.wait(self.sub("index", {"path": self.ws2})["id"], workspace=self.ws, env=self.env)
        self.assertEqual(bad["state"], "failed")
        self.assertIn("inside", bad["error"])


if __name__ == "__main__":
    unittest.main()
