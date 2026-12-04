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

    def test_worktree_cwd_prefers_deepest_containing_root_and_sibling_worktrees_stay_separate(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"TERSER_INDEX_PATH": str(root / "idx")}
            (root / "idx").mkdir()
            main, wt = root / "app", root / "app" / ".worktrees" / "feat"
            wt.mkdir(parents=True)
            for slug, src in (("app-main", main), ("app-feat", wt)):
                (root / "idx" / f"{slug}.meta.json").write_text(
                    json.dumps({"repo": slug, "source_root": str(src)}), encoding="utf-8")
            old = os.getcwd()
            try:
                os.chdir(wt)
                self.assertEqual(index_mcp._resolve_repo_slug("", env=env)[0], "app-feat")
                os.chdir(main)
                self.assertEqual(index_mcp._resolve_repo_slug("", env=env)[0], "app-main")
            finally:
                os.chdir(old)
            with self.assertRaisesRegex(ValueError, "app-feat.*app-main|app-main.*app-feat"):
                index_mcp._resolve_repo_slug("app", env=env)

    def test_symlinked_workspace_resolves_to_same_root_only_when_target_matches(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"TERSER_INDEX_PATH": str(root / "idx")}
            (root / "idx").mkdir()
            real = root / "real"
            real.mkdir()
            link = root / "link"
            try:
                link.symlink_to(real, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            (root / "idx" / "real-1.meta.json").write_text(
                json.dumps({"repo": "real-1", "source_root": str(real)}), encoding="utf-8")
            (root / "idx" / "other-1.meta.json").write_text(
                json.dumps({"repo": "other-1", "source_root": str(root / "other")}), encoding="utf-8")
            old = os.getcwd()
            try:
                os.chdir(link)
                got = index_mcp._resolve_repo_slug("", env=env)
            finally:
                os.chdir(old)
            # Never silently pick the unrelated repository; either the real one or no match.
            self.assertTrue(got is None or got[0] == "real-1")

    def test_concurrent_registration_never_yields_a_wrong_or_partial_resolution(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"TERSER_INDEX_PATH": str(root)}
            (root / "svc-a.meta.json").write_text(json.dumps({"repo": "svc-a", "source_root": str(root / "a")}), encoding="utf-8")
            outcomes, stop = [], threading.Event()

            def register():
                for i in range(40):
                    (root / f"svc-b{i}.meta.json").write_text(
                        json.dumps({"repo": f"svc-b{i}", "source_root": str(root / f"b{i}")}), encoding="utf-8")
                stop.set()

            t = threading.Thread(target=register)
            t.start()
            while not stop.is_set():
                try:
                    outcomes.append(index_mcp._resolve_repo_slug("svc", env=env)[0])
                except ValueError as exc:
                    outcomes.append("ambiguous" if "svc-a" in str(exc) else "bad")
            t.join()
            self.assertTrue(set(outcomes) <= {"svc-a", "ambiguous"})
            with self.assertRaises(ValueError):
                index_mcp._resolve_repo_slug("svc", env=env)
            self.assertEqual(index_mcp._resolve_repo_slug("svc-a", env=env)[0], "svc-a")


if __name__ == "__main__":
    unittest.main()
