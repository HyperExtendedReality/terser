import json
import tempfile
import time
import unittest
from pathlib import Path

from runtime import job_manager as jm
from runtime.config import estimate_tokens


class JobMeasurementTests(unittest.TestCase):
    """Latency and token impact are measured (local estimates), with explicit bounds."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.env = {"TERSER_HOME": str(Path(self.tmp.name) / "home")}
        self.ws = str(Path(self.tmp.name) / "ws")
        Path(self.ws).mkdir()
        jm.register_kind("m_ok", lambda ctx: {"rows": ["x" * 40] * 2000})

    def test_submit_to_result_latency_and_compact_result_tokens(self):
        t0 = time.perf_counter()
        job = jm.submit("m_ok", {}, workspace=self.ws, env=self.env)
        done = jm.wait(job["id"] if isinstance(job, dict) else job, workspace=self.ws, timeout=10, env=self.env)
        latency = time.perf_counter() - t0
        self.assertEqual(done["state"], "succeeded")
        self.assertLess(latency, 5.0)  # generous ceiling; the measured value is informational
        jid = done["id"]
        status_tokens = estimate_tokens(json.dumps(jm.get(jid, workspace=self.ws, env=self.env)))
        full = jm.get(jid, workspace=self.ws, env=self.env, with_result=True)
        result_tokens = estimate_tokens(json.dumps(full))
        raw_tokens = estimate_tokens(json.dumps({"rows": ["x" * 40] * 2000}))
        self.assertLess(status_tokens, 200)  # polling cost is small and bounded
        self.assertLess(result_tokens, raw_tokens)  # stored result is size-capped, never larger than raw
        self.assertLessEqual(len(json.dumps(full["result"]).encode()) if "result" in full else 0, jm.MAX_RESULT_BYTES * 2)


if __name__ == "__main__":
    unittest.main()
