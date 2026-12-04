"""Installer lifecycle: interrupted upgrade, version mismatch, uninstall/reinstall, dirty dev checkout, offline."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runtime import host_install, install_safety as S


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name)
        self.home = self.d / "cursor"
        self.home.mkdir()
        self.env = {"CURSOR_HOME": str(self.home), "TERSER_HOME": str(self.d / "t"), "HOME": str(self.d),
                    "USERPROFILE": str(self.d)}
        self.hooks, self.mcp = host_install.cursor_home(self.env) / "hooks.json", host_install.cursor_home(self.env) / "mcp.json"
        self.hooks.parent.mkdir(parents=True, exist_ok=True)

    def install(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            host_install.install_cursor("python", env=self.env, **kw)
        return out.getvalue()

    def uninstall(self):
        with contextlib.redirect_stdout(io.StringIO()):
            host_install.uninstall_cursor(env=self.env)


class InterruptedUpgrade(Base):
    def test_killed_install_is_rolled_back_from_the_journal(self):
        self.mcp.write_text(json.dumps({"mcpServers": {"mine": {"command": "x"}}}), encoding="utf-8")
        original = self.mcp.read_bytes()
        script = (
            "import os,sys,json\n"
            "from pathlib import Path\n"
            "from runtime import install_safety as S\n"
            f"env={{'TERSER_HOME': {str(self.d / 't')!r}}}\n"
            f"j=S.journal_root(env)/'killed'\n"
            "tx=S.Transaction(j)\n"
            f"tx.write(Path({str(self.mcp)!r}), json.dumps({{'mcpServers': {{}}}}))\n"
            f"tx.write(Path({str(self.hooks)!r}), '{{}}')\n"
            "os._exit(9)\n"  # simulated crash: no rollback, no commit
        )
        root = str(Path(__file__).resolve().parent.parent)
        proc = subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 9, proc.stderr)
        self.assertNotEqual(self.mcp.read_bytes(), original)  # half-applied state on disk
        self.assertTrue(self.hooks.exists())
        reports = S.recover_interrupted(self.env)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["failed"], [])
        self.assertEqual(self.mcp.read_bytes(), original)
        self.assertFalse(self.hooks.exists())  # file that did not exist before is removed
        self.assertEqual(S.recover_interrupted(self.env), [])

    def test_install_recovers_a_previous_interrupted_run_first(self):
        self.mcp.write_text(json.dumps({"mcpServers": {"mine": {"command": "x"}}}), encoding="utf-8")
        original = self.mcp.read_bytes()
        j = S.journal_root(self.env) / "dead"
        tx = S.Transaction(j)
        tx.manifest_pid = 0
        tx.write(self.mcp, "{}")
        manifest = json.loads((j / "manifest.json").read_text())
        manifest["pid"] = 2 ** 22 + 12345  # a pid that is not running
        (j / "manifest.json").write_text(json.dumps(manifest))
        out = self.install()
        self.assertIn("Recovered an interrupted install", out)
        data = json.loads(self.mcp.read_text())
        self.assertIn("mine", data["mcpServers"])
        self.assertIn("terser-index", data["mcpServers"])
        self.assertEqual(S.recover_interrupted(self.env), [])
        self.assertNotEqual(original, b"")

    def test_live_writer_journal_is_left_alone(self):
        j = S.journal_root(self.env) / "live"
        tx = S.Transaction(j)
        tx.write(self.mcp, "{}")
        self.assertEqual(S.recover_interrupted(self.env), [])
        self.assertTrue((j / "manifest.json").exists())

    def test_failed_validation_rolls_back_and_cleans_journal_and_tmp(self):
        self.mcp.write_text('{"a": 1}', encoding="utf-8")
        j = S.journal_root(self.env) / "fail"
        with self.assertRaises(ValueError):
            with S.transaction(j) as tx:
                tx.write(self.mcp, '{"a": 2}')
                tx.write(self.hooks, "not json", validate=lambda t: bool(json.loads(t)))
        self.assertEqual(self.mcp.read_text(), '{"a": 1}')
        self.assertFalse(j.exists())
        self.assertFalse(list(self.home.rglob("*.terser-tmp")))

    def test_dead_pid_lock_is_taken_over_immediately(self):
        base = Path(self.env["TERSER_HOME"])
        base.mkdir(parents=True)
        (base / S.LOCK_NAME).write_text(str(2 ** 22 + 777))
        with S.install_lock(self.env):
            pass
        (base / S.LOCK_NAME).write_text(str(os.getpid()))
        with self.assertRaises(S.InstallBusy):
            with S.install_lock(self.env):
                pass


class VersionMismatch(Base):
    def test_upgrade_downgrade_same_and_unknown(self):
        self.install()
        from runtime import __version__ as cur
        self.assertEqual(S.version_state(self.mcp, cur, self.env), "same")
        self.assertEqual(S.version_state(self.mcp, "99.0.0", self.env), "upgrade")
        self.assertEqual(S.version_state(self.mcp, "0.0.1", self.env), "downgrade")
        self.assertEqual(S.version_state(self.mcp, "garbage", self.env), "unknown")
        self.assertEqual(S.version_state(self.d / "other.json", cur, self.env), "fresh")

    def test_installing_older_over_newer_notifies_and_keeps_user_config(self):
        self.mcp.write_text(json.dumps({"mcpServers": {"mine": {"command": "x"}}}), encoding="utf-8")
        with mock.patch("runtime.__version__", "9.9.9"):
            self.install()
        out = self.install()  # real (older) version over the recorded newer one
        self.assertIn("newer Terser", out)
        self.assertIn("mine", json.loads(self.mcp.read_text())["mcpServers"])

    def test_user_edit_is_reported_and_preserved(self):
        self.install()
        doc = json.loads(self.mcp.read_text())
        doc["mcpServers"]["user-added"] = {"command": "y"}
        self.mcp.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(S.ownership_state(self.mcp, self.env), "modified")
        out = self.install()
        self.assertIn("edited since Terser wrote it", out)
        self.assertIn("user-added", json.loads(self.mcp.read_text())["mcpServers"])


class UninstallReinstall(Base):
    def test_uninstall_removes_only_terser_entries_and_ownership_then_reinstall(self):
        self.mcp.write_text(json.dumps({"mcpServers": {"mine": {"command": "x"}}, "other": True}), encoding="utf-8")
        self.hooks.write_text(json.dumps({"version": 1, "hooks": {"stop": [{"command": "mine-hook"}]}}), encoding="utf-8")
        self.install()
        self.assertEqual(S.ownership_state(self.mcp, self.env), "owned")
        self.uninstall()
        mcp = json.loads(self.mcp.read_text())
        self.assertEqual(mcp["mcpServers"], {"mine": {"command": "x"}})
        self.assertTrue(mcp["other"])
        self.assertIn("mine-hook", self.hooks.read_text())
        self.assertNotIn("terser", self.hooks.read_text().lower().replace("mine-hook", ""))
        self.assertEqual(S.ownership_state(self.mcp, self.env), "unowned")
        self.install()
        self.assertEqual(S.ownership_state(self.mcp, self.env), "owned")
        self.assertIn("terser-index", json.loads(self.mcp.read_text())["mcpServers"])
        once = self.hooks.read_text()
        self.install()  # idempotent
        self.assertEqual(self.hooks.read_text(), once)

    def test_opencode_user_authored_plugin_is_backed_up_and_removal_keeps_edits(self):
        env = dict(self.env, XDG_CONFIG_HOME=str(self.d / "xdg"))
        dest = host_install.opencode_plugin_path(env)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("// my own plugin", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            host_install.install_opencode("python", env=env)
        self.assertEqual(dest.with_name(dest.name + ".user-backup").read_text(), "// my own plugin")
        self.assertEqual(S.ownership_state(dest, env), "owned")
        dest.write_text(dest.read_text() + "\n// tweak", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            host_install.uninstall_opencode(env=env)
        self.assertFalse(dest.exists())
        self.assertIn("// tweak", dest.with_name(dest.name + ".user-backup").read_text())
        self.assertEqual(S.ownership_state(dest, env), "unowned")

    def test_kiro_install_is_transactional_and_malformed_config_untouched(self):
        env = dict(self.env)
        mcp = host_install.kiro_mcp_path(env)
        mcp.parent.mkdir(parents=True, exist_ok=True)
        mcp.write_text("{broken", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(RuntimeError):
            host_install.install_kiro("python", env=env)
        self.assertEqual(mcp.read_text(), "{broken")
        mcp.write_text(json.dumps({"mcpServers": {"mine": {"command": "x"}}}), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            host_install.install_kiro("python", env=env)
            self.assertEqual(S.ownership_state(mcp, env), "owned")
            host_install.uninstall_kiro(env=env)
        self.assertEqual(json.loads(mcp.read_text())["mcpServers"], {"mine": {"command": "x"}})


class DirtyDevCheckout(Base):
    def test_dev_checkout_state_and_install_never_touches_it(self):
        repo = self.d / "devrepo"
        repo.mkdir()
        run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, check=True)
        try:
            run("init")
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("git unavailable")
        self.assertEqual(S.dev_checkout_state(self.d / "nogit"), "not-git")
        (repo / "a.txt").write_text("x")
        run("add", "a.txt")
        run("-c", "user.email=a@b", "-c", "user.name=t", "commit", "-m", "i")
        self.assertEqual(S.dev_checkout_state(repo), "clean")
        (repo / "a.txt").write_text("dirty")
        (repo / "wip.py").write_text("print(1)")
        before = {p.name: p.read_bytes() for p in repo.iterdir() if p.is_file()}
        self.install()
        self.assertEqual(S.dev_checkout_state(repo), "dirty")
        self.assertEqual({p.name: p.read_bytes() for p in repo.iterdir() if p.is_file()}, before)


class Offline(Base):
    def test_install_makes_no_network_requests(self):
        import socket
        with mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network used")):
            self.install()
            self.uninstall()
        self.assertEqual(S.update_check({}, "1")["status"], "disabled")


if __name__ == "__main__":
    unittest.main()
