import sqlite3
import unittest
from unittest.mock import patch

from runtime import sqlite_store


class _Result:
    def __init__(self, value):
        self.value = value

    def fetchone(self):
        return (self.value,)


class _Connection:
    def __init__(self, failures=0, code=sqlite3.SQLITE_BUSY):
        self.failures = failures
        self.code = code
        self.commands = []

    def execute(self, statement):
        self.commands.append(statement)
        if statement == "PRAGMA journal_mode" and self.failures:
            self.failures -= 1
            exc = sqlite3.OperationalError("database is locked")
            exc.sqlite_errorcode = self.code
            raise exc
        return _Result("DELETE")


class SQLiteWriterLockingTests(unittest.TestCase):
    def test_transient_journal_lock_is_retried_and_timeout_restored(self):
        conn = _Connection(failures=2)
        with patch.object(sqlite_store, "journal_mode", return_value="DELETE"):
            sqlite_store.configure_writer(conn, busy_ms=250)
        self.assertEqual(conn.commands.count("PRAGMA journal_mode"), 3)
        self.assertIn("PRAGMA busy_timeout=250", conn.commands)
        self.assertIn("PRAGMA synchronous=NORMAL", conn.commands)

    def test_non_lock_errors_are_not_retried_or_ignored(self):
        conn = _Connection(failures=1, code=sqlite3.SQLITE_ERROR)
        with self.assertRaises(sqlite3.OperationalError):
            sqlite_store.configure_writer(conn, busy_ms=50)
        self.assertEqual(conn.commands.count("PRAGMA journal_mode"), 1)
        self.assertEqual(conn.commands[-1], "PRAGMA busy_timeout=50")
        self.assertNotIn("PRAGMA synchronous=NORMAL", conn.commands)

    def test_unavailable_safe_mode_fails_closed(self):
        conn = _Connection()
        with patch.object(sqlite_store, "journal_mode", return_value="WAL"):
            with self.assertRaisesRegex(sqlite3.OperationalError, "Could not select"):
                sqlite_store.configure_writer(conn, busy_ms=50)
        self.assertNotIn("PRAGMA synchronous=NORMAL", conn.commands)

    def test_persistent_lock_gives_up_and_restores_timeout(self):
        conn = _Connection(failures=1000)
        with self.assertRaises(sqlite3.OperationalError):
            sqlite_store.configure_writer(conn, busy_ms=50)
        self.assertGreater(conn.commands.count("PRAGMA journal_mode"), 1)
        self.assertEqual(conn.commands[-1], "PRAGMA busy_timeout=50")


if __name__ == "__main__":
    unittest.main()
