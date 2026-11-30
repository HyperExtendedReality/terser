from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from runtime import index_mcp, repo_atlas


def _make_mock_index_db(db_path: Path) -> None:
    with sqlite3.connect(str(db_path)) as conn:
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


def test_repo_atlas_l0_and_l1_surface(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERSER_HOME", str(tmp_path / "terser_home"))
    repo = tmp_path / "demo_repo"
    (repo / "runtime").mkdir(parents=True)
    (repo / "runtime" / "cli.py").write_text("def main(): pass\n", encoding="utf-8")
    db_path = tmp_path / "demo.db"
    _make_mock_index_db(db_path)

    atlas = repo_atlas.build_repo_atlas(repo, db_path=db_path)
    assert atlas["source"] == "code_index"
    assert any(m["name"] == "runtime" and m["files"] == 2 for m in atlas["modules"])
    assert any(e["src"] == "tests" and e["dst"] == "runtime" for e in atlas["edges"])
    assert "runtime/cli.py" in atlas["entrypoints"]

    l0_lines = repo_atlas.format_atlas_l0(atlas)
    assert any("runtime(" in ln for ln in l0_lines)

    surface = repo_atlas.build_module_surface(repo, "runtime", db_path=db_path)
    names = [s["name"] for s in surface["symbols"]]
    assert "main" in names and "Engine" in names
    assert "_helper" not in names
    assert any(x["module"] == "tests" for x in surface["inbound"])


def test_cochange_and_hot_neighbors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERSER_HOME", str(tmp_path / "terser_home"))
    repo = tmp_path / "co_repo"
    repo.mkdir()

    n = repo_atlas.record_session_coaccess(repo, ["runtime/a.py", "runtime/b.py", "tests/test_a.py"])
    assert n == 3
    neighbors = repo_atlas.query_hot_neighbors(repo, ["runtime/a.py"], refresh_git=False)
    files = [x["file"] for x in neighbors]
    assert "runtime/b.py" in files
    assert "tests/test_a.py" in files


def test_project_factsheet_and_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERSER_HOME", str(tmp_path / "terser_home"))
    repo = tmp_path / "fact_repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    assert repo_atlas.record_project_fact(repo, "gotcha", "run pytest with PYTHONPATH=.")

    lines = repo_atlas.build_project_factsheet(repo)
    joined = "\n".join(lines)
    assert "python" in joined
    assert "gotcha: run pytest with PYTHONPATH=." in joined


def test_format_graph_dsl_and_mcp_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERSER_HOME", str(tmp_path / "terser_home"))
    repo = tmp_path / "mcp_repo"
    repo.mkdir()
    (repo / "main.py").write_text("print(1)\n", encoding="utf-8")

    payload = index_mcp.dispatch_action("repo_atlas", {"path": str(repo)})
    dsl = index_mcp.format_mcp_response("repo_atlas", payload)
    assert "[atlas:mcp_repo" in dsl
    assert "EP: main.py" in dsl

    graph_dsl = index_mcp.format_mcp_response(
        "get_code_graph",
        {"repo": "mcp_repo", "edges": [{"source": "a.py:f", "target": "b.py:g", "kind": "call", "file": "a.py", "line": 4}]},
    )
    assert "a.py:f -> b.py:g [call] @a.py:4" in graph_dsl
