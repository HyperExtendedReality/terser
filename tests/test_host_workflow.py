from __future__ import annotations

import json
import io
from contextlib import redirect_stdout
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
    def test_latency_distribution_uses_observed_nearest_rank_and_rejects_invalid_values(self):
        self.assertIsNone(benchmark_workflow.latency_distribution(None))
        result = benchmark_workflow.latency_distribution([4, 1, 2, 3])
        self.assertEqual((result['count'], result['median'], result['p95'], result['mean']), (4, 2, 4, 2.5))
        for invalid in ([-1], [float('nan')], [float('inf')]):
            with self.assertRaises(ValueError):
                benchmark_workflow.latency_distribution(invalid)

    def test_latency_cli_requires_both_arms_and_definition(self):
        common = ['--before', 'unused', '--after', 'unused', '--before-result', 'pass', '--after-result', 'pass']
        with redirect_stdout(io.StringIO()), patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaises(SystemExit):
                benchmark_workflow.main(common + ['--before-latency-seconds', '1'])

    def test_partial_usage_is_not_reported_as_total(self):
        rows = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Try it"},
                {"type": "PLANNER_RESPONSE", "model": "sample", "input_tokens": 12},
                {"type": "PLANNER_RESPONSE", "model": "sample"}]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "run.jsonl"
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            _, _, result = benchmark_workflow.summarize(path, True)
        self.assertIsNone(result["input_tokens"])
        self.assertEqual(result["token_partial_totals"]["input_tokens"], 12)
        self.assertEqual(result["token_reporting_turns"]["input_tokens"], 1)

    def test_normalization_does_not_invent_missing_usage(self):
        rows = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Try it"},
                {"type": "PLANNER_RESPONSE", "model": "sample", "tool_calls": [{"name": "read"}]}]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "run.jsonl"
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                result = benchmark_workflow.main(["--before", str(path), "--after", str(path),
                    "--before-result", "pass", "--after-result", "pass", "--logical-tasks", "2"])
            self.assertEqual(result, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["normalization"]["per_logical_task"]["before"]["tool_calls"], 0.5)
            self.assertNotIn("input_tokens", report["normalization"]["per_logical_task"]["before"])
            self.assertIn("Observational", report["limitations"][0])

    def test_latency_samples_are_reported_separately_from_transcript_elapsed_time(self):
        rows = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Try it"},
                {"type": "PLANNER_RESPONSE", "model": "sample"}]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "run.jsonl"
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                status = benchmark_workflow.main(["--before", str(path), "--after", str(path),
                    "--before-result", "pass", "--after-result", "fail", "--batching", "two reads per task",
                    "--latency-definition", "end to end", "--before-latency-seconds", "1",
                    "--before-latency-seconds", "3", "--after-latency-seconds", "2"])
            report = json.loads(out.getvalue())
            self.assertEqual(status, 0)
            self.assertEqual(report['latency_samples']['before']['count'], 2)
            self.assertEqual(report['latency_samples']['after']['p95'], 2)
            self.assertEqual(report['normalization']['batching_definition'], 'two reads per task')
            self.assertIsNone(report['before']['elapsed_seconds'])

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
