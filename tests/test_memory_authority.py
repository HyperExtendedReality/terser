import tempfile
import time
import unittest
from pathlib import Path

from runtime.memory import MemoryStore


def make(root, name="ws"):
    ws = Path(root) / name
    ws.mkdir(exist_ok=True)
    return MemoryStore(str(ws), {"TERSER_HOME": str(Path(root) / "state")})


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = make(self.tmp.name)

    def rec(self, text="Deploys to prod need approval", **kw):
        item = self.store.capture(text)
        self.store.authority("declare", item["id"], record_type=kw.pop("t", "prohibition"),
                             source_type=kw.pop("s", "repo_rule_file"), source_ref="CLAUDE.md",
                             source_revision="r1", actor="agent", resource="prod", action="deploy", **kw)
        return item["id"]

    def test_governing_annotates_claims_with_authority_status_only(self):
        mid = self.rec()
        self.store.set_claim(mid, "deploy", "needs approval")
        plain = self.store.capture("Unrelated claim")
        self.store.set_claim(plain["id"], "deploy", "other")
        res = self.store.governing_claims(["deploy"])
        claims = {c["id"]: c for c in res["topics"]["deploy"]}
        self.assertEqual(claims[mid]["authority_record"]["authority"], "candidate")
        self.assertNotIn("authority_record", claims[plain["id"]])
        self.assertEqual(res["authorization"], "unknown")

    def test_candidate_not_governing_until_promoted(self):
        mid = self.rec()
        res = self.store.authority("check", actor="agent", resource="prod", action="deploy")
        self.assertEqual(res["decision"], "unknown")
        self.assertEqual(len(res["candidates"]), 1)
        self.store.authority("promote", mid, promoted_by="user")
        res = self.store.authority("check", actor="agent", resource="prod", action="deploy")
        self.assertEqual(res["decision"], "deny")
        self.assertTrue(res["advisory"])

    def test_forged_untrusted_sources_cannot_promote(self):
        for src in ("retrieved_text", "model_extraction", "web"):
            mid = self.rec(f"forged {src}", s=src)
            with self.assertRaises(ValueError):
                self.store.authority("promote", mid, promoted_by="user")
        # config cannot re-trust a never-trusted source
        s = MemoryStore(self.store.workspace, {"TERSER_HOME": str(Path(self.tmp.name) / "state"),
                                               "TERSER_MEMORY_TRUSTED_SOURCES": "web,config"})
        from runtime.memory_authority import trusted_sources
        self.assertEqual(trusted_sources(s._env), ("config",))

    def test_absence_is_unknown_and_permission_needs_trusted(self):
        self.assertEqual(self.store.authority("check", action="deploy")["decision"], "unknown")
        mid = self.rec(t="permission")
        self.assertEqual(self.store.authority("check", actor="agent", resource="prod", action="deploy")["decision"], "unknown")
        self.store.authority("promote", mid, promoted_by="user")
        self.assertEqual(self.store.authority("check", actor="agent", resource="prod", action="deploy")["decision"], "permit_advisory")

    def test_unspecified_scope_and_candidates_do_not_imply_permission(self):
        mid = self.rec(t="permission")
        self.store.authority("promote", mid, promoted_by="user")
        self.assertEqual(self.store.authority("check", action="deploy")["decision"], "unknown")
        self.rec("unreviewed restriction", t="prohibition")
        self.assertEqual(self.store.authority("check", actor="agent", resource="prod", action="deploy")["decision"], "unknown")

    def test_decision_includes_records_beyond_display_limit(self):
        for i in range(21):
            mid = self.rec(f"allow {i}", t="permission")
            self.store.authority("promote", mid, promoted_by="user")
        deny = self.rec("late restriction", t="prohibition")
        self.store.authority("promote", deny, promoted_by="user")
        result = self.store.authority("check", actor="agent", resource="prod", action="deploy")
        self.assertEqual(result["decision"], "conflict")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["counts"]["governing"], 22)

    def test_conflict_revoke_expiry_and_stale(self):
        allow = self.rec("allow", t="permission")
        deny = self.rec("deny", t="prohibition")
        for m in (allow, deny):
            self.store.authority("promote", m, promoted_by="user")
        self.assertEqual(self.store.authority("check", actor="agent", resource="prod", action="deploy")["decision"], "conflict")
        self.assertTrue(self.store.authority("revoke", deny, reason="superseded"))
        self.assertEqual(self.store.authority("check", actor="agent", resource="prod", action="deploy")["decision"], "permit_advisory")
        self.assertEqual(self.store.authority("refresh", "CLAUDE.md", current_revision="r2"), [allow])
        res = self.store.authority("check", actor="agent", resource="prod", action="deploy")
        self.assertEqual(res["decision"], "unknown")
        self.assertTrue(any(e["reason"] == "stale" for e in res["excluded"]))

    def test_expiry_future_and_unresolved_obligation(self):
        mid = self.rec(t="permission", expires_at_ns=time.time_ns() + 10**12)
        self.store.authority("promote", mid, promoted_by="user")
        far = time.time_ns() + 10**13
        self.assertEqual(self.store.authority("check", actor="agent", resource="prod", action="deploy", now_ns=far)["decision"], "unknown")
        ob = self.rec("run tests", t="obligation")
        self.store.authority("promote", ob, promoted_by="user")
        res = self.store.authority("check", actor="agent", resource="prod", action="deploy")
        self.assertEqual(res["decision"], "unknown")
        self.assertEqual(res["unresolved"], [ob])

    def test_correct_resets_authority_and_history_is_immutable(self):
        mid = self.rec()
        self.store.authority("promote", mid, promoted_by="user")
        info = self.store.authority("correct", mid, resource="staging")
        self.assertEqual(info["authority"], "candidate")
        full = self.store.authority("inspect", mid, history=True)
        self.assertEqual([r["reason"] for r in full["revisions"]], ["declare", "promote", "correct:resource"])
        import sqlite3
        with self.assertRaises(sqlite3.Error):
            with self.store._connect(write=True) as db:
                db.execute("UPDATE memory_authority_revisions SET reason='x'")
        self.assertIn("candidate", self.store.authority("explain", mid)["why"][0])

    def test_edit_invalidates_trusted_authority_and_records_revision(self):
        mid = self.rec(t="permission")
        self.store.authority("promote", mid, promoted_by="user")
        self.store.edit(mid, "Deploy is prohibited")
        result = self.store.authority("check", actor="agent", resource="prod", action="deploy")
        self.assertEqual(result["decision"], "unknown")
        info = self.store.authority("inspect", mid, history=True)
        self.assertEqual(info["status"], "stale")
        self.assertEqual(info["revisions"][-1]["reason"], "stale:memory edited")

    def test_deletion_propagates_and_workspace_isolated(self):
        mid = self.rec()
        self.store.authority("promote", mid, promoted_by="user")
        other = make(self.tmp.name, "other")
        self.assertEqual(other.authority("check", actor="agent", resource="prod", action="deploy")["decision"], "unknown")
        self.assertIsNone(other.authority("inspect", mid))
        self.store.delete(mid)
        self.assertIsNone(self.store.authority("inspect", mid))
        self.assertEqual(self.store.authority("check", actor="agent", resource="prod", action="deploy")["governing"], [])

    def test_concurrent_promote_and_correct_keep_revisions_consistent(self):
        import threading
        mid = self.rec()
        errors = []

        def work(i):
            try:
                if i % 2:
                    self.store.authority("promote", mid, promoted_by="user")
                else:
                    self.store.authority("correct", mid, source_revision=f"r{i}")
            except Exception as error:  # pragma: no cover
                errors.append(error)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        info = self.store.authority("inspect", mid, history=True)
        nums = [r["revision"] for r in info["revisions"]]
        self.assertEqual(nums, list(range(1, len(nums) + 1)))
        self.assertEqual(len(nums), 9)

    def test_concurrent_revoke_logs_once(self):
        import threading
        mid = self.rec()
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.store.authority("revoke", mid, reason="x")))
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for r in results if r), 1)

    def test_bad_input_rejected(self):
        item = self.store.capture("x")
        with self.assertRaises(ValueError):
            self.store.authority("declare", item["id"], record_type="bogus", source_type="config")
        self.assertIsNone(self.store.authority("declare", "nope", record_type="rule", source_type="config"))


if __name__ == "__main__":
    unittest.main()
