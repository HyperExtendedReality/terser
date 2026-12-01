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

    def test_progressive_recall_is_scoped_and_bounded(self):
        first = self.memory.capture("renderer " + "x" * 300, evidence="local fixture")
        second = self.memory.capture("renderer regression")
        preview = self.memory.preview(first)
        self.assertEqual(len(preview["preview"]), 160)
        self.assertNotIn("evidence", preview)
        self.assertEqual([item["id"] for item in self.memory.timeline(second["id"])],
                         [first["id"], second["id"]])
        self.assertEqual(self.memory.details([second["id"], first["id"], second["id"]]), [second, first])
        other = MemoryStore(str(self.other), self.env)
        self.assertEqual(other.details([first["id"]]), [])
        self.assertEqual(other.timeline(first["id"]), [])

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

    def test_phase6_cache_liveness_compaction_pins_and_skill_verifier(self):
        from runtime import analytics, config, hud

        st = analytics.SessionStats(
            path="s.jsonl", host="claude", session_id="s-p6", model="gemini-4-neon",
            started=100.0, ended=100.0, input_tokens=500, cache_read=10000, cache_write=200,
            request_usage=[
                ("gemini-4-neon", 100.0, 500, 10000, 0, 0, 100),
                ("gemini-4-hydrogen", 120.0, 400, 9000, 0, 0, 100),
                ("gemini-4-hydrogen", 350.0, 400, 200, 5000, 0, 100),
            ],
        )
        misses = analytics.attribute_cache_misses(st)
        self.assertEqual(misses["modelSwitch"], 1)
        self.assertEqual(misses["compactionResets"], 1)
        live = analytics.provider_cache_liveness(st, now=150.0)
        self.assertEqual(live["ttl_s"], 120)

        grp = analytics.holdout_assign("sess-holdout-1", rate=0.5, env=self.env)
        self.assertIn(grp, ("control", "treatment"))
        rep = analytics.holdout_report([st], env=self.env)
        self.assertEqual(rep["control"]["sessions"] + rep["treatment"]["sessions"], 1)

        # Compaction state selection + @terser pin/unpin + CHITCHAT skip
        events = [
            {"kind": "index", "summary": "indexed repo"},
            {"kind": "toolerr", "summary": "pytest failed in auth.py"},
            {"kind": "decision", "summary": "use WAL mode"},
        ]
        sel = session_brief.select_compaction_state(events, budget_bytes=2048)
        self.assertEqual(sel[0]["kind"], "toolerr")
        self.assertTrue(session_brief.should_skip_injection("thanks!"))
        self.assertFalse(session_brief.should_skip_injection("fix the auth bug"))

        pins_text = "@terser pin Always run pytest -q\n@terser pin Keep WAL\n@terser unpin Keep WAL\nNormal rule"
        self.assertEqual(session_brief.extract_user_pins(pins_text), ["Always run pytest -q"])
        self.assertEqual(session_brief.strip_user_pins(pins_text), "Normal rule")

        # Compaction re-injection advisory on SessionStart(source="compact")
        with patch.object(unified_hook.index_bridge, "spawn_auto_index", return_value=False):
            comp_out = unified_hook.dispatch(
                "SessionStart",
                {"session_id": "s-comp", "cwd": str(self.workspace), "source": "compact"},
                host_hint="claude",
                env=self.env,
            )
        self.assertIn("system-reminder", json.dumps(comp_out))

        # Memory sanitization strips <thinking> and unsafe javascript links
        rec = self.memory.capture("<thinking>secret</thinking>Use [docs](javascript:alert(1)) and [site](https://example.com)")
        self.assertNotIn("<thinking>", rec["text"])
        self.assertNotIn("javascript:", rec["text"])
        self.assertIn("https://example.com", rec["text"])

        # Zero-LLM deterministic skill verifier
        config.ensure_vendor_paths()
        from tokeneconomizer.microskills import distiller  # type: ignore

        ok_s, _ = distiller.verify_skill_draft(
            "Run pytest tests/test_auth.py", ["bash"], ["bash", "read"], ["bash: pytest tests/test_auth.py"],
        )
        self.assertTrue(ok_s)
        bad_s, why_s = distiller.verify_skill_draft(
            "Run magic tool", ["nonexistent_tool"], ["bash"], ["bash: pytest tests/test_auth.py"],
        )
        self.assertFalse(bad_s)
        self.assertIn("ungrounded-tools", why_s)

        # HUD cache warmth + urgent action
        tr = self.workspace.parent / "hud_p6.jsonl"
        tr.write_text(json.dumps({
            "type": "assistant", "timestamp": "2026-11-29T11:50:00Z",
            "message": {"model": "claude-opus-5-5", "role": "assistant", "content": [],
                        "usage": {"input_tokens": 900_000, "output_tokens": 50,
                                  "cache_read_input_tokens": 50_000, "cache_creation_input_tokens": 0}},
        }) + "\n", encoding="utf-8")
        snap = hud.snapshot(str(tr), host="claude")
        self.assertIn("Context >=85%", snap["session"]["urgent_action"])
