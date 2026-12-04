import json
import tempfile
import unittest
from pathlib import Path

from runtime import code_mode, index_analysis, index_live, index_mcp


class ResolutionTests(unittest.TestCase):
    def test_repository_prefix_requires_unique_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            env = {"TERSER_INDEX_PATH": tmp}
            for name in ("project-aaa", "project-bbb"):
                (directory / f"{name}.meta.json").write_text(
                    json.dumps({"repo": name, "source_root": str(directory / name)}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "project-aaa.*project-bbb"):
                index_mcp._resolve_repo_slug("project", env=env)
            self.assertEqual(index_mcp._resolve_repo_slug("project-aaa", env=env)[0], "project-aaa")
            for result in (
                index_mcp.dispatch_action("get_test_impact", {"repo": "project", "symbol": "run"}, env=env),
                index_live.dispatch("index_status", {"repo": "project"}, env=env),
                code_mode.dispatch("code_search", {"repo": "project", "any": ["run"]}, env=env),
            ):
                self.assertIn("Ambiguous repository", result["error"])

    def test_symbol_names_and_qualified_names_cannot_select_first_collision(self):
        class Context:
            symbols = [
                {"id": "a.py::A.run", "qualified_name": "A.run", "name": "run"},
                {"id": "b.py::A.run", "qualified_name": "A.run", "name": "run"},
            ]

            def defs_named(self, name):
                return [s for s in self.symbols if s["name"] == name]

        ctx = Context()
        for ref in ("run", "A.run"):
            with self.assertRaisesRegex(ValueError, "a.py::A.run.*b.py::A.run"):
                index_analysis._find_symbol(ctx, ref)
        self.assertEqual(index_analysis._find_symbol(ctx, "a.py::A.run"), ctx.symbols[0])

    def test_ambiguous_repository_rejects_impact_and_edit_preflights(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"TERSER_INDEX_PATH": str(root / "index"), "TERSER_HOME": str(root / "state")}
            originals = []
            for suffix in ("one", "two"):
                repo = root / f"project-{suffix}"
                repo.mkdir()
                source = repo / "module.py"
                source.write_text("def run():\n    return 1\n", encoding="utf-8")
                originals.append(source)
                index_mcp.index_folder(str(repo), env=env)
            for action, args in (("get_test_impact", {"symbol": "run"}),
                                 ("preview_rename", {"symbol": "run", "new_name": "work"})):
                result = index_mcp.dispatch_action(action, {"repo": "project", **args}, env=env)
                self.assertIn("Ambiguous repository", result["error"])
            self.assertTrue(all(path.read_text(encoding="utf-8") == "def run():\n    return 1\n" for path in originals))


if __name__ == "__main__":
    unittest.main()
