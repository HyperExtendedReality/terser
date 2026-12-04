import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from runtime import context_sandbox as sb
from runtime.sqlite_store import spool_write


class ResumableIngestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {"TERSER_HOME": str(Path(self.tmp.name) / "state")}
        self.sdir = sb._sandbox_spool_dir(self.env)

    def tearDown(self):
        self.tmp.cleanup()

    def _events(self, conn):
        return conn.execute("SELECT COUNT(*) FROM session_events").fetchone()[0]

    def test_replayed_event_is_not_duplicated_but_equal_text_events_are_kept(self):
        item = {"op": "event", "eid": "e1", "sid": "s", "ws": "w", "kind": "edit", "sum": "same text", "ts": time.time()}
        spool_write(self.sdir, item)
        with closing(sb._connect(self.env)) as conn:
            self.assertEqual(sb._drain_sandbox_spool(conn, self.env), 1)
        # Simulate crash after commit but before claim removal: the same identity returns.
        spool_write(self.sdir, item)
        spool_write(self.sdir, dict(item, eid="e2"))  # distinct legitimate event, same text
        with closing(sb._connect(self.env)) as conn:
            sb._drain_sandbox_spool(conn, self.env)
            self.assertEqual(self._events(conn), 2)

    def test_corrupt_spool_item_does_not_block_later_items(self):
        self.sdir.mkdir(parents=True)
        (self.sdir / "0000_bad.json").write_text("{not json", encoding="utf-8")
        spool_write(self.sdir, {"op": "event", "eid": "e9", "sid": "s", "ws": "w", "kind": "edit", "sum": "ok", "ts": time.time()})
        with closing(sb._connect(self.env)) as conn:
            sb._drain_sandbox_spool(conn, self.env)
            self.assertEqual(self._events(conn), 1)
        self.assertTrue(list(self.sdir.glob("*.corrupt")))
        self.assertFalse(list(self.sdir.glob("*.json")))

    def test_blob_replay_is_idempotent(self):
        aid = sb.store_output("line one\nline two\n", command="echo", env=self.env, session_id="s", workspace="w")
        self.assertTrue(aid)
        spool_write(self.sdir, {"op": "blob", "aid": aid, "cmd": "echo", "text": "line one\nline two\n", "ts": time.time(), "sess": "s"})
        with closing(sb._connect(self.env)) as conn:
            before = conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
            sb._drain_sandbox_spool(conn, self.env)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], before)


if __name__ == "__main__":
    unittest.main()
