"""Write settings shared by the local archive and source index."""
from __future__ import annotations

import sqlite3


def journal_mode(version: tuple[int, ...] = sqlite3.sqlite_version_info) -> str:
    # SQLite documents a WAL-reset race in earlier releases, with two backport branches.
    fixed = (version >= (3, 51, 3) or (3, 44, 6) <= version < (3, 45, 0)
             or (3, 50, 7) <= version < (3, 51, 0))
    return "WAL" if fixed else "DELETE"


def configure_writer(connection: sqlite3.Connection) -> None:
    mode = journal_mode()
    current = connection.execute("PRAGMA journal_mode").fetchone()[0]
    if current.upper() != mode:
        actual = connection.execute(f"PRAGMA journal_mode={mode}").fetchone()[0]
        if actual.upper() != mode:
            raise sqlite3.OperationalError(f"Could not select SQLite {mode} journaling")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA temp_store=MEMORY")
