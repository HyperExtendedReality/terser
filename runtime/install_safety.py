"""Installer safety primitives: preflight, single-writer lock, rollback transaction, ownership
records and an opt-in, transparent update check.

Everything is local and offline by default. Ownership records say which files Terser generated
(path + sha256 + version) so a later upgrade/uninstall can tell Terser's content from the
user's: a file whose current hash differs from the recorded one is treated as user-modified
and is reported, not overwritten, by ``is_user_modified`` callers.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

from runtime.config import state_home

OWNERSHIP_FILE = "install-ownership.json"
LOCK_NAME = "install.lock"
LOCK_STALE_S = 600.0
MIN_PYTHON = (3, 9)


class InstallBusy(RuntimeError):
    """Another installer run holds the lock."""


def sha256_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def preflight(targets: Iterable[Path], env: Mapping[str, str] | None = None) -> list[str]:
    """Problems that should stop an install before anything is written ([] = proceed)."""
    problems: list[str] = []
    if sys.version_info < MIN_PYTHON:
        problems.append(f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ required, found {sys.version.split()[0]}")
    for t in targets:
        t = Path(t)
        parent = t.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        if not os.access(parent, os.W_OK):
            problems.append(f"cannot write under {parent}")
        if t.suffix == ".json" and t.is_file():
            try:
                text = t.read_text(encoding="utf-8").strip()
                if text and not isinstance(json.loads(text), dict):
                    problems.append(f"{t.name} is not a JSON object; refusing to overwrite")
            except (OSError, ValueError, UnicodeError):
                problems.append(f"{t.name} is unreadable or malformed JSON; refusing to overwrite")
    return problems


@contextmanager
def install_lock(env: Mapping[str, str] | None = None) -> Iterator[Path]:
    """Exclusive installer lock; stale locks (older than 10 min) are replaced."""
    base = state_home(dict(env) if env is not None else None)
    base.mkdir(parents=True, exist_ok=True)
    lock = base / LOCK_NAME
    for _ in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                age = time.time() - lock.stat().st_mtime
            except OSError:
                continue
            if age < LOCK_STALE_S:
                raise InstallBusy("another Terser install is running")
            try:
                lock.unlink()
            except OSError:
                raise InstallBusy("another Terser install is running")
    else:
        raise InstallBusy("could not acquire the install lock")
    try:
        yield lock
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


class Transaction:
    """Snapshot files before writing; ``rollback`` restores them (and deletes files that were new)."""

    def __init__(self) -> None:
        self._snap: dict[Path, bytes | None] = {}
        self.written: list[Path] = []

    def snapshot(self, path: Path) -> None:
        path = Path(path)
        if path in self._snap:
            return
        try:
            self._snap[path] = path.read_bytes()
        except OSError:
            self._snap[path] = None

    def write(self, path: Path, text: str, validate: Callable[[str], bool] | None = None) -> None:
        """Stage to a temp file, validate, then atomically replace."""
        path = Path(path)
        self.snapshot(path)
        if validate is not None and not validate(text):
            raise ValueError(f"staged content for {path.name} failed validation")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".terser-tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        self.written.append(path)

    def rollback(self) -> list[str]:
        """Restore every snapshotted file; returns paths that could not be restored."""
        failed: list[str] = []
        for path, data in self._snap.items():
            try:
                if data is None:
                    if path.exists():
                        path.unlink()
                else:
                    path.write_bytes(data)
            except OSError:
                failed.append(path.name)
        return failed


@contextmanager
def transaction() -> Iterator[Transaction]:
    tx = Transaction()
    try:
        yield tx
    except BaseException:
        failed = tx.rollback()
        if failed:
            print(f"[install] rollback incomplete for: {', '.join(failed)}", file=sys.stderr)
        raise


# ------------------------------------------------------------------ ownership

def _ownership_path(env: Mapping[str, str] | None = None) -> Path:
    return state_home(dict(env) if env is not None else None) / OWNERSHIP_FILE


def load_ownership(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    try:
        data = json.loads(_ownership_path(env).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("files"), dict) else {"files": {}}
    except (OSError, ValueError, UnicodeError):
        return {"files": {}}


def record_ownership(path: Path, version: str, env: Mapping[str, str] | None = None, host: str = "") -> None:
    """Record that Terser generated ``path`` with its current content hash."""
    data = load_ownership(env)
    data["files"][str(Path(path))] = {"sha256": sha256_file(Path(path)), "version": version,
                                      "host": host, "ts": int(time.time())}
    p = _ownership_path(env)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def forget_ownership(path: Path, env: Mapping[str, str] | None = None) -> None:
    data = load_ownership(env)
    if data["files"].pop(str(Path(path)), None) is not None:
        p = _ownership_path(env)
        p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def ownership_state(path: Path, env: Mapping[str, str] | None = None) -> str:
    """'unowned' (never recorded), 'owned' (matches record), 'modified' (user changed it), 'missing'."""
    rec = load_ownership(env)["files"].get(str(Path(path)))
    if rec is None:
        return "unowned"
    current = sha256_file(Path(path))
    if current is None:
        return "missing"
    return "owned" if current == rec.get("sha256") else "modified"


# ------------------------------------------------------------------ update check

def update_check(cfg: Mapping[str, Any], current: str,
                 fetch_latest: Callable[[], str] | None = None) -> dict[str, Any]:
    """Opt-in only (``update_check`` true in config); the fetcher is injected so nothing here
    touches the network by itself and offline operation is always a clean 'unavailable'."""
    if not cfg.get("update_check"):
        return {"status": "disabled", "detail": "update_check is off (no network request made)"}
    if fetch_latest is None:
        return {"status": "unavailable", "detail": "no update source configured"}
    try:
        latest = str(fetch_latest()).strip()
    except Exception:
        return {"status": "unavailable", "detail": "update source unreachable (offline?)"}
    return {"status": "current" if latest == current else "available", "current": current, "latest": latest,
            "detail": "network request was made because update_check is enabled"}
