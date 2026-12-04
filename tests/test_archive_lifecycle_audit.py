"""WS5: dedup ownership/lifecycle safety, no-persistence audit across archive write paths, batch recovery."""
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from runtime import archive_batch as ab
from runtime import context_sandbox as sb

PY = sys.executable
SECRET = "sk-" + "Q1w2E3r4T5y6U7i8O9p0AsDf"
TB = "Traceback (most recent call last):\n  File \"x.py\", line 1, in f\nValueError: auditmarker"


def disk(root: Path) -> bytes:
    return b"".join(p.read_bytes() for p in root.rglob("*") if p.is_file())


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "state"
        self.ws = str(Path(self.tmp.name) / "ws")
        self.env = {"TERSER_HOME": str(self.root)}
        self.strict = dict(self.env, TERSER_SENSITIVE_PERSISTENCE_GUARD="1")

    def tearDown(self):
        self.tmp.cleanup()

    def store(self, text, sid="s1", env=None):
        return sb.store_output(text, command="c", session_id=sid, workspace=self.ws, env=env or self.env)


class DedupLifecycle(Base):
    def test_legacy_database_migrates_with_conservative_pin(self):
        self.root.mkdir(parents=True)
        with closing(sqlite3.connect(self.root / "sandbox.db")) as c, c:
            c.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, command TEXT, created_at REAL, total_lines INT, total_bytes INT, content TEXT)")
            c.execute("INSERT INTO blobs VALUES ('aaaaaaaaaaaa','x',?,1,5,'legacy')", (time.time(),))
        sb.purge_archives(session_id="anyone", env=self.env)
        self.assertEqual(sb.expand_output("aaaaaaaaaaaa", env=self.env).strip(), "legacy")
        sb.purge_archives(archive_id="aaaaaaaaaaaa", env=self.env)
        self.assertIsNone(sb.expand_output("aaaaaaaaaaaa", env=self.env))

    def test_session_purge_keeps_shared_content_and_sidecar(self):
        a = self.store("shared dedup body", "one")
        self.assertEqual(a, self.store("shared dedup body", "two"))
        side = self.root / "raw-archives"
        side.mkdir(parents=True)
        (side / f"{a}.txt").write_text("raw", encoding="utf-8")
        sb.purge_archives(session_id="one", env=self.env)
        self.assertIsNotNone(sb.expand_output(a, env=self.env))
        self.assertTrue((side / f"{a}.txt").exists())
        sb.purge_archives(session_id="two", env=self.env)
        self.assertIsNone(sb.expand_output(a, env=self.env))
        self.assertFalse((side / f"{a}.txt").exists())

    def test_purged_session_cannot_resurrect_via_stale_spool(self):
        a = self.store("body to purge", "one")
        sb.purge_archives(archive_id=a, env=self.env)
        sdir = self.root / "pending" / "sandbox"
        from runtime.sqlite_store import spool_write
        spool_write(sdir, {"op": "blob", "aid": a, "cmd": "c", "ts": time.time() - 5, "text": "body to purge", "sess": "one"})
        self.store("other unrelated", "two")  # drains the spool
        self.assertIsNone(sb.expand_output(a, env=self.env))


class NoPersistenceAudit(Base):
    def test_every_write_path_refuses_sensitive_content_in_strict_mode(self):
        self.assertIsNone(self.store(TB, env=self.strict))
        self.assertIsNone(self.store(f"K={SECRET}", env=self.strict))
        f = Path(self.tmp.name) / "doc.txt"
        f.write_text(TB, encoding="utf-8")
        self.assertIn("error", sb.index_file(str(f), env=self.strict))
        sb.record_session_event("s1", self.ws, "error", TB, env=self.strict)
        sb.record_session_event("s1", self.ws, "cmd", f"curl -H 'Authorization: Bearer {SECRET}'", env=self.strict)
        from runtime.sqlite_store import spool_write
        sdir = self.root / "pending" / "sandbox"
        spool_write(sdir, {"op": "blob", "aid": "bbbbbbbbbbbb", "cmd": "c", "ts": time.time() - 1, "text": TB, "sess": "s"})
        spool_write(sdir, {"op": "event", "eid": "e1", "sid": "s", "ws": self.ws, "kind": "error", "sum": TB, "ts": time.time()})
        with closing(sb._connect(self.strict)) as conn:
            sb._drain_sandbox_spool(conn, self.strict)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM session_events").fetchone()[0], 0)
        self.assertNotIn(b"auditmarker", disk(self.root))
        self.assertNotIn(SECRET.encode(), disk(self.root))

    def test_batch_does_not_archive_sensitive_output_in_strict_mode(self):
        res = ab.run_batch([[PY, "-c", f"print('Traceback (most recent call last):'); print('auditmarker')"]],
                           workspace=self.tmp.name, env=self.strict, allow_all=True)
        e = res["commands"][0]
        self.assertFalse(e["archived"])
        self.assertNotIn(b"auditmarker", disk(self.root))

    def test_private_regions_removed_before_event_and_batch_persistence(self):
        m = "PRIVMARK9"
        sb.record_session_event("s1", self.ws, "cmd", f"x <private>{m}</private> y", env=self.env)
        ab.run_batch([[PY, "-c", f"print('a <private>{m}</private> b')"]], workspace=self.tmp.name, env=self.env, allow_all=True)
        self.assertNotIn(m.encode(), disk(self.root))


class BatchRecovery(Base):
    def test_recovery_hint_and_line_expansion(self):
        code = "print(chr(10).join(f'row {i}' for i in range(1, 31)))"
        res = ab.run_batch([[PY, "-c", code]], workspace=self.tmp.name, session_id="s1", env=self.env,
                           allow_all=True, expand={0: (10, 12), 5: (1, 2)})
        e = res["commands"][0]
        self.assertTrue(e["archived"])
        self.assertIn(e["archive_id"], e["recovery"])
        self.assertIn("row 10", e["expanded"]["text"])
        self.assertNotIn("row 13", e["expanded"]["text"])

    def test_bad_expand_spans_ignored_and_truncation_noted(self):
        code = "print('x' * 5000)"
        res = ab.run_batch([[PY, "-c", code]], workspace=self.tmp.name, env=self.env, allow_all=True,
                           max_output_bytes=1024, expand={0: (5, 1), 9: (1, 2)})
        e = res["commands"][0]
        self.assertNotIn("expanded", e)
        self.assertTrue(e["output_truncated"])
        self.assertIn("prefix", e["recovery_note"])


if __name__ == "__main__":
    unittest.main()
