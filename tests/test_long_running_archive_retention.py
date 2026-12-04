import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from runtime import archive_recovery as rec
from runtime import context_sandbox as sb
from runtime import savings_explain


class ArchiveRetentionAcrossRestartTests(unittest.TestCase):
    """Archived output must stay recoverable across restarts and be reported honestly after expiry."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {"TERSER_HOME": str(Path(self.tmp.name) / "state")}
        self.ws = str(Path(self.tmp.name) / "ws")

    def tearDown(self):
        self.tmp.cleanup()

    def test_recoverable_after_fresh_process_connection_then_expiry_is_reported(self):
        body = "\n".join(f"line {i} critical-evidence" for i in range(50))
        aid = sb.store_output(body, command="cmd", session_id="s", workspace=self.ws, env=self.env)
        epoch = sb.archive_epoch(self.env)
        # A fresh interpreter (server restart) can still expand the archive.
        import subprocess
        code = ("import sys,json;from runtime import context_sandbox as s;"
                f"r=s.expand_output({aid!r},start_line=1,end_line=3,env={self.env!r});print(r is not None)")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             cwd=str(Path(__file__).resolve().parents[1]), timeout=60)
        self.assertEqual(out.stdout.strip(), "True", out.stderr[-300:])
        comp = [{"id": "c1", "raw_tokens": 1000, "served_tokens": 50, "archive_id": aid}]
        self.assertEqual(savings_explain.explain([], comp, env=self.env)["recovery"]["recoverable"], 1)
        self.assertTrue(rec.reference_still_valid(aid, epoch, env=self.env))
        # Retention expiry: reference is invalidated, nothing is claimed recoverable.
        with closing(sb._connect(self.env)) as conn, conn:
            conn.execute("UPDATE archive_occurrences SET created_at=? WHERE blob_id=?", (time.time() - sb._TTL_SECONDS - 1, aid))
        sb.purge_archives(archive_id=aid, env=self.env)
        self.assertFalse(rec.reference_still_valid(aid, epoch, env=self.env))
        self.assertIsNone(sb.expand_output(aid, start_line=1, end_line=1, env=self.env))
        after = savings_explain.explain([], comp, env=self.env)["recovery"]
        self.assertEqual((after["recoverable"], after["not_recoverable"]), (0, 1))


if __name__ == "__main__":
    unittest.main()
