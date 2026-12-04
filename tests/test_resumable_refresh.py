import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from runtime import index_queue, memory_ingest
from runtime.memory import MemoryStore

ROOT = str(Path(__file__).resolve().parents[1])

CHILD = """
import os, sys
sys.path.insert(0, {root!r})
from runtime import memory_ingest
from runtime.memory import MemoryStore
store = MemoryStore(sys.argv[2], {{"TERSER_HOME": sys.argv[1]}})
def items():
    for i in range(25):
        if i == 17:
            os._exit(9)  # killed mid-stream; batch 0-9 committed, 10-16 never flushed
        yield i, {{"event_id": f"e{{i}}", "text": "identical text", "source": "t"}}
memory_ingest.ingest_stream(store, "stream", items(), batch_size=10)
"""


class MemoryIngestResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = str(Path(self.tmp.name) / "state")
        self.ws = Path(self.tmp.name) / "ws"
        self.ws.mkdir()
        self.store = MemoryStore(str(self.ws), {"TERSER_HOME": self.home})

    def count(self):
        with self.store._connect() as db:
            return db.execute("SELECT COUNT(*) FROM memory_ingest_events").fetchone()[0]

    def test_process_killed_mid_stream_resumes_exactly_once(self):
        proc = subprocess.run([sys.executable, "-c", CHILD.format(root=ROOT), self.home, str(self.ws)], timeout=120)
        self.assertEqual(proc.returncode, 9)
        self.assertEqual(memory_ingest.checkpoint(self.store, "stream"), {"position": "9", "status": "ok"})
        self.assertEqual(self.count(), 10)
        events = [(i, {"event_id": f"e{i}", "text": "identical text", "source": "t"}) for i in range(25)]
        result = memory_ingest.ingest_stream(self.store, "stream", iter(events), batch_size=10)
        self.assertEqual(result["resumed_from"], 9)
        self.assertEqual(result["stored"], 15)
        self.assertEqual(self.count(), 25)
        again = memory_ingest.ingest_stream(self.store, "stream", iter(events), batch_size=10)
        self.assertEqual((again["stored"], again["replayed"]), (0, 0))  # fully past the checkpoint

    def test_lost_checkpoint_replays_without_duplicates(self):
        events = [{"event_id": f"e{i}", "text": "same", "source": "t"} for i in range(6)]
        memory_ingest.ingest_batch(self.store, "s", events, position="5")
        with self.store._connect(write=True) as db:
            db.execute("DELETE FROM memory_checkpoints")
        result = memory_ingest.ingest_batch(self.store, "s", events, position="5")
        self.assertEqual((result["stored"], result["replayed"]), (0, 6))


class IndexRefreshResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "dirty"

    def drain(self, token, reindex):
        return index_queue.drain(self.dir, "repo", token, reindex, interval=0.01, idle_timeout=0)

    def test_crash_during_reindex_keeps_dirty_paths_and_new_worker_resumes(self):
        paths = [Path("a.py"), Path("b.py")]
        token = index_queue.enqueue(self.dir, "repo", paths)

        def crash(repo, batch):
            raise KeyboardInterrupt  # simulates the worker dying mid-refresh

        with self.assertRaises(KeyboardInterrupt):
            self.drain(token, crash)
        self.assertEqual(index_queue.status(self.dir, "repo")["pending"], 2)
        self.assertFalse(index_queue.status(self.dir, "repo")["worker_running"])  # lease released

        token2 = index_queue.enqueue(self.dir, "repo", ())
        self.assertIsNotNone(token2)
        seen = []
        self.assertTrue(self.drain(token2, lambda repo, batch: (seen.extend(batch), set(batch))[1]))
        self.assertEqual(sorted(seen), ["a.py", "b.py"])
        self.assertEqual(index_queue.status(self.dir, "repo")["pending"], 0)

    def test_expired_lease_from_killed_worker_is_taken_over(self):
        index_queue.enqueue(self.dir, "repo", [Path("a.py")])
        import sqlite3
        from contextlib import closing
        with closing(index_queue._connect(self.dir, "repo")) as conn, conn:
            conn.execute("UPDATE worker SET expires = ?", (time.time() - 1,))
        token = index_queue.enqueue(self.dir, "repo", ())
        self.assertIsNotNone(token)
        self.assertTrue(self.drain(token, lambda repo, batch: set(batch)))
        self.assertEqual(index_queue.status(self.dir, "repo")["pending"], 0)

    def test_edit_during_reindex_is_not_lost(self):
        token = index_queue.enqueue(self.dir, "repo", [Path("a.py")])

        fired = []

        def reindex(repo, batch):
            if not fired:
                fired.append(1)
                index_queue.enqueue(self.dir, "repo", [Path("a.py")])  # newer version of the same path
                return set(batch)
            return set(batch)

        self.drain(token, reindex)
        # First pass indexed the stale version only; the newer version was re-run, not lost.
        self.assertEqual(len(fired), 1)
        self.assertEqual(index_queue.status(self.dir, "repo")["pending"], 0)


if __name__ == "__main__":
    unittest.main()
