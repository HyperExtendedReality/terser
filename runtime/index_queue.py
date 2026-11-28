"""Durable per-repository edit batches shared by all hook processes."""
from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from itertools import islice
from pathlib import Path
from typing import Iterable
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


def release(directory: Path, repo: str, token: str) -> None:
    with closing(_connect(directory, repo)) as conn, conn:
        conn.execute("DELETE FROM worker WHERE lease = ?", (token,))


def drain(directory: Path, repo: str, token: str, reindex) -> bool:
    # Accumulate edits driven by one tool call or a quick burst of calls.
    time.sleep(0.12)
    failed_once: set[tuple[str, str]] = set()
    deferred: set[tuple[str, str]] = set()
    try:
        with closing(_connect(directory, repo)) as conn:
            while True:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if not conn.execute("SELECT 1 FROM worker WHERE lease = ?", (token,)).fetchone():
                        return True
                    with closing(conn.execute("SELECT path, version FROM dirty ORDER BY path")) as rows:
                        jobs = list(islice((row for row in rows if row not in deferred), 64))
                    if not jobs:
                        conn.execute("DELETE FROM worker WHERE lease = ?", (token,))
                        return conn.execute("SELECT 1 FROM dirty LIMIT 1").fetchone() is None
                    conn.execute("UPDATE worker SET expires = ? WHERE lease = ?", (time.time() + _LEASE_SECONDS, token))
                indexed = reindex(repo, [path for path, _ in jobs])
                completed = [(path, version) for path, version in jobs if path in indexed]
                with conn:
                    conn.executemany("DELETE FROM dirty WHERE path = ? AND version = ?", completed)
                failed = {job for job in jobs if job[0] not in indexed}
                deferred.update(failed & failed_once)
                failed_once.update(failed)
    finally:
        release(directory, repo, token)
