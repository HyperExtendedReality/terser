"""Repo atlas tests (unittest port of the original pytest file)."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from runtime import index_mcp, repo_atlas


def _make_mock_index_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE files(path TEXT PRIMARY KEY);
            CREATE TABLE symbols(
                id TEXT PRIMARY KEY, name TEXT, qualified_name TEXT, kind TEXT,
                file TEXT, start_line INTEGER, end_line INTEGER, signature TEXT, doc TEXT
            );
            CREATE TABLE imports(src_file TEXT, token TEXT);
            """
        )
        conn.executemany(
            "INSERT INTO files(path) VALUES (?)",
            [("runtime/cli.py",), ("runtime/core.py",), ("tests/test_core.py",)],
        )
        conn.executemany(
            "INSERT INTO symbols VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("s1", "main", "runtime.cli.main", "function", "runtime/cli.py", 10, 20, "def main()", ""),
                ("s2", "_helper", "runtime.core._helper", "function", "runtime/core.py", 1, 5, "def _helper()", ""),
                ("s3", "Engine", "runtime.core.Engine", "class", "runtime/core.py", 7, 30, "class Engine", ""),
            ],
        )
        conn.executemany(
            "INSERT INTO imports VALUES (?, ?)",
            [("tests/test_core.py", "runtime.core"), ("runtime/cli.py", "runtime.core")],
        )
        conn.commit()
    finally:
        conn.close()


class RepoAtlasTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="terser-atlas-")
        self.tmp_path = Path(self._tmp.name)
        self._saved_env = {k: v for k, v in os.environ.items() if k == "TERSER_HOME"}

    def tearDown(self):
        if "TERSER_HOME" in self._saved_env:
            os.environ["TERSER_HOME"] = self._saved_env["TERSER_HOME"]
        else:
            os.environ.pop("TERSER_HOME", None)
        self._tmp.cleanup()

    def _home(self, name: str) -> None:
        os.environ["TERSER_HOME"] = str(self.tmp_path / name / "terser_home")

    def test_repo_atlas_l0_and_l1_surface(self):
        self._home("atlas")
        repo = self.tmp_path / "demo_repo"
        (repo / "runtime").mkdir(parents=True)
        (repo / "runtime" / "cli.py").write_text("def main(): pass\n", encoding="utf-8")
        db_path = self.tmp_path / "demo.db"
        _make_mock_index_db(db_path)

        atlas = repo_atlas.build_repo_atlas(repo, db_path=db_path)
        self.assertEqual(atlas["source"], "code_index")
        self.assertTrue(any(m["name"] == "runtime" and m["files"] == 2 for m in atlas["modules"]))
        self.assertTrue(any(e["src"] == "tests" and e["dst"] == "runtime" for e in atlas["edges"]))
        self.assertIn("runtime/cli.py", atlas["entrypoints"])

        l0_lines = repo_atlas.format_atlas_l0(atlas)
        self.assertTrue(any("runtime(" in ln for ln in l0_lines))

        surface = repo_atlas.build_module_surface(repo, "runtime", db_path=db_path)
        names = [s["name"] for s in surface["symbols"]]
        self.assertIn("main", names)
        self.assertIn("Engine", names)
        self.assertNotIn("_helper", names)
        self.assertTrue(any(x["module"] == "tests" for x in surface["inbound"]))

    def test_cochange_and_hot_neighbors(self):
        self._home("cochange")
        repo = self.tmp_path / "co_repo"
        repo.mkdir()

        n = repo_atlas.record_session_coaccess(repo, ["runtime/a.py", "runtime/b.py", "tests/test_a.py"])
        self.assertEqual(n, 3)
        neighbors = repo_atlas.query_hot_neighbors(repo, ["runtime/a.py"], refresh_git=False)
        files = [x["file"] for x in neighbors]
        self.assertIn("runtime/b.py", files)
        self.assertIn("tests/test_a.py", files)

    def test_project_factsheet_and_record(self):
        self._home("facts")
        repo = self.tmp_path / "fact_repo"
        repo.mkdir()
        (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        self.assertTrue(repo_atlas.record_project_fact(repo, "gotcha", "run with PYTHONPATH=."))

        lines = repo_atlas.build_project_factsheet(repo)
        joined = "\n".join(lines)
        self.assertIn("python", joined)
        self.assertIn("gotcha: run with PYTHONPATH=.", joined)

    def test_format_graph_dsl_and_mcp_dispatch(self):
        self._home("mcp")
        repo = self.tmp_path / "mcp_repo"
        repo.mkdir()
        (repo / "main.py").write_text("print(1)\n", encoding="utf-8")

        payload = index_mcp.dispatch_action("repo_atlas", {"path": str(repo)})
        dsl = index_mcp.format_mcp_response("repo_atlas", payload)
        self.assertIn("[atlas:mcp_repo", dsl)
        self.assertIn("EP: main.py", dsl)


if __name__ == "__main__":
    unittest.main()
