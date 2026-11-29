from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import benchmark_workflow, install


class StagedInstallerTests(unittest.TestCase):
    def test_failed_antigravity_smoke_test_leaves_live_install_in_place(self):
        with tempfile.TemporaryDirectory() as state:
            home = Path(state)
            live = home / "config" / "plugins" / "terser"
            live.mkdir(parents=True)
            installed = live / "hooks.json"
            installed.write_text("previous version", encoding="utf-8")

            def fail_staged_candidate(candidate: Path):
                self.assertNotEqual(candidate, live)
                self.assertIn(str(candidate), json.loads((candidate / "mcp_config.json").read_text())[
                    "mcpServers"]["terser-index"]["args"][-1])
                raise ValueError("invalid staged runtime")

            with (patch.dict(os.environ, {"TOKEN_OPTIMIZER_ANTIGRAVITY_HOME": state}),
                  patch.object(install, "_check_antigravity", side_effect=fail_staged_candidate),
                  self.assertRaisesRegex(ValueError, "invalid staged runtime")):
                install.install_antigravity(use_native=False)
            self.assertEqual(installed.read_text(), "previous version")


class WorkflowBenchmarkTests(unittest.TestCase):
    def test_reports_actual_tool_calls_and_leaves_unreported_tokens_unknown(self):
        rows = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Try it",
             "created_at": "2026-10-02T10:00:00Z"},
            {"type": "PLANNER_RESPONSE", "model": "sample", "cache_read_tokens": 0,
             "created_at": "2026-10-02T10:00:03Z", "tool_calls": [{"name": "run_command"}, {"name": "finish"}]},
            {"type": "FINISH", "source": "MODEL", "created_at": "2026-10-02T10:00:04Z"},
        ]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "transcript.jsonl"
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            prompts, models, result = benchmark_workflow.summarize(path, True)
        self.assertEqual(prompts, ["Try it"])
        self.assertEqual(models, ("sample",))
        self.assertEqual(result["tool_calls"], 1)
        self.assertEqual(result["elapsed_seconds"], 4)
        self.assertEqual(result["cache_read_tokens"], 0)
        self.assertIsNone(result["input_tokens"])
        self.assertTrue(result["success"])
