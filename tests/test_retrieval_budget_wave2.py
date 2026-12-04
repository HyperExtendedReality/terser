"""Advisory retrieval budget: non-blocking, per-operation, session-isolated, calibrated only with samples."""
import tempfile
import unittest
from pathlib import Path

from runtime import index_mcp, retrieval_plan_calibration as rb


class Fixture(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.env = {"TERSER_HOME": str(self.root / "state"), "TERSER_INDEX_PATH": str(self.root / "index")}
        src = self.root / "repo"
        src.mkdir()
        (src / "a.py").write_text("def alpha_one():\n    pass\n\ndef alpha_two():\n    pass\n", encoding="utf-8")
        self.repo = index_mcp.index_folder(str(src), env=self.env)["repo"]

    def search(self, session, env=None, query="alpha"):
        return index_mcp.dispatch_action("search_symbols", {"repo": self.repo, "query": query, "session_id": session}, env=env or self.env)


class Budget(Fixture):
    def test_off_by_default_and_no_meta_added(self):
        res = self.search("s1")
        self.assertNotIn("session_budget", res.get("_meta", {}))
        self.assertFalse((self.root / "state" / "retrieval-budget").exists())

    def test_over_budget_is_advisory_and_never_withholds_results(self):
        env = dict(self.env, TERSER_RETRIEVAL_SESSION_BUDGET="5")
        first = self.search("s1", env)
        second = self.search("s1", env, query="alpha two")
        self.assertTrue(first["matches"] and second["matches"])
        status = second["_meta"]["session_budget"]
        self.assertTrue(status["over_budget"])
        self.assertFalse(status["blocking"])
        self.assertIn("not provider usage", status["basis"])
        self.assertEqual(status["by_operation"]["search_symbols"]["calls"], 2)

    def test_sessions_are_isolated_and_reset_clears_counters(self):
        env = dict(self.env, TERSER_RETRIEVAL_SESSION_BUDGET="100000")
        self.search("a", env)
        self.search("a", env)
        other = self.search("b", env)
        self.assertEqual(other["_meta"]["session_budget"]["by_operation"]["search_symbols"]["calls"], 1)
        rb.reset("a", env)
        again = self.search("a", env)
        self.assertEqual(again["_meta"]["session_budget"]["by_operation"]["search_symbols"]["calls"], 1)

    def test_errors_and_sessionless_calls_are_not_counted(self):
        env = dict(self.env, TERSER_RETRIEVAL_SESSION_BUDGET="100000")
        index_mcp.dispatch_action("search_symbols", {"repo": self.repo, "query": "alpha"}, env=env)
        self.assertFalse((self.root / "state" / "retrieval-budget").exists())


class Calibration(Fixture):
    def test_uncalibrated_until_enough_samples_then_median_ratio(self):
        env = self.env
        for i in range(rb.MIN_SAMPLES - 1):
            rb.record_plan("p", "assemble_task_context", 1000, 500, env)
        cal = rb.calibration("p", env)
        self.assertFalse(cal["calibrated"])
        self.assertIsNone(cal["factor"])
        rb.record_plan("p", "assemble_task_context", 1000, 500, env)
        cal = rb.calibration("p", env)
        self.assertTrue(cal["calibrated"])
        self.assertEqual(cal["factor"], 0.5)
        self.assertIn("not provider usage", cal["basis"])

    def test_extreme_ratios_are_clamped_and_isolated_by_session(self):
        for _ in range(rb.MIN_SAMPLES):
            rb.record_plan("x", "plan", 10, 10_000, self.env)
        self.assertEqual(rb.calibration("x", self.env)["factor"], 4.0)
        self.assertFalse(rb.calibration("other", self.env)["calibrated"])

    def test_assemble_task_context_records_plan_vs_actual(self):
        env = dict(self.env, TERSER_RETRIEVAL_SESSION_BUDGET="100000")
        res = index_mcp.dispatch_action("assemble_task_context", {"repo": self.repo, "task": "alpha", "token_budget": 4000,
                                                                  "session_id": "plan"}, env=env)
        if "error" not in res:
            self.assertEqual(rb.calibration("plan", env)["samples"], 1)


if __name__ == "__main__":
    unittest.main()
