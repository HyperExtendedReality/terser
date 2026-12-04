import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from runtime import context_sandbox as sandbox


class ArchiveSearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {"TERSER_HOME": str(Path(self.tmp.name) / "state")}
        self.ws = str(Path(self.tmp.name) / "one")
        self.other = str(Path(self.tmp.name) / "two")

    def tearDown(self):
        self.tmp.cleanup()

    def store(self, text, sid, ws=None, command="build"):
        return sandbox.store_output(text, command=command, session_id=sid, workspace=ws or self.ws, env=self.env)

    def search(self, query="needle", **kw):
        return sandbox.search_archives(query, workspace=self.ws, env=self.env, **kw)

    def test_workspace_session_source_and_shared_content(self):
        a = self.store("needle same content", "first")
        self.assertEqual(a, self.store("needle same content", "second", self.other, "test"))
        self.store("needle visible second", "second", command="test")
        results = self.search()["results"]
        self.assertEqual({r["session_id"] for r in results}, {"first", "second"})
        self.assertEqual(len(self.search(session_id="first")["results"]), 1)
        self.assertEqual(len(self.search(source="test")["results"]), 1)
        self.assertEqual(len(sandbox.search_archives("needle", workspace=self.other, env=self.env)["results"]), 1)
        sandbox.purge_archives(session_id="first", env=self.env)
        self.assertEqual(len(self.search()["results"]), 1)
        self.assertEqual(len(sandbox.search_archives("needle", workspace=self.other, env=self.env)["results"]), 1)

    def test_pagination_snapshot_invalidation_and_redaction(self):
        self.store("needle one token=abcdefghijklmnopqrstuvxyz123456", "a")
        self.store("needle two", "b")
        first = self.search(limit=1)
        self.assertTrue(first["next_cursor"])
        self.assertNotIn("abcdefghijklmnopqrstuvxyz123456", str(first))
        second = self.search(limit=1, cursor=first["next_cursor"])
        self.assertEqual(len(second["results"]), 1)
        self.assertNotEqual(first["results"][0]["archive_id"], second["results"][0]["archive_id"])
        self.store("needle three", "c")
        self.assertIn("error", self.search(limit=1, cursor=first["next_cursor"]))

    def test_legacy_expired_and_deleted_entries_excluded(self):
        aid = self.store("needle legacy", "a")
        with closing(sandbox._connect(self.env)) as conn, conn:
            conn.execute("DELETE FROM archive_occurrences WHERE blob_id=?", (aid,))
        self.assertEqual(self.search()["results"], [])
        aid = self.store("needle expired", "b")
        with closing(sandbox._connect(self.env)) as conn, conn:
            conn.execute("UPDATE archive_occurrences SET created_at=? WHERE blob_id=?", (time.time() - sandbox._TTL_SECONDS - 1, aid))
        self.assertEqual(self.search()["results"], [])
        aid = self.store("needle delete", "c")
        sandbox.purge_archives(archive_id=aid, env=self.env)
        self.assertEqual(self.search()["results"], [])

    def test_invalid_requests_and_bounded_unicode(self):
        self.assertIn("error", self.search(cursor="bad!"))
        self.assertIn("error", self.search(limit=0))
        self.store("needle " + "界" * 3000, "a")
        hit = self.search()["results"][0]
        self.assertLessEqual(len(hit["excerpt"].encode()), 1200)
        self.assertTrue(hit["excerpt_truncated"])


if __name__ == "__main__":
    unittest.main()
