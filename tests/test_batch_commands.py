"""Tests for the batch command workflow (P1 C2): object entries with
per-command argv/intent/timeout/label, string and list entries, failure
isolation, and archive provenance for large filtered output."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import context_sandbox, index_mcp  # noqa: E402


class BatchCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = {"TERSER_HOME": str(self.home)}

    def tearDown(self):
        self.tmp.cleanup()

    def test_object_entries_with_per_command_options(self):
        res = index_mcp.dispatch_action("execute_batch", {"commands": [
            {"argv": [sys.executable, "-c", "print('alpha')"], "label": "first"},
            {"command": "echo beta", "intent": "beta"} if os.name != "nt"
            else {"argv": [sys.executable, "-c", "print('beta')"], "intent": "beta"},
            [sys.executable, "-c", "print('gamma')"],
        ], "cwd": str(self.home)}, env=self.env)
        batch = res["batch"]
        self.assertIn("first", batch)
        self.assertIn("alpha", batch)
        self.assertIn("beta", batch)
        self.assertIn("gamma", batch)
        self.assertEqual(res["failed_commands"], 0)

    def test_per_command_timeout_and_failure_isolation(self):
        res = index_mcp.dispatch_action("execute_batch", {"commands": [
            {"argv": [sys.executable, "-c", "import time; time.sleep(5)"], "timeout": 1, "label": "slow"},
            {"argv": [sys.executable, "-c", "print('ok')"], "label": "fast"},
        ]}, env=self.env)
        batch = res["batch"]
        self.assertIn("timed out after 1s", batch)
        self.assertIn("ok", batch)
        self.assertEqual(res["failed_commands"], 1)

    def test_invalid_entry_reports_error_and_keeps_others(self):
        res = index_mcp.dispatch_action("execute_batch", {"commands": [
            {"label": "bad"},
            {"argv": [sys.executable, "-c", "print('still here')"]},
            42,
        ]}, env=self.env)
        batch = res["batch"]
        self.assertIn("needs argv or command", batch)
        self.assertIn("strings, argv lists, or objects", batch)
        self.assertIn("still here", batch)
        self.assertEqual(res["failed_commands"], 2)

    def test_large_output_filtered_with_archive_provenance(self):
        big = " ".join("line of searchable invoice content padding" for _ in range(400))
        res = index_mcp.dispatch_action("execute_batch", {"commands": [
            {"argv": [sys.executable, "-c", f"print({big!r})"], "intent": "invoice", "label": "big"},
        ]}, env=self.env)
        batch = res["batch"]
        self.assertIn("archive", batch)
        self.assertIn("filtered", batch)
        # The archive is retrievable later (selective result retrieval).
        found = re.findall(r"archive ([a-f0-9]+)", batch) if (re := __import__("re")) else []
        if found:
            aid = found[0]
            hits = context_sandbox.query_output(aid, "invoice", limit=5, env=self.env)
            self.assertTrue(hits)


if __name__ == "__main__":
    unittest.main()
