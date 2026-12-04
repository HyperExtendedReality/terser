import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from runtime import edit_journal as ej


class Crash(BaseException):
    """Simulates process death: not caught by apply()'s rollback."""


class JournalTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)
        self.base = self.root / "journal"
        self.a = self.root / "a.txt"
        self.b = self.root / "b.txt"
        self.c = self.root / "c.txt"  # to be created
        self.a.write_bytes(b"A0\n")
        self.b.write_bytes(b"B0\n")
        self.j = ej.EditJournal(self.base, durable=False)

    def tearDown(self):
        self._t.cleanup()

    def tx(self, **kw):
        return self.j.prepare([(self.a, "A0\n", "A1\n", None), (self.b, "B0\n", "B1\n", None),
                               (self.c, None, "C1\n", None)], root=self.root, **kw)

    def test_success_commits_and_cleans(self):
        rep = self.tx().apply()
        self.assertTrue(rep.ok)
        self.assertEqual((self.a.read_text(), self.b.read_text(), self.c.read_text()), ("A1\n", "B1\n", "C1\n"))
        self.assertEqual(list(self.base.iterdir()), [])

    def test_stale_expected_revision_refused_before_any_write(self):
        stale = hashlib.sha256(b"old").hexdigest()
        with self.assertRaises(ej.JournalError):
            self.j.prepare([(self.a, "A0\n", "A1\n", None), (self.b, "B0\n", "B1\n", stale)], root=self.root)
        self.assertEqual(self.a.read_text(), "A0\n")
        self.assertEqual(list(self.base.iterdir()), [])

    def test_failure_mid_batch_rolls_back(self):
        calls = []

        def write(p, text):
            calls.append(p.name)
            if p == self.b:
                raise OSError("disk full")
            ej._atomic_write_bytes(p, text.encode())
        with self.assertRaises(ej.ApplyFailed) as cm:
            self.tx().apply(write)
        self.assertFalse(cm.exception.report.incomplete_rollback)
        self.assertEqual((self.a.read_text(), self.b.read_text(), self.c.exists()), ("A0\n", "B0\n", False))

    def test_cancellation_between_files_rolls_back(self):
        n = {"i": 0}

        def cancelled():
            n["i"] += 1
            return n["i"] > 1
        with self.assertRaises(ej.ApplyFailed) as cm:
            self.tx().apply(cancelled=cancelled)
        self.assertIn("cancelled", cm.exception.report.reason)
        self.assertEqual(self.a.read_text(), "A0\n")

    def test_concurrent_modification_detected_and_reported_incomplete(self):
        def write(p, text):
            if p == self.b:
                self.a.write_text("third-party\n")  # clobbers an already-applied file
                raise OSError("boom")
            ej._atomic_write_bytes(p, text.encode())
        with self.assertRaises(ej.ApplyFailed) as cm:
            self.tx().apply(write)
        rep = cm.exception.report
        self.assertTrue(rep.incomplete_rollback)
        self.assertEqual(rep.unresolved, ["a.txt"])
        self.assertEqual(self.a.read_text(), "third-party\n")  # never overwritten
        self.assertIn("Rollback incomplete", rep.message())
        self.assertTrue(any(self.base.iterdir()))  # backups kept

    def test_file_changed_after_prepare_aborts(self):
        tx = self.tx()
        self.b.write_text("edited elsewhere\n")
        with self.assertRaises(ej.ApplyFailed):
            tx.apply()
        self.assertEqual((self.a.read_text(), self.b.read_text()), ("A0\n", "edited elsewhere\n"))

    def test_crash_then_recover(self):
        def write(p, text):
            if p == self.b:
                raise Crash()
            ej._atomic_write_bytes(p, text.encode())
        tx = self.tx()
        with self.assertRaises(Crash):
            tx.apply(write)
        self.assertEqual(self.a.read_text(), "A1\n")  # partial state visible, as after a real crash
        # live owner (this process) is skipped
        self.assertEqual(ej.recover(self.base)[0].get("skipped"), "owner process is still running")
        self.assertEqual(self.a.read_text(), "A1\n")
        rep = ej.recover(self.base, include_live=True)[0]
        self.assertEqual(rep["state"], "rolled_back")
        self.assertEqual((self.a.read_text(), self.b.read_text(), self.c.exists()), ("A0\n", "B0\n", False))
        self.assertEqual(list(self.base.iterdir()), [])

    def test_dead_owner_recovered_and_conflict_unresolved(self):
        tx = self.tx()
        tx.apply(lambda p, t: (_ for _ in ()).throw(Crash()) if p == self.b else ej._atomic_write_bytes(p, t.encode())) \
            if False else None
        # emulate crash: write a, mark applying, owner pid dead
        ej._atomic_write_bytes(self.a, b"A1\n")
        tx.manifest["state"] = "applying"
        tx.manifest["pid"] = 2 ** 22 + 12345
        tx._save()
        self.b.write_text("third-party\n")
        tx.manifest["entries"][1]["status"] = "applying"
        tx._save()
        rep = ej.recover(self.base)[0]
        self.assertEqual(rep["rolled_back"], ["a.txt"])
        self.assertEqual(rep["unresolved"], ["b.txt"])
        self.assertEqual(self.a.read_text(), "A0\n")
        self.assertEqual(self.b.read_text(), "third-party\n")
        self.assertTrue(rep["incomplete_rollback"])
        self.assertEqual(json.loads((next(self.base.iterdir()) / "manifest.json").read_text())["state"], "rollback_incomplete")

    def test_prune_only_finished(self):
        self.tx().apply(keep=True)
        self.assertEqual(ej.prune(self.base, max_age_seconds=-1), 1)


if __name__ == "__main__":
    unittest.main()
