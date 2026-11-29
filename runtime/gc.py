"""State directory and code-index garbage collection for Terser.

Cleans up:
  * Dead-PID ``hook-worker-*.json`` files and orphaned ``hook-worker-*.lease`` files.
  * Aged per-session caches (``read-cache``, ``loop-state``, ``session-flags``,
    ``cmd-delta``, ``outline-cache``).
  * Code-index SQLite DBs whose workspace no longer exists, freelist compaction
    via ``VACUUM``, and LRU eviction when total index size exceeds ``max_index_total_mb``.

Stdlib only, fail-open, never deletes the active CWD's index unless ``force_index_evict=True``.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from runtime.config import normalize_workspace, state_home

_CACHE_DIRS = ("read-cache", "loop-state", "session-flags", "cmd-delta", "outline-cache")
_GC_LEASE_SECONDS = 86400.0
_LEASE_ORPHAN_SECONDS = 3600.0


def is_pid_alive(pid: int) -> bool:
    """Return True if a process with ``pid`` is currently running."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True  # Fail-safe: assume alive if API unavailable
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _remove_file(path: Path, dry_run: bool) -> int:
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    if not dry_run:
        try:
            path.unlink()
        except OSError:
            return 0
    return size


def _clean_workers(home: Path, now: float, dry_run: bool) -> tuple[int, int]:
    removed = 0
    reclaimed = 0
    live_keys: set[str] = set()
    for p in home.glob("hook-worker-*.json"):
        key = p.stem[len("hook-worker-"):]
        alive = False
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            pid = int(data.get("pid") or 0) if isinstance(data, dict) else 0
            alive = is_pid_alive(pid)
        except (OSError, ValueError, TypeError):
            alive = False
        if alive:
            live_keys.add(key)
        else:
            sz = _remove_file(p, dry_run)
            if sz or dry_run or not p.exists():
                removed += 1
                reclaimed += sz
    for p in home.glob("hook-worker-*.lease"):
        key = p.stem[len("hook-worker-"):]
        if key in live_keys:
            continue
        try:
            age = now - p.stat().st_mtime
        except OSError:
            continue
        if age >= _LEASE_ORPHAN_SECONDS:
            sz = _remove_file(p, dry_run)
            removed += 1
            reclaimed += sz
    return removed, reclaimed


def _clean_caches(home: Path, now: float, max_cache_age_days: int, dry_run: bool) -> tuple[int, int]:
    removed = 0
    reclaimed = 0
    cutoff = now - max(1, max_cache_age_days) * 86400.0
    for dirname in _CACHE_DIRS:
        d = home / dirname
        if not d.is_dir():
            continue
        try:
            for p in d.iterdir():
                if not p.is_file():
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                if st.st_mtime < cutoff:
                    sz = _remove_file(p, dry_run)
                    removed += 1
                    reclaimed += sz
        except OSError:
            continue
    return removed, reclaimed


def _vacuum_db(db_path: Path, dry_run: bool) -> tuple[bool, int]:
    try:
        before = db_path.stat().st_size
    except OSError:
        return False, 0
    try:
        conn = sqlite3.connect(str(db_path), timeout=0.5)
        try:
            row = conn.execute("PRAGMA freelist_count").fetchone()
            freelist = int(row[0]) if row else 0
            if freelist <= 0:
                return False, 0
            if dry_run:
                return True, 0
            conn.execute("VACUUM")
        finally:
            conn.close()
        after = db_path.stat().st_size
        return True, max(0, before - after)
    except (sqlite3.Error, OSError):
        return False, 0


def _evict_index(idx_dir: Path, stem: str, dry_run: bool) -> tuple[int, int]:
    removed = 0
    reclaimed = 0
    for target in (
        idx_dir / f"{stem}.db",
        idx_dir / f"{stem}.db-wal",
        idx_dir / f"{stem}.db-shm",
        idx_dir / f"{stem}.meta.json",
        idx_dir / "dirty" / f"{stem}.db",
    ):
        if target.is_file():
            reclaimed += _remove_file(target, dry_run)
            removed += 1
    return removed, reclaimed


def run_gc(
    *,
    env: dict[str, str] | None = None,
    dry_run: bool = False,
    max_index_age_days: int = 14,
    max_index_total_mb: int = 250,
    vacuum: bool = True,
    max_cache_age_days: int = 7,
    force_index_evict: bool = False,
    cwd: str | None = None,
) -> dict[str, Any]:
    """Run Terser state and code-index garbage collection."""
    home = state_home(env)
    now = time.time()
    removed_files = 0
    reclaimed_bytes = 0
    vacuumed_dbs = 0
    evicted_indexes = 0

    if not home.is_dir():
        return {
            "removed_files": 0,
            "vacuumed_dbs": 0,
            "evicted_indexes": 0,
            "reclaimed_bytes": 0,
            "dry_run": dry_run,
        }

    r, b = _clean_workers(home, now, dry_run)
    removed_files += r
    reclaimed_bytes += b

    r, b = _clean_caches(home, now, max_cache_age_days, dry_run)
    removed_files += r
    reclaimed_bytes += b

    idx_dir = home / "code-index"
    if idx_dir.is_dir():
        cwd_norm = normalize_workspace(cwd or os.getcwd()) if (cwd or os.getcwd()) else ""
        survivors: list[tuple[float, int, str, bool]] = []
        for db in sorted(idx_dir.glob("*.db")):
            stem = db.stem
            meta_path = idx_dir / f"{stem}.meta.json"
            ws_path = ""
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        ws_path = str(meta.get("root") or meta.get("workspace") or "")
                except (OSError, ValueError):
                    pass
            if ws_path and not Path(ws_path).exists():
                r, b = _evict_index(idx_dir, stem, dry_run)
                removed_files += r
                reclaimed_bytes += b
                evicted_indexes += 1
                continue
            if vacuum:
                vac_ok, saved = _vacuum_db(db, dry_run)
                if vac_ok:
                    vacuumed_dbs += 1
                    reclaimed_bytes += saved
            try:
                st = db.stat()
            except OSError:
                continue
            is_cwd = bool(ws_path and cwd_norm and normalize_workspace(ws_path) == cwd_norm)
            survivors.append((st.st_mtime, st.st_size, stem, is_cwd))

        max_bytes = max(1, max_index_total_mb) * 1024 * 1024
        total_bytes = sum(s[1] for s in survivors)
        if total_bytes > max_bytes:
            age_cutoff = now - max(1, max_index_age_days) * 86400.0
            survivors.sort(key=lambda s: s[0])  # oldest first
            for mtime, size, stem, is_cwd in survivors:
                if total_bytes <= max_bytes:
                    break
                if is_cwd and not force_index_evict:
                    continue
                if mtime >= age_cutoff and not force_index_evict:
                    continue
                r, b = _evict_index(idx_dir, stem, dry_run)
                removed_files += r
                reclaimed_bytes += b
                evicted_indexes += 1
                total_bytes -= size

    return {
        "removed_files": removed_files,
        "vacuumed_dbs": vacuumed_dbs,
        "evicted_indexes": evicted_indexes,
        "reclaimed_bytes": reclaimed_bytes,
        "dry_run": dry_run,
    }


def maybe_background_cleanup(env: dict[str, str] | None = None) -> bool:
    """Lease-debounced (24h) lightweight cleanup of dead workers and aged caches."""
    try:
        home = state_home(env)
        if not home.is_dir():
            return False
        lease = home / "gc.lease"
        now = time.time()
        try:
            if lease.is_file() and (now - lease.stat().st_mtime) < _GC_LEASE_SECONDS:
                return False
        except OSError:
            pass
        try:
            lease.write_text(str(int(now)), encoding="utf-8")
        except OSError:
            return False
        _clean_workers(home, now, dry_run=False)
        _clean_caches(home, now, max_cache_age_days=7, dry_run=False)
        return True
    except Exception:
        return False
