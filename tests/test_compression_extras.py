import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from runtime import compression_verifier as cv
from runtime import filter_budget as fb
from runtime import filter_transforms as ft
from runtime import grep_search as gs
from runtime import output_compressor as oc


class LogDedupe(unittest.TestCase):
    def sample(self):
        lines = []
        for i in range(150):
            lines.append(f"2024-12-03 10:00:{i % 60:02d} INFO request {1000 + i} from 10.0.0.{i % 3} id={i:08x}abcd")
            if i % 50 == 25:
                lines.append(f"2024-12-03 10:01:00 ERROR upstream {i} failed")
        lines += [f"2024-12-03 10:02:00 unique event {k} named {'abc'[k % 3]}x" for k in range(60)]
        return "\n".join(lines) + "\n"

    def test_merges_non_adjacent_and_never_errors(self):
        text = self.sample()
        out, st = ft.dedupe_log_lines(text)
        self.assertTrue(st["applied"])
        self.assertLess(len(out), len(text) * 0.7)
        self.assertEqual(out.count("ERROR upstream"), 3)
        self.assertIn("[x", out)
        self.assertIn("last seen line", out)
        self.assertIn("lossy", out)

    def test_size_gate_and_first_occurrence_order(self):
        small = "a 1111\nb\na 2222\n"
        self.assertEqual(ft.dedupe_log_lines(small)[0], small)
        out, _ = ft.dedupe_log_lines("a 11111\nb\n" + "a 22222\n" * 5 + "c\n" * 250, min_lines=5)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("a 11111"))
        self.assertEqual(lines[1], "b")

    def test_off_by_default_in_compress_output(self):
        text = self.sample()
        with tempfile.TemporaryDirectory() as home:
            out, _ = oc.compress_output(text, command="tail app.log", env={"TERSER_HOME": home})
            self.assertNotIn("deduplicated (lossy)", out)


class JsonViews(unittest.TestCase):
    DOC = {"data": [{"id": 1, "name": "a" * 30, "tags": ["x", "y"], "request_id": "r1", "extra": [], "node_id": "n1"}
                    for _ in range(20)],
           "next_cursor": "abc", "total": 400, "_links": {"self": "x"}, "has_more": True}

    def test_structure_view_marks_lossy_and_keeps_keys(self):
        text = json.dumps(self.DOC)
        view = ft.json_structure_view(text, archive_hint="recover: id123")
        self.assertIsNotNone(view)
        self.assertIn("lossy", view)
        self.assertIn("recover: id123", view)
        self.assertIn('"next_cursor"', view)
        self.assertNotIn("a" * 30, view)
        self.assertIsNone(ft.json_structure_view("not json " * 200))
        self.assertIsNone(ft.json_structure_view('{"a":1}'))

    def test_projection_drops_only_bookkeeping_and_protects_pagination(self):
        text = json.dumps(self.DOC)
        got = ft.project_bookkeeping(text)
        self.assertIsNotNone(got)
        out, rep = got
        body = json.loads(out.splitlines()[0])
        self.assertTrue(rep["lossy"])
        self.assertEqual(body["next_cursor"], "abc")
        self.assertEqual(body["total"], 400)
        self.assertTrue(body["has_more"])
        self.assertNotIn("_links", body)
        first = body["data"][0]
        self.assertEqual(first["id"], 1)
        self.assertEqual(first["name"], "a" * 30)
        self.assertNotIn("request_id", first)
        self.assertNotIn("extra", first)
        # round trip: original minus reported keys
        orig = json.loads(text)
        for item in orig["data"]:
            for k in ("request_id", "node_id", "extra"):
                item.pop(k)
        orig.pop("_links")
        self.assertEqual(body, orig)

    def test_protected_empty_collection_kept(self):
        text = json.dumps({"items": [{"parent_id": [], "z": [], "request_id": "q"} for _ in range(30)]})
        out, _ = ft.project_bookkeeping(text)
        self.assertIn("parent_id", out)

    def test_compress_output_json_view_opt_in_archives(self):
        text = json.dumps(self.DOC, indent=1)
        with tempfile.TemporaryDirectory() as home:
            env = {"TERSER_HOME": home, "TERSER_JSON_VIEW": "structure"}
            out, st = oc.compress_output(text, command="curl https://x/api", env=env)
            self.assertIn("structure-only view", out)
            self.assertTrue(st["archive_id"])
            out2, _ = oc.compress_output(text, command="curl https://x/api", env={"TERSER_HOME": home})
            self.assertNotIn("structure-only view", out2)


class TokenVerification(unittest.TestCase):
    RAW = "\n".join(["setup ok"] * 30 + ["ERROR commit=9f2c1ab77e3 failed code=137 after 42 files", "===== 3 failed, 97 passed in 4s ====="])

    def test_dropped_tokens_detected(self):
        bad = "setup ok\n===== some tests failed ====="
        res = cv.verify_critical_tokens(self.RAW, bad)
        self.assertFalse(res["ok"])
        self.assertTrue(any("9f2c1ab77e3" in t or "code=137" in t for t in res["missing"]))

    def test_verbatim_and_archive_pointer_pass(self):
        keep = "ERROR commit=9f2c1ab77e3 failed code=137 after 42 files\n===== 3 failed, 97 passed in 4s ====="
        self.assertEqual(cv.verify_critical_tokens(self.RAW, keep)["via"], "verbatim")
        ptr = "setup ok\n[terser: full output archive abc123]"
        res = cv.verify_critical_tokens(self.RAW, ptr, archive_ref="abc123")
        self.assertTrue(res["ok"])
        self.assertEqual(res["via"], "archive")

    def test_passthrough_rate_measured(self):
        before = cv.token_passthrough_stats()
        cv.verify_critical_tokens(self.RAW, "x")
        after = cv.token_passthrough_stats()
        self.assertEqual(after["fell_back"], before["fell_back"] + 1)
        self.assertIsNotNone(after["passthrough_rate"])

    def test_longer_replacement_does_not_bypass_token_check(self):
        raw = "ERROR code=137 failed"
        result = cv.verify_critical_tokens(raw, "ERROR failed " + "padding " * 20)
        self.assertFalse(result["ok"])
        self.assertIn("code=137", result["missing"])

    def test_compress_output_falls_back_when_numbers_vanish(self):
        raw = self.RAW
        with tempfile.TemporaryDirectory() as home, mock.patch.object(
            oc, "apply_stream_filters", side_effect=lambda t, c: "setup ok\nERROR failed\n"
        ):
            out, st = oc.compress_output(raw, command="make all", env={"TERSER_HOME": home})
        self.assertIn("9f2c1ab77e3", out)
        self.assertEqual(st.get("token_verify"), "fallback")


class InlineBudget(unittest.TestCase):
    def test_fits_unchanged(self):
        self.assertEqual(fb.fit_inline_budget("short", 100)[0], "short")

    def test_over_budget_keeps_errors_status_and_ref(self):
        lines = [f"line {i} " + "é" * 20 for i in range(300)]
        lines[150] = "ERROR: something exploded ünïcode"
        lines.append("exit status 2")
        text = "\n".join(lines)
        out, rep = fb.fit_inline_budget(text, 2000, wrapper_overhead=200, recovery_ref="[recover: abc]")
        self.assertLessEqual(len(out.encode("utf-8")), 1800)
        self.assertTrue(rep["fit"])
        self.assertIn("ERROR: something exploded ünïcode", out)
        self.assertIn("exit status 2", out)
        self.assertTrue(out.endswith("[recover: abc]"))
        self.assertIn("omitted to fit", out)
        out.encode("utf-8")  # valid UTF-8

    def test_boundaries_and_tiny_budget(self):
        text = "é" * 500
        for cap in (99, 100, 101, 400):
            out, rep = fb.fit_inline_budget(text, cap, recovery_ref="[recover]")
            self.assertLessEqual(len(out.encode("utf-8")), cap)
        out, rep = fb.fit_inline_budget("x" * 500, 40, recovery_ref="[r: z]")
        self.assertLessEqual(len(out.encode()), 40)
        self.assertIn("[r: z]", out)

    def test_no_loss_without_complete_recovery_reference(self):
        text = "sensitive output " * 100
        for ref in (None, "reference that cannot fit"):
            out, rep = fb.fit_inline_budget(text, 5, recovery_ref=ref)
            self.assertEqual(out, text)
            self.assertFalse(rep["fit"])
            self.assertEqual(rep["reason"], "recovery_unavailable")

    def test_compress_output_preserves_original_if_archive_fails(self):
        text = "\n".join(f"unique row {i}" for i in range(400))
        with tempfile.TemporaryDirectory() as home, mock.patch.object(oc, "_archive_full_output", return_value=None):
            out, report = oc.compress_output(text, command="tail app.log", env={"TERSER_HOME": home, "TERSER_INLINE_BUDGET_BYTES": "200"}, max_chars=10**6)
        self.assertEqual(out, text)
        self.assertFalse(report["inline_budget"]["fit"])

    def test_signal_lines_alone_exceeding_budget_are_truncated_not_dropped(self):
        text = "\n".join(f"ERROR e{i} " + "z" * 80 for i in range(40)) + "\ndone"
        out, rep = fb.fit_inline_budget(text, 600, recovery_ref="[recover]")
        self.assertLessEqual(len(out.encode()), 600)
        self.assertIn("done", out)
        self.assertIn("ERROR e0", out)

    def test_resolve_off_by_default_and_per_host(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(fb.resolve_inline_budget("claude", {"TERSER_HOME": home}), (None, 0))
            Path(home, "config.json").write_text(json.dumps({"inline_budget_bytes": {"claude": 5000, "default": 9000},
                                                              "inline_budget_overhead_bytes": 300}))
            self.assertEqual(fb.resolve_inline_budget("claude", {"TERSER_HOME": home}), (5000, 300))
            self.assertEqual(fb.resolve_inline_budget("other", {"TERSER_HOME": home}), (9000, 300))
            self.assertEqual(fb.resolve_inline_budget("claude", {"TERSER_HOME": home, "TERSER_INLINE_BUDGET_BYTES": "1234"})[0], 1234)

    def test_compress_output_applies_budget_only_when_configured(self):
        text = "\n".join(f"unique row {i} payload {i * 7919}" for i in range(400)) + "\n"
        with tempfile.TemporaryDirectory() as home:
            env = {"TERSER_HOME": home, "TERSER_INLINE_BUDGET_BYTES": "3000"}
            out, st = oc.compress_output(text, command="tail x.log", env=env, max_chars=10 ** 6)
            self.assertLessEqual(len(out.encode()), 3000)
            self.assertIn("inline_budget", st)
            plain, st2 = oc.compress_output(text, command="tail x.log", env={"TERSER_HOME": home}, max_chars=10 ** 6)
            self.assertNotIn("inline_budget", st2)


class Throttle(unittest.TestCase):
    def test_policy(self):
        self.assertEqual(fb.throttle_policy(0, base_limit=40)["limit"], 40)
        self.assertEqual(fb.throttle_policy(1, base_limit=40)["limit"], 40)
        p = fb.throttle_policy(3, base_limit=40)
        self.assertEqual(p["limit"], 10)
        self.assertIn("code_search_batch", p["hint"])
        self.assertEqual(fb.throttle_policy(9, base_limit=40, bypass=True)["limit"], 40)
        self.assertEqual(fb.throttle_policy(9, base_limit=40)["limit"], 5)

    def test_tracker_isolation_and_changed_results_reset(self):
        t = fb.ThrottleTracker()
        self.assertEqual(t.observe("s1", "q", "f1"), 0)
        self.assertEqual(t.observe("s1", "q", "f1"), 1)
        self.assertEqual(t.observe("s1", "q", "f1"), 2)
        self.assertEqual(t.observe("s2", "q", "f1"), 0)      # other session unaffected
        self.assertEqual(t.observe("s1", "q", "f2"), 0)      # new output is never withheld
        self.assertEqual(t.observe("s1", "q", "f2", now=time.time() + 10 ** 6), 0)  # ttl expiry


class LitmOrdering(unittest.TestCase):
    SECS = [{"id": "a", "priority": 1, "independent": True}, {"id": "b", "priority": 5, "independent": True},
            {"id": "c", "priority": 3, "independent": False}, {"id": "d", "priority": 4, "independent": True},
            {"id": "e", "priority": 2, "independent": True}]

    def test_default_off_is_identity(self):
        out, meta = fb.reorder_litm(self.SECS)
        self.assertEqual([s["id"] for s in out], list("abcde"))
        self.assertNotIn("label", out[0])
        self.assertEqual(meta["arm"], "control")

    def test_enabled_moves_only_independent_and_labels(self):
        out, meta = fb.reorder_litm(self.SECS, enabled=True)
        ids = [s["id"] for s in out]
        self.assertEqual(ids[2], "c")                       # dependent section keeps its slot
        self.assertEqual(ids[0], "b")                       # top priority first
        self.assertEqual(ids[-1], "d")                      # second priority last
        self.assertEqual(sorted(ids), list("abcde"))
        self.assertIn("was:", out[0]["label"])
        self.assertEqual(meta["arm"], "litm")
        self.assertIn(fb.assign_arm("session-1"), ("litm", "control"))
        self.assertEqual(fb.assign_arm("x"), fb.assign_arm("x"))


class GrepGlobRecovery(unittest.TestCase):
    def test_correct_glob(self):
        self.assertEqual(gs.correct_glob("*.py|*.js"), "{*.py,*.js}")
        self.assertEqual(gs.correct_glob("py"), "*.py")
        self.assertEqual(gs.correct_glob("auth"), "*auth*")
        self.assertEqual(gs.correct_glob("src\\*.py"), "src/*.py")
        self.assertEqual(gs.correct_glob("src\\app\\*.ts"), "src/app/*.ts")
        for valid in ("*.py", "**/*.ts", "src/**", "{a,b}", "!*.min.js", "*.{py,js}"):
            self.assertIsNone(gs.correct_glob(valid), valid)

    def _fake(self, calls):
        def once(root, repo, query, scope, args, limit, env):
            calls.append(args.get("glob"))
            if args.get("glob") == "{*.py,*.js}":
                return {"repo": repo, "matches": [{"file": "a.py", "line": 1, "text": "x"}], "truncated": False}
            return {"repo": repo, "matches": [], "truncated": False}
        return once

    def test_retries_once_and_flags(self):
        calls = []
        with mock.patch.object(gs, "_search_once", self._fake(calls)):
            res = gs.search(Path("."), "r", "x", "", {"glob": "*.py|*.js"}, 10, {})
        self.assertEqual(calls, ["*.py|*.js", "{*.py,*.js}"])
        self.assertEqual(res["glob_corrected"]["to"], "{*.py,*.js}")
        self.assertIn("glob_recovery=false", res["glob_corrected"]["note"])

    def test_opt_out_valid_glob_and_failed_retry(self):
        calls = []
        with mock.patch.object(gs, "_search_once", self._fake(calls)):
            gs.search(Path("."), "r", "x", "", {"glob": "*.py|*.js", "glob_recovery": False}, 10, {})
            self.assertEqual(len(calls), 1)
            calls.clear()
            gs.search(Path("."), "r", "x", "", {"glob": "*.rs"}, 10, {})
            self.assertEqual(calls, ["*.rs"])
            calls.clear()
            res = gs.search(Path("."), "r", "x", "", {"glob": "zzz|qqq"}, 10, {})
            self.assertEqual(len(calls), 2)
            self.assertNotIn("glob_corrected", res)
            self.assertEqual(res["glob_retry"]["matches"], 0)
            calls.clear()
            with mock.patch.dict("os.environ", {"TERSER_GLOB_RECOVERY": "0"}):
                gs.search(Path("."), "r", "x", "", {"glob": "*.py|*.js"}, 10, None)
            self.assertEqual(len(calls), 1)

    def test_throttle_side_session_scoped_and_bypass(self):
        gs._TRACKER = None
        matches = [{"file": f"f{i}.py", "line": i, "text": "t"} for i in range(40)]

        def once(*a, **k):
            return {"repo": "r", "matches": list(matches), "truncated": False}

        args = {"session_id": "s1", "throttle": True}
        with mock.patch.object(gs, "_search_once", once):
            sizes = [len(gs.search(Path("."), "r", "q", "", dict(args), 40, {})["matches"]) for _ in range(5)]
            self.assertEqual(sizes[:2], [40, 40])
            self.assertLess(sizes[-1], 40)
            full = gs.search(Path("."), "r", "q", "", dict(args, full_output=True), 40, {})
            self.assertEqual(len(full["matches"]), 40)
            other = gs.search(Path("."), "r", "q", "", {"session_id": "s2", "throttle": True}, 40, {})
            self.assertEqual(len(other["matches"]), 40)
            nosession = gs.search(Path("."), "r", "q", "", {"throttle": True}, 40, {})
            self.assertNotIn("throttled", nosession)
            off = gs.search(Path("."), "r", "q", "", {"session_id": "s1"}, 40, {})
            self.assertNotIn("throttled", off)


if __name__ == "__main__":
    unittest.main()
