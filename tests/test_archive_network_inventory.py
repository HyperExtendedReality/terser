import unittest
import tempfile
from pathlib import Path

from runtime import network_inventory as ni

ROOT = Path(__file__).resolve().parents[1]


class NetworkInventoryTests(unittest.TestCase):
    def test_no_unreviewed_network_sites(self):
        self.assertEqual(ni.unreviewed(ROOT), set(), "Review new network sites; update runtime/network_inventory.py ALLOWED and docs/network-activity.md")

    def test_automatic_sites_are_loopback_or_local_only(self):
        self.assertEqual({p for p, _, _ in ni.automatic_sites()}, {"runtime/hook_worker.py", "runtime/memory.py"})

    def test_detects_command_sites_and_aliases(self):
        found = ni.scan_source('import requests as r\nimport subprocess\nsubprocess.run(["curl", "-s", "x"])\nsubprocess.run(["git", "clone", "u"])\n')
        self.assertEqual(found, {("import", "requests"), ("command", "curl"), ("command", "git clone")})

    def test_detects_literal_command_prefix_with_computed_arguments(self):
        source = r'''
subprocess.run(["curl", url])
subprocess.run(["/usr/bin/git", "fetch", remote])
subprocess.run([r"C:\\tools\\WGET.EXE", destination])
subprocess.run(["git", operation, remote])
'''
        self.assertEqual(ni.command_sites(source), {"curl", "git fetch", "wget"})

    def test_diagnostics_redact_credentials(self):
        from runtime import web_fetch
        shown = web_fetch._display_url("https://u:p@h.test/a?token=zzz#frag")
        for leak in ("u:p", "zzz", "frag"):
            self.assertNotIn(leak, shown)

    def test_unparseable_source_fails_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "runtime").mkdir()
            (root / "runtime" / "broken.py").write_text("import (", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "runtime/broken.py"):
                ni.unreviewed(root)


if __name__ == "__main__":
    unittest.main()
