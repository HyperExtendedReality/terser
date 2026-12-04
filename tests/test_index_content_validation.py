import json
import os
import tempfile
import unittest
from pathlib import Path

from runtime import index_mcp


class ContentValidationTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name)
        self.root = self.tmp / "w"
        self.root.mkdir()
        self.env = {"TERSER_HOME": str(self.tmp / "state"), "TERSER_INDEX_PATH": str(self.tmp / "index")}
        self.target = self.root / "a.py"
        self.target.write_text("def alpha_one():\n    return 1\n", encoding="utf-8")
        self.repo = index_mcp.index_folder(str(self.root), env=self.env)["repo"]

    def act(self, action, **args):
        return json.dumps(index_mcp.dispatch_action(action, {"repo": self.repo, **args}, env=self.env))

    def _swap(self, text, atomic):
        st = self.target.stat()
        if atomic:
            tmp = self.root / "a.py.new"
            tmp.write_text(text, encoding="utf-8")
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(tmp, self.target)
        else:
            self.target.write_text(text, encoding="utf-8")
            os.utime(self.target, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(self.target.stat().st_size, st.st_size)

    def test_reindex_reparses_same_size_restored_mtime(self):
        for atomic, name in ((False, "bravo_two"), (True, "charli_te")):
            with self.subTest(atomic=atomic):
                prev = self.target.read_text(encoding="utf-8").split("(")[0][4:]
                self._swap(f"def {name}():\n    return 1\n".replace(name, name.ljust(len(prev), "x")[: len(prev)]), atomic)
                res = index_mcp.index_folder(str(self.root), env=self.env)
                self.assertEqual(res["reparsed"], 1)
                new = self.target.read_text(encoding="utf-8").split("(")[0][4:]
                self.assertIn(new, self.act("search_symbols", query=new))
                self.assertNotIn(f'"{prev}"', self.act("search_symbols", query=prev))

    def test_warm_search_without_reindex_sees_same_size_rewrite(self):
        self._swap("def alpha_two():\n    return 1\n", atomic=True)
        self.assertIn("alpha_two", self.act("search_text", query="alpha_two"))
        self.assertNotIn("alpha_one", self.act("search_text", query="alpha_one"))

    def test_unchanged_files_are_reused(self):
        res = index_mcp.index_folder(str(self.root), env=self.env)
        self.assertEqual((res["reparsed"], res["reused"]), (0, 1))


if __name__ == "__main__":
    unittest.main()
