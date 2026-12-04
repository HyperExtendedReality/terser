from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime import doctor_capabilities, host_install


class DoctorCapabilitiesTests(unittest.TestCase):
    def test_hosts_distinguish_isolated_probe_from_live_delivery(self):
        with patch.object(host_install, "_probe_hook", return_value=(True, "{}")):
            for host in ("claude", "codex", "antigravity", "cursor", "opencode"):
                with self.subTest(host=host), tempfile.TemporaryDirectory() as temp:
                    env = {"CURSOR_HOME": temp, "OPENCODE_CONFIG_DIR": temp}
                    result = "\n".join(doctor_capabilities.report(host, env))
                    self.assertIn("isolated synthetic invocation succeeded", result)
                    self.assertIn("live delivery unverified", result)
                    self.assertIn("version    : not detected", result)

    def test_cursor_configuration_and_missing_or_malformed_repair(self):
        with tempfile.TemporaryDirectory() as temp:
            env = {"CURSOR_HOME": temp}
            self.assertEqual(doctor_capabilities._configuration("cursor", env)[0], "missing")
            root = Path(temp)
            (root / "hooks.json").write_text(json.dumps(host_install.merge_cursor_hooks({}, sys.executable)))
            (root / "mcp.json").write_text(json.dumps(host_install.merge_cursor_mcp({}, sys.executable)))
            self.assertEqual(doctor_capabilities._configuration("cursor", env)[0], "matches")
            (root / "mcp.json").write_text('not json secret=do-not-print')
            status, detail = doctor_capabilities._configuration("cursor", env)
            self.assertEqual(status, "invalid")
            self.assertNotIn("do-not-print", detail)

    def test_opencode_plugin_detects_changes_and_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            env = {"OPENCODE_CONFIG_DIR": temp}
            self.assertEqual(doctor_capabilities._configuration("opencode", env)[0], "missing")
            path = host_install.opencode_plugin_path(env)
            path.parent.mkdir()
            path.write_text(host_install.render_opencode_plugin(sys.executable), encoding="utf-8")
            self.assertEqual(doctor_capabilities._configuration("opencode", env)[0], "matches")
            path.write_text("different", encoding="utf-8")
            self.assertEqual(doctor_capabilities._configuration("opencode", env)[0], "different")

    def test_failed_probe_and_unsupported_host_do_not_leak_details(self):
        with patch.object(host_install, "_probe_hook", return_value=(False, "secret=do-not-print")):
            result = "\n".join(doctor_capabilities.report("claude"))
            self.assertIn("isolated invocation failed", result)
            self.assertNotIn("do-not-print", result)
            unsupported = "\n".join(doctor_capabilities.report("unknown"))
            self.assertIn("unsupported host", unsupported)

    def test_isolated_probe_does_not_inherit_terser_overrides(self):
        class Result:
            returncode = 0
            stdout = "{}"

        with patch.dict(os.environ, {"TERSER_DISABLE": "1", "TERSER_CONFIG": "external",
                                     "TERSER_INDEX_PATH": "external-index"}), \
             patch.object(host_install.subprocess, "run", return_value=Result()) as run:
            ok, _ = host_install._probe_hook(sys.executable, "claude", "PreToolUse", {})
            self.assertTrue(ok)
            env = run.call_args.kwargs["env"]
            self.assertNotIn("TERSER_DISABLE", env)
            self.assertNotIn("TERSER_CONFIG", env)
            self.assertNotEqual(env["TERSER_INDEX_PATH"], "external-index")
            self.assertEqual(env["TERSER_PYTHON_WORKER"], "0")


if __name__ == "__main__":
    unittest.main()
