"""Workspace memory lifecycle and detached episode integration."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime import context_sandbox, session_brief, unified_hook
from runtime.memory import MemoryStore, SQLiteMemoryBackend


class WorkspaceMemoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.workspace = self.base / "one"
        self.workspace.mkdir()
        self.other = self.base / "two"
        self.other.mkdir()
        self.env = {"TERSER_HOME": str(self.base / "state")}
        self.memory = MemoryStore(str(self.workspace), self.env)

    def test_workspace_lifecycle_and_evidence_ranking(self):
        self.assertEqual(self.memory.recall(), [])
        self.assertFalse((Path(self.env["TERSER_HOME"]) / "memory").exists())
        record = self.memory.capture("Use the renderer fixture.", kind="decision", evidence="renderer tests")
        self.assertEqual(
            self.memory.capture("Use the renderer fixture.", kind="decision", evidence="renderer tests"),
            record,
        )
        evidence_match = self.memory.capture("Reproduce using the local test.", evidence="renderer fixture")
        reopened = MemoryStore(self.workspace.as_uri(), self.env)
        self.assertEqual(reopened.recall("renderer fixture"), [record, evidence_match])
        self.assertEqual(reopened.recall("renderer", kind="decision"), [record])
        self.assertEqual(reopened.recall("missing"), [])
        unrelated = MemoryStore(str(self.other), self.env)
        self.assertEqual(unrelated.recall(), [])
        self.assertIsNone(unrelated.edit(record["id"], "wrong scope"))
        self.assertFalse(unrelated.delete(record["id"]))
        edited = reopened.edit(record["id"], "Use the integration fixture.")
        self.assertEqual(edited["id"], record["id"])
        self.assertEqual(edited["evidence"], record["evidence"])
        self.assertEqual(edited["created_at"], record["created_at"])
        self.assertGreaterEqual(edited["updated_at"], record["updated_at"])
        self.assertTrue(reopened.repair()["ok"])
        self.assertTrue(reopened.delete(record["id"]))
        self.assertEqual(reopened.export(), [evidence_match])

    def test_episode_retries_respect_edits_and_deletion(self):
        text = "Investigate the renderer. password=private-example-value"
        args = dict(session_id="session-one", evidence="session event log")
        record = self.memory.capture_episode(text, **args)
        self.assertIn("[REDACTED]", record["text"])
        self.assertNotIn("private-example-value", json.dumps(self.memory.export()))
        corrected = self.memory.edit(record["id"], "Investigate the preview.")
        self.assertEqual(self.memory.capture_episode(text, **args), corrected)
        self.assertTrue(self.memory.delete(record["id"]))
        self.assertIsNone(self.memory.capture_episode(text, **args))
        self.assertEqual(self.memory.export(), [])

    def test_custom_sqlite_backend(self):
        backend = SQLiteMemoryBackend(self.base / "custom")
        alternate = MemoryStore(str(self.workspace), self.env, backend=backend)
        alternate.capture("An alternate backend uses the same scope rules.")
        self.assertEqual(self.memory.recall(), [])
        self.assertEqual(len(list((self.base / "custom").glob("*.sqlite3"))), 1)

    def test_episode_worker_records_only_this_session_and_workspace(self):
        for session, workspace, summary in (
            ("one", self.workspace, "renderer.py"),
            ("other", self.workspace, "alien-session.py"),
            ("one", self.other, "alien-workspace.py"),
        ):
            context_sandbox.record_session_event(session, str(workspace), "edit", summary, env=self.env)
        job = self.base / "episode.json"
        job.write_text(json.dumps({
            "cwd": str(self.workspace), "session_id": "one", "_terser_episode_only": True,
        }), encoding="utf-8")
        with patch.object(unified_hook, "load_config", return_value={"memory": True}):
            unified_hook._run_background_fold("codex", str(job), self.env)
        self.assertFalse(job.exists())
        record, = self.memory.recall(kind="episode")
        self.assertEqual(record["source"], "codex")
        self.assertEqual(record["text"], "Edit: renderer.py")
        self.assertEqual(record["session_id"], "one")
        self.assertEqual(record["evidence"], "codex session event IDs 1")

    def test_session_end_learning_bypasses_rollup_lease(self):
        from runtime.config import ensure_vendor_paths

        ensure_vendor_paths()
        from tokeneconomizer.plugin import hook as vendor_hook
        from tokeneconomizer.plugin.config import load_config as vendor_config

        payload = {"cwd": str(self.workspace), "session_id": "one", "hook_event_name": "SessionEnd"}
        env = dict(self.env)
        with patch.object(unified_hook, "_touch_lease", return_value=False), \
             patch.object(unified_hook, "_spawn_detached") as spawn:
            unified_hook._trigger_background_fold("codex", payload, env)
        job = spawn.call_args.args[0][-1]
        with patch.object(vendor_hook, "run") as fold:
            unified_hook._run_background_fold("codex", job, env)
        event, child_env = fold.call_args.args
        self.assertEqual(event["hook_event_name"], "SessionEnd")
        self.assertEqual(vendor_config(str(self.base), env=child_env).microskills, "envfacts+distiller")

        Path(job).write_text(json.dumps(dict(payload, hook_event_name="Stop", _terser_fold_only=True)),
                             encoding="utf-8")
        with patch.object(vendor_hook, "run") as fold:
            unified_hook._run_background_fold("codex", job, env)
        fold.assert_not_called()

    def test_antigravity_default_induces_a_workflow_from_finished_transcripts(self):
        from runtime.config import ensure_vendor_paths, load_config, microskills_env

        ensure_vendor_paths()
        from tokeneconomizer.plugin import history, repos
        from tokeneconomizer.plugin.config import load_config as vendor_config

        env = dict(self.env, TOKENECONOMIZER_HOME=str(self.base / "vendor"), TE_FOLD_SYNC="1")
        self.assertEqual(load_config(env)["microskills"], "on")
        for profile in ("off", "envfacts"):
            configured = dict(env, TERSER_MICROSKILLS=profile)
            child = microskills_env(load_config(configured), configured)
            self.assertEqual(vendor_config(str(self.base), env=child, host="antigravity").microskills, profile)

        now = time.time()
        with patch.object(history, "maybe_start"), patch.object(repos, "start_migration"):
            for index in range(5):
                transcript = self.base / f"transcript-{index}.jsonl"
                steps = [
                    {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Verify the project"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command",
                        "args": {"CommandLine": "cargo test", "Cwd": str(self.workspace)}}]},
                    {"type": "COMMAND", "source": "MODEL", "exit_code": 0, "content": "test result: ok"},
                ]
                transcript.write_text("".join(json.dumps(step) + "\n" for step in steps), encoding="utf-8")
                payload = {"hookEventName": "SessionStart", "conversationId": f"session-{index}",
                           "workspacePaths": [str(self.workspace)], "transcriptPath": str(transcript)}
                with patch.object(unified_hook, "_spawn_detached") as spawn, \
                     patch.object(unified_hook.index_bridge, "spawn_auto_index", return_value=False):
                    unified_hook.dispatch("SessionStart", payload, host_hint="antigravity", env=env)
                unified_hook._run_background_fold("antigravity", spawn.call_args.args[0][-1], env)
                os.utime(transcript, (now - 1200, now - 1200))
        with patch.object(unified_hook, "_spawn_detached"), \
             patch.object(unified_hook.index_bridge, "spawn_auto_index", return_value=False):
            result = unified_hook.dispatch("SessionStart", dict(payload, conversationId="next-session"),
                                           host_hint="antigravity", env=env)
        self.assertIn("Repository verification has used `cargo test` successfully.", json.dumps(result))

    def test_brief_injects_bounded_memory_when_enabled(self):
        self.memory.capture("Use a stable fixture.")
        cfg = {
            "memory": True, "session_brief_max_chars": 300, "workspace_snapshot": False,
            "continuity_restore": False, "repo_map": False, "microskills": "off",
        }
        brief, notice = session_brief.build_session_brief(
            str(self.workspace), host="codex", cfg=cfg, env=self.env,
        )
        self.assertIn('"Use a stable fixture."', brief)
        self.assertLessEqual(len(brief), 300)
        self.assertIn("workspace memory", notice)
        off = dict(cfg, memory=False)
        brief, _ = session_brief.build_session_brief(str(self.workspace), host="codex", cfg=off, env=self.env)
        self.assertIsNone(brief)
