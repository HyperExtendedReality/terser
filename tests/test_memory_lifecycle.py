"""Schema migration, acquisition cost, history, consolidation, file memory and <private> audit."""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from runtime import memory_files
from runtime.memory import MemoryStore, file_context

LEGACY_SCHEMA = """
CREATE TABLE memories (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
  source TEXT NOT NULL, session_id TEXT NOT NULL, text TEXT NOT NULL, evidence TEXT NOT NULL,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE memory_provenance (memory_id TEXT NOT NULL, source_type TEXT NOT NULL, reference TEXT NOT NULL,
  PRIMARY KEY(memory_id, source_type, reference));
CREATE TABLE memory_claims (memory_id TEXT NOT NULL, topic TEXT NOT NULL, value TEXT NOT NULL,
  PRIMARY KEY(memory_id, topic));
"""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "ws").mkdir()
        self.env = {"TERSER_HOME": str(self.root / "state")}
        self.store = MemoryStore(str(self.root / "ws"), self.env)


class MigrationTests(Base):
    def test_legacy_database_is_migrated_additively(self):
        path = self.root / "state" / "memory"
        path.mkdir(parents=True)
        db = sqlite3.connect(path / (self.store.scope + ".sqlite3"))
        db.executescript(LEGACY_SCHEMA)
        db.execute("INSERT INTO memories VALUES ('old1','fp1','note','manual','','legacy fact','ev',1,1)")
        db.commit()
        db.close()
        # read-only access to the unmigrated store still works
        self.assertEqual([r["id"] for r in self.store.recall("legacy")], ["old1"])
        self.assertEqual(self.store.recall_page("legacy")["results"][0]["id"], "old1")
        new = self.store.capture("fresh fact", acquisition_tokens=120)
        old = self.store.details(["old1"])[0]
        self.assertNotIn("acquisition_tokens", old)  # unknown stays unknown, never 0
        self.assertEqual(new["acquisition_tokens"], 120)
        self.assertIn("caller-supplied", new["acquisition_basis"])
        self.assertIn("unverified", new["acquisition_basis"])
        from runtime.memory import _LEGACY_ACQUISITION_BASIS, ACQUISITION_BASIS
        with self.store._connect(write=True) as db:
            db.execute("UPDATE memories SET acquisition_basis=? WHERE id=?", (_LEGACY_ACQUISITION_BASIS, new["id"]))
        self.assertEqual(self.store.details([new["id"]])[0]["acquisition_basis"], ACQUISITION_BASIS)
        with self.store._connect(write=True) as db:
            self.assertEqual(db.execute("SELECT acquisition_basis FROM memories WHERE id=?", (new["id"],)).fetchone()[0], ACQUISITION_BASIS)
        with self.assertRaises(ValueError):
            self.store.capture("bad", acquisition_tokens=-1)
        self.assertTrue(self.store.add_provenance("old1", "file", "a.txt", source_revision="abc123"))
        self.assertEqual(self.store.provenance("old1")[-1]["source_revision"], "abc123")


class HistoryAndConsolidationTests(Base):
    def test_consolidation_chunks_are_disjoint_when_one_record_remains(self):
        old = time.time_ns() - 40 * 86_400_000_000_000
        ids = {self.store.capture(f"episode {i}", kind="episode", session_id="s", evidence=f"e{i}")["id"]
               for i in range(26)}
        with self.store._connect(write=True) as db:
            db.execute("UPDATE memories SET created_at=?, updated_at=? WHERE kind='episode'", (old, old))
        preview = self.store.consolidate(older_than_days=7)
        chunks = [group["ids"] for group in preview["groups"]]
        self.assertEqual(list(map(len, chunks)), [24, 2])
        self.assertFalse(set(chunks[0]) & set(chunks[1]))
        self.assertEqual(set(chunks[0] + chunks[1]), ids)
        result = self.store.consolidate(older_than_days=7, apply=True)
        self.assertEqual(result["pruned"], 26)
        self.assertEqual(len(result["digests"]), 2)
        self.assertEqual(self.store.consolidate(older_than_days=7, apply=True)["pruned"], 0)

    def test_history_is_bounded_and_purged_with_record(self):
        item = self.store.capture("v0")
        for i in range(1, 26):
            self.store.edit(item["id"], f"v{i}")
        revs = self.store.history(item["id"])
        self.assertEqual(len(revs), 20)
        self.store.delete(item["id"])
        self.assertEqual(self.store.history(item["id"]), [])

    def test_prune_and_consolidate_purge_revisions_and_restore_roundtrip(self):
        item = self.store.capture('old v0')
        self.store.edit(item['id'], 'old v1')
        self.assertEqual(self.store.restore(item['id'], 1)['text'], 'old v0')
        with self.store._connect(write=True) as db:
            db.execute('UPDATE memories SET updated_at=1')
        self.assertEqual(self.store.prune(older_than_days=7, apply=True)['deleted'], 1)
        self.assertEqual(self.store.history(item['id']), [])
        with self.store._connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM memory_revisions').fetchone()[0], 0)

    def test_history_redacts_on_output(self):
        item = self.store.capture("first")
        self.store.edit(item["id"], "second")
        with self.store._connect(write=True) as db:
            db.execute("UPDATE memory_revisions SET text='token password=hunter2-secret'")
        self.assertNotIn("hunter2", self.store.history(item["id"])[0]["text"])

    def test_consolidate_is_idempotent_and_prunes_after_write(self):
        old = time.time_ns() - 40 * 86_400_000_000_000
        ids = [self.store.capture(f"episode {i}", kind="episode", session_id="s", evidence=f"e{i}")["id"]
               for i in range(3)]
        self.store.capture("keep me", kind="note")
        with self.store._connect(write=True) as db:
            db.execute("UPDATE memories SET created_at=?, updated_at=? WHERE kind='episode'", (old, old))
        preview = self.store.consolidate(older_than_days=7)
        self.assertEqual(len(self.store.export()), 4)
        self.assertEqual(preview["groups"][0]["count"], 3)
        done = self.store.consolidate(older_than_days=7, apply=True)
        self.assertEqual(done["pruned"], 3)
        kinds = sorted(r["kind"] for r in self.store.export())
        self.assertEqual(kinds, ["digest", "note"])
        digest = [r for r in self.store.export() if r["kind"] == "digest"][0]
        self.assertTrue(all(i in digest["evidence"] for i in ids))
        self.assertIn("cannot be recovered", digest["text"])
        again = self.store.consolidate(older_than_days=7, apply=True)
        self.assertEqual((again["digests"], again["pruned"]), ([], 0))
        # tombstones: the pruned episodes cannot be re-captured
        self.assertIsNone(self.store.capture("episode 0", kind="episode", session_id="s", evidence="e0"))

    def test_consolidate_rolls_back_when_digest_fails(self):
        old = time.time_ns() - 40 * 86_400_000_000_000
        for i in range(2):
            self.store.capture(f"ep {i}", kind="episode", session_id="s", evidence="e")
        with self.store._connect(write=True) as db:
            db.execute("UPDATE memories SET created_at=?, updated_at=?", (old, old))
        original = self.store._insert
        self.store._insert = lambda db, p: None
        with self.assertRaises(Exception):
            self.store.consolidate(older_than_days=7, apply=True)
        self.store._insert = original
        self.assertEqual(len(self.store.export()), 2)


class FileMemoryTests(Base):
    def test_file_context_previews_labels_and_dedupes(self):
        env = self.env
        target = self.root / "ws" / "src" / "a.py"
        target.parent.mkdir()
        target.write_text("x")
        rec = self.store.capture("a.py parses config <private>token=abc</private> carefully",
                                 files=[{"path": "src/a.py", "hash": "deadbeefcafe"}])
        self.store.capture("unlinked note")
        text = file_context(str(self.root / "ws"), "src/a.py", "deadbeefcafe", "sess", env=env)
        self.assertIn("HISTORICAL", text)
        self.assertIn(rec["id"], text)
        self.assertIn("recorded at this file revision", text)
        self.assertNotIn("abc", text)
        self.assertNotIn("unlinked", text)
        self.assertIsNone(file_context(str(self.root / "ws"), "src/a.py", "deadbeefcafe", "sess", env=env))
        changed = file_context(str(self.root / "ws"), "src/a.py", "0123456789ab", "sess", env=env)
        self.assertIn("file changed since recorded", changed)
        self.assertIsNone(file_context(str(self.root / "ws"), "src/none.py", "r", "s2", env=env))
        self.assertIsNone(file_context(str(self.root / "ws"), "../outside.py", "r", "s2", env=env))
        cost = memory_files.injection_cost(changed, 20_000)
        self.assertTrue(cost["cheaper_than_read"])
        self.assertIsNone(memory_files.injection_cost(changed, None)["cheaper_than_read"])

    def test_missing_store_is_none_and_not_created(self):
        self.assertIsNone(file_context(str(self.root / "ws"), "a.py", "r", "s", env=self.env))
        self.assertFalse((self.root / "state" / "memory").exists())

    def test_file_links_follow_deletion_and_workspace(self):
        rec = self.store.capture("note", files=["a.py"])
        self.store.delete(rec["id"])
        self.assertIsNone(file_context(str(self.root / "ws"), "a.py", "r", "s", env=self.env))
        with self.assertRaises(ValueError):
            self.store.capture("bad", files=["../x.py"])


class PrivateNoStoreAuditTests(Base):
    def test_private_text_never_reaches_any_memory_table(self):
        s = self.store
        with self.assertRaises(ValueError):
            s.capture("<private>only secret</private>")
        rec = s.capture("visible <private>SECRETA</private> tail <PRIVATE>SECRETB", evidence="e <private>SECRETC</private>",
                        source_revision="r<private>SECRETD</private>1")
        s.edit(rec["id"], "edited <private>SECRETE</private> ok")
        s.add_provenance(rec["id"], "file", "ref <private>SECRETF</private>")
        s.set_claim(rec["id"], "topic<private>SECRETG</private>", "val<private>SECRETH</private>")
        s.capture("x1 note", files=[{"path": "a<private>SECRETI</private>.py"}])
        from runtime.memory_ingest import ingest_batch
        ingest_batch(s, "st", [{"event_id": "e<private>SECRETJ</private>1", "text": "ev <private>SECRETK</private> text"}])
        with s._connect() as db:
            dump = " ".join(str(v) for t in [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                            for row in db.execute(f"SELECT * FROM {t}") for v in tuple(row))
        self.assertNotRegex(dump, "SECRET[A-K]")
        self.assertIn("visible", dump)
        self.assertNotIn("SECRETB", dump)  # unclosed region dropped, visible prefix kept


if __name__ == "__main__":
    unittest.main()
