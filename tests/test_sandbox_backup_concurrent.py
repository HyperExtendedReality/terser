import gzip
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from runtime import context_sandbox, sandbox_backup


class ConcurrentWriteBackupTests(unittest.TestCase):
    def test_backup_during_writes_is_consistent_and_leaves_no_temp_files(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            home = Path(tmp) / "home"
            env = {"TERSER_HOME": str(home), "TERSER_SNAPSHOT_BIN": ""}
            with mock.patch.dict(os.environ, {"TERSER_HOME": str(home)}):
                conn = context_sandbox._connect(env)
                conn.execute("CREATE TABLE IF NOT EXISTS marker (v TEXT)")
                conn.commit()
                conn.close()
                db = context_sandbox._db_path(env)
                stop, errors = threading.Event(), []

                def writer():
                    try:
                        with closing(sqlite3.connect(db, timeout=30)) as c:
                            i = 0
                            while not stop.is_set():
                                c.execute("INSERT INTO marker VALUES (?)", (f"row{i}",))
                                c.commit()
                                i += 1
                    except Exception as exc:  # pragma: no cover - reported below
                        errors.append(exc)

                t = threading.Thread(target=writer)
                t.start()
                try:
                    results = [sandbox_backup.create(env, native=False) for _ in range(3)]
                finally:
                    stop.set()
                    t.join(10)
                self.assertEqual(errors, [])
                for res in results:
                    self.assertNotIn("error", res, res)
                    snap = Path(tmp) / f"{Path(res['path']).name}.db"
                    snap.write_bytes(gzip.decompress(Path(res["path"]).read_bytes()))
                    with closing(sqlite3.connect(snap)) as c:
                        self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                        self.assertGreaterEqual(c.execute("SELECT COUNT(*) FROM marker").fetchone()[0], 0)
                self.assertEqual([p for p in sandbox_backup.backup_dir(env).iterdir() if ".tmp" in p.name], [])


if __name__ == "__main__":
    unittest.main()
