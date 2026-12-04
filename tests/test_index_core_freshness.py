import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from runtime import index_core_freshness as fresh
from runtime import index_core_graphcache as gc
from runtime import index_mcp, wire_format

HAS_GIT = subprocess.run(["git", "--version"], capture_output=True).returncode == 0


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.env = {"TERSER_HOME": str(self.root / "state"), "TERSER_INDEX_PATH": str(self.root / "index")}
        fresh.LEDGER.reset()

    def index(self, folder, files):
        root = self.root / folder
        for rel, text in files.items():
            tgt = root / rel
            tgt.parent.mkdir(parents=True, exist_ok=True)
            tgt.write_text(text, encoding="utf-8")
        return index_mcp.index_folder(str(root), env=self.env)["repo"]

    def act(self, action, **args):
        return index_mcp.dispatch_action(action, args, env=self.env)


class CoverageTests(Base):
    def test_parser_generation_change_marks_coverage_stale(self):
        from unittest import mock
        repo = self.index("parser", {"a.py": "def alpha(): pass\n"})
        before = fresh.coverage_contract(repo, self.env)
        self.assertEqual(before["indexed_extractor"], before["live_extractor"])
        with mock.patch.object(index_mcp, "_extractor_tag", return_value="new-grammar"):
            changed = fresh.coverage_contract(repo, self.env)
            self.assertEqual(changed["state"], "stale")
            self.assertFalse(changed["absence_assertable"])
            self.assertIn("extractor_changed_since_index", changed["reasons"])
            payload = {}
            fresh.annotate(payload, changed, empty=True)
            self.assertEqual(payload["_meta"]["coverage"]["live_extractor"], "new-grammar")
            self.assertEqual(payload["no_match_meaning"], "unknown_coverage_do_not_infer_absence")

    @unittest.skipUnless(HAS_GIT, "git required")
    def test_unchanged_git_head_does_not_hide_worktree_or_new_files(self):
        root = self.root / "dirty"
        root.mkdir()
        source = root / "a.py"
        source.write_text("def alpha():\n    pass\n", encoding="utf-8")
        (root / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
        git = lambda *a: subprocess.run(["git", "-C", str(root), *a], capture_output=True, check=True)
        git("init", "-q")
        git("-c", "user.email=a@b", "-c", "user.name=n", "add", ".")
        git("-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", "x")
        repo = index_mcp.index_folder(str(root), env=self.env)["repo"]
        self.assertTrue(self.act("get_index_coverage", repo=repo)["absence_assertable"])
        old = source.stat()
        source.write_text("def gamma():\n    pass\n", encoding="utf-8")
        os.utime(source, ns=(old.st_atime_ns, old.st_mtime_ns))
        cov = self.act("get_index_coverage", repo=repo)
        self.assertFalse(cov["absence_assertable"])
        self.assertIn("source_content_changed_or_unverifiable", cov["reasons"])
        source.write_text("def alpha():\n    pass\n", encoding="utf-8")
        (root / "added.py").write_text("def added(): pass\n", encoding="utf-8")
        cov = self.act("get_index_coverage", repo=repo)
        self.assertFalse(cov["absence_assertable"])
        self.assertIn("source_files_added", cov["reasons"])

    def test_capped_verification_never_asserts_absence(self):
        from unittest import mock
        repo = self.index("cap", {"a.py": "a = 1\n", "b.py": "b = 2\n"})
        with mock.patch.object(fresh, "MISSING_SAMPLE", 1):
            result = self.act("get_index_coverage", repo=repo)
        self.assertFalse(result["absence_assertable"])
        self.assertIn("source_verification_incomplete", result["reasons"])

    def test_complete_then_stale_on_pending_missing_and_unknown_on_no_index(self):
        repo = self.index("r", {"a.py": "def alpha():\n    pass\n", "b.py": "def beta():\n    pass\n"})
        res = self.act("search_symbols", repo=repo, query="alpha")
        self.assertIn(res["coverage_state"], ("unverified", "complete"))  # no git -> live revision unknown
        self.assertFalse(res["absence_assertable"])
        none = self.act("search_symbols", repo=repo, query="zzzqqq")
        self.assertEqual(none["no_match_meaning"], "unknown_coverage_do_not_infer_absence")
        (self.root / "r" / "b.py").unlink()
        cov = self.act("get_index_coverage", repo=repo)
        self.assertEqual(cov["state"], "stale")
        self.assertIn("source_files_missing", cov["reasons"])
        self.assertIsNone(self.act("get_index_coverage", repo=repo).get("indexed_revision"))

    @unittest.skipUnless(HAS_GIT, "git required")
    def test_complete_requires_matching_revision_and_survives_wire_formats(self):
        root = self.root / "g"
        root.mkdir()
        (root / "a.py").write_text("def alpha():\n    pass\n\ndef alphabet():\n    pass\n", encoding="utf-8")
        git = lambda *a: subprocess.run(["git", "-C", str(root), *a], capture_output=True, check=True)
        git("init", "-q")
        git("-c", "user.email=a@b", "-c", "user.name=n", "add", ".")
        git("-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", "x")
        repo = index_mcp.index_folder(str(root), env=self.env)["repo"]
        cov = self.act("get_index_coverage", repo=repo)
        self.assertEqual(cov["state"], "complete")
        self.assertTrue(cov["absence_assertable"])
        res = self.act("search_symbols", repo=repo, query="alpha")
        self.assertEqual(res["no_match_meaning"] if not res["matches"] else "x", "x")
        for fmt in ("gcx1", "munch", "json"):
            text = index_mcp.format_mcp_response("search_symbols", res, fmt=fmt)
            self.assertIn("complete", text, fmt)
            self.assertIn("coverage_state", text, fmt)
        (root / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
        git("-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qam", "y")
        self.assertEqual(self.act("get_index_coverage", repo=repo)["state"], "stale")
        empty = self.act("search_symbols", repo=repo, query="zzzqqq")
        self.assertFalse(empty["absence_assertable"])

    def test_unknown_for_missing_repo(self):
        self.assertFalse(fresh.coverage_contract("nope", self.env)["absence_assertable"])

    def test_rebuild_in_progress_blocks_absence(self):
        repo = self.index("r2", {"a.py": "def alpha():\n    pass\n"})
        from runtime import index_queue
        orig = index_queue.status
        index_queue.status = lambda d, r: {"pending": 2, "worker_running": True}
        try:
            cov = fresh.coverage_contract(repo, self.env)
        finally:
            index_queue.status = orig
        self.assertEqual(cov["state"], "rebuilding")
        self.assertFalse(cov["absence_assertable"])


class WarmIndexTests(Base):
    def test_same_size_rewrite_with_restored_mtime_matches_direct_scan(self):
        repo = self.index("w", {"a.py": "def keep_one():\n    return 'AAAA'\n", "b.py": "x = 1\n"})
        target = self.root / "w" / "a.py"
        st = target.stat()
        target.write_text("def keep_one():\n    return 'BBBB'\n", encoding="utf-8")
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
        warm = self.act("search_text", repo=repo, query="BBBB")
        direct = "BBBB" in target.read_text(encoding="utf-8")
        self.assertTrue(direct)
        self.assertIn("a.py", json.dumps(warm))

    def test_worktree_switch_added_and_removed_files_reindex(self):
        repo = self.index("s", {"a.py": "def one():\n    pass\n"})
        (self.root / "s" / "a.py").rename(self.root / "s" / "c.py")
        res = index_mcp.index_folder(str(self.root / "s"), env=self.env)
        self.assertEqual(res["repo"], repo)
        files = index_mcp._db_query_files(repo, env=self.env)
        self.assertEqual(files, ["c.py"])

    def test_extractor_tag_changes_with_parser_config(self):
        repo = self.index("t", {"a.py": "def one():\n    pass\n"})
        from unittest import mock
        with mock.patch.object(index_mcp, "_extractor_tag", return_value="grammar-v2"):
            res = index_mcp.index_folder(str(self.root / "t"), env=self.env)
        self.assertEqual(res["reused"], 0)
        self.assertEqual(res["reparsed"], 1)
        with mock.patch.object(index_mcp, "_extractor_tag", return_value="grammar-v1-rollback"):
            self.assertEqual(index_mcp.index_folder(str(self.root / "t"), env=self.env)["reparsed"], 1)


class TelemetryTests(Base):
    def test_served_fetched_redelivered_edited(self):
        repo = self.index("m", {"a.py": "def alpha_one():\n    pass\n\ndef alpha_two():\n    pass\n"})
        r1 = self.act("search_symbols", repo=repo, query="alpha one", session_id="S")
        self.act("search_symbols", repo=repo, query="alpha", session_id="S")
        self.act("get_symbol_source", repo=repo, symbol_id=r1["matches"][0]["id"], session_id="S")
        rep = self.act("get_retrieval_telemetry", repo=repo, session_id="S")
        self.assertEqual(rep["queries"], 2)
        self.assertGreaterEqual(rep["redelivered_same_revision"], 1)
        self.assertEqual(rep["served_then_fetched"], 1)
        self.assertIn("denominators", rep)
        self.assertIn("non-causal", rep["note"].lower())
        unknown = self.act("get_retrieval_telemetry", repo=repo, session_id="other")
        self.assertFalse(unknown["session_known"])
        fresh.LEDGER.edited(["a.py"])
        self.assertEqual(self.act("get_retrieval_telemetry", repo=repo, session_id="S")["unique_symbols_served"], 0)


class ReceiptTests(Base):
    def setUp(self):
        super().setUp()
        self.repo = self.index("q", {"a.py": "line1\nline2\nline3\n"})
        self.q = self.root / "q"

    def issue(self, **kw):
        return self.act("issue_evidence_receipt", repo=self.repo, path="a.py", start_line=1, end_line=2, **kw)

    def test_valid_changed_partial_and_unavailable(self):
        rec = self.issue(session_id="s1")
        self.assertEqual(self.act("verify_evidence_receipt", repo=self.repo, receipt=rec, session_id="s1")["status"], "valid")
        (self.q / "a.py").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
        self.assertEqual(self.act("verify_evidence_receipt", repo=self.repo, receipt=rec, session_id="s1")["status"], "valid_range_file_changed")
        (self.q / "a.py").write_text("lineX\nline2\n", encoding="utf-8")
        self.assertEqual(self.act("verify_evidence_receipt", repo=self.repo, receipt=rec, session_id="s1")["status"], "source_changed")
        (self.q / "a.py").unlink()
        self.assertEqual(self.act("verify_evidence_receipt", repo=self.repo, receipt=rec, session_id="s1")["status"], "unavailable")

    def test_cross_session_expiry_tamper_and_scope(self):
        rec = self.issue(session_id="s1", ttl=60)
        self.assertEqual(self.act("verify_evidence_receipt", repo=self.repo, receipt=rec, session_id="s2")["status"], "session_mismatch")
        self.assertEqual(fresh.verify_receipt(rec, self.q, session="s1", now=int(time.time()) + 120)["status"], "expired")
        bad = dict(rec, end_line=3)
        self.assertEqual(self.act("verify_evidence_receipt", repo=self.repo, receipt=bad, session_id="s1")["status"], "tampered_or_corrupt")
        self.assertIn("does not verify any conclusion", rec["limitations"])
        self.assertIn("error", self.act("issue_evidence_receipt", repo=self.repo, path="../x", start_line=1, end_line=1))
        self.assertIn("error", self.act("issue_evidence_receipt", repo=self.repo, path="a.py", start_line=50, end_line=60))

    def test_receipt_survives_compact_formats(self):
        rec = self.issue()
        self.assertEqual(wire_format.decode_munch(wire_format.encode_munch(rec, force=True)), rec)
        self.assertEqual(json.loads(index_mcp.format_mcp_response("issue_evidence_receipt", rec, fmt="gcx1")), rec)


class ReachCacheTests(Base):
    def setUp(self):
        super().setUp()
        files = {"core.py": "def core():\n    pass\n"}
        files["m1.py"] = "import core\ndef m1():\n    core.core()\n"
        files["m2.py"] = "import m1\ndef m2():\n    pass\n"
        files["m3.py"] = "import m2\nimport missing_pkg\n"
        files["m4.py"] = "import m3\n"
        files["cyc_a.py"] = "import cyc_b\nimport core\n"
        files["cyc_b.py"] = "import cyc_a\n"
        self.repo = self.index("c", files)

    def test_depth_limit_cycles_and_incomplete_flag(self):
        r = self.act("get_file_reach", repo=self.repo, file="core.py", depth=3)
        self.assertEqual(r["dependents"]["1"], ["cyc_a.py", "m1.py"])
        self.assertIn("m2.py", r["dependents"]["2"])
        self.assertNotIn("m4.py", json.dumps(r["dependents"]))  # depth 4
        self.assertTrue(r["incomplete"])
        self.assertIn("cyc_b.py", r["dependents"]["2"])

    def test_cache_hits_match_uncached_and_invalidate_on_edit(self):
        os.environ["TERSER_REACH_CACHE"] = "on"
        self.addCleanup(os.environ.pop, "TERSER_REACH_CACHE", None)
        first = self.act("get_file_reach", repo=self.repo, file="core.py")
        second = self.act("get_file_reach", repo=self.repo, file="core.py")
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(first["dependents"], second["dependents"])
        (self.root / "c" / "newmod.py").write_text("import core\n", encoding="utf-8")
        index_mcp.index_folder(str(self.root / "c"), env=self.env)
        third = self.act("get_file_reach", repo=self.repo, file="core.py")
        self.assertFalse(third["cached"])
        self.assertIn("newmod.py", third["dependents"]["1"])
        self.assertNotEqual(first["graph_generation"], third["graph_generation"])
        self.assertIn("error", self.act("get_file_reach", repo=self.repo, file="nope.py"))

    def test_benchmark_reports_timings_and_auto_mode_off_for_small_graphs(self):
        b = self.act("get_file_reach", repo=self.repo, benchmark=True, samples=5)
        self.assertIn("uncached_median_ms", b)
        self.assertFalse(gc.cache_enabled(10, {}))
        self.assertTrue(gc.cache_enabled(5000, {}))
        self.assertFalse(gc.cache_enabled(5000, {"TERSER_REACH_CACHE": "off"}))


class RuntimeIdentityProcessTests(unittest.TestCase):
    def test_two_server_processes_have_distinct_private_identities(self):
        code = ("import json,sys;from runtime import index_mcp;"
                "print(json.dumps(index_mcp._runtime_identity()))")
        env = dict(os.environ, TERSER_SECRET_CANARY="s3cr3t-value")
        outs = [json.loads(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                                          cwd=str(Path(__file__).resolve().parents[1])).stdout) for _ in range(2)]
        self.assertNotEqual(outs[0]["instance_id"], outs[1]["instance_id"])
        blob = json.dumps(outs)
        self.assertNotIn("s3cr3t-value", blob)
        self.assertNotIn(str(Path(__file__).resolve().parents[1]), blob)
        self.assertIsNone(outs[0]["started_at"])


if __name__ == "__main__":
    unittest.main()
