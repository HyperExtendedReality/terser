"""Persistent backup/restore of the context-sandbox SQLite database (``sandbox.db``).

Backups live in ``<state>/backups``. The Rust ``terser-snapshot`` binary (feature ``snapshot``) is
used when found (``.sqlite.zst``); otherwise a pure-Python path writes ``.sqlite.gz``. Both take a
consistent ``VACUUM INTO`` snapshot, check ``PRAGMA integrity_check``, and publish atomically
(temp file beside the destination, fsync, rename). A free-space preflight runs before any write.

Restore verifies the snapshot, takes a ``sandbox.db.pre-restore`` safety copy of the live database,
removes stale WAL/SHM sidecars (the Rust restore refuses them) and publishes atomically. Restore
needs exclusive access: stop running Terser/MCP processes first.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
_PREFIX = "sandbox-"
_EXTS = (".sqlite.zst", ".sqlite.gz")
_MARGIN = 1024 * 1024
KEEP_DEFAULT = 5


def backup_dir(env: dict[str, str] | None = None) -> Path:
    from runtime.config import state_home

    return state_home(env) / "backups"


def _db_path(env: dict[str, str] | None) -> Path:
    from runtime import context_sandbox

    return context_sandbox._db_path(env)


def snapshot_binary(env: dict[str, str] | None = None) -> str | None:
    e = env if env is not None else os.environ
    names = ("terser-snapshot.exe", "terser-snapshot") if os.name == "nt" else ("terser-snapshot",)
    cands: list[Path] = []
    if e.get("TERSER_SNAPSHOT_BIN"):
        cands.append(Path(e["TERSER_SNAPSHOT_BIN"]))
    if e.get("TERSER_FAST_BIN"):
        cands += [Path(e["TERSER_FAST_BIN"]).parent / n for n in names]
    for base in (_ROOT / "bin", _ROOT / "native" / "terser-fast" / "target" / "release"):
        cands += [base / n for n in names]
    for c in cands:
        if c.is_file():
            return str(c)
    return None


def _free(path: Path) -> int:
    p = path
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(p).free


def _db_bytes(db: Path) -> int:
    return sum(p.stat().st_size for p in (db, Path(f"{db}-wal")) if p.is_file())


def _check_space(dest_dir: Path, need: int) -> str | None:
    free = _free(dest_dir)
    if free < need + _MARGIN:
        return f"insufficient free space in {dest_dir}: need ~{need + _MARGIN} bytes, have {free}"
    return None


def _run_native(binary: str, args: list[str]) -> dict[str, Any]:
    proc = subprocess.run([binary, *args], capture_output=True, text=True, timeout=600,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        return {"error": (proc.stderr or proc.stdout or "terser-snapshot failed").strip()[:300]}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": "terser-snapshot gave unparseable output"}


def _fsync_replace(tmp: Path, dest: Path) -> None:
    with tmp.open("r+b") as fh:
        os.fsync(fh.fileno())
    os.replace(tmp, dest)


def _python_snapshot(db: Path, out: Path) -> dict[str, Any]:
    raw = out.with_name(out.name + ".raw.tmp")
    gz = out.with_name(out.name + ".gz.tmp")
    try:
        with closing(sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=30)) as conn:
            conn.execute("VACUUM INTO ?", (str(raw),))
        with closing(sqlite3.connect(raw)) as chk:
            if chk.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return {"error": "snapshot failed integrity_check"}
        digest = hashlib.sha256()
        total = 0
        with raw.open("rb") as src, gzip.open(gz, "wb", compresslevel=6) as dst:
            for chunk in iter(lambda: src.read(1 << 20), b""):
                digest.update(chunk)
                total += len(chunk)
                dst.write(chunk)
        _fsync_replace(gz, out)
        return {"uncompressed_bytes": total, "compressed_bytes": out.stat().st_size, "sha256": digest.hexdigest()}
    except (sqlite3.Error, OSError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        for t in (raw, gz):
            try:
                t.unlink()
            except OSError:
                pass


def list_backups(env: dict[str, str] | None = None) -> list[dict[str, Any]]:
    d = backup_dir(env)
    if not d.is_dir():
        return []
    rows = [{"name": p.name, "path": str(p), "bytes": p.stat().st_size, "mtime": p.stat().st_mtime}
            for p in d.iterdir() if p.name.startswith(_PREFIX) and p.name.endswith(_EXTS)]
    return sorted(rows, key=lambda r: r["mtime"], reverse=True)


def prune(keep: int, env: dict[str, str] | None = None) -> list[str]:
    gone = []
    for row in list_backups(env)[max(1, keep):]:
        try:
            Path(row["path"]).unlink()
            gone.append(row["name"])
        except OSError:
            pass
    return gone


def create(env: dict[str, str] | None = None, *, out: str | None = None, native: bool = True,
           keep: int = KEEP_DEFAULT) -> dict[str, Any]:
    db = _db_path(env)
    if not db.is_file():
        return {"error": f"no sandbox database at {db}"}
    binary = snapshot_binary(env) if native else None
    ext = ".sqlite.zst" if binary else ".sqlite.gz"
    if out:
        dest = Path(out)
    else:
        stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"
        dest = backup_dir(env) / f"{_PREFIX}{stamp}{ext}"
        n = 1
        while dest.exists():  # never overwrite; auto-named backups stay unique and time-ordered
            dest = backup_dir(env) / f"{_PREFIX}{stamp}-{n}{ext}"
            n += 1
    if dest.exists():
        return {"error": f"{dest} already exists"}
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = _db_bytes(db)
    problem = _check_space(dest.parent, 2 * size)  # VACUUM INTO copy + compressed output
    if problem:
        return {"error": problem, "preflight": True}
    res = _run_native(binary, ["create", str(db), str(dest)]) if binary else _python_snapshot(db, dest)
    if "error" in res:
        return res
    res.update(path=str(dest), engine="rust" if binary else "python")
    if not out:
        res["pruned"] = prune(keep, env)
    return res


def _read_snapshot_to(src: Path, tmp: Path) -> dict[str, Any]:
    if src.name.endswith(".gz"):
        with gzip.open(src, "rb") as fh, tmp.open("wb") as dst:
            shutil.copyfileobj(fh, dst, 1 << 20)
        return {}
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:
        return {"error": "restoring .zst needs terser-snapshot (cargo build --features snapshot) or Python 3.14+"}
    with zstd.open(src, "rb") as fh, tmp.open("wb") as dst:
        shutil.copyfileobj(fh, dst, 1 << 20)
    return {}


def _estimated_size(src: Path) -> int:
    if src.name.endswith(".gz"):
        try:
            with src.open("rb") as fh:
                fh.seek(-4, 2)
                return int.from_bytes(fh.read(4), "little") or src.stat().st_size * 8
        except OSError:
            pass
    return src.stat().st_size * 8


def restore(src: str, env: dict[str, str] | None = None, *, force: bool = False) -> dict[str, Any]:
    s = Path(src)
    if not s.is_file():
        return {"error": f"backup not found: {s}"}
    if not s.name.endswith(_EXTS):
        return {"error": "unrecognised backup extension (expected .sqlite.zst or .sqlite.gz)"}
    db = _db_path(env)
    if db.exists() and not force:
        return {"error": f"{db} exists; pass --force to replace it (a .pre-restore copy is kept)"}
    need = _estimated_size(s) + (_db_bytes(db) if db.exists() else 0)
    problem = _check_space(db.parent, need)
    if problem:
        return {"error": problem, "preflight": True}
    db.parent.mkdir(parents=True, exist_ok=True)
    safety = None
    if db.exists():
        safety = Path(f"{db}.pre-restore")
        try:
            with closing(sqlite3.connect(db, timeout=30)) as live:
                live.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                safety.unlink(missing_ok=True)
                live.execute("VACUUM INTO ?", (str(safety),))
        except (sqlite3.Error, OSError) as exc:
            return {"error": f"could not take safety copy ({type(exc).__name__}: {exc}); restore aborted"}
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)
    binary = snapshot_binary(env) if s.name.endswith(".zst") else None
    if binary:
        res = _run_native(binary, ["restore", str(s), str(db), "--force"])
        if "error" in res:
            return res
        res["engine"] = "rust"
    else:
        tmp = db.with_name(db.name + ".restore.tmp")
        try:
            err = _read_snapshot_to(s, tmp)
            if err:
                return err
            with closing(sqlite3.connect(tmp)) as chk:
                if chk.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    return {"error": "backup failed integrity_check; live database untouched"}
            _fsync_replace(tmp, db)
            res = {"engine": "python", "uncompressed_bytes": db.stat().st_size}
        except (sqlite3.Error, OSError, EOFError) as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            tmp.unlink(missing_ok=True)
    res.update(path=str(db), restored_from=str(s), safety_copy=str(safety) if safety else None)
    return res
