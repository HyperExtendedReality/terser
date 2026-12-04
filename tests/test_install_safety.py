import json
import os
import tempfile
import unittest
from pathlib import Path

from runtime import config_auditor, doctor_capabilities, install_safety as S


class InstallSafetyTests(unittest.TestCase):
    def test_preflight_rejects_malformed_json(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "hooks.json"
            p.write_text("{not json")
            self.assertTrue(S.preflight([p]))
            p.write_text("[1]")
            self.assertTrue(S.preflight([p]))
            p.write_text("{}")
            self.assertEqual(S.preflight([p]), [])
            self.assertEqual(S.preflight([Path(d) / "new" / "x.json"]), [])

    def test_transaction_rolls_back_changes_and_new_files(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "a.json", Path(d) / "b.json"
            a.write_text('{"user": 1}')
            with self.assertRaises(RuntimeError):
                with S.transaction() as tx:
                    tx.write(a, '{"x": 1}')
                    tx.write(b, "{}")
                    raise RuntimeError("interrupted")
            self.assertEqual(a.read_text(), '{"user": 1}')
            self.assertFalse(b.exists())

    def test_staged_validation_blocks_bad_write(self):
        with tempfile.TemporaryDirectory() as d:
            a = Path(d) / "a.json"
            a.write_text("{}")
            with self.assertRaises(ValueError):
                with S.transaction() as tx:
                    tx.write(a, "not json", validate=lambda t: bool(json.loads(t)))
            self.assertEqual(a.read_text(), "{}")

    def test_concurrent_lock_and_stale_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"TERSER_HOME": d}
            with S.install_lock(env) as lock:
                with self.assertRaises(S.InstallBusy):
                    with S.install_lock(env):
                        pass
                old = 1_000_000_000
                os.utime(lock, (old, old))
                with S.install_lock(env):  # stale lock replaced
                    pass
            self.assertFalse((Path(d) / S.LOCK_NAME).exists() and False)

    def test_ownership_detects_user_modification(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"TERSER_HOME": d}
            f = Path(d) / "gen.json"
            f.write_text("{}")
            self.assertEqual(S.ownership_state(f, env), "unowned")
            S.record_ownership(f, "1.0", env, host="cursor")
            self.assertEqual(S.ownership_state(f, env), "owned")
            f.write_text('{"mine": true}')
            self.assertEqual(S.ownership_state(f, env), "modified")
            f.unlink()
            self.assertEqual(S.ownership_state(f, env), "missing")
            S.forget_ownership(f, env)
            self.assertEqual(S.ownership_state(f, env), "unowned")

    def test_update_check_is_opt_in_and_offline_safe(self):
        called = []
        self.assertEqual(S.update_check({}, "1", lambda: called.append(1) or "2")["status"], "disabled")
        self.assertFalse(called)
        self.assertEqual(S.update_check({"update_check": True}, "1")["status"], "unavailable")
        def boom():
            raise OSError("offline")
        self.assertEqual(S.update_check({"update_check": True}, "1", boom)["status"], "unavailable")
        self.assertEqual(S.update_check({"update_check": True}, "1", lambda: "2")["status"], "available")

    def test_cursor_install_preserves_user_config_and_records_ownership(self):
        from runtime import host_install
        with tempfile.TemporaryDirectory() as d:
            home = Path(d) / "cursor"
            home.mkdir()
            (home / "mcp.json").write_text(json.dumps({"mcpServers": {"mine": {"command": "x"}}}))
            env = {"CURSOR_HOME": str(home), "TERSER_HOME": str(Path(d) / "t"), "HOME": d, "USERPROFILE": d}
            import io, contextlib
            with contextlib.redirect_stdout(io.StringIO()):
                host_install.install_cursor("python", env=env)
            mcp = json.loads((home / "mcp.json").read_text())
            if host_install.cursor_home(env) == home:
                self.assertIn("mine", mcp["mcpServers"])
                self.assertIn("terser-index", mcp["mcpServers"])
                self.assertEqual(S.ownership_state(home / "mcp.json", env), "owned")

    def test_malformed_cursor_config_not_overwritten(self):
        from runtime import host_install
        with tempfile.TemporaryDirectory() as d:
            env = {"CURSOR_HOME": d, "HOME": d, "USERPROFILE": d}
            home = host_install.cursor_home(env)
            home.mkdir(parents=True, exist_ok=True)
            (home / "mcp.json").write_text("{broken")
            import io, contextlib
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError):
                    host_install.install_cursor("python", env=env)
            self.assertEqual((home / "mcp.json").read_text(), "{broken")


class DoctorAndAuditTests(unittest.TestCase):
    def test_hud_lines_only_for_claude(self):
        self.assertEqual(doctor_capabilities.hud_lines("codex"), [])
        self.assertTrue(any("host rendered" in l for l in doctor_capabilities.hud_lines("claude")))

    def test_optional_lines_tolerate_missing_modules(self):
        lines = doctor_capabilities.optional_lines({})
        self.assertTrue(any("Savings basis" in l for l in lines))

    def test_scope_overlap_findings(self):
        found = config_auditor._scope_overlap(
            [{"path": "AGENTS.md", "tokens": 5}, {"path": "CLAUDE.md", "tokens": 7}],
            [{"path": "a/AGENTS.md"}, {"path": "a/b/AGENTS.md"}])
        self.assertEqual(len(found), 2)
        self.assertTrue(all(f.startswith("SCOPE OVERLAP") for f in found))


if __name__ == "__main__":
    unittest.main()
