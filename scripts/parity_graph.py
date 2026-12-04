#!/usr/bin/env python3
"""Parity check: Python `_graph_action` vs the Rust `terser-mcp` graph handlers.

Builds a case list from this repo's own index, runs every case through the
Python engine, then through the Rust handlers (the ignored `parity_dump` test in
native/terser-mcp, which reuses the real handler code), and diffs the JSON.
A Rust `FALLBACK:` reply is counted separately (core defers those to Python).

    python scripts/parity_graph.py [--repo SLUG] [--crate-dir DIR] [--limit N]

Exit status 1 when any case differs.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from runtime import index_mcp  # noqa: E402


def pick_repo(explicit: str) -> str:
    if explicit:
        return explicit
    idir = index_mcp.index_dir()
    want = index_mcp.normalize_workspace(str(ROOT)) if hasattr(index_mcp, "normalize_workspace") else str(ROOT).lower()
    for mp in sorted(idir.glob("*.meta.json")):
        try:
            meta = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if index_mcp.normalize_workspace(str(meta.get("source_root") or "")) == want:
            return str(meta.get("repo") or mp.name[: -len(".meta.json")])
    raise SystemExit("no index for this repo; run index_folder first or pass --repo")


def snapshot(slug: str, dest: Path) -> None:
    """Freeze the index and the files it points at, so concurrent edits cannot skew either side."""
    src_db = index_mcp._db_path(slug)
    meta = json.loads(index_mcp._meta_path(slug).read_text(encoding="utf-8"))
    idx, src = dest / "idx", dest / "src"
    idx.mkdir(parents=True)
    with sqlite3.connect(str(src_db)) as a, sqlite3.connect(str(idx / f"{slug}.db")) as b:
        a.backup(b)
    conn = sqlite3.connect(str(idx / f"{slug}.db"))
    rels = [r[0] for r in conn.execute("SELECT path FROM files")]
    conn.close()
    root = Path(str(meta.get("source_root") or ""))
    for rel in rels:
        try:
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / rel, src / rel)
        except OSError:
            pass
    meta["source_root"] = str(src)
    (idx / f"{slug}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    os.environ["TERSER_INDEX_PATH"] = str(idx)


def build_cases(slug: str, limit: int) -> list[dict]:
    conn = sqlite3.connect(str(index_mcp._db_path(slug)))
    names = [r[0] for r in conn.execute(
        "SELECT name FROM symbols GROUP BY name ORDER BY count(*) DESC, name LIMIT ?", (limit,)
    )]
    rare = [r[0] for r in conn.execute(
        "SELECT name FROM symbols WHERE length(name) > 5 GROUP BY name HAVING count(*) = 1 ORDER BY random() LIMIT ?",
        (limit,),
    )]
    ids = [r[0] for r in conn.execute("SELECT id FROM symbols ORDER BY random() LIMIT ?", (limit,))]
    modules = [r[0] for r in conn.execute("SELECT path FROM files ORDER BY random() LIMIT ?", (limit,))]
    conn.close()
    cases: list[dict] = []

    def add(action: str, **args) -> None:
        cases.append({"action": action, "args": {"repo": slug, **args}})

    for n in names + rare:
        add("find_references", symbol=n, precise=False)
        add("check_edit_safe", symbol=n)
        add("check_delete_safe", symbol=n)
        add("check_rename_safe", symbol=n, new_name=n + "_x")
    for n in names[: limit // 2]:
        add("check_rename_safe", symbol=n, new_name=names[-1])
    for sid in ids:
        add("get_call_hierarchy", symbol=sid, depth=3)
    for n in names[:8] + rare[:8]:
        add("get_call_hierarchy", symbol=n)
    for m in modules:
        add("find_importers", module=m)
        add("find_importers", module=m.rsplit(".", 1)[0].replace("/", "."))
    add("find_importers", module="")
    add("find_references")
    add("find_dead_code")
    add("find_dead_code", include_tests=True, limit=200)
    add("find_dead_code", path_prefix="runtime")
    add("get_dependency_cycles")
    add("get_dependency_cycles", path_prefix="runtime")
    add("get_call_hierarchy", symbol="no_such_symbol_zz")
    add("get_call_hierarchy", symbol="main", depth="bad")
    add("find_references", symbol="x", repo="no-such-repo")
    return cases


def run_rust(crate_dir: Path, cases: list[dict]) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        cpath, opath = Path(tmp, "cases.json"), Path(tmp, "out.json")
        cpath.write_text(json.dumps(cases), encoding="utf-8")
        env = {**os.environ, "TERSER_PARITY_CASES": str(cpath), "TERSER_PARITY_OUT": str(opath)}
        proc = subprocess.run(
            ["cargo", "test", "--release", "parity_dump", "--", "--ignored", "--nocapture"],
            cwd=crate_dir, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if not opath.is_file():
            sys.stderr.write(proc.stdout[-3000:] + proc.stderr[-3000:])
            raise SystemExit("rust parity run produced no output")
        return json.loads(opath.read_text(encoding="utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="")
    ap.add_argument("--crate-dir", default=str(ROOT / "native" / "terser-mcp"))
    ap.add_argument("--limit", type=int, default=25)
    opts = ap.parse_args()

    slug = pick_repo(opts.repo)
    snap = tempfile.TemporaryDirectory()
    snapshot(slug, Path(snap.name))
    cases = build_cases(slug, opts.limit)
    py_out = []
    for c in cases:
        try:
            py_out.append(index_mcp.dispatch_action(c["action"], dict(c["args"])))
        except Exception as exc:  # parity of crashes is not required
            py_out.append({"__python_exception__": repr(exc)})
    rs_out = run_rust(Path(opts.crate_dir), cases)

    same = fallback = diff = 0
    for c, py, rs in zip(cases, py_out, rs_out):
        if "err" in rs:
            if str(rs["err"]).startswith("FALLBACK:"):
                fallback += 1
                continue
            diff += 1
            print(f"RUST ERROR {c['action']} {c['args']}: {rs['err']}")
            continue
        if json.dumps(py, sort_keys=True) == json.dumps(rs["ok"], sort_keys=True):
            same += 1
        else:
            diff += 1
            print(f"DIFF {c['action']} {json.dumps(c['args'])[:160]}")
            print("  python:", json.dumps(py, sort_keys=True)[:400])
            print("  rust:  ", json.dumps(rs["ok"], sort_keys=True)[:400])
    snap.cleanup()
    print(f"repo={slug} cases={len(cases)} identical={same} fallback={fallback} different={diff}")
    return 1 if diff else 0


if __name__ == "__main__":
    raise SystemExit(main())
