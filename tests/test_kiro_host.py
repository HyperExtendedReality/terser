"""Tests for the Kiro host installer: terser-index MCP merge into
~/.kiro/settings/mcp.json, ownership isolation, uninstall, and paths."""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from runtime import host_install


class KiroHostTests(unittest.TestCase):
    def test_paths_respect_override(self):
        env = {"KIRO_USER_DIR": str(Path("/tmp/kiro-home"))}
        self.assertEqual(host_install.kiro_mcp_path(env), Path("/tmp/kiro-home/settings/mcp.json"))
        default = host_install.kiro_mcp_path({**os.environ, "KIRO_USER_DIR": ""})
        self.assertEqual(default, Path.home() / ".kiro" / "settings" / "mcp.json")

    def test_merge_preserves_other_servers_and_uninstall_removes_only_terser(self):
        doc = {"mcpServers": {"other": {"command": "npx", "args": ["-y", "x"]}}}
        merged = host_install.merge_kiro_mcp(doc, "C:/Python/python.exe")
        self.assertEqual(merged["mcpServers"]["other"]["command"], "npx")
        entry = merged["mcpServers"]["terser-index"]
        self.assertEqual(entry["command"], "C:/Python/python.exe")
        self.assertEqual(entry["env"]["TERSER_CLIENT_ID"], "kiro")
        self.assertEqual(entry["env"]["TERSER_TOOL_SURFACE"], "counter")
        self.assertFalse(entry["disabled"])
        self.assertTrue(entry["args"][-1].endswith("index_mcp.py"))
        self.assertIn("mcpServers", merged)
        # The input document is not mutated.
        self.assertNotIn("terser-index", doc["mcpServers"])

        removed = host_install.merge_kiro_mcp(merged, "", remove=True)
        self.assertNotIn("terser-index", removed["mcpServers"])
        self.assertEqual(removed["mcpServers"]["other"]["command"], "npx")

    def test_install_and_uninstall_roundtrip(self):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="terser-kiro-") as work:
            env = {"KIRO_USER_DIR": work}
            path = host_install.kiro_mcp_path(env)
            host_install.install_kiro("C:/Python/python.exe", env=env)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["mcpServers"]["terser-index"]["env"]["TERSER_CLIENT_ID"], "kiro")
            # A pre-existing unrelated server survives reinstall.
            data["mcpServers"]["other"] = {"command": "npx", "args": ["-y", "x"]}
            path.write_text(json.dumps(data), encoding="utf-8")
            host_install.install_kiro("C:/Python/python.exe", env=env)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("other", data["mcpServers"])
            host_install.uninstall_kiro(env=env)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("terser-index", data["mcpServers"])
            self.assertIn("other", data["mcpServers"])

    def test_merge_rejects_non_object_json(self):
        path = host_install.kiro_mcp_path({"KIRO_USER_DIR": "nowhere"})
        self.assertEqual(host_install.merge_kiro_mcp({}, "python")["mcpServers"]["terser-index"]["command"], "python")


if __name__ == "__main__":
    unittest.main()
