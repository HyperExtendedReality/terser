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

    def test_governing_claims_reports_conflicts_unknown_and_workspace_scope(self):
        first = self.memory.capture("Run integration tests", evidence="AGENTS.md")
        second = self.memory.capture("Run unit tests", evidence="policy.md")
        self.memory.set_claim(first["id"], "deploy", "integration")
        self.memory.set_claim(second["id"], "deploy", "unit")
        result = self.memory.governing_claims(["Deploy", "approval"])
        self.assertEqual(result["conflicts"], ["deploy"])
        self.assertEqual(result["missing"], ["approval"])
        self.assertEqual(result["authorization"], "unknown")
        self.assertEqual(len(result["topics"]["deploy"]), 2)
        self.assertTrue(self.memory.governing_claims(["deploy"], limit=1)["truncated"])
        self.assertEqual(MemoryStore(str(self.other), self.env).governing_claims(["deploy"])["missing"], ["deploy"])
        self.memory.delete(first["id"])
        self.assertEqual(self.memory.governing_claims(["deploy"])["conflicts"], [])

    def test_governing_dependency_traversal_is_bounded_and_scoped(self):
        link = self.memory.capture("Deploy requires release approval", evidence="AGENTS.md")
        rule = self.memory.capture("Approval comes from release owner", evidence="release.md")
        self.memory.set_claim(rule["id"], "approval", "release owner")
        self.assertTrue(self.memory.set_topic_dependency(link["id"], "deploy", "approval"))
        self.assertTrue(self.memory.set_topic_dependency(link["id"], "approval", "deploy"))
        result = self.memory.governing_claims(["deploy"], depth=3)
        self.assertEqual(result["topics"]["approval"][0]["id"], rule["id"])
        self.assertEqual(len(result["dependencies"]), 3)  # Includes the sourced, automatically extracted edge.
        self.assertEqual(result["authorization"], "unknown")
        self.assertEqual(MemoryStore(str(self.other), self.env).governing_claims(["deploy"], depth=3)["dependencies"], [])
        self.assertTrue(self.memory.delete(link["id"]))
        self.assertEqual(self.memory.governing_claims(["deploy"], depth=3)["dependencies"], [])

    def test_automatic_governing_context_and_revision_invalidation(self):
        link = self.memory.capture("Deploy requires approval", evidence="release.md")
        claim = self.memory.capture("Approval by owner", evidence="release.md")
        self.memory.set_claim(claim["id"], "approval", "owner")
        cfg = {"memory": True, "index_auto_init": False}
        for host, payload in (("claude", {"prompt": "Please deploy the service"}),
                              ("codex", {"prompt": "Please deploy the service"}),
                              ("antigravity", {"lastUserInput": "Please deploy the service", "invocationNum": 2})):
            payload.update(cwd=str(self.workspace), session_id="auto")
            output = json.dumps(unified_hook.handle_pre_invocation(host, payload, cfg, self.env))
            self.assertIn("approval", output)
            self.assertIn("not authorization", output)
        self.assertEqual(session_brief.automatic_governing_context(str(self.workspace), "deploy", {"memory": False}, self.env), "")
        self.assertEqual(session_brief.automatic_governing_context(str(self.other), "deploy", cfg, self.env), "")
        self.memory.edit(link["id"], "Deploy has changed")
        self.assertEqual(self.memory.governing_claims(["deploy"], depth=2)["dependencies"], [])
        unsourced = self.memory.capture("Publish requires testing")
        self.assertIsNotNone(unsourced)
        self.assertEqual(self.memory.governing_claims(["publish"], depth=2)["dependencies"], [])

    def test_governing_dependency_depth_reports_incomplete_coverage(self):
        link = self.memory.capture("Related rules", evidence="policies.md")
        self.memory.set_topic_dependency(link["id"], "a", "b")
        self.memory.set_topic_dependency(link["id"], "b", "c")
        result = self.memory.governing_claims(["a"], depth=1)
        self.assertEqual(result["dependency_coverage"], "truncated")
        self.assertNotIn("c", result["topics"])

    def test_labeled_multilingual_set_reports_recall_precision_and_bounded_time(self):
        import time
        corpus = {
            "zh1": "生产环境数据库需要备份", "zh2": "部署前检查配置文件", "ja1": "本番データベースの定期バックアップ",
            "ja2": "ユーザー認証のテスト手順", "ko1": "데이터베이스 백업 절차", "en1": "Nightly database backup runs at two",
            "mix1": "API 数据库 migration 注意事項", "th1": "สำรองฐานข้อมูลทุกคืน", "noise1": "Release notes for the dashboard",
            "noise2": "Lunch menu on Friday",
        }
        ids = {self.memory.capture(text)["id"]: key for key, text in corpus.items()}
        labeled = {"数据库": {"zh1", "mix1"}, "データベース": {"ja1"}, "备份": {"zh1"}, "認証": {"ja2"},
                   "데이터베이스": {"ko1"}, "database": {"en1"}, "配置文件": {"zh2"}, "ฐานข้อมูล": {"th1"}}
        found = relevant = returned = 0
        started = time.perf_counter()
        for query, truth in labeled.items():
            got = {ids[r["id"]] for r in self.memory.recall(query, limit=8)}
            found += len(got & truth)
            relevant += len(truth)
            returned += len(got)
        elapsed = time.perf_counter() - started
        self.assertEqual(found / relevant, 1.0)             # recall on the labeled set
        self.assertGreaterEqual(found / returned, 0.9)      # precision: no stray non-labeled hits
        self.assertLess(elapsed / len(labeled), 0.5)        # bounded per-query time on a small store

    def test_multilingual_recall_normalizes_and_reports_substrings(self):
        first = self.memory.capture("生产环境数据库需要备份", evidence="操作手册")
        second = self.memory.capture("APIデータベースの設定", evidence="運用手順")
        self.memory.capture("Database backup")
        result = self.memory.recall("数据库", explain=True)
        self.assertEqual([item["id"] for item in result], [first["id"]])
        self.assertEqual(result[0]["recall_reason"]["approximate_substrings_text"], ["数据库"])
        self.assertEqual(self.memory.recall("データベース")[0]["id"], second["id"])
        self.assertEqual(self.memory.recall("操作手册")[0]["id"], first["id"])
        normalized = self.memory.capture("Use ＡＰＩ for café")
        self.assertEqual(self.memory.recall("api cafe\u0301")[0]["id"], normalized["id"])
        # Recall stays functional when the optional FTS table is unavailable.
        with self.memory._connect(write=True) as db:
            db.execute("DROP TABLE IF EXISTS memories_fts")
        self.assertEqual(self.memory.recall("数据库")[0]["id"], first["id"])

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

    def test_structured_provenance_and_explicit_conflicts(self):
        first = self.memory.capture("Use Python 3.12", evidence="build log")
        second = self.memory.capture("Use Python 3.13")
        self.assertTrue(self.memory.add_provenance(first["id"], "file", "README.md password=secret-value"))
        references = self.memory.provenance(first["id"])
        self.assertEqual(references[0], {"source_type": "manual", "reference": "build log"})
        self.assertNotIn("secret-value", json.dumps(references))
        self.assertTrue(self.memory.set_claim(first["id"], "Python Version", "3.12"))
        self.assertTrue(self.memory.set_claim(second["id"], "python version", "3.13"))
        exported = next(item for item in self.memory.export(include_metadata=True) if item['id'] == first['id'])
        self.assertEqual(exported['claims'], [{'topic': 'python version', 'value': '3.12'}])
        self.assertEqual(exported['provenance'][0]['source_type'], 'file')
        self.assertEqual({item["id"] for item in self.memory.conflicts("PYTHON VERSION")},
                         {first["id"], second["id"]})
        other = MemoryStore(str(self.other), self.env)
        self.assertEqual(other.provenance(first["id"]), [])
        self.assertEqual(other.conflicts("python version"), [])
        self.assertFalse(other.set_claim(first["id"], "python version", "3.14"))
        self.assertTrue(self.memory.delete(second["id"]))
        self.assertEqual(self.memory.conflicts("python version"), [])
        with self.memory._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memory_claims WHERE memory_id=?", (second["id"],)).fetchone()[0], 0)

        self.memory.edit(first['id'], 'Changed recommendation', evidence='new evidence')
        self.assertEqual(self.memory.provenance(first['id']), [{'source_type': 'manual', 'reference': 'new evidence'}])
        self.assertEqual(self.memory.export(include_metadata=True)[0]['claims'], [])

    def test_remove_structured_provenance_is_workspace_scoped(self):
        record = self.memory.capture("decision", evidence="primary")
        self.assertTrue(self.memory.add_provenance(record["id"], "file", "notes.txt"))
        self.assertTrue(self.memory.remove_provenance(record["id"], "file", "notes.txt"))
        self.assertFalse(self.memory.remove_provenance(record["id"], "file", "notes.txt"))
        self.assertEqual(self.memory.provenance(record["id"]), [{"source_type": "manual", "reference": "primary"}])

    def test_claim_removal_requires_reviewed_value_and_workspace(self):
        first = self.memory.capture("first")
        second = self.memory.capture("second")
        self.memory.set_claim(first['id'], 'Version', 'one')
        self.memory.set_claim(second['id'], 'Version', 'two')
        other = MemoryStore(str(self.other), self.env)
        self.assertFalse(other.remove_claim(first['id'], 'version', expected_value='one'))
        self.assertFalse(self.memory.remove_claim(first['id'], 'version', expected_value='stale'))
        self.assertEqual(len(self.memory.conflicts('version')), 2)
        self.assertTrue(self.memory.remove_claim(first['id'], 'VERSION', expected_value='one'))
        self.assertEqual(self.memory.conflicts('version'), [])
        self.assertTrue(self.memory.set_claim(first['id'], 'version', 'one'))
        self.assertEqual(len(self.memory.conflicts('version')), 2)

    def test_conflicts_preserve_case_sensitive_values(self):
        first = self.memory.capture('first case-sensitive path')
        second = self.memory.capture('second case-sensitive path')
        self.memory.set_claim(first['id'], 'Asset', 'Assets/Tree.png')
        self.memory.set_claim(second['id'], 'asset', 'assets/tree.png')
        self.assertEqual({row['id'] for row in self.memory.conflicts('ASSET')}, {first['id'], second['id']})

    def test_legacy_memory_store_lazily_upgrades_structured_evidence(self):
        record = self.memory.capture("Original record", evidence="old evidence")
        with self.memory._connect(write=True) as db:
            db.execute("DROP TABLE memory_claims")
            db.execute("DROP TABLE memory_provenance")
        self.assertEqual(self.memory.provenance(record["id"]),
                         [{"source_type": "manual", "reference": "old evidence"}])
        self.assertEqual(self.memory.conflicts("legacy"), [])
        self.assertTrue(self.memory.add_provenance(record["id"], "file", "notes.txt"))
        self.assertTrue(self.memory.set_claim(record["id"], "legacy", "value"))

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

    def test_timeline_filters_and_session_relations(self):
        first = self.memory.capture("first", source="hook", session_id="s1")
        other = self.memory.capture("other", source="hook", session_id="s2")
        anchor = self.memory.capture("anchor", source="manual", session_id="s1")
        unknown = self.memory.capture("unknown", source="hook")
        last = self.memory.capture("last", source="hook", session_id="s1")
        with self.memory._connect(write=True) as db:
            db.execute("UPDATE memories SET created_at=1")
        # Equal timestamps still have a stable tie-breaker and do not duplicate records.
        expected = sorted([first, other, anchor, unknown, last], key=lambda r: r["id"])
        actual = self.memory.timeline(anchor["id"], before=10, after=10)
        self.assertEqual([r["id"] for r in actual], [r["id"] for r in expected])
        relations = {r["id"]: r["session_relation"] for r in actual}
        self.assertEqual(relations[other["id"]], "different")
        self.assertEqual(relations[unknown["id"]], "unknown")
        filtered = self.memory.timeline(anchor["id"], before=10, after=10,
                                        same_session=True, source="hook")
        self.assertEqual({r["id"] for r in filtered}, {first["id"], anchor["id"], last["id"]})
        with self.assertRaises(ValueError):
            self.memory.timeline(unknown["id"], same_session=True)
        self.memory.delete(anchor["id"])
        self.assertEqual(self.memory.timeline(anchor["id"], same_session=True), [])

    def test_timeline_session_filter_improves_relevance_and_cuts_expansion_on_interleaved_sessions(self):
        records = []
        for i in range(12):  # strictly interleaved: even -> s1, odd -> s2
            records.append(self.memory.capture(f"step {i}", source="hook", session_id="s1" if i % 2 == 0 else "s2"))
        anchor = records[6]
        self.assertEqual(self.memory.timeline("no-such-id", same_session=True), [])
        wide = self.memory.timeline(anchor["id"], before=3, after=3)
        scoped = self.memory.timeline(anchor["id"], before=3, after=3, same_session=True)
        relevance = lambda rows: sum(r["session_relation"] in ("same", "anchor") for r in rows) / len(rows)
        self.assertLessEqual(len(scoped), len(wide))  # never larger
        self.assertLess(relevance(wide), 0.6)     # unfiltered neighbours are about half noise
        self.assertEqual(relevance(scoped), 1.0)  # filtered neighbours are all same-session
        # Reaching the s1 records at distance 3 each side costs 6 expansions unfiltered and 3 filtered.
        needed = {records[0]["id"], records[2]["id"], records[4]["id"], records[8]["id"], records[10]["id"]}
        self.assertTrue(needed <= {r["id"] for r in self.memory.timeline(anchor["id"], before=6, after=6)})
        self.assertTrue(needed <= {r["id"] for r in self.memory.timeline(anchor["id"], before=3, after=3, same_session=True)})
        self.assertFalse(needed <= {r["id"] for r in wide})

    def test_explanation_and_retention_preserve_scope_and_tombstones(self):
        note = self.memory.capture("renderer decision", evidence="integration test")
        episode = self.memory.capture_episode("renderer failed", session_id="s1", evidence="test output")
        other = MemoryStore(str(self.other), self.env)
        other.capture("renderer in another workspace")
        results = self.memory.recall("renderer test", explain=True)
        matched = next(item for item in results if item["id"] == note["id"])
        self.assertEqual(matched["recall_reason"]["matched_text"], ["renderer"])
        self.assertEqual(matched["recall_reason"]["matched_evidence"], ["test"])
        with self.memory._connect(write=True) as db:
            db.execute("UPDATE memories SET updated_at=? WHERE id=?", (1, episode["id"]))
        self.assertEqual(self.memory.prune(older_than_days=1)["matched"], 1)
        self.assertEqual(len(self.memory.export()), 2)
        self.assertEqual(self.memory.prune(older_than_days=1, kind="episode", apply=True)["deleted"], 1)
        self.assertIsNone(self.memory.capture_episode("renderer failed", session_id="s1", evidence="test output"))
        self.assertEqual(len(other.export()), 1)
        with self.assertRaises(ValueError):
            self.memory.prune(older_than_days=float("nan"))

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
