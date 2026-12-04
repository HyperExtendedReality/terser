import tempfile
import time
import unittest
from pathlib import Path

from runtime.memory import MemoryStore


class AuthorityReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / "workspace").mkdir()
        self.store = MemoryStore(str(root / "workspace"), {"TERSER_HOME": str(root / "state")})

    def record(self, text, kind, source="file"):
        mid = self.store.capture(text)["id"]
        self.store.authority("declare", mid, record_type=kind, source_type="config", source_ref=source,
                             source_revision="1", actor="agent", resource="prod", action="deploy")
        self.store.authority("promote", mid, promoted_by="user")
        return mid

    def test_stale_restriction_prevents_permission(self):
        self.record("allow", "permission", "allow")
        self.record("deny", "prohibition", "deny")
        self.store.authority("refresh", "deny", current_revision="2")
        result = self.store.authority("check", actor="agent", resource="prod", action="deploy")
        self.assertEqual(result["decision"], "unknown")
        self.assertTrue(any("stale" in message for message in result["missing"]))

    def test_correct_temporal_fields_and_invalid_interval(self):
        mid = self.record("allow", "permission")
        now = time.time_ns()
        result = self.store.authority("correct", mid, effective_from_ns=now, expires_at_ns=now + 100)
        self.assertEqual(result["effective_from"], now)
        self.assertEqual(result["expires_at"], now + 100)
        with self.assertRaises(ValueError):
            self.store.authority("correct", mid, effective_from_ns=now + 200)
        self.assertEqual(self.store.authority("inspect", mid)["effective_from"], now)
        self.assertEqual(self.store.authority("correct", mid, source_ref="")["source_ref"], "")

    def test_explain_honors_effective_time(self):
        mid = self.record("allow", "permission")
        self.store.authority("correct", mid, expires_at_ns=time.time_ns() - 1)
        self.store.authority("promote", mid, promoted_by="user")
        self.assertIn("expired", self.store.authority("explain", mid)["why"][0])

    def test_long_scope_cannot_match_by_truncation(self):
        mid = self.record("allow", "permission")
        self.store.authority("correct", mid, resource="a" * 256)
        self.store.authority("promote", mid, promoted_by="user")
        result = self.store.authority("check", actor="agent", resource="a" * 256 + "b", action="deploy")
        self.assertEqual(result["decision"], "unknown")
        self.assertTrue(any("check failed closed" in message for message in result["missing"]))
        with self.assertRaises(ValueError):
            self.store.authority("correct", mid, resource="a" * 257)


if __name__ == "__main__":
    unittest.main()
