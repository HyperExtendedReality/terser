"""Workspace memory lifecycle and detached episode integration."""
from __future__ import annotations

import json
import tempfile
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
