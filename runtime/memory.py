"""Workspace-scoped local memory with explicit provenance and bounded recall."""
from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import sqlite3
import time
import unicodedata
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit
from urllib.request import url2pathname

from runtime.config import state_home
from runtime.redaction import redact, strip_private_regions
from runtime.sqlite_store import configure_writer

_TEXT_LIMIT = 4_000
_EVIDENCE_LIMIT = 2_000
_TERMS = re.compile(r"\w+", re.UNICODE)
# Scripts written without word spaces: Han, kana, Hangul, Thai, Lao, Myanmar, Khmer.
_UNSEGMENTED = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff]{2,}")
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
CREATE TABLE IF NOT EXISTS memory_provenance (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    source_type TEXT NOT NULL,
    reference TEXT NOT NULL,
    PRIMARY KEY(memory_id, source_type, reference)
);
CREATE TABLE IF NOT EXISTS memory_claims (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    topic TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY(memory_id, topic)
);
CREATE INDEX IF NOT EXISTS memory_claims_topic ON memory_claims(topic);
CREATE TABLE IF NOT EXISTS memory_topic_dependencies (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    topic TEXT NOT NULL,
    dependency TEXT NOT NULL,
    PRIMARY KEY(memory_id, topic, dependency)
);
CREATE INDEX IF NOT EXISTS memory_topic_dependencies_topic ON memory_topic_dependencies(topic);
CREATE TABLE IF NOT EXISTS memory_meta (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_files (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    file_hash TEXT,
    PRIMARY KEY(memory_id, path)
);
CREATE INDEX IF NOT EXISTS memory_files_path ON memory_files(path);
CREATE TABLE IF NOT EXISTS memory_file_injections (
    session_id TEXT NOT NULL,
    path TEXT NOT NULL,
    revision TEXT NOT NULL,
    injected_at INTEGER NOT NULL,
    PRIMARY KEY(session_id, path, revision)
);
CREATE TABLE IF NOT EXISTS memory_authority (
    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
    record_type TEXT NOT NULL,
    effect TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    source_revision TEXT,
    actor TEXT NOT NULL,
    resource TEXT NOT NULL,
    action TEXT NOT NULL,
    effective_from INTEGER,
    expires_at INTEGER,
    authority TEXT NOT NULL,
    status TEXT NOT NULL,
    promoted_by TEXT,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_authority_revisions (
    memory_id TEXT NOT NULL REFERENCES memory_authority(memory_id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    snapshot TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY(memory_id, revision)
);
CREATE TRIGGER IF NOT EXISTS memory_authority_revisions_immutable BEFORE UPDATE ON memory_authority_revisions
BEGIN SELECT RAISE(ABORT, 'authority revisions are immutable'); END;
CREATE TABLE IF NOT EXISTS memory_revisions (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    text TEXT NOT NULL,
    evidence TEXT NOT NULL,
    claims TEXT NOT NULL DEFAULT '[]',
    provenance TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY(memory_id, revision)
);
CREATE TABLE IF NOT EXISTS memory_reinforcement (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    day INTEGER NOT NULL,
    uses INTEGER NOT NULL,
    PRIMARY KEY(memory_id, day)
);
CREATE TABLE IF NOT EXISTS memory_observations (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    independence_key TEXT NOT NULL,
    polarity TEXT NOT NULL,
    source_revision TEXT,
    observed_at INTEGER NOT NULL,
    PRIMARY KEY(memory_id, independence_key)
);
CREATE TABLE IF NOT EXISTS memory_resolutions (
    id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    kept_id TEXT NOT NULL,
    superseded_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    reverted_at INTEGER
);
CREATE TABLE IF NOT EXISTS memory_ingest_events (
    stream TEXT NOT NULL,
    event_id TEXT NOT NULL,
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    PRIMARY KEY(stream, event_id)
);
CREATE TABLE IF NOT EXISTS forgotten_events (
    stream TEXT NOT NULL,
    event_id TEXT NOT NULL,
    PRIMARY KEY(stream, event_id)
);
CREATE TABLE IF NOT EXISTS memory_checkpoints (
    stream TEXT PRIMARY KEY,
    position TEXT NOT NULL,
    check_digest TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_embeddings (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    generation INTEGER NOT NULL,
    text_hash TEXT NOT NULL,
    dims INTEGER NOT NULL,
    vector TEXT NOT NULL,
    PRIMARY KEY(memory_id, generation)
);
CREATE TABLE IF NOT EXISTS memory_embedding_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Additive column migrations for databases created by earlier versions.
_COLUMN_MIGRATIONS = (
    ("memories", "acquisition_tokens", "INTEGER"),
    ("memories", "acquisition_basis", "TEXT"),
    ("memories", "superseded_by", "TEXT"),
    ("memories", "source_revision", "TEXT"),
    ("memory_provenance", "source_revision", "TEXT"),
)
# Columns hidden from public records while they are NULL (legacy rows, unknown values).
_OPTIONAL_COLUMNS = frozenset(column for table, column, _ in _COLUMN_MIGRATIONS if table == "memories")
_GENERATION_TRIGGERS = tuple(
    f"""CREATE TRIGGER IF NOT EXISTS memory_generation_{event.lower()} AFTER {event} ON memories BEGIN
        INSERT INTO memory_meta(key, value) VALUES ('generation', 1)
        ON CONFLICT(key) DO UPDATE SET value = value + 1;
    END""" for event in ("INSERT", "UPDATE", "DELETE")
)
_LEGACY_ACQUISITION_BASIS = ("hypothetical upper bound of the source evidence size (UTF-8 bytes / 4 heuristic); "
                             "an estimate, not a measured cost")
ACQUISITION_BASIS = ("caller-supplied estimate of source evidence tokens; method and upper-bound status "
                     "are unverified; not a measured cost")


def has_column(db: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in db.execute(f"PRAGMA table_info({table})"))


def has_table(db: sqlite3.Connection, table: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


# A record superseded by a live record is hidden from recall; if its superseder is
# deleted the supersession lapses automatically, so a deletion never hides evidence.
ACTIVE_SQL = "(superseded_by IS NULL OR superseded_by NOT IN (SELECT id FROM memories))"


def forget_rows(db: sqlite3.Connection, ids: list[str]) -> int:
    """Delete records by ID, retaining episode and ingestion-event tombstones; returns rows deleted."""
    deleted = 0
    for offset in range(0, len(ids), 400):
        chunk = ids[offset:offset + 400]
        marks = ",".join("?" for _ in chunk)
        db.execute("INSERT OR IGNORE INTO forgotten_episodes "
                   f"SELECT fingerprint, memory_id FROM episode_captures WHERE memory_id IN ({marks})", chunk)
        db.execute("INSERT OR IGNORE INTO forgotten_episodes "
                   f"SELECT fingerprint, id FROM memories WHERE kind='episode' AND id IN ({marks})", chunk)
        db.execute("INSERT OR IGNORE INTO forgotten_events SELECT stream, event_id "
                   f"FROM memory_ingest_events WHERE memory_id IN ({marks})", chunk)
        deleted += db.execute(f"DELETE FROM memories WHERE id IN ({marks})", chunk).rowcount
    return deleted


def _migrate(db: sqlite3.Connection) -> None:
    """Additively upgrade a legacy database; existing rows keep unknown (NULL) values."""
    for table, column, kind in _COLUMN_MIGRATIONS:
        if not has_column(db, table, column):
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    for trigger in _GENERATION_TRIGGERS:
        db.execute(trigger)
    # Older versions incorrectly asserted a bytes/4 method for arbitrary caller
    # values. Correct that exact legacy label without changing other provenance.
    db.execute("UPDATE memories SET acquisition_basis=? WHERE acquisition_basis=?",
               (ACQUISITION_BASIS, _LEGACY_ACQUISITION_BASIS))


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
    # Remove private spans before any HTML transformation can remove their
    # delimiters while leaving the content behind.
    s = _THINKING_RE.sub(" ", strip_private_regions(text))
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
    record = {key: row[key] for key in row.keys()
              if key != "fingerprint" and not (key in _OPTIONAL_COLUMNS and row[key] is None)}
    if record.get("acquisition_basis") == _LEGACY_ACQUISITION_BASIS:
        record["acquisition_basis"] = ACQUISITION_BASIS
    return record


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
        self._env = dict(env) if env is not None else None
        self.backend = backend if backend is not None else SQLiteMemoryBackend(state_home(env) / "memory")

    def _guard_write(self, value: object) -> None:
        from runtime.redaction import blocks_sensitive_persistence

        if blocks_sensitive_persistence(value, env=self._env):
            raise ValueError("Memory write blocked by sensitive persistence guard")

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
                _migrate(connection)
                _ensure_fts(connection)
            with connection:
                yield connection
        finally:
            connection.close()

    def _prepare(self, text: str, kind: str, source: str, evidence: str, session_id: str,
                 *, event_key: str | None = None, acquisition_tokens: int | None = None,
                 source_revision: str | None = None) -> dict[str, Any]:
        self._guard_write({"text": text, "kind": kind, "source": source,
                           "evidence": evidence, "session_id": session_id})
        text = _clean(text, _TEXT_LIMIT)
        if not text:
            raise ValueError("Memory text is required")
        kind = _label(kind, "kind")
        source = _label(source, "source")
        session_id = _clean(session_id, 128)
        evidence = _clean(evidence, _EVIDENCE_LIMIT)
        if kind == "episode" and (not session_id or not evidence):
            raise ValueError("Episode memory requires a session ID and evidence")
        if acquisition_tokens is not None and (
                isinstance(acquisition_tokens, bool) or not isinstance(acquisition_tokens, int)
                or acquisition_tokens < 0):
            raise ValueError("Acquisition tokens must be a non-negative integer or None (unknown)")
        if source_revision is not None:
            source_revision = _clean(source_revision, 128) or None
        fields = [kind, source, session_id, text, evidence]
        if event_key is not None:
            # A durable event identity keeps separate legitimate events with
            # identical text distinct while letting a replay of one event dedupe.
            fields.append("event:" + event_key)
        return {"text": text, "kind": kind, "source": source, "session_id": session_id,
                "evidence": evidence, "fingerprint": _fingerprint(*fields),
                "acquisition_tokens": acquisition_tokens, "source_revision": source_revision}

    def _insert(self, db: sqlite3.Connection, p: dict[str, Any]) -> dict[str, Any] | None:
        kind, fingerprint = p["kind"], p["fingerprint"]
        now = time.time_ns()
        if kind == "episode":
            if db.execute("SELECT 1 FROM forgotten_episodes WHERE fingerprint=?", (fingerprint,)).fetchone():
                return None
            existing = db.execute(
                "SELECT memories.* FROM episode_captures JOIN memories ON memories.id=episode_captures.memory_id "
                "WHERE episode_captures.fingerprint=?", (fingerprint,),
            ).fetchone()
            if existing is not None:
                return _public(existing)
        tokens = p["acquisition_tokens"]
        db.execute(
            """INSERT INTO memories(id, fingerprint, kind, source, session_id, text, evidence,
                                    created_at, updated_at, acquisition_tokens, acquisition_basis, source_revision)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(fingerprint) DO NOTHING""",
            (uuid.uuid4().hex, fingerprint, kind, p["source"], p["session_id"], p["text"], p["evidence"],
             now, now, tokens, ACQUISITION_BASIS if tokens is not None else None, p["source_revision"]),
        )
        row = db.execute("SELECT * FROM memories WHERE fingerprint=?", (fingerprint,)).fetchone()
        if kind == "episode":
            db.execute("INSERT INTO episode_captures VALUES (?, ?)", (fingerprint, row["id"]))
        return _public(row)

    @staticmethod
    def _extract_topic_dependency(db: sqlite3.Connection, record: dict[str, Any], prepared: dict[str, Any]) -> None:
        """Index only simple, explicitly sourced relationships as advisory links."""
        if not prepared["evidence"]:
            return
        match = re.fullmatch(r"\s*([\w][\w -]{1,63}?)\s+requires\s+([\w][\w -]{1,63}?)\s*[.!]?\s*", prepared["text"], re.IGNORECASE)
        if match:
            topic, dependency = (part.strip().casefold() for part in match.groups())
            if topic != dependency:
                db.execute("INSERT OR IGNORE INTO memory_topic_dependencies VALUES (?, ?, ?)",
                           (record["id"], topic, dependency))

    def capture(
        self,
        text: str,
        *,
        kind: str = "note",
        source: str = "manual",
        evidence: str = "",
        session_id: str = "",
        acquisition_tokens: int | None = None,
        source_revision: str | None = None,
        files: list[Any] | None = None,
    ) -> dict[str, Any] | None:
        """Persist one record. `acquisition_tokens` is an optional *estimate* (never zero-filled);
        `files` links the record to workspace files (paths or {path, hash} mappings)."""
        prepared = self._prepare(text, kind, source, evidence, session_id,
                                 acquisition_tokens=acquisition_tokens, source_revision=source_revision)
        with self._connect(write=True) as db:
            record = self._insert(db, prepared)
            if record is not None and files:
                from runtime.memory_files import link_files_in_txn
                link_files_in_txn(self, db, record["id"], files)
            # Only extract an explicitly stated, simple relationship from a sourced
            # record. Never turn free-form text into an authorization decision.
            if record is not None:
                self._extract_topic_dependency(db, record, prepared)
            return record

    def capture_episode(
        self, text: str, *, session_id: str, evidence: str = "", source: str = "continuity",
    ) -> dict[str, Any] | None:
        return self.capture(text, kind="episode", source=source, evidence=evidence, session_id=session_id)

    @staticmethod
    def _filter_sql(db: sqlite3.Connection, kind: str | None,
                    include_superseded: bool) -> tuple[str, tuple[Any, ...]]:
        clauses, params = [], []
        if kind is not None:
            clauses.append("kind=?")
            params.append(kind)
        if not include_superseded and has_column(db, "memories", "superseded_by"):
            clauses.append(ACTIVE_SQL)
        sql = "SELECT * FROM memories" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        return sql + " ORDER BY updated_at DESC, id", tuple(params)

    @staticmethod
    def _query_terms(query: str) -> tuple[str, set[str], set[str]]:
        query = unicodedata.normalize("NFKC", _clean(query, 512)).casefold()
        return query, set(_TERMS.findall(query)) - _STOP_WORDS, set(_UNSEGMENTED.findall(query))

    @staticmethod
    def _iter_matches(db: sqlite3.Connection, sql: str, params: tuple[Any, ...], query: str,
                      terms: set[str], substrings: set[str]):
        """Yield ((phrase, text hits, evidence hits, approximate), row) for every accepted row.

        SQLite's unicode61 tokenizer is not a superset of Python's casefold +
        _TERMS matching (for example, Straße/strasse and underscores), so FTS is
        not used as an exclusive candidate filter; this workspace-scoped scan is
        the reference semantics (see runtime.memory_eval.measure_fts_parity)."""
        for row in db.execute(sql, params):
            content = unicodedata.normalize("NFKC", row["text"]).casefold()
            evidence = unicodedata.normalize("NFKC", row["evidence"]).casefold()
            content_hits = len(terms.intersection(_TERMS.findall(content)))
            evidence_hits = len(terms.intersection(_TERMS.findall(evidence)))
            approximate = sum(term in content or term in evidence for term in substrings)
            if content_hits or evidence_hits or approximate:
                yield (query in content, content_hits, evidence_hits, approximate), row

    def recall(self, query: str = "", *, limit: int = 8, kind: str | None = None,
               explain: bool = False, include_superseded: bool = False) -> list[dict[str, Any]]:
        query, terms, substrings = self._query_terms(query)
        if query and not terms:
            return []
        limit = max(0, min(50, int(limit)))
        if not limit:
            return []
        kind = _label(kind, "kind") if kind is not None else None
        with self._connect() as db:
            if db is None:
                return []
            sql, params = self._filter_sql(db, kind, include_superseded)
            if not query:
                records = [_public(row) for row in db.execute(sql + " LIMIT ?", (*params, limit))]
                if explain:
                    for record in records:
                        record["recall_reason"] = {"order": "recently updated", "matched_text": [], "matched_evidence": []}
                return records
            def matches():
                return self._iter_matches(db, sql, params, query, terms, substrings)

            ranked = heapq.nlargest(limit, matches(), key=lambda match: match[0])
            records = []
            for _, row in ranked:
                record = _public(row)
                if explain:
                    content = unicodedata.normalize("NFKC", row["text"]).casefold()
                    evidence = unicodedata.normalize("NFKC", row["evidence"]).casefold()
                    record["recall_reason"] = {
                        "order": "phrase, exact terms, approximate substrings, then recency",
                        "phrase_in_text": query in content,
                        "matched_text": sorted(terms.intersection(_TERMS.findall(content))),
                        "matched_evidence": sorted(terms.intersection(_TERMS.findall(evidence))),
                        "approximate_substrings_text": sorted(term for term in substrings if term in content and term not in _TERMS.findall(content)),
                        "approximate_substrings_evidence": sorted(term for term in substrings if term in evidence and term not in _TERMS.findall(evidence)),
                    }
                records.append(record)
            return records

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

    def add_provenance(self, memory_id: str, source_type: str, reference: str,
                       *, source_revision: str | None = None) -> bool:
        """Attach an explicit, sanitized evidence reference without changing the memory text.

        `source_revision` optionally records the revision (commit, file hash) the reference was read at."""
        self._guard_write({"source_type": source_type, "reference": reference, "source_revision": source_revision})
        source_revision = (_clean(source_revision, 128) or None) if source_revision is not None else None
        source_type = _label(source_type, "provenance type")
        reference = _clean(reference, _EVIDENCE_LIMIT)
        if not reference:
            raise ValueError("Provenance reference is required")
        with self._connect(write=True) as db:
            if not db.execute("SELECT 1 FROM memories WHERE id=?", (memory_id,)).fetchone():
                return False
            db.execute("INSERT OR IGNORE INTO memory_provenance(memory_id, source_type, reference, source_revision) "
                       "VALUES (?, ?, ?, ?)", (memory_id, source_type, reference, source_revision))
            return True

    def provenance(self, memory_id: str) -> list[dict[str, str]]:
        """Return structured references scoped to this workspace, including legacy evidence."""
        with self._connect() as db:
            if db is None:
                return []
            row = db.execute("SELECT source, evidence FROM memories WHERE id=?", (memory_id,)).fetchone()
            if row is None:
                return []
            refs = ([{"source_type": row["source"], "reference": row["evidence"]}]
                    if row["evidence"] else [])
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_provenance'").fetchone():
                revision = ", source_revision" if has_column(db, "memory_provenance", "source_revision") else ""
                for item in db.execute(
                    f"SELECT source_type, reference{revision} FROM memory_provenance WHERE memory_id=? "
                    "ORDER BY source_type, reference", (memory_id,),
                ):
                    entry = {"source_type": item["source_type"], "reference": item["reference"]}
                    if revision and item["source_revision"] is not None:
                        entry["source_revision"] = item["source_revision"]
                    refs.append(entry)
            return refs

    def remove_provenance(self, memory_id: str, source_type: str, reference: str) -> bool:
        """Remove one explicit reference; the record's primary evidence is unchanged."""
        source_type = _label(source_type, "provenance type")
        reference = _clean(reference, _EVIDENCE_LIMIT)
        if not reference:
            raise ValueError("Provenance reference is required")
        with self._connect(write=True) as db:
            result = db.execute("DELETE FROM memory_provenance WHERE memory_id=? AND source_type=? AND reference=?",
                                (memory_id, source_type, reference))
            return result.rowcount > 0

    def set_claim(self, memory_id: str, topic: str, value: str) -> bool:
        """Associate an explicit claim for conflict review; never resolve conflicts automatically."""
        self._guard_write({"topic": topic, "value": value})
        topic = _clean(topic, 128).casefold()
        value = _clean(value, 512)
        if not topic or not value:
            raise ValueError("Claim topic and value are required")
        with self._connect(write=True) as db:
            if not db.execute("SELECT 1 FROM memories WHERE id=?", (memory_id,)).fetchone():
                return False
            db.execute("INSERT INTO memory_claims VALUES (?, ?, ?) ON CONFLICT(memory_id, topic) "
                       "DO UPDATE SET value=excluded.value", (memory_id, topic, value))
            return True

    def remove_claim(self, memory_id: str, topic: str, *, expected_value: str) -> bool:
        """Remove an explicit claim only if its reviewed value has not changed."""
        topic = _clean(topic, 128).casefold()
        expected_value = _clean(expected_value, 512)
        if not topic or not expected_value:
            raise ValueError("Claim topic and expected value are required")
        with self._connect(write=True) as db:
            result = db.execute("DELETE FROM memory_claims WHERE memory_id=? AND topic=? AND value=?",
                                (memory_id, topic, expected_value))
            return result.rowcount > 0

    def conflicts(self, topic: str) -> list[dict[str, Any]]:
        """List explicitly registered, disagreeing values; no semantic inference is made."""
        topic = _clean(topic, 128).casefold()
        if not topic:
            raise ValueError("Claim topic is required")
        with self._connect() as db:
            if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_claims'"
            ).fetchone():
                return []
            active = " AND " + ACTIVE_SQL.replace("superseded_by", "memories.superseded_by")                 if has_column(db, "memories", "superseded_by") else ""
            rows = [dict(row) for row in db.execute(
                "SELECT memories.id, memories.text, memories.updated_at, memory_claims.value "
                "FROM memory_claims JOIN memories ON memories.id=memory_claims.memory_id "
                "WHERE memory_claims.topic=?" + active + " ORDER BY memories.updated_at DESC, memories.id", (topic,),
            )]
            # Claim values may be case-sensitive identifiers, paths, or tokens.
            # Only fold the topic: suppressing a value difference here can hide
            # a real contradiction from a human reviewer.
            return rows if len({row['value'] for row in rows}) > 1 else []

    def set_topic_dependency(self, memory_id: str, topic: str, dependency: str, *, remove: bool = False) -> bool:
        """Link two topics to a specific, reviewable workspace memory."""
        self._guard_write({"topic": topic, "dependency": dependency})
        topic, dependency = (_clean(value, 128).casefold() for value in (topic, dependency))
        if not topic or not dependency or topic == dependency:
            raise ValueError("Distinct nonempty topics are required")
        with self._connect(write=True) as db:
            if remove:
                return db.execute("DELETE FROM memory_topic_dependencies WHERE memory_id=? AND topic=? AND dependency=?",
                                  (memory_id, topic, dependency)).rowcount > 0
            if not db.execute("SELECT 1 FROM memories WHERE id=?", (memory_id,)).fetchone():
                return False
            db.execute("INSERT OR IGNORE INTO memory_topic_dependencies VALUES (?, ?, ?)",
                       (memory_id, topic, dependency))
            return True

    def governing_claims(self, topics: list[str], *, limit: int = 20, depth: int = 0) -> dict[str, Any]:
        """Retrieve explicitly linked claims, without deciding their authority or applicability."""
        cleaned = list(dict.fromkeys(_clean(topic, 128).casefold() for topic in topics))
        if not cleaned or len(cleaned) > 20 or any(not topic for topic in cleaned):
            raise ValueError("Provide 1-20 nonempty claim topics")
        if not 1 <= limit <= 50:
            raise ValueError("Limit must be between 1 and 50")
        if not 0 <= depth <= 3:
            raise ValueError("Depth must be between 0 and 3")
        links: list[dict[str, str]] = []
        graph_truncated = False
        with self._connect() as db:
            if db is not None:
                # One snapshot for dependencies and claims, including on read-only connections.
                db.execute("BEGIN")
            if db is not None and depth and has_table(db, "memory_topic_dependencies"):
                frontier = list(cleaned)
                visited = set(cleaned)
                active = " AND " + ACTIVE_SQL.replace("superseded_by", "memories.superseded_by") if has_column(db, "memories", "superseded_by") else ""
                for _ in range(depth):
                    following = []
                    for topic in frontier:
                        for edge in db.execute(
                            "SELECT d.topic, d.dependency, d.memory_id FROM memory_topic_dependencies d "
                            "JOIN memories ON memories.id=d.memory_id WHERE d.topic=?" + active +
                            " ORDER BY d.dependency, d.memory_id LIMIT 51", (topic,)):
                            if len(links) >= 50:
                                graph_truncated = True
                                break
                            links.append(dict(edge))
                            target = edge["dependency"]
                            if target not in visited:
                                if len(visited) >= 50:
                                    graph_truncated = True
                                    continue
                                visited.add(target)
                                cleaned.append(target)
                                following.append(target)
                        if graph_truncated:
                            break
                    frontier = following
                    if not frontier or graph_truncated:
                        break
                # A depth limit is a coverage boundary even if no more nodes are followed.
                if frontier and not graph_truncated:
                    marks = ",".join("?" for _ in frontier)
                    graph_truncated = bool(db.execute(
                        "SELECT 1 FROM memory_topic_dependencies d JOIN memories ON memories.id=d.memory_id "
                        f"WHERE d.topic IN ({marks})" + active + " LIMIT 1", frontier).fetchone())
            if db is None or not has_table(db, "memory_claims"):
                rows = []
            else:
                placeholders = ",".join("?" for _ in cleaned)
                active = " AND " + ACTIVE_SQL.replace("superseded_by", "memories.superseded_by") if has_column(db, "memories", "superseded_by") else ""
                rows = [dict(row) for row in db.execute(
                    "SELECT memory_claims.topic, memory_claims.value, memories.id, memories.text, "
                    "memories.source, memories.evidence, memories.updated_at FROM memory_claims "
                    "JOIN memories ON memories.id=memory_claims.memory_id "
                    f"WHERE memory_claims.topic IN ({placeholders})" + active +
                    " ORDER BY memory_claims.topic, memories.updated_at DESC, memories.id LIMIT ?",
                    (*cleaned, limit + 1),
                )]
        truncated = len(rows) > limit
        rows = rows[:limit]
        authority: dict[str, dict[str, Any]] = {}
        if rows:
            try:
                with self._connect() as adb:
                    if adb is not None and has_table(adb, "memory_authority"):
                        ids = [row["id"] for row in rows]
                        marks = ",".join("?" for _ in ids)
                        for a in adb.execute(
                                "SELECT memory_id, record_type, effect, status, authority, source_type, expires_at "
                                f"FROM memory_authority WHERE memory_id IN ({marks})", ids):
                            authority[a["memory_id"]] = {
                                "record_type": a["record_type"], "effect": a["effect"], "status": a["status"],
                                "authority": a["authority"], "source_type": a["source_type"],
                                "expires_at": a["expires_at"]}
            except Exception:
                authority = {}  # advisory annotation only; never fail retrieval on it
        grouped = {topic: [] for topic in cleaned}
        for row in rows:
            claim = {
                "id": row["id"], "value": row["value"], "preview": self.preview({
                    "id": row["id"], "kind": "claim", "created_at": row["updated_at"], "text": row["text"]
                })["preview"], "source": row["source"], "evidence": row["evidence"]
            }
            if row["id"] in authority:
                claim["authority_record"] = authority[row["id"]]
            grouped[row["topic"]].append(claim)
        return {"topics": grouped,
                "conflicts": [topic for topic, claims in grouped.items() if len({c["value"] for c in claims}) > 1],
                "missing": [topic for topic, claims in grouped.items() if not claims] if not truncated else [],
                "unresolved_topics": [topic for topic, claims in grouped.items() if not claims] if truncated else [],
                "dependencies": links, "dependency_coverage": "truncated" if graph_truncated else ("not_requested" if depth == 0 else "bounded"),
                "truncated": truncated, "authorization": "unknown",
                "notice": "Advisory explicit claims only; source authority, freshness, applicability and completeness are unverified."}

    def timeline(self, anchor: str, *, before: int = 3, after: int = 3,
                 same_session: bool = False, source: str | None = None) -> list[dict[str, Any]]:
        if not 0 <= before <= 10 or not 0 <= after <= 10:
            raise ValueError("Timeline bounds must be between 0 and 10")
        with self._connect() as db:
            if db is None:
                return []
            row = db.execute("SELECT * FROM memories WHERE id=?", (anchor,)).fetchone()
            if row is None:
                return []
            if same_session and not row["session_id"]:
                raise ValueError("Anchor has no session ID; same-session timeline is unavailable")
            clauses = []
            filters: list[Any] = []
            if same_session:
                clauses.append("session_id=?")
                filters.append(row["session_id"])
            if source is not None:
                clauses.append("source=?")
                filters.append(_label(source, "source"))
            restriction = " AND " + " AND ".join(clauses) if clauses else ""
            key = (row["created_at"], anchor)
            earlier = db.execute(
                "SELECT * FROM memories WHERE (created_at,id)<(?,?)" + restriction + " ORDER BY created_at DESC,id DESC LIMIT ?",
                (*key, *filters, before),
            ).fetchall()
            later = db.execute(
                "SELECT * FROM memories WHERE (created_at,id)>(?,?)" + restriction + " ORDER BY created_at,id LIMIT ?",
                (*key, *filters, after),
            ).fetchall()
            results = []
            for item in [*reversed(earlier), row, *later]:
                preview = self.preview(_public(item))
                preview["source"] = item["source"]
                preview["session_relation"] = ("anchor" if item["id"] == anchor else
                    "unknown" if not row["session_id"] or not item["session_id"] else
                    "same" if item["session_id"] == row["session_id"] else "different")
                results.append(preview)
            return results

    def edit(self, memory_id: str, text: str, *, evidence: str | None = None) -> dict[str, Any] | None:
        self._guard_write({"text": text, "evidence": evidence})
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
            # Explicit references and claims describe the previous revision.  Do not
            # silently present them as evidence for changed text or evidence.
            if text != row["text"] or evidence != row["evidence"]:
                from runtime.memory_history import snapshot_revision
                snapshot_revision(db, row, reason="edit")
                db.execute("DELETE FROM memory_claims WHERE memory_id=?", (memory_id,))
                db.execute("DELETE FROM memory_topic_dependencies WHERE memory_id=?", (memory_id,))
                db.execute("DELETE FROM memory_provenance WHERE memory_id=?", (memory_id,))
                # Authority described the previous text/evidence, so it must not
                # survive an edit as an active trusted claim.
                if has_table(db, "memory_authority"):
                    updated = db.execute("UPDATE memory_authority SET status='stale', updated_at=? "
                                         "WHERE memory_id=? AND status='active'", (time.time_ns(), memory_id))
                    if updated.rowcount:
                        from runtime.memory_authority import _log
                        _log(db, memory_id, "stale:memory edited")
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
            db.execute("INSERT OR IGNORE INTO forgotten_events SELECT stream, event_id "
                       "FROM memory_ingest_events WHERE memory_id=?", (memory_id,))
            return db.execute("DELETE FROM memories WHERE id=?", (memory_id,)).rowcount == 1

    def prune(self, *, older_than_days: float, kind: str | None = None,
              apply: bool = False) -> dict[str, Any]:
        """Preview or delete stale records in this workspace, retaining episode tombstones."""
        import math
        if not math.isfinite(older_than_days) or older_than_days <= 0:
            raise ValueError("Retention age must be a positive finite number of days")
        kind = _label(kind, "kind") if kind is not None else None
        now = time.time_ns()
        cutoff = 0 if older_than_days >= now / 86_400_000_000_000 else int(now - older_than_days * 86_400_000_000_000)
        where = "updated_at < ?" + (" AND kind=?" if kind is not None else "")
        params = (cutoff, kind) if kind is not None else (cutoff,)
        with self._connect(write=apply) as db:
            if db is None:
                return {"matched": 0, "deleted": 0, "cutoff_ns": cutoff}
            count = db.execute("SELECT COUNT(*) FROM memories WHERE " + where, params).fetchone()[0]
            if apply and count:
                db.execute("INSERT OR IGNORE INTO forgotten_episodes "
                           "SELECT episode_captures.fingerprint, episode_captures.memory_id "
                           "FROM episode_captures JOIN memories ON memories.id=episode_captures.memory_id "
                           "WHERE " + where.replace("updated_at", "memories.updated_at").replace("kind=?", "memories.kind=?"), params)
                db.execute("INSERT OR IGNORE INTO forgotten_episodes SELECT fingerprint, id FROM memories "
                           "WHERE kind='episode' AND " + where, params)
                db.execute("INSERT OR IGNORE INTO forgotten_events SELECT stream, event_id FROM memory_ingest_events "
                           "WHERE memory_id IN (SELECT id FROM memories WHERE " + where + ")", params)
                db.execute("DELETE FROM memories WHERE " + where, params)
            return {"matched": count, "deleted": count if apply else 0, "cutoff_ns": cutoff}

    def export(self, *, include_metadata: bool = False) -> list[dict[str, Any]]:
        with self._connect() as db:
            if db is None:
                return []
            records = [_public(row) for row in db.execute("SELECT * FROM memories ORDER BY created_at, id")]
            if include_metadata:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                references: dict[str, list[dict[str, str]]] = {}
                claims: dict[str, list[dict[str, str]]] = {}
                if 'memory_provenance' in tables:
                    for item in db.execute("SELECT memory_id, source_type, reference FROM memory_provenance ORDER BY source_type, reference"):
                        references.setdefault(item['memory_id'], []).append({'source_type': item['source_type'], 'reference': item['reference']})
                if 'memory_claims' in tables:
                    for item in db.execute("SELECT memory_id, topic, value FROM memory_claims ORDER BY topic"):
                        claims.setdefault(item['memory_id'], []).append({'topic': item['topic'], 'value': item['value']})
                for record in records:
                    record['provenance'] = references.get(record['id'], [])
                    record['claims'] = claims.get(record['id'], [])
            return records

    # -- lifecycle extensions: implemented in focused sibling modules -------------------
    def history(self, memory_id: str, *, full: bool = False) -> dict[str, Any] | None:
        from runtime.memory_history import history
        return history(self, memory_id, full=full)

    def restore(self, memory_id: str, revision: int) -> dict[str, Any] | None:
        from runtime.memory_history import restore
        return restore(self, memory_id, revision)

    def consolidate(self, **kwargs: Any) -> dict[str, Any]:
        from runtime.memory_history import consolidate
        return consolidate(self, **kwargs)

    def link_file(self, memory_id: str, path: str, file_hash: str | None = None) -> bool:
        from runtime.memory_files import link_file
        return link_file(self, memory_id, path, file_hash)

    def record_use(self, ids: list[str], **kwargs: Any) -> int:
        from runtime.memory_rank import record_use
        return record_use(self, ids, **kwargs)

    def ranked_recall(self, prompt: str, **kwargs: Any) -> list[dict[str, Any]]:
        from runtime.memory_rank import ranked_recall
        return ranked_recall(self, prompt, **kwargs)

    def dedupe_candidates(self, **kwargs: Any) -> dict[str, Any]:
        from runtime.memory_dedupe import dedupe_candidates
        return dedupe_candidates(self, **kwargs)

    def recall_page(self, query: str = "", **kwargs: Any) -> dict[str, Any]:
        from runtime.memory_paging import recall_page
        return recall_page(self, query, **kwargs)

    def authority(self, verb: str, memory_id: str = "", **kwargs: Any) -> Any:
        """declare|promote|correct|revoke|inspect|explain|check|refresh|validate|supersede over versioned authority records."""
        from runtime import memory_authority as m
        fn = {"declare": m.declare, "promote": m.promote, "correct": m.correct, "revoke": m.revoke,
              "inspect": m.inspect, "explain": m.explain, "refresh": m.refresh_source,
              "validate": m.validate_source}.get(verb)
        if verb == "supersede":
            return m.supersede(self, memory_id, kwargs["new_id"])
        if verb == "check":
            return m.check(self, **kwargs)
        if fn is None:
            raise ValueError("Unknown authority action")
        return fn(self, memory_id, **kwargs)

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


def file_context(workspace: str, file_path: str, revision: str, session_id: str,
                 *, env: Mapping[str, str] | None = None, mark: bool = True) -> str | None:
    """Previews-only, redacted, labelled-historical memory linked to `file_path`, or None.

    Fails open (None) on any error, when nothing relevant exists, or when the same
    (session, file, revision) was already injected. `mark=False` peeks without
    recording the dedupe gate. See docs/memory.md."""
    try:
        from runtime.memory_files import file_context as _file_context
        return _file_context(workspace, file_path, revision, session_id, env=env, mark=mark)
    except Exception:
        return None
