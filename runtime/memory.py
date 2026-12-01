"""Workspace-scoped local memory with explicit provenance and bounded recall."""
from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit
from urllib.request import url2pathname

from runtime.config import state_home
from runtime.redaction import redact
from runtime.sqlite_store import configure_writer

_TEXT_LIMIT = 4_000
_EVIDENCE_LIMIT = 2_000
_TERMS = re.compile(r"\w+", re.UNICODE)
_STOP_WORDS = frozenset("a an and are at be for from in is of on or that the this to was were with".split())
_LABEL = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    session_id TEXT NOT NULL,
    text TEXT NOT NULL,
    evidence TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS memories_updated ON memories(updated_at DESC, id);
CREATE TABLE IF NOT EXISTS forgotten_episodes (
    fingerprint TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episode_captures (
    fingerprint TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE
);
"""


_FTS_CREATE = '''
CREATE VIRTUAL TABLE memories_fts USING fts5(
    text, evidence, content='memories', content_rowid='rowid',
    tokenize="unicode61 tokenchars '_'"
)
'''
_FTS_TRIGGERS = (
    '''CREATE TRIGGER memories_fts_insert AFTER INSERT ON memories BEGIN
        INSERT INTO memories_fts(rowid, text, evidence)
        VALUES (new.rowid, new.text, new.evidence);
    END''',
    '''CREATE TRIGGER memories_fts_delete AFTER DELETE ON memories BEGIN
        INSERT INTO memories_fts(memories_fts, rowid, text, evidence)
        VALUES ('delete', old.rowid, old.text, old.evidence);
    END''',
    '''CREATE TRIGGER memories_fts_update AFTER UPDATE OF text, evidence ON memories BEGIN
        INSERT INTO memories_fts(memories_fts, rowid, text, evidence)
        VALUES ('delete', old.rowid, old.text, old.evidence);
        INSERT INTO memories_fts(rowid, text, evidence)
        VALUES (new.rowid, new.text, new.evidence);
    END''',
)


def _has_fts(db: sqlite3.Connection) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts'"
    ).fetchone() is not None


def _ensure_fts(db: sqlite3.Connection) -> None:
    if _has_fts(db):
        return
    try:
        db.execute(_FTS_CREATE)
    except sqlite3.OperationalError as error:
        if "no such module" in str(error):
            return
        raise
    for trigger in _FTS_TRIGGERS:
        db.execute(trigger)
    db.execute("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')")


class MemoryBackend(Protocol):
    def connect(self, scope: str, *, write: bool) -> sqlite3.Connection | None:
        """Open a connection for the scope, or return None for a missing read store."""


class SQLiteMemoryBackend:
    """One SQLite database per workspace, rooted in Terser's state directory."""

    def __init__(self, base: Path):
        self.base = base

    def connect(self, scope: str, *, write: bool) -> sqlite3.Connection | None:
        path = self.base / (scope + ".sqlite3")
        if write:
            self.base.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(path, timeout=5)
        else:
            if not path.is_file():
                return None
            connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        return connection


_THINKING_RE = re.compile(r"<thinking>.*?</thinking>", re.IGNORECASE | re.DOTALL)
_UNSAFE_HTML_RE = re.compile(r"<(?:script|iframe|object|embed|style)\b[^>]*>.*?</(?:script|iframe|object|embed|style)>", re.IGNORECASE | re.DOTALL)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_memory_text(text: str) -> str:
    """Strip <thinking> blocks, unsafe HTML, control chars, and non-http(s)/mailto links."""
    if not text:
        return ""
    s = _THINKING_RE.sub(" ", text)
    s = _UNSAFE_HTML_RE.sub(" ", s)
    s = _CTRL_CHARS_RE.sub("", s)

    def _safe_link(m: re.Match[str]) -> str:
        label, url = m.group(1), m.group(2)
        low = url.strip().lower()
        if low.startswith(("http://", "https://", "mailto:")):
            return m.group(0)
        return label

    return _MD_LINK_RE.sub(_safe_link, s)


def _clean(value: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError("Memory text and metadata must be strings")
    value = sanitize_memory_text(value)
    value = redact(value, command=True)
    value = "".join(ch for ch in value if ch.isprintable() or ch in "\n\t").strip()
    return value[:limit]


def _label(value: str, name: str) -> str:
    if not isinstance(value, str) or not _LABEL.fullmatch(value):
        raise ValueError(f"Invalid memory {name}")
    return value


def _fingerprint(*fields: str) -> str:
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()


def _public(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys() if key != "fingerprint"}


class MemoryStore:
    """Persist and retrieve evidence-linked records within one workspace."""

    def __init__(
        self,
        workspace: str,
        env: Mapping[str, str] | None = None,
        *,
        backend: MemoryBackend | None = None,
    ):
        if not isinstance(workspace, str) or not workspace.strip():
            raise ValueError("Memory requires a workspace")
        if workspace.startswith("file://"):
            uri = urlsplit(workspace)
            if not uri.path or uri.query or uri.fragment:
                raise ValueError("Memory requires a local workspace path")
            if uri.netloc and uri.netloc.lower() != "localhost":
                if os.name != "nt":
                    raise ValueError("Memory requires a local workspace path")
                workspace = f"//{uri.netloc}{url2pathname(uri.path)}"
            else:
                workspace = url2pathname(uri.path)
        self.workspace = os.path.normcase(os.path.realpath(os.path.abspath(workspace)))
        self.scope = hashlib.sha256(self.workspace.encode("utf-8")).hexdigest()
        self.backend = backend if backend is not None else SQLiteMemoryBackend(state_home(env) / "memory")

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection | None]:
        connection = self.backend.connect(self.scope, write=write)
        if connection is None:
            if write:
                raise sqlite3.OperationalError("Memory backend did not open a writable store")
            yield None
            return
        try:
            connection.row_factory = sqlite3.Row
            if write:
                configure_writer(connection)
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA secure_delete=ON")
                connection.executescript(_SCHEMA)
                connection.execute("BEGIN IMMEDIATE")
                _ensure_fts(connection)
            with connection:
                yield connection
        finally:
            connection.close()

    def capture(
        self,
        text: str,
        *,
        kind: str = "note",
        source: str = "manual",
        evidence: str = "",
        session_id: str = "",
    ) -> dict[str, Any] | None:
        text = _clean(text, _TEXT_LIMIT)
        if not text:
            raise ValueError("Memory text is required")
        kind = _label(kind, "kind")
        source = _label(source, "source")
        session_id = _clean(session_id, 128)
        evidence = _clean(evidence, _EVIDENCE_LIMIT)
        if kind == "episode" and (not session_id or not evidence):
            raise ValueError("Episode memory requires a session ID and evidence")
        fingerprint = _fingerprint(kind, source, session_id, text, evidence)
        now = time.time_ns()
        with self._connect(write=True) as db:
            if kind == "episode":
                if db.execute("SELECT 1 FROM forgotten_episodes WHERE fingerprint=?", (fingerprint,)).fetchone():
                    return None
                existing = db.execute(
                    "SELECT memories.* FROM episode_captures JOIN memories ON memories.id=episode_captures.memory_id "
                    "WHERE episode_captures.fingerprint=?", (fingerprint,),
                ).fetchone()
                if existing is not None:
                    return _public(existing)
            db.execute(
                """INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(fingerprint) DO NOTHING""",
                (uuid.uuid4().hex, fingerprint, kind, source, session_id, text, evidence, now, now),
            )
            row = db.execute("SELECT * FROM memories WHERE fingerprint=?", (fingerprint,)).fetchone()
            if kind == "episode":
                db.execute("INSERT INTO episode_captures VALUES (?, ?)", (fingerprint, row["id"]))
            return _public(row)

    def capture_episode(
        self, text: str, *, session_id: str, evidence: str = "", source: str = "continuity",
    ) -> dict[str, Any] | None:
        return self.capture(text, kind="episode", source=source, evidence=evidence, session_id=session_id)

    def recall(self, query: str = "", *, limit: int = 8, kind: str | None = None) -> list[dict[str, Any]]:
        query = _clean(query, 512).casefold()
        terms = set(_TERMS.findall(query)) - _STOP_WORDS
        if query and not terms:
            return []
        limit = max(0, min(50, int(limit)))
        if not limit:
            return []
        kind = _label(kind, "kind") if kind is not None else None
        sql = "SELECT * FROM memories"
        params = ()
        if kind is not None:
            sql += " WHERE kind=?"
            params = (kind,)
        sql += " ORDER BY updated_at DESC, id"
        with self._connect() as db:
            if db is None:
                return []
            if not query:
                return [_public(row) for row in db.execute(sql + " LIMIT ?", (*params, limit))]
            def matches():
                rows = db.execute(sql, params)
                if terms and all(term.isascii() for term in terms) and _has_fts(db):
                    expression = " OR ".join('"' + term + '"' for term in sorted(terms))
                    condition = "kind=? AND " if kind is not None else ""
                    try:
                        rows = db.execute(
                            "SELECT * FROM memories WHERE " + condition
                            + "rowid IN (SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?) "
                            + "ORDER BY updated_at DESC, id",
                            (*params, expression),
                        )
                    except sqlite3.OperationalError:
                        pass
                for row in rows:
                    content = row["text"].casefold()
                    evidence = row["evidence"].casefold()
                    content_hits = len(terms.intersection(_TERMS.findall(content)))
                    evidence_hits = len(terms.intersection(_TERMS.findall(evidence)))
                    if content_hits or evidence_hits:
                        yield (query in content, content_hits, evidence_hits), row

            ranked = heapq.nlargest(limit, matches(), key=lambda match: match[0])
            return [_public(row) for _, row in ranked]

    @staticmethod
    def preview(record: dict[str, Any]) -> dict[str, Any]:
        text = " ".join(record["text"].split())
        return {"id": record["id"], "kind": record["kind"], "created_at": record["created_at"],
                "preview": text if len(text) <= 160 else text[:157] + "..."}

    def details(self, ids: list[str]) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(ids))
        if not 1 <= len(ids) <= 20:
            raise ValueError("Provide 1–20 distinct memory IDs")
        with self._connect() as db:
            if db is None:
                return []
            placeholders = ",".join("?" for _ in ids)
            records = {row["id"]: _public(row) for row in db.execute(
                f"SELECT * FROM memories WHERE id IN ({placeholders})", ids
            )}
        return [records[memory_id] for memory_id in ids if memory_id in records]

    def timeline(self, anchor: str, *, before: int = 3, after: int = 3) -> list[dict[str, Any]]:
        if not 0 <= before <= 10 or not 0 <= after <= 10:
            raise ValueError("Timeline bounds must be between 0 and 10")
        with self._connect() as db:
            if db is None:
                return []
            row = db.execute("SELECT * FROM memories WHERE id=?", (anchor,)).fetchone()
            if row is None:
                return []
            key = (row["created_at"], anchor)
            earlier = db.execute(
                "SELECT * FROM memories WHERE (created_at,id)<(?,?) ORDER BY created_at DESC,id DESC LIMIT ?",
                (*key, before),
            ).fetchall()
            later = db.execute(
                "SELECT * FROM memories WHERE (created_at,id)>(?,?) ORDER BY created_at,id LIMIT ?",
                (*key, after),
            ).fetchall()
            return [self.preview(_public(item)) for item in [*reversed(earlier), row, *later]]

    def edit(self, memory_id: str, text: str, *, evidence: str | None = None) -> dict[str, Any] | None:
        text = _clean(text, _TEXT_LIMIT)
        if not text:
            raise ValueError("Memory text is required")
        if evidence is not None:
            evidence = _clean(evidence, _EVIDENCE_LIMIT)
        with self._connect(write=True) as db:
            row = db.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
            if row is None:
                return None
            if evidence is None:
                evidence = row["evidence"]
            if row["kind"] == "episode" and not evidence:
                raise ValueError("Episode memory requires evidence")
            fingerprint = _fingerprint(row["kind"], row["source"], row["session_id"], text, evidence)
            duplicate = db.execute("SELECT 1 FROM memories WHERE fingerprint=? AND id!=?", (fingerprint, memory_id))
            if duplicate.fetchone():
                raise ValueError("An equivalent memory already exists")
            db.execute(
                "UPDATE memories SET text=?, evidence=?, fingerprint=?, updated_at=? WHERE id=?",
                (text, evidence, fingerprint, time.time_ns(), memory_id),
            )
            return _public(db.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone())

    def delete(self, memory_id: str) -> bool:
        with self._connect(write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO forgotten_episodes "
                "SELECT fingerprint, memory_id FROM episode_captures WHERE memory_id=?", (memory_id,),
            )
            db.execute(
                "INSERT OR IGNORE INTO forgotten_episodes "
                "SELECT fingerprint, id FROM memories WHERE id=? AND kind='episode'", (memory_id,),
            )
            return db.execute("DELETE FROM memories WHERE id=?", (memory_id,)).rowcount == 1

    def export(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            if db is None:
                return []
            return [_public(row) for row in db.execute("SELECT * FROM memories ORDER BY created_at, id")]

    def repair(self) -> dict[str, Any]:
        """Check SQLite integrity and rebuild indexes when the database is readable."""
        try:
            with self._connect(write=True) as db:
                issues = [row[0] for row in db.execute("PRAGMA quick_check") if row[0] != "ok"]
                if issues:
                    return {"ok": False, "issues": issues, "reindexed": False}
                db.execute("REINDEX")
                if _has_fts(db):
                    db.execute("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')")
                issues = [row[0] for row in db.execute("PRAGMA integrity_check") if row[0] != "ok"]
                issues.extend(f"Broken reference in {row[0]} row {row[1]}"
                              for row in db.execute("PRAGMA foreign_key_check"))
                if issues:
                    db.rollback()
                return {"ok": not issues, "issues": issues, "reindexed": not issues}
        except sqlite3.DatabaseError as error:
            return {"ok": False, "issues": [str(error)], "reindexed": False}
