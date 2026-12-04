"""Persistent cross-session Repo Atlas, Co-Change Graph, Project Fact Sheet,
Session Git Delta, and Compact Graph DSL formatter.

Pure stdlib, fail-open, zero network, prompt-cache-stable.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from runtime.config import state_home
from runtime.redaction import redact

_GIT_TIMEOUT_S = 0.9
_MAX_COMMIT_FILES = 20
_ENTRYPOINT_NAMES = frozenset({
    "main.py", "cli.py", "app.py", "__main__.py", "unified_hook.py", "index_mcp.py",
    "main.rs", "lib.rs", "main.go", "index.ts", "index.js", "server.ts", "server.js",
    "app.ts", "app.tsx", "main.ts", "main.tsx",
})
_IGNORE_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", "target", "dist", "build",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".next", ".turbo", "vendor",
})


def _repo_slug(repo_root: str | Path) -> str:
    p = Path(repo_root).resolve()
    norm = str(p).replace("\\", "/").lower()
    h = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    name = re.sub(r"[^a-zA-Z0-9._-]+", "-", p.name or "repo").strip("-") or "repo"
    return f"{name}-{h}"


def _atlas_db_path(repo_root: str | Path) -> Path:
    d = state_home() / "atlas-cache"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{_repo_slug(repo_root)}.db"


from contextlib import closing, contextmanager

@contextmanager
def _atlas_conn(repo_root):
    conn = _open_atlas_db(repo_root)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _open_atlas_db(repo_root: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(_atlas_db_path(repo_root)), timeout=1.5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS cochange_edges (
            src TEXT NOT NULL,
            dst TEXT NOT NULL,
            git_weight REAL NOT NULL DEFAULT 0.0,
            session_weight REAL NOT NULL DEFAULT 0.0,
            updated_at REAL NOT NULL DEFAULT 0.0,
            PRIMARY KEY (src, dst)
        );
        CREATE INDEX IF NOT EXISTS idx_cochange_src ON cochange_edges(src);
        CREATE INDEX IF NOT EXISTS idx_cochange_dst ON cochange_edges(dst);
        CREATE TABLE IF NOT EXISTS project_facts (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'invariant',
            updated_at REAL NOT NULL DEFAULT 0.0
        );
        CREATE TABLE IF NOT EXISTS session_cursor (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            head_sha TEXT NOT NULL DEFAULT '',
            branch TEXT NOT NULL DEFAULT '',
            dirty_json TEXT NOT NULL DEFAULT '[]',
            updated_at REAL NOT NULL DEFAULT 0.0
        );
        """
    )
    return conn


def _run_git(repo_root: str | Path, args: list[str], timeout: float = _GIT_TIMEOUT_S) -> str | None:
    from runtime.config import no_window_kwargs

    try:
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-c", "core.fsmonitor=false",
                "-c", "gpg.program=false",
                "-c", "diff.external=",
                *args,
            ],
            cwd=str(repo_root),
            capture_output=True,
            **no_window_kwargs(),
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _module_of(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").lstrip("./")
    parts = norm.split("/")
    if len(parts) <= 1:
        return "(root)"
    return parts[0]


def _find_code_index_db(repo_root: str | Path) -> Path | None:
    root_norm = str(Path(repo_root).resolve()).replace("\\", "/").lower().rstrip("/")
    idx_dir = state_home() / "code-index"
    if not idx_dir.is_dir():
        return None
    for meta_path in idx_dir.glob("*.meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
            folder = str(meta.get("folder") or "").replace("\\", "/").lower().rstrip("/")
            if folder == root_norm:
                db = meta_path.with_name(meta_path.name.removesuffix(".meta.json") + ".db")
                if db.is_file():
                    return db
        except (OSError, ValueError):
            continue
    return None


# ---------------------------------------------------------------------------
# 1. Persistent Layered Architecture Graph ("Zoomable Repo Atlas")
# ---------------------------------------------------------------------------

def build_repo_atlas(
    repo_root: str | Path,
    *,
    db_path: Path | None = None,
    max_modules: int = 16,
    max_edges: int = 24,
    force: bool = False,
) -> dict[str, Any]:
    """Build or load cached L0 Repo Atlas (module DAG, counts, entrypoints)."""
    root = Path(repo_root).resolve()
    idx_db = db_path if db_path is not None else _find_code_index_db(root)
    cache_sig = ""
    if idx_db and idx_db.is_file():
        try:
            st = idx_db.stat()
            cache_sig = f"db:{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            cache_sig = ""
    else:
        head = (_run_git(root, ["rev-parse", "--short", "HEAD"]) or "").strip()
        cache_sig = f"fs:{head}"

    if not force and cache_sig:
        try:
            with _atlas_conn(root) as aconn:
                row = aconn.execute("SELECT v FROM meta WHERE k = 'atlas_l0_v1'").fetchone()
                if row:
                    cached = json.loads(row[0])
                    if cached.get("_sig") == cache_sig:
                        return cached
        except (sqlite3.Error, ValueError, OSError):
            pass

    mod_files: Counter[str] = Counter()
    mod_symbols: Counter[str] = Counter()
    entrypoints: list[str] = []
    edges: Counter[tuple[str, str]] = Counter()
    source = "filesystem"

    if idx_db and idx_db.is_file():
        source = "code_index"
        try:
            with closing(sqlite3.connect(idx_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)) as iconn:
                file_rows = [r[0] for r in iconn.execute("SELECT path FROM files")]
                mod_names: set[str] = set()
                for fpath in file_rows:
                    norm = fpath.replace("\\", "/")
                    m = _module_of(norm)
                    mod_files[m] += 1
                    mod_names.add(m)
                    if Path(norm).name in _ENTRYPOINT_NAMES:
                        entrypoints.append(norm)
                for fpath, cnt in iconn.execute("SELECT file, COUNT(*) FROM symbols GROUP BY file"):
                    mod_symbols[_module_of(fpath)] += int(cnt)
                for src_file, token in iconn.execute("SELECT src_file, token FROM imports"):
                    src_m = _module_of(src_file)
                    tok_head = str(token or "").replace("\\", "/").split(".")[0].split("/")[0].lstrip(".")
                    if tok_head in mod_names and tok_head != src_m:
                        edges[(src_m, tok_head)] += 1
        except sqlite3.Error:
            source = "filesystem"
            mod_files.clear()
            mod_symbols.clear()
            entrypoints.clear()
            edges.clear()

    if source == "filesystem":
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in _IGNORE_DIRS and not d.startswith("."))
            rel_dir = Path(dirpath).relative_to(root)
            for fn in filenames:
                rel = str((rel_dir / fn)).replace("\\", "/") if str(rel_dir) != "." else fn
                m = _module_of(rel)
                mod_files[m] += 1
                if fn in _ENTRYPOINT_NAMES:
                    entrypoints.append(rel)

    top_mods = [
        {"name": m, "files": int(c), "symbols": int(mod_symbols.get(m, 0))}
        for m, c in sorted(mod_files.items(), key=lambda kv: (-kv[1], kv[0]))[:max_modules]
    ]
    top_edges = [
        {"src": s, "dst": d, "weight": int(w)}
        for (s, d), w in sorted(edges.items(), key=lambda kv: (-kv[1], kv[0]))[:max_edges]
    ]
    atlas: dict[str, Any] = {
        "repo": root.name,
        "source": source,
        "modules": top_mods,
        "edges": top_edges,
        "entrypoints": sorted(set(entrypoints))[:10],
        "_sig": cache_sig,
    }
    try:
        with _atlas_conn(root) as aconn:
            aconn.execute(
                "INSERT OR REPLACE INTO meta(k, v) VALUES ('atlas_l0_v1', ?)",
                (json.dumps(atlas, separators=(",", ":")),),
            )
    except (sqlite3.Error, OSError):
        pass
    return atlas


def build_module_surface(
    repo_root: str | Path,
    module: str,
    *,
    db_path: Path | None = None,
    max_symbols: int = 40,
) -> dict[str, Any]:
    """Build L1 public API surface + inbound/outbound edges for a module/dir."""
    root = Path(repo_root).resolve()
    mod = module.replace("\\", "/").strip("/")
    idx_db = db_path if db_path is not None else _find_code_index_db(root)
    if not idx_db or not idx_db.is_file():
        return {"repo": root.name, "module": mod, "symbols": [], "inbound": [], "outbound": [], "indexed": False}

    symbols: list[dict[str, Any]] = []
    inbound: Counter[str] = Counter()
    outbound: Counter[str] = Counter()
    prefix = "" if mod in ("", "(root)") else f"{mod}/"

    try:
        with closing(sqlite3.connect(idx_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)) as iconn:
            for name, kind, fpath, start_line, sig in iconn.execute(
                "SELECT name, kind, file, start_line, signature FROM symbols ORDER BY file, start_line"
            ):
                norm = fpath.replace("\\", "/")
                in_mod = ("/" not in norm) if not prefix else norm.startswith(prefix)
                if not in_mod:
                    continue
                if str(name or "").startswith("_") and not str(name).startswith("__"):
                    continue
                symbols.append({
                    "file": norm,
                    "line": int(start_line or 0),
                    "kind": str(kind or ""),
                    "name": str(name or ""),
                    "sig": str(sig or "")[:120],
                })
                if len(symbols) >= max_symbols:
                    break

            for src_file, token in iconn.execute("SELECT src_file, token FROM imports"):
                src_m = _module_of(src_file)
                tok_head = str(token or "").replace("\\", "/").split(".")[0].split("/")[0].lstrip(".")
                if src_m == mod and tok_head and tok_head != mod:
                    outbound[tok_head] += 1
                elif tok_head == mod and src_m != mod:
                    inbound[src_m] += 1
    except sqlite3.Error:
        pass

    return {
        "repo": root.name,
        "module": mod or "(root)",
        "indexed": True,
        "symbols": symbols,
        "inbound": [{"module": m, "weight": w} for m, w in inbound.most_common(12)],
        "outbound": [{"module": m, "weight": w} for m, w in outbound.most_common(12)],
    }


def format_atlas_l0(atlas: dict[str, Any], *, max_chars: int = 420) -> list[str]:
    """Render L0 Atlas into compact, prompt-cache-stable lines for SessionStart."""
    lines: list[str] = []
    mods = atlas.get("modules") or []
    if mods:
        parts = []
        for m in mods[:8]:
            s = f"{m['name']}({m['files']}f"
            if m.get("symbols"):
                s += f",{m['symbols']}s"
            s += ")"
            parts.append(s)
        lines.append("Modules: " + ", ".join(parts))
    edges = atlas.get("edges") or []
    if edges:
        eparts = [f"{e['src']}->{e['dst']}({e['weight']})" for e in edges[:6]]
        lines.append("Module edges: " + ", ".join(eparts))
    eps = atlas.get("entrypoints") or []
    if eps:
        lines.append("Entrypoints: " + ", ".join(eps[:5]))

    out: list[str] = []
    used = 0
    for ln in lines:
        if used + len(ln) + 1 > max_chars:
            break
        out.append(ln)
        used += len(ln) + 1
    return out


# ---------------------------------------------------------------------------
# 2. Cross-Session Hot-Path & Co-Change Graph
# ---------------------------------------------------------------------------

def refresh_git_cochange(repo_root: str | Path, *, max_commits: int = 120) -> int:
    """Incrementally populate git co-change edges when HEAD moves."""
    root = Path(repo_root).resolve()
    head = (_run_git(root, ["rev-parse", "HEAD"]) or "").strip()
    if not head:
        return 0
    try:
        with _atlas_conn(root) as conn:
            row = conn.execute("SELECT v FROM meta WHERE k = 'cochange_head'").fetchone()
            if row and row[0] == head:
                return 0
    except sqlite3.Error:
        return 0

    raw = _run_git(root, ["log", "--name-only", "--pretty=format:---", f"-n{max_commits}"], timeout=1.2)
    if not raw:
        return 0

    pair_counts: Counter[tuple[str, str]] = Counter()
    for block in raw.split("---"):
        files = sorted({ln.strip().replace("\\", "/") for ln in block.splitlines() if ln.strip()})
        if 2 <= len(files) <= _MAX_COMMIT_FILES:
            for i in range(len(files)):
                for j in range(i + 1, len(files)):
                    pair_counts[(files[i], files[j])] += 1

    now = time.time()
    try:
        with _atlas_conn(root) as conn:
            conn.execute("UPDATE cochange_edges SET git_weight = 0.0")
            for (a, b), cnt in pair_counts.items():
                conn.execute(
                    """
                    INSERT INTO cochange_edges(src, dst, git_weight, session_weight, updated_at)
                    VALUES (?, ?, ?, 0.0, ?)
                    ON CONFLICT(src, dst) DO UPDATE SET git_weight = excluded.git_weight, updated_at = excluded.updated_at
                    """,
                    (a, b, float(cnt), now),
                )
            conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('cochange_head', ?)", (head,))
    except sqlite3.Error:
        return 0
    return len(pair_counts)


def record_session_coaccess(repo_root: str | Path, files: list[str]) -> int:
    """Record files accessed/edited together in a session to boost hot-path edges."""
    clean = sorted({str(f).replace("\\", "/").lstrip("./") for f in files if f})[:_MAX_COMMIT_FILES]
    if len(clean) < 2:
        return 0
    root = Path(repo_root).resolve()
    now = time.time()
    updated = 0
    try:
        with _atlas_conn(root) as conn:
            for i in range(len(clean)):
                for j in range(i + 1, len(clean)):
                    conn.execute(
                        """
                        INSERT INTO cochange_edges(src, dst, git_weight, session_weight, updated_at)
                        VALUES (?, ?, 0.0, 1.0, ?)
                        ON CONFLICT(src, dst) DO UPDATE SET
                            session_weight = cochange_edges.session_weight + 1.0,
                            updated_at = excluded.updated_at
                        """,
                        (clean[i], clean[j], now),
                    )
                    updated += 1
    except sqlite3.Error:
        return 0
    return updated


def query_hot_neighbors(
    repo_root: str | Path,
    target_files: list[str],
    *,
    limit: int = 8,
    refresh_git: bool = True,
) -> list[dict[str, Any]]:
    """Return top-K co-changed/co-accessed neighbor files for target_files."""
    root = Path(repo_root).resolve()
    if refresh_git:
        refresh_git_cochange(root)
    targets = {str(f).replace("\\", "/").lstrip("./") for f in target_files if f}
    if not targets:
        return []
    scores: dict[str, dict[str, float]] = defaultdict(lambda: {"git": 0.0, "session": 0.0, "score": 0.0})
    try:
        with _atlas_conn(root) as conn:
            for t in targets:
                for src, dst, gw, sw in conn.execute(
                    "SELECT src, dst, git_weight, session_weight FROM cochange_edges WHERE src = ? OR dst = ?",
                    (t, t),
                ):
                    other = dst if src == t else src
                    if other in targets:
                        continue
                    scores[other]["git"] += float(gw)
                    scores[other]["session"] += float(sw)
                    scores[other]["score"] += float(gw) + 1.5 * float(sw)
    except sqlite3.Error:
        return []

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1]["score"], kv[0]))[:limit]
    return [
        {
            "file": f,
            "score": round(v["score"], 2),
            "git_weight": round(v["git"], 1),
            "session_weight": round(v["session"], 1),
        }
        for f, v in ranked
        if v["score"] > 0
    ]


# ---------------------------------------------------------------------------
# 3. Shared Cross-Session Structured Project Fact Sheet
# ---------------------------------------------------------------------------

def record_project_fact(repo_root: str | Path, key: str, value: str, kind: str = "invariant") -> bool:
    """Persist a deduplicated project invariant/command/gotcha across sessions."""
    k = key.strip()[:64]
    v = redact(value.strip())[:160]
    if not k or not v:
        return False
    try:
        with _atlas_conn(repo_root) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO project_facts(key, value, kind, updated_at) VALUES (?, ?, ?, ?)",
                (k, v, kind.strip()[:24] or "invariant", time.time()),
            )
        return True
    except sqlite3.Error:
        return False


def build_project_factsheet(repo_root: str | Path, *, max_chars: int = 360) -> list[str]:
    """Build deterministic, prompt-cache-stable project metadata + persisted invariants."""
    root = Path(repo_root).resolve()
    stack: list[str] = []
    cmds: list[str] = []

    if (root / "pyproject.toml").is_file():
        stack.append("python")
        cmds.append("pytest")
    if (root / "Cargo.toml").is_file():
        stack.append("rust")
        cmds.append("cargo test")
    if (root / "go.mod").is_file():
        stack.append("go")
        cmds.append("go test ./...")
    pkg_json = root / "package.json"
    if pkg_json.is_file():
        stack.append("node")
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace")[:65536])
            scripts = data.get("scripts") if isinstance(data, dict) else None
            if isinstance(scripts, dict):
                for name in ("test", "build", "lint", "typecheck"):
                    if name in scripts:
                        cmds.append(f"npm run {name}")
        except (OSError, ValueError):
            pass

    lines: list[str] = []
    if stack:
        line = f"Stack: {', '.join(stack)}"
        if cmds:
            line += f" | Cmds: {', '.join(dict.fromkeys(cmds))}"
        lines.append(line)

    try:
        with _atlas_conn(root) as conn:
            rows = conn.execute(
                "SELECT key, value FROM project_facts ORDER BY key ASC LIMIT 6"
            ).fetchall()
            for k, v in rows:
                lines.append(f"{k}: {v}")
    except sqlite3.Error:
        pass

    out: list[str] = []
    used = 0
    for ln in lines:
        if used + len(ln) + 1 > max_chars:
            break
        out.append(ln)
        used += len(ln) + 1
    return out


# ---------------------------------------------------------------------------
# 4. Diff-Aware Cross-Session Continuity ("Since Last Session" Delta)
# ---------------------------------------------------------------------------

def session_git_delta(
    repo_root: str | Path,
    *,
    record: bool = True,
    max_chars: int = 240,
) -> list[str]:
    """Compare current git HEAD/dirty files against the last session cursor."""
    root = Path(repo_root).resolve()
    head = (_run_git(root, ["rev-parse", "--short", "HEAD"]) or "").strip()
    if not head:
        return []
    branch = (_run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"]) or "").strip()
    status_raw = _run_git(root, ["status", "--porcelain=v1", "--untracked-files=normal"]) or ""
    dirty = sorted({
        ln[3:].strip().replace("\\", "/")
        for ln in status_raw.splitlines()
        if len(ln) > 3 and ln[3:].strip()
    })

    prev_head = ""
    prev_dirty: list[str] = []
    try:
        with _atlas_conn(root) as conn:
            row = conn.execute("SELECT head_sha, dirty_json FROM session_cursor WHERE id = 1").fetchone()
            if row:
                prev_head = str(row[0] or "")
                try:
                    prev_dirty = json.loads(row[1] or "[]")
                except ValueError:
                    prev_dirty = []
            if record:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO session_cursor(id, head_sha, branch, dirty_json, updated_at)
                    VALUES (1, ?, ?, ?, ?)
                    """,
                    (head, branch, json.dumps(dirty[:50]), time.time()),
                )
    except sqlite3.Error:
        return []

    if not prev_head:
        return []

    parts: list[str] = []
    if prev_head != head:
        cnt_raw = (_run_git(root, ["rev-list", "--count", f"{prev_head}..{head}"]) or "").strip()
        cnt_note = f" (+{cnt_raw} commits)" if cnt_raw.isdigit() else ""
        parts.append(f"HEAD {prev_head}..{head}{cnt_note}")

    newly_dirty = [f for f in dirty if f not in set(prev_dirty)]
    if newly_dirty:
        shown = ", ".join(redact(f) for f in newly_dirty[:4])
        extra = f" (+{len(newly_dirty) - 4})" if len(newly_dirty) > 4 else ""
        parts.append(f"newly dirty: {shown}{extra}")

    if not parts:
        return []
    line = "Since last session: " + "; ".join(parts)
    if len(line) > max_chars:
        line = line[: max_chars - 3].rstrip() + "..."
    return [line]


# ---------------------------------------------------------------------------
# 5. Compact Graph Serialization DSL for LLMs
# ---------------------------------------------------------------------------

def format_graph_dsl(action: str, payload: dict[str, Any]) -> str:
    """Render graph/atlas/cochange payloads as ultra-compact edge-list DSL."""
    if action == "repo_atlas":
        lines = [f"[atlas:{payload.get('repo', '')} src={payload.get('source', '')}]"]
        mods = payload.get("modules") or []
        if mods:
            lines.append("M: " + " ".join(
                f"{m['name']}({m['files']}f/{m.get('symbols', 0)}s)" for m in mods
            ))
        edges = payload.get("edges") or []
        if edges:
            lines.append("E: " + " ".join(f"{e['src']}->{e['dst']}:{e['weight']}" for e in edges))
        eps = payload.get("entrypoints") or []
        if eps:
            lines.append("EP: " + " ".join(eps))
        return "\n".join(lines)

    if action == "module_surface":
        lines = [f"[surface:{payload.get('repo', '')}/{payload.get('module', '')}]"]
        inb = payload.get("inbound") or []
        outb = payload.get("outbound") or []
        if inb:
            lines.append("IN: " + " ".join(f"{x['module']}->{payload.get('module')}:{x['weight']}" for x in inb))
        if outb:
            lines.append("OUT: " + " ".join(f"{payload.get('module')}->{x['module']}:{x['weight']}" for x in outb))
        for s in (payload.get("symbols") or []):
            sig = f" {s['sig']}" if s.get("sig") else ""
            lines.append(f"{s['file']}:{s['line']} {s['kind']} {s['name']}{sig}")
        return "\n".join(lines)

    if action == "hot_neighbors":
        neighbors = payload.get("neighbors") or []
        lines = [f"[hot:{payload.get('repo', '')} for={','.join(payload.get('targets') or [])}]"]
        if not neighbors:
            lines.append("(none)")
        else:
            for n in neighbors:
                lines.append(f"{n['file']} score={n['score']} (git={n['git_weight']} sess={n['session_weight']})")
        return "\n".join(lines)

    if action == "get_code_graph":
        edges = payload.get("edges") or []
        lines = [f"[graph:{payload.get('repo', '')} edges={len(edges)}]"]
        for e in edges:
            loc = f" @{e['file']}:{e['line']}" if e.get("file") else ""
            lines.append(f"{e.get('source', '')} -> {e.get('target', '')} [{e.get('kind', '')}]{loc}")
        if payload.get("truncated"):
            lines.append("... (truncated)")
        return "\n".join(lines)

    return json.dumps(payload, separators=(",", ":"))
