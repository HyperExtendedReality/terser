"""Integration coverage for Code Mode repository workflows."""
from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runtime import index_mcp


class CodeWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.ws = root / "repo"
        (self.ws / "src").mkdir(parents=True)
        (self.ws / "src" / "core.py").write_text("def thing():\n    return 1\n", encoding="utf-8")
        home = root / "state"
        self.env = {**os.environ, "TERSER_HOME": str(home), "TERSER_CODE_MODE": "1"}
        # In-process edit helpers read the process environment, not the explicit
        # dispatch environment. Keep their durable journal inside this test's state.
        journal = mock.patch("runtime.code_mode_helpers._journal_dir", return_value=home / "edit-journal")
        journal.start()
        self.addCleanup(journal.stop)
        self.slug = index_mcp.index_folder(str(self.ws), env=self.env)["repo"]

    def act(self, action: str, **args) -> dict:
        return index_mcp.dispatch_action(action, {"repo": self.slug, **args}, env=self.env)

    def test_workflows_batch_search_and_exact_slices(self) -> None:
        batch = self.act("code_search_batch", queries=[
            {"action": "search_symbols", "args": {"query": "thing"}},
            {"action": "run_checks", "args": {}},
            {"action": "search_text", "args": {"query": "return 1"}},
            {"action": "code_search", "args": {"all": ["def "], "glob": "core.py"}},
        ])
        self.assertEqual(len(batch["results"]), 4)
        self.assertIn("thing", batch["code_search_batch"])
        self.assertIn("error", batch["results"][1]["result"])
        self.assertIn("return 1", batch["code_search_batch"])
        self.assertIn("src/core.py", batch["results"][3]["result"]["code_search"])
        path = self.ws / "src" / "exact.py"
        path.write_bytes(b"def exact():\r\n    return 1\r\n# final")
        result = self.act("code_outline", paths=["src/exact.py"], slices=[
            {"path": "src/exact.py", "start_line": 2, "end_line": 3},
            {"path": "../outside.py", "start_line": 1, "end_line": 1},
            {"path": "src/exact.py", "start_line": 1, "end_line": 4},
        ])
        self.assertIn("def exact", result["outlines"][0]["outline"])
        self.assertEqual(result["slices"][0]["source"], "    return 1\r\n# final")
        self.assertIn("outside", result["slices"][1]["error"])
        self.assertIn("3 lines", result["slices"][2]["error"])

    def test_workflows_concurrent_checks_and_edit_verification(self) -> None:
        from threading import Barrier

        barrier = Barrier(2)
        profiles = [
            {"name": "clean", "argv": ["check-clean"]},
            {"name": "broken", "argv": ["check-broken"]},
        ]

        def execute(args, *, env=None):
            barrier.wait(timeout=10)
            self.assertEqual(Path(args["cwd"]).resolve(), self.ws.resolve())
            if args["name"] == "clean":
                return {"returncode": 0, "output": "passed"}
            return {"returncode": 2, "stderr": "diagnostic"}

        with mock.patch.object(index_mcp, "_exec_filtered", side_effect=execute):
            checks = self.act("run_checks", profiles=profiles)
        self.assertEqual([c["name"] for c in checks["checks"]], ["clean", "broken"])
        self.assertEqual(checks["failed_checks"], 1)
        self.assertIn("diagnostic", checks["run_checks"])

        edits = [{"path": "src/core.py", "old": "return 1", "new": "return 7"}]
        invalid = self.act("code_edit", edits=edits, apply=True, verify=[{"name": "bad"}])
        self.assertIn("Nothing was written", invalid["error"])
        with mock.patch.object(index_mcp, "_exec_filtered") as execute_check:
            dry = self.act("code_edit", edits=edits, verify=profiles)
        self.assertIn("Verification runs with apply=true.", dry["code_edit"])
        execute_check.assert_not_called()

        def verify(args, *, env=None):
            self.assertIn("return 7", (self.ws / "src" / "core.py").read_text(encoding="utf-8"))
            return {"returncode": 3, "stderr": "verification failed"}

        with mock.patch.object(index_mcp, "_exec_filtered", side_effect=verify):
            result = self.act("code_edit", edits=edits, apply=True, verify=profiles[:1])
        self.assertTrue(result["edited"])
        self.assertEqual(result["verification"]["failed_checks"], 1)
        self.assertIn("verification failed", result["code_edit"])

    def test_stale_edit_revision_leaves_all_files_intact(self) -> None:
        target = self.ws / "src" / "core.py"
        original = target.read_bytes()
        revision = hashlib.sha256(original).hexdigest()
        edits = [
            {"path": "src/new.py", "content": "x = 1\n"},
            {"path": "src/core.py", "old": "return 1", "new": "return 9",
             "expected_revision": revision},
        ]
        target.write_bytes(original + b"# changed elsewhere\n")
        stale = self.act("code_edit", edits=edits, apply=True)
        self.assertIn("changed since", stale["error"])
        self.assertFalse((self.ws / "src" / "new.py").exists())
        self.assertEqual(target.read_bytes(), original + b"# changed elsewhere\n")

    def test_batch_write_failure_rolls_back_prior_files(self) -> None:
        from runtime import code_mode_helpers

        first = self.ws / "src" / "core.py"
        second = self.ws / "src" / "other.py"
        second.write_text("old\n", encoding="utf-8")
        original = first.read_bytes()
        write = code_mode_helpers._write_atomic

        def fail_second(path, text):
            if path == second:
                raise OSError("simulated write failure")
            return write(path, text)

        with mock.patch.object(code_mode_helpers, "_write_atomic", side_effect=fail_second):
            result = self.act("code_edit", apply=True, edits=[
                {"path": "src/core.py", "old": "return 1", "new": "return 2"},
                {"path": "src/other.py", "old": "old", "new": "new"},
            ])
        self.assertIn("rolled back", result["error"])
        self.assertEqual(first.read_bytes(), original)
        self.assertEqual(second.read_text(encoding="utf-8"), "old\n")

    def test_batch_rollback_reports_external_changes(self) -> None:
        from runtime import code_mode_helpers

        first = self.ws / "src" / "core.py"
        second = self.ws / "src" / "other.py"
        second.write_text("old\n", encoding="utf-8")
        write = code_mode_helpers._write_atomic

        def fail_second(path, text):
            if path == second:
                first.write_text("external change\n", encoding="utf-8")
                raise OSError("simulated write failure")
            return write(path, text)

        with mock.patch.object(code_mode_helpers, "_write_atomic", side_effect=fail_second):
            result = self.act("code_edit", apply=True, edits=[
                {"path": "src/core.py", "old": "return 1", "new": "return 2"},
                {"path": "src/other.py", "old": "old", "new": "new"},
            ])
        self.assertIn("Rollback incomplete", result["error"])
        self.assertIn("src/core.py", result["error"])
        self.assertEqual(first.read_text(encoding="utf-8"), "external change\n")
