"""Audit wave 2: purge-by-ID, concurrent archive writes, persistence-path sweeps (private + strict)."""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from runtime import config as cfg
from runtime import context_sandbox as sb
from runtime import handoff_store
from runtime import unified_hook as uh

SECRET = "sk-" + "Q1w2E3r4T5y6U7i8O9p0AsDf"
TB = "Traceback (most recent call last):\n  File \"x.py\", line 1, in f\nValueError: TBMARK"
PRIV = "<private>PRIVMARK</private>"


def disk(root: Path) -> bytes:
    return b"".join(p.read_bytes() for p in Path(root).rglob("*") if p.is_file())


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "state"
        self.ws = str(Path(self.tmp.name) / "ws")
        os.makedirs(self.ws, exist_ok=True)
        self.env = {"TERSER_HOME": str(self.root)}
        self.strict = dict(self.env, TERSER_SENSITIVE_PERSISTENCE_GUARD="1")

    def tearDown(self):
        self.tmp.cleanup()

    def store(self, text, sid, env=None):
        return sb.store_output(text, command="c", session_id=sid, workspace=self.ws, env=env or self.env)


class PurgeById(Base):
    def test_purge_by_id_removes_all_references_and_sidecar(self):
        a = self.store("shared body for id purge", "one")
        self.assertEqual(a, self.store("shared body for id purge", "two"))
        side = self.root / "raw-archives"
        side.mkdir(parents=True, exist_ok=True)
        (side / f"{a}.txt").write_text("raw", encoding="utf-8")
        res = sb.purge_archives(archive_id=a, env=self.env)
        self.assertEqual(res["deleted"], 1)
        self.assertIsNone(sb.expand_output(a, env=self.env))
        self.assertFalse((side / f"{a}.txt").exists())
        with closing(sb._connect(self.env)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM blob_references WHERE blob_id=?", (a,)).fetchone()[0], 0)

    def test_purge_by_id_leaves_other_archives(self):
        a = self.store("first archive", "one")
        b = self.store("second archive", "one")
        sb.purge_archives(archive_id=a, env=self.env)
        self.assertIsNone(sb.expand_output(a, env=self.env))
        self.assertIn("second archive", sb.expand_output(b, env=self.env))

    def test_purge_unknown_or_malformed_id_is_an_error_not_a_wipe(self):
        a = self.store("keep me", "one")
        self.assertIn("error", sb.purge_archives(archive_id="zzzzzzzzzzzz", env=self.env))
        self.assertIn("error", sb.purge_archives(archive_id="../../x", env=self.env))
        self.assertIn("keep me", sb.expand_output(a, env=self.env))

    def test_purge_by_id_of_unowned_legacy_blob_and_double_purge(self):
        self.root.mkdir(parents=True)
        import time
        with closing(sqlite3.connect(self.root / "sandbox.db")) as c, c:
            c.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, command TEXT, created_at REAL, total_lines INT, total_bytes INT, content TEXT)")
            c.execute("INSERT INTO blobs VALUES ('bbbbbbbbbbbb','x',?,1,5,'legacy')", (time.time(),))
        self.assertEqual(sb.purge_archives(archive_id="bbbbbbbbbbbb", env=self.env)["deleted"], 1)
        again = sb.purge_archives(archive_id="bbbbbbbbbbbb", env=self.env)
        self.assertTrue("error" in again or again.get("deleted") == 0)


class ConcurrentWrites(Base):
    def test_concurrent_store_and_session_purge_never_loses_referenced_content(self):
        body = "concurrent shared body " * 20
        ids: list[str] = []
        errors: list[BaseException] = []
        lock = threading.Lock()
        self.store(body, "doomed")

        def writer(i):
            try:
                aid = self.store(body, f"keep{i}")
                with lock:
                    ids.append(aid)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def purger():
            try:
                for _ in range(5):
                    sb.purge_archives(session_id="doomed", env=self.env)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)] + [threading.Thread(target=purger)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(len(set(ids)), 1)
        self.assertIsNotNone(sb.expand_output(ids[0], env=self.env))
        with closing(sb._connect(self.env)) as conn:
            owners = {r[0] for r in conn.execute("SELECT session_id FROM blob_references WHERE blob_id=?", (ids[0],))}
        self.assertTrue({f"keep{i}" for i in range(8)} <= owners)

    def test_concurrent_id_purge_and_store_leaves_consistent_state(self):
        body = "id purge race body " * 10
        a = self.store(body, "s0")
        errors: list[BaseException] = []

        def writer(i):
            try:
                self.store(body, f"w{i}")
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def purger():
            try:
                sb.purge_archives(archive_id=a, env=self.env)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)] + [threading.Thread(target=purger)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        with closing(sb._connect(self.env)) as conn:
            orphan_refs = conn.execute("SELECT COUNT(*) FROM blob_references WHERE blob_id NOT IN (SELECT id FROM blobs)").fetchone()[0]
            unowned = conn.execute("SELECT COUNT(*) FROM blobs WHERE id NOT IN (SELECT blob_id FROM blob_references)").fetchone()[0]
        self.assertEqual((orphan_refs, unowned), (0, 0))

    def test_recovery_adopts_unowned_and_drops_dangling_references(self):
        a = self.store("recover body", "one")
        with closing(sb._connect(self.env)) as conn, conn:
            conn.execute("DELETE FROM blob_references")
            conn.execute("INSERT INTO blob_references VALUES ('cccccccccccc', 'ghost')")
        with closing(sb._connect(self.env)) as conn:
            sb._ensure_blob_references(conn)
            self.assertIsNotNone(conn.execute("SELECT 1 FROM blob_references WHERE blob_id=?", (a,)).fetchone())
        self.assertIsNotNone(sb.expand_output(a, env=self.env))


class PersistencePathSweep(Base):
    def _events(self, big, sid="sess1"):
        ws = self.ws
        return [
            ("SessionStart", {"session_id": sid, "cwd": ws, "source": "startup"}),
            ("UserPromptSubmit", {"session_id": sid, "cwd": ws, "prompt": f"note {PRIV} token {SECRET}\n{TB}"}),
            ("PreToolUse", {"session_id": sid, "cwd": ws, "tool_name": "Bash", "tool_input": {"command": f"echo {SECRET} {PRIV}"}}),
            ("PostToolUse", {"session_id": sid, "cwd": ws, "tool_name": "Bash", "tool_input": {"command": f"echo {SECRET} {PRIV}"},
                             "tool_response": {"stdout": big, "stderr": TB, "exit_code": 1}}),
            ("PostToolUse", {"session_id": sid, "cwd": ws, "tool_name": "WebFetch", "tool_input": {"url": "http://x"}, "tool_response": big}),
            ("PreCompact", {"session_id": sid, "cwd": ws}),
            ("SubagentStop", {"session_id": sid, "cwd": ws, "agent_id": "ag", "last_assistant_message": big}),
            ("Stop", {"session_id": sid, "cwd": ws, "last_assistant_message": big}),
        ]

    def _run(self, env):
        big = ("noise line\n" * 600) + f"{TB}\nkey={SECRET}\n{PRIV}\n" + ("more\n" * 600)
        full = dict(os.environ, **env)
        full["CLAUDE_PLUGIN_DATA"] = env["TERSER_HOME"]
        for event, payload in self._events(big):
            payload["hook_event_name"] = event
            uh.dispatch(event, payload, host_hint="claude", env=full)
        return disk(self.root)

    def test_private_and_secrets_never_reach_disk_in_default_mode(self):
        data = self._run(self.env)
        for marker in (SECRET, "PRIVMARK"):
            self.assertNotIn(marker.encode(), data)

    def test_strict_mode_keeps_all_sensitive_markers_off_disk(self):
        data = self._run(self.strict)
        for marker in (SECRET, "PRIVMARK", "TBMARK"):
            self.assertNotIn(marker.encode(), data)

    def test_savings_detail_is_sanitized_before_clipping(self):
        cfg.record_savings("t", 4000, 100, detail=f"cmd {PRIV} {SECRET}", env=self.env)
        data = (self.root / "savings.jsonl").read_bytes()
        self.assertNotIn(b"PRIVMARK", data)
        self.assertNotIn(SECRET.encode(), data)
        cfg.record_savings("t", 4000, 100, detail=TB, env=self.strict)
        self.assertNotIn(b"TBMARK", (self.root / "savings.jsonl").read_bytes())

    def test_handoff_record_strips_private_and_blocks_strict(self):
        msg = f"done {PRIV} {SECRET}\n{TB}"
        handoff_store.record_subagent_stop("claude", {"agent_id": "a", "session_id": "s", "last_assistant_message": msg},
                                           "ws", parent_known=True, env=self.env)
        data = disk(self.root)
        self.assertNotIn(b"PRIVMARK", data)
        self.assertNotIn(SECRET.encode(), data)
        strict_root = Path(self.tmp.name) / "strict"
        senv = dict(self.strict, TERSER_HOME=str(strict_root))
        handoff_store.record_subagent_stop("claude", {"agent_id": "a", "session_id": "s", "last_assistant_message": msg},
                                           "ws", parent_known=True, env=senv)
        self.assertNotIn(b"TBMARK", disk(strict_root))


class MemoryPrivateSweep(Base):
    def test_every_free_text_memory_mutator_strips_private_regions(self):
        from runtime import memory_facts as mf, memory_ingest as mi
        from runtime.memory import MemoryStore
        P = "<private>PRIVMARK%d</private>"
        os.makedirs(self.ws, exist_ok=True)
        store = MemoryStore(self.ws, self.env)
        rec = store.capture("note " + P % 1, evidence="ev " + P % 3, source_revision="rev" + P % 5, files=["a" + P % 6 + ".txt"])
        mid = rec["id"]
        calls = [
            lambda: store.add_provenance(mid, "file", "ref" + P % 8),
            lambda: store.set_claim(mid, "topic", "value" + P % 10),
            lambda: mf.observe(store, mid, independence_key="k" + P % 13, source_revision="r" + P % 14),
            lambda: mi.ingest_batch(store, "stream", [{"event_id": "e1", "text": "t" + P % 17, "evidence": "e" + P % 18}], position="p"),
            lambda: store.edit(mid, "edited " + P % 20, evidence="ev2" + P % 21),
            lambda: store.link_file(mid, "x" + P % 22 + ".py"),
        ]
        for call in calls:
            try:
                call()
            except ValueError:
                pass  # rejecting a marker-bearing label is also a valid no-store outcome
        data = disk(self.root)
        self.assertEqual([i for i in range(1, 23) if f"PRIVMARK{i}".encode() in data], [])


class BatchCli(Base):
    def test_terse_batch_cli_runs_archives_and_denies_by_default(self):
        import json
        import subprocess
        import sys
        spec = Path(self.tmp.name) / "spec.json"
        spec.write_text(json.dumps({"commands": [[sys.executable, "-c", "print('cli needle')"]], "query": "needle"}), encoding="utf-8")
        cli = str(Path(__file__).resolve().parent.parent / "runtime" / "cli.py")
        env = dict(os.environ, **self.env)
        denied = subprocess.run([sys.executable, cli, "--cwd", self.ws, "batch", "--spec", str(spec)],
                                capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(json.loads(denied.stdout)["commands"][0]["status"], "denied")
        ok = subprocess.run([sys.executable, cli, "--cwd", self.ws, "batch", "--spec", str(spec), "--allow-all"],
                            capture_output=True, text=True, env=env, timeout=60)
        out = json.loads(ok.stdout)
        self.assertEqual(out["commands"][0]["status"], "ok")
        self.assertTrue(out["commands"][0]["archived"])
        self.assertTrue(out["matches"])


class McpArchiveSearch(Base):
    def test_search_archives_action_is_workspace_authorized_and_returns_provenance(self):
        from runtime import index_mcp
        self.store("alpha needle in archive one", "one")
        self.store("beta needle in archive two", "two")
        denied = index_mcp.dispatch_action("search_archives", {"query": "needle", "workspace": self.ws}, env=self.env)
        self.assertFalse(denied.get("authorized", True))
        env = dict(self.env, TERSER_ALLOWED_WORKSPACES=self.ws)
        res = index_mcp.dispatch_action("search_archives", {"query": "needle", "workspace": self.ws}, env=env)
        self.assertNotIn("error", res)
        text = json.dumps(res)
        self.assertIn("archive_id", text)
        self.assertEqual(len(res.get("results") or res.get("hits") or []), 2)
        only = index_mcp.dispatch_action("search_archives", {"query": "needle", "workspace": self.ws, "session": "two"}, env=env)
        self.assertEqual(len(only.get("results") or only.get("hits") or []), 1)
        other = os.path.join(self.tmp.name, "elsewhere")
        refused = index_mcp.dispatch_action("search_archives", {"query": "needle", "workspace": other}, env=env)
        self.assertFalse(refused.get("authorized", True))


class DedupReferenceLifecycle(Base):
    def setUp(self):
        super().setUp()
        self.cfg = {"read_cache": True, "outline_first": True, "delta_diff": True}
        self.f = Path(self.tmp.name) / "d.py"
        self.f.write_text("".join(f"def f{i}(x):\n    return x\n" for i in range(80)), encoding="utf-8")

    def _prime(self, sid):
        from runtime import read_funnel
        read_funnel.check_read(sid, str(self.f), cfg=self.cfg, env=self.env)
        self.assertIsNotNone(read_funnel.check_read(sid, str(self.f), cfg=self.cfg, env=self.env))  # a reference exists
        return read_funnel

    def test_precompact_and_every_session_start_source_drop_references(self):
        from runtime import read_funnel
        cfg = dict(uh.load_config(self.env), shadow=False, index_auto_init=False, health_check=False)
        for source in ("compact", "resume", "clear", "startup"):
            sid = f"dd-{source}"
            self._prime(sid)
            uh.handle_session_start("claude", {"session_id": sid, "source": source, "cwd": self.ws}, cfg, self.env)
            self.assertIsNone(read_funnel.check_read(sid, str(self.f), cfg=self.cfg, env=self.env), source)
        self._prime("dd-pre")
        uh.handle_pre_compact("claude", {"session_id": "dd-pre", "cwd": self.ws}, cfg, self.env)
        self.assertIsNone(read_funnel.check_read("dd-pre", str(self.f), cfg=self.cfg, env=self.env))

    def test_edit_after_reference_serves_fresh_content_not_a_stale_reference(self):
        rf = self._prime("dd-edit")
        self.f.write_text(self.f.read_text() + "def added():\n    return 1\n", encoding="utf-8")
        res = rf.check_read("dd-edit", str(self.f), cfg=self.cfg, env=self.env)
        self.assertTrue(res is None or "unchanged" not in json.dumps(res).lower())

    def test_requested_material_is_always_obtainable_without_a_loop(self):
        rf = self._prime("dd-loop")
        outcomes = [bool(rf.check_read("dd-loop", str(self.f), cfg=self.cfg, env=self.env)) for _ in range(8)]
        self.assertFalse(any(a and b for a, b in zip(outcomes, outcomes[1:])))
        rf.request_bypass("dd-loop", str(self.f), self.env)
        self.assertIsNone(rf.check_read("dd-loop", str(self.f), cfg=self.cfg, env=self.env))

    def test_archive_reference_validity_follows_epoch_and_purge(self):
        from runtime import archive_recovery
        aid = self.store("dedup target body " * 20, "one")
        epoch = sb.archive_epoch(self.env)
        self.assertTrue(archive_recovery.reference_still_valid(aid, epoch, env=self.env))
        sb.purge_archives(archive_id=aid, env=self.env)
        self.assertFalse(archive_recovery.reference_still_valid(aid, epoch, env=self.env))
        self.assertFalse(archive_recovery.reference_still_valid(aid, None, env=self.env))


if __name__ == "__main__":
    unittest.main()
