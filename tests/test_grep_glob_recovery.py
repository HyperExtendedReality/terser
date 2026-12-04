import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.grep_search import _correct_glob, search


class GlobRecoveryTests(unittest.TestCase):
    def test_corrections_are_conservative(self):
        self.assertEqual(_correct_glob("*.py|*.js"), "{*.py,*.js}")
        self.assertEqual(_correct_glob("widget"), "*widget*")
        for pattern in ("*.py", "dir/*.py", r"dir\file", "{*.py,*.js}", "foo|../bar"):
            self.assertIsNone(_correct_glob(pattern))
        self.assertEqual(_correct_glob(r"src\*.py"), "src/*.py")

    def test_single_retry_respects_opt_out_and_surfaces_errors(self):
        empty = {"repo": "test", "matches": [], "truncated": False}
        root = Path(".")
        for args, env in (({"glob": "widget", "glob_recovery": False}, {}),
                          ({"glob": "widget", "auto_glob_correction": False}, {}),
                          ({"glob": "widget"}, {"TERSER_GLOB_RECOVERY": "0"})):
            with self.subTest(args=args, env=env), patch("runtime.grep_search._search_once", return_value=empty) as run:
                self.assertEqual(search(root, "test", "needle", ".", args, 10, env), empty)
                self.assertEqual(run.call_count, 1)
        with patch("runtime.grep_search._search_once", side_effect=[empty, {"error": "retry failed"}]) as run:
            result = search(root, "test", "needle", ".", {"glob": "widget"}, 10, {})
            self.assertEqual(run.call_count, 2)
            self.assertEqual(result["error"], "retry failed")
            self.assertEqual(result["glob_correction"]["retried"], "*widget*")

    @unittest.skipUnless(shutil.which("rg"), "ripgrep required")
    def test_retry_and_opt_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "widget.py").write_text("needle\n", encoding="utf-8")
            result = search(root, "test", "needle", ".", {"glob": "widget"}, 10, None)
            self.assertEqual(result["matches"][0]["file"], "widget.py")
            self.assertEqual(result["glob_correction"]["retried"], "*widget*")
            result = search(root, "test", "needle", ".", {"glob": "widget", "auto_glob_correction": False}, 10, None)
            self.assertEqual(result["matches"], [])
            self.assertNotIn("glob_correction", result)
            result = search(root, "test", "needle", ".", {"glob": "*.py|*.js"}, 10, None)
            self.assertEqual(len(result["matches"]), 1)
            self.assertIn("glob_correction", result)
            result = search(root, "test", "needle", ".", {"glob": "*.py"}, 10, None)
            self.assertNotIn("glob_correction", result)


if __name__ == "__main__":
    unittest.main()
