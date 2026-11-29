"""Durable per-repository edit batches shared by all hook processes."""
from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing, contextmanager
from itertools import islice
from pathlib import Path
from threading import Event, Thread
from typing import Callable, Iterable
from uuid import uuid4

_LEASE_SECONDS = 60


def _connect(directory: Path, repo: str) -> sqlite3.Connection:
    if not re.fullmatch(r"[\w.-]{1,160}", repo) or repo in {".", ".."}:
        raise ValueError("Invalid index queue name")
    directory.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(directory / f"{repo}.db", timeout=0.25)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS dirty (path TEXT PRIMARY KEY, version TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS worker (lease TEXT NOT NULL, expires REAL NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS reconciliation (checked_at REAL NOT NULL, outcome TEXT NOT NULL)")
    except BaseException:
        conn.close()
        raise
    return conn


def enqueue(directory: Path, repo: str, paths: Iterable[Path]) -> str | None:
    """Queue an edit and return a lease only when this caller should start the drainer."""
    token = uuid4().hex
    with closing(_connect(directory, repo)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany("INSERT OR REPLACE INTO dirty VALUES (?, ?)", ((str(path), token) for path in paths))
        now = time.time()
        if conn.execute("SELECT 1 FROM worker WHERE expires > ?", (now,)).fetchone():
            return None
        conn.execute("DELETE FROM worker")
        conn.execute("INSERT INTO worker VALUES (?, ?)", (token, now + _LEASE_SECONDS))
        return token


def _open_existing(directory: Path, repo: str, *, read_only: bool = False) -> sqlite3.Connection:
    path = (directory / f"{repo}.db").absolute()
    mode = "ro" if read_only else "rw"
    return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=0.05 if read_only else 0.25)


def release(directory: Path, repo: str, token: str) -> None:
    if not re.fullmatch(r"[\w.-]{1,160}", repo) or repo in {".", ".."} or not (directory / f"{repo}.db").is_file():
        return
    try:
        with closing(_open_existing(directory, repo)) as conn, conn:
            conn.execute("DELETE FROM worker WHERE lease = ?", (token,))
    except sqlite3.OperationalError:
        if (directory / f"{repo}.db").is_file():
            raise


def cancel(directory: Path, repo: str) -> None:
    """Drop queued changes and retire the current lease when the index is invalidated."""
    if not re.fullmatch(r"[\w.-]{1,160}", repo) or repo in {".", ".."} or not (directory / f"{repo}.db").is_file():
        return
    with closing(_connect(directory, repo)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM worker")
        conn.execute("DELETE FROM dirty")
        conn.execute("DELETE FROM reconciliation")


def status(directory: Path, repo: str) -> dict:
    """Summarize durable pending changes and the last checkout-wide scan."""
    result = {"pending": 0, "worker_running": False, "reconciled_at": None, "last_reconciliation": None}
    path = directory / f"{repo}.db"
    if not re.fullmatch(r"[\w.-]{1,160}", repo) or repo in {".", ".."} or not path.is_file():
        return result
    try:
        with closing(_open_existing(directory, repo, read_only=True)) as conn:
            result["pending"] = conn.execute("SELECT count(*) FROM dirty").fetchone()[0]
            result["worker_running"] = bool(
                conn.execute("SELECT 1 FROM worker WHERE expires > ?", (time.time(),)).fetchone()
            )
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'reconciliation'").fetchone():
                row = conn.execute("SELECT checked_at, outcome FROM reconciliation").fetchone()
                if row:
                    result["reconciled_at"], result["last_reconciliation"] = row
    except (OSError, sqlite3.Error):
        result["pending"] = None
    return result


@contextmanager
def _heartbeat(directory: Path, repo: str, token: str):
    stop = Event()

    def renew():
        while not stop.wait(_LEASE_SECONDS / 4):
            try:
                with closing(_open_existing(directory, repo)) as conn, conn:
                    cursor = conn.execute(
                        "UPDATE worker SET expires = ? WHERE lease = ?",
                        (time.time() + _LEASE_SECONDS, token),
                    )
                    if not cursor.rowcount:
                        return
            except (OSError, sqlite3.Error):
                # The main loop checks ownership before taking its next batch.
                continue

    thread = Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def drain(
    directory: Path,
    repo: str,
    token: str,
    reindex,
    *,
    reconcile: Callable[[], str] | None = None,
    reconcile_first: bool = False,
    interval: float = 15,
    idle_timeout: float = 120,
) -> bool:
    """Process dirty batches and optionally reconcile external edits during a bounded watch."""
    time.sleep(0.12)
    failed_once: set[tuple[str, str]] = set()
    deferred: set[tuple[str, str]] = set()
    deadline = time.monotonic() + idle_timeout
    next_scan = time.monotonic() + (0 if reconcile_first else interval)
    last_outcome = None
    try:
        with closing(_connect(directory, repo)) as conn, _heartbeat(directory, repo, token):
            while True:
                now = time.monotonic()
                scan_due = reconcile is not None and now >= next_scan
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if not conn.execute("SELECT 1 FROM worker WHERE lease = ?", (token,)).fetchone():
                        return True
                    with closing(conn.execute("SELECT path, version FROM dirty ORDER BY path")) as rows:
                        jobs = list(islice((row for row in rows if row not in deferred), 64))
                    if not jobs and not scan_due and (reconcile is None or now >= deadline):
                        conn.execute("DELETE FROM worker WHERE lease = ?", (token,))
                        return last_outcome != "failed" and conn.execute("SELECT 1 FROM dirty LIMIT 1").fetchone() is None
                if scan_due:
                    last_outcome = reconcile()
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        if not conn.execute("SELECT 1 FROM worker WHERE lease = ?", (token,)).fetchone():
                            return True
                        conn.execute("DELETE FROM reconciliation")
                        conn.execute("INSERT INTO reconciliation VALUES (?, ?)", (time.time(), last_outcome))
                    if last_outcome in {"file_limit", "missing_index", "missing_checkout"}:
                        reconcile = None
                    next_scan = time.monotonic() + interval
                    if last_outcome == "ready":
                        failed_once.clear()
                        deferred.clear()
                if not jobs:
                    if not scan_due:
                        time.sleep(max(0, min(0.25, next_scan - now, deadline - now)))
                    continue
                deadline = time.monotonic() + idle_timeout
                indexed = reindex(repo, [path for path, _ in jobs])
                completed = [(path, version) for path, version in jobs if path in indexed]
                with conn:
                    conn.executemany("DELETE FROM dirty WHERE path = ? AND version = ?", completed)
                failed = {job for job in jobs if job[0] not in indexed}
                deferred.update(failed & failed_once)
                failed_once.update(failed)
    finally:
        release(directory, repo, token)
