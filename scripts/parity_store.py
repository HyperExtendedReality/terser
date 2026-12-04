#!/usr/bin/env python3
"""Parity check: Python index store (runtime/index_mcp.py) vs the native Rust store
(native/terser-mcp, handlers/store.rs, exercised through the `store_probe` binary).

What it does
  1. Indexes a repository (default: this repo) with Python and with Rust, into separate
     index directories, and diffs the SQLite contents (files, symbols, imports, digests,
     file stats, trigram bodies) plus the `index_folder` payload.
  2. Runs every natively ported read action four ways and compares to the Python/Python
     baseline: Rust reading the Python DB, Rust reading the Rust DB, Python reading the
     Rust DB. Any `{"fallback": ...}` from Rust is reported separately (it is a
     deliberate hand-off to Python, not a failure).
  3. Runs invalidate_cache on both and checks the files disappear.

Usage:  python scripts/parity_store.py [--repo PATH] [--probe PATH] [--no-build] [--snapshot] [-v]
Exit status is 1 when any comparison differs.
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CRATE = ROOT / "native" / "terser-mcp"


def build_probe() -> Path:
    exe = "store_probe.exe" if os.name == "nt" else "store_probe"
    subprocess.run(["cargo", "build", "--bin", "store_probe"], cwd=CRATE, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return CRATE / "target" / "debug" / exe


class Runner:
    def __init__(self, probe: Path, home: Path):
        self.probe = probe
        self.home = home

    def rust(self, action: str, args: dict, idx: Path):
        env = dict(os.environ, TERSER_INDEX_PATH=str(idx), TERSER_HOME=str(self.home),
                   TERSER_NATIVE_TS_AVAILABLE=os.environ.get("TERSER_NATIVE_TS_AVAILABLE", "0"))
        p = subprocess.run([str(self.probe), action, json.dumps(args)], capture_output=True, text=True,
                           encoding="utf-8", env=env)
        try:
            return json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": f"probe crashed: rc={p.returncode} {p.stderr[-400:]}"}

    def python(self, action: str, args: dict, idx: Path):
        os.environ["TERSER_INDEX_PATH"] = str(idx)
        os.environ["TERSER_HOME"] = str(self.home)
        from runtime import index_mcp

        # Python's bulk first-index shortcut (`terser-exec scan-index`, >=20 new files) uses a
        # lossier import tokenizer than `_extract_imports`, so imports for non-Python files
        # depend on how many files were parsed at once. Pin the reference to `_extract_imports`,
        # which every other Python path (incremental refresh, reindex_files) uses.
        index_mcp._native_scan_repo = lambda *a, **k: None
        return index_mcp.dispatch_action(action, dict(args), env=dict(os.environ))


def norm(v):
    return json.loads(json.dumps(v, sort_keys=True))


def db_dump(path: Path) -> dict:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    out = {}
    q = {
        "files": "SELECT path FROM files ORDER BY path",
        "symbols": "SELECT id,name,qualified_name,kind,file,start_line,end_line,signature,doc FROM symbols ORDER BY id",
        "imports": "SELECT src_file, token FROM imports ORDER BY src_file, token",
        "digests": "SELECT path, digest FROM file_digests ORDER BY path",
        "stats": "SELECT path, mtime_ns, size FROM file_stats ORDER BY path",
        "bodies": "SELECT path, body FROM content_fts ORDER BY path",
    }
    for k, sql in q.items():
        try:
            out[k] = [list(r) for r in conn.execute(sql).fetchall()]
            if k == "bodies":  # Python keeps raw case for terser-exec-scanned files
                out[k] = [[p, b.lower()] for p, b in out[k]]
        except sqlite3.Error as exc:
            out[k] = f"error: {exc}"
    conn.close()
    return out


def first_diff(a, b, path="$"):
    if type(a) != type(b):
        return f"{path}: type {type(a).__name__} != {type(b).__name__}: {str(a)[:80]!r} vs {str(b)[:80]!r}"
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                return f"{path}.{k}: only in {'rust' if k in b else 'python'}"
            d = first_diff(a[k], b[k], f"{path}.{k}")
            if d:
                return d
        return None
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{path}: len {len(a)} != {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            d = first_diff(x, y, f"{path}[{i}]")
            if d:
                return d
        return None
    return None if a == b else f"{path}: {str(a)[:120]!r} != {str(b)[:120]!r}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=str(ROOT))
    ap.add_argument("--probe")
    ap.add_argument("--no-build", action="store_true")
    ap.add_argument("--snapshot", action="store_true", help="copy the sources first so concurrent edits cannot skew results")
    ap.add_argument("-v", "--verbose", action="store_true")
    opts = ap.parse_args()

    probe = Path(opts.probe) if opts.probe else (
        CRATE / "target" / "debug" / ("store_probe.exe" if os.name == "nt" else "store_probe"))
    if not opts.no_build and not opts.probe:
        probe = build_probe()
    if not probe.is_file():
        print(f"probe binary not found: {probe}", file=sys.stderr)
        return 2

    tmp = Path(tempfile.mkdtemp(prefix="terser-parity-"))
    home = tmp / "home"
    home.mkdir()
    py_idx, rs_idx = tmp / "py-idx", tmp / "rs-idx"
    repo = Path(opts.repo).resolve()
    if opts.snapshot:
        snap = tmp / "snap" / repo.name
        files = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                               capture_output=True, check=True).stdout.decode("utf-8", "replace").split("\0")
        for rel in filter(None, files):
            src = repo / rel
            if src.is_file():
                (snap / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, snap / rel)
        repo = snap
    run = Runner(probe, home)
    failures: list[str] = []
    fallbacks: list[str] = []
    passed = 0

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal passed
        if ok:
            passed += 1
            if opts.verbose:
                print(f"PASS  {label}")
        else:
            failures.append(f"{label}: {detail}")
            print(f"FAIL  {label}: {detail}")

    # ---- 1. index_folder ------------------------------------------------------------
    py_res = run.python("index_folder", {"path": str(repo)}, py_idx)
    rs_raw = run.rust("index_folder", {"path": str(repo)}, rs_idx)
    if "fallback" in rs_raw:
        fallbacks.append(f"index_folder: {rs_raw['fallback']}")
        print(f"FALLBACK index_folder: {rs_raw['fallback']}  (Rust DB not produced; reads use the Python DB only)")
        rs_res = None
    else:
        rs_res = rs_raw.get("ok", rs_raw)
        check("index_folder payload", norm(py_res) == norm(rs_res), first_diff(norm(py_res), norm(rs_res)) or "")
    slug = py_res.get("repo")
    if slug is None:
        # Python refused to index (e.g. an oversized/binary source file). Rust must refuse identically.
        same = rs_res is not None and norm(py_res) == norm(rs_res)
        print(f"python index_folder error: {py_res}")
        if rs_res is not None:
            print(("PASS" if same else "FAIL") + "  rust returns the identical error")
        else:
            print("rust fell back")
        shutil.rmtree(tmp, ignore_errors=True)
        return 0 if (same or rs_res is None) else 1

    if rs_res is not None and "repo" in rs_res:
        a, b = db_dump(py_idx / f"{slug}.db"), db_dump(rs_idx / f"{slug}.db")
        for key in a:
            d = first_diff(a[key], b[key])
            check(f"db.{key} ({len(a[key]) if isinstance(a[key], list) else '?'} rows)", d is None, d or "")
        pm = json.loads((py_idx / f"{slug}.meta.json").read_text(encoding="utf-8"))
        rm = json.loads((rs_idx / f"{slug}.meta.json").read_text(encoding="utf-8"))
        for k in ("repo", "source_root", "file_count", "symbol_count"):
            check(f"meta.{k}", pm.get(k) == rm.get(k), f"{pm.get(k)!r} != {rm.get(k)!r}")
        # incremental refresh: second run reuses everything
        again = run.rust("index_folder", {"path": str(repo)}, rs_idx)
        ok = again.get("ok", {})
        check("rust incremental reuse", ok.get("reparsed") == 0 and ok.get("reused") == rs_res.get("files"), str(again)[:200])

    # ---- 2. read actions -----------------------------------------------------------
    conn = sqlite3.connect(f"file:{(py_idx / f'{slug}.db').as_posix()}?mode=ro", uri=True)
    sample_files = [r[0] for r in conn.execute(
        "SELECT file FROM symbols GROUP BY file ORDER BY count(*) DESC LIMIT 4")]
    for extra in ("runtime/index_mcp.py", "native/terser-mcp/src/registry.rs"):
        if extra not in sample_files:
            sample_files.append(extra)
    sample_ids: list[str] = []
    for f in sample_files:
        rows = conn.execute("SELECT id FROM symbols WHERE file = ? ORDER BY start_line LIMIT 40", (f,)).fetchall()
        sample_ids += [rows[i][0] for i in (0, len(rows) // 2, len(rows) - 1) if rows]
    sample_ids = list(dict.fromkeys(sample_ids))
    conn.close()

    cases: list[tuple[str, dict]] = [("list_repos", {}), ("get_file_tree", {"repo": slug}),
                                     ("get_repo_outline", {"repo": slug})]
    cases += [("get_file_outline", {"repo": slug, "file_path": f}) for f in sample_files]
    for q, extra in [("dispatch_action", {}), ("index folder", {}), ("_extract_generic_symbols", {}),
                     ("wrr_fuse_channels calibrated_confidence", {}), ("parseConfig load_config", {}),
                     ("register", {"limit": 5}), ("fn", {"path": "native"}), ("class", {"limit": 3, "path": "tests"}),
                     ("nothing_matches_this_zzqq", {}), ("hud", {"limit": -2})]:
        cases.append(("search_symbols", {"repo": slug, "query": q, **extra}))
    cases += [("get_symbol_source", {"repo": slug, "symbol_id": sid}) for sid in sample_ids]
    cases += [("get_symbol_source", {"repo": slug, "symbol_id": sample_ids[0], "start_line": 2}),
              ("get_symbol_source", {"repo": slug, "symbol_id": sample_ids[0], "start_line": 0}),
              ("get_symbol_source", {"repo": slug, "symbol_id": "no/such::sym"}),
              ("get_symbol_source", {"repo": slug, "symbol_id": sample_ids[-1], "max_lines": 6}),
              ("get_symbol_source", {"repo": slug, "symbol_id": sample_ids[-1], "raw": True, "max_lines": 6})]
    cases += [("get_symbols", {"repo": slug, "symbol_ids": sample_ids[:6]}),
              ("get_symbols", {"repo": slug, "symbol_ids": []})]
    for q, extra in [("TERSER_INDEX_PATH", {}), ("def dispatch_action", {"case_sensitive": True}),
                     ("import", {"limit": 7}), ("fn ", {"path": "native/terser-mcp"}),
                     ("zzzz_not_present_qq", {}), ("é", {})]:
        cases.append(("search_text", {"repo": slug, "query": q, **extra}))
    cases += [("search_text", {"repo": slug, "query": "x", "path": "../.."})]
    for task in ("fix dispatch_action search routing", "refactor `index_dir` and _resolve_repo_slug",
                 "wrr_fuse_channels confidence"):
        for budget in (4000, 800):
            cases.append(("assemble_task_context", {"repo": slug, "task": task, "token_budget": budget}))
    cases += [("assemble_task_context", {"repo": slug, "task": "fix dispatch_action", "raw": True})]
    cases += [("get_blast_radius", {"repo": slug, "symbol": s})
              for s in ("index_dir", "dispatch_action", "Registry", "nothing_zzqq")]
    cases += [("get_blast_radius", {"repo": slug}), ("get_file_tree", {"repo": "not-a-repo"})]

    def compare(label: str, base, other, source: str) -> None:
        d = first_diff(norm(base), norm(other))
        check(f"{label} [{source}]", d is None, d or "")

    for action, args in cases:
        label = f"{action} {json.dumps({k: v for k, v in args.items() if k != 'repo'})[:90]}"
        base = run.python(action, args, py_idx)
        r1 = run.rust(action, args, py_idx)
        if "fallback" in r1:
            fallbacks.append(f"{label}: {r1['fallback']}")
            if opts.verbose:
                print(f"FALLBACK {label}: {r1['fallback']}")
        else:
            compare(label, base, r1.get("ok", r1), "rust reads python db")
        if rs_res is not None and "repo" in rs_res:
            r2 = run.rust(action, args, rs_idx)
            if "fallback" not in r2:
                compare(label, base, r2.get("ok", r2), "rust reads rust db")
            r3 = run.python(action, args, rs_idx)
            compare(label, base, r3, "python reads rust db")

    # ---- 3. invalidate_cache ---------------------------------------------------------
    for name, idx, fn in (("python", py_idx, run.python), ("rust", rs_idx, None)):
        if not (idx / f"{slug}.db").is_file():
            continue
        res = fn("invalidate_cache", {"repo": slug}, idx) if fn else run.rust("invalidate_cache", {"repo": slug}, idx).get("ok")
        gone = not any((idx / f"{slug}{e}").exists() for e in (".db", ".meta.json", ".json"))
        check(f"invalidate_cache {name}", res == {"invalidated": slug} and gone, f"{res} gone={gone}")

    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{passed} checks passed, {len(failures)} failed, {len(fallbacks)} deliberate FALLBACKs")
    for f in fallbacks[:20]:
        print(f"  FALLBACK {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
