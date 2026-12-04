"""Terser — Local SQLite FTS5 Context Sandbox & Session Continuity Store.

Every oversized command, MCP, or indexed doc/log output is:
  1. Scrubbed for credentials/API keys before hitting disk.
  2. Chunked with Markdown-heading & code-fence awareness.
  3. Indexed into a local SQLite FTS5 database (`~/.terser/sandbox.db`) with
     Porter stemming (`porter unicode61`) and BM25 relevance ranking, plus a
     trigram table for partial-word matches. Both rankings are merged with
     reciprocal rank fusion, and a query with no hits gets one spelling
     correction drawn from the archive's own words.

Also maintains a lightweight structured `session_events` log (recent edits &
errors per workspace) for instant, zero-latency compaction/session continuity.

100% Python stdlib (`sqlite3`), local-only, auto-pruned after 7 days, fail-open.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import base64
import math
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from runtime.config import ensure_vendor_paths, normalize_workspace, state_home

_TTL_SECONDS = 7 * 86400
_MAX_TOTAL_BYTES = 50 * 1024 * 1024  # 50 MB total archive cap
_CHUNK_LINES = 30
_CHUNK_OVERLAP = 2
_MAX_BLOCK_LINES = 80
_MAX_CHUNK_BYTES = 8192  # Bound indexed text even for minified or single-line output.
_MAX_SESSION_EVENTS = 200
_ID_RE = re.compile(r"^[0-9a-f]{6,32}$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+\S")
_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")
_RRF_K = 60
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_VOCAB_MAX_CHARS = 2 * 1024 * 1024

# Lightweight fallback secret patterns if vendored credential_patterns is unavailable
_FALLBACK_SECRET_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
    r")"
)


# Host whose agent will read emitted retrieval hints. Set by the hook dispatcher.
# Agent hosts get MCP `order(...)` calls (always available, no PATH dependency);
# standalone CLI use keeps the `terse` shell form.
_HINT_HOST: str | None = None
_MCP_HINT_HOSTS = frozenset({"claude", "codex", "antigravity", "agent"})


def set_hint_host(host: str | None) -> None:
    global _HINT_HOST
    _HINT_HOST = (host or "").strip().lower() or None


def _hint_host(env: dict[str, str] | None = None) -> str | None:
    if _HINT_HOST:
        return _HINT_HOST
    import os

    src = env if env is not None else os.environ
    # TERSER_CLIENT_ID is set by the MCP server configs for each agent host.
    raw = src.get("TERSER_HINT_HOST") or src.get("TERSER_CLIENT_ID") or ""
    return raw.strip().lower() or None


def retrieval_hint(archive_id: str, mode: str = "both", *, env: dict[str, str] | None = None) -> str:
    """Return a retrieval instruction for an archived output.

    ``mode``: ``query`` (FTS search), ``expand`` (line range), ``both``, or ``raw`` (full text).
    """
    aid = str(archive_id)
    if _hint_host(env) in _MCP_HINT_HOSTS:
        q = f'order(action="search_sandbox", args={{"archive_id": "{aid}", "query": "<terms>"}})'
        e = f'order(action="expand_sandbox", args={{"archive_id": "{aid}", "start_line": 1, "end_line": 100}})'
        r = f'order(action="expand_sandbox", args={{"archive_id": "{aid}"}})'
    else:
        q = f'terse query {aid} "<terms>"'
        e = f"terse expand {aid} 1 100"
        r = f"terse expand {aid} --raw"
    if mode == "query":
        return f"`{q}`"
    if mode == "expand":
        return f"`{e}`"
    if mode == "raw":
        return f"`{r}`"
    return f"`{q}` or `{e}`"


def redact_text(text: str, *, is_command: bool = False) -> str:
    """Scrub API keys, tokens, and secrets before persisting text to disk."""
    if not text:
        return ""
    try:
        from runtime import redaction

        return redaction.redact(text, command=is_command)
    except Exception:
        # Never persist input when the centralized privacy filter fails: the
        # credential-only fallback cannot detect private regions reliably.
        return "[Content withheld: redaction unavailable]"


def _chunk_lines(lines: list[str]) -> list[tuple[int, int, str]]:
    """Structure-aware chunking: respects Markdown headings and keeps code fences intact."""
    if not lines:
        return []
    chunks: list[tuple[int, int, str]] = []
    cur: list[str] = []
    cur_start = 1
    in_fence = False
    fence_marker = ""

    def flush(end_line: int) -> None:
        nonlocal cur
        if cur:
            body = "\n".join(cur)
            if body.strip():
                # Split encoded bytes only on UTF-8 boundaries.  Line labels refer
                # to the original output, including when a line spans chunks;
                # the complete redacted output remains stored independently.
                from runtime.archive_chunks import split_utf8

                line = cur_start
                for data_piece in split_utf8(body.encode("utf-8"), _MAX_CHUNK_BYTES):
                    piece = data_piece.decode("utf-8", errors="replace")
                    newlines = piece.count("\n")
                    last_line = line + newlines - int(piece.endswith("\n"))
                    # A whitespace-only fragment can sit between meaningful
                    # fragments of one long line. Keep it so byte-splitting
                    # never removes content from an indexed block.
                    chunks.append((line, min(end_line, last_line), piece))
                    line += newlines
            cur = []

    for idx, line in enumerate(lines, start=1):
        m_fence = _FENCE_RE.match(line)
        if m_fence:
            marker = m_fence.group(1)
            if not in_fence:
                # Start of fenced code block: flush prior chunk if already substantial
                if len(cur) >= _CHUNK_LINES // 2:
                    flush(idx - 1)
                    cur_start = idx
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            cur.append(line)
            if not in_fence and len(cur) >= _CHUNK_LINES:
                flush(idx)
                cur_start = idx + 1
            continue

        if not in_fence and _HEADING_RE.match(line) and cur:
            flush(idx - 1)
            cur_start = idx
            cur.append(line)
            continue

        if not cur:
            cur_start = idx
        cur.append(line)

        limit = _MAX_BLOCK_LINES if in_fence else _CHUNK_LINES
        if len(cur) >= limit:
            overlap = (
                cur[-_CHUNK_OVERLAP:]
                if (not in_fence and _CHUNK_OVERLAP > 0 and len(cur) > _CHUNK_OVERLAP and idx < len(lines))
                else []
            )
            flush(idx)
            if overlap:
                cur = list(overlap)
                cur_start = idx - len(overlap) + 1
            else:
                cur_start = idx + 1

    flush(len(lines))
    return chunks


_INITIALIZED_DBS: dict[str, int] = {}
_HAS_FTS5_CACHE: dict[str, bool] = {}
_HAS_TRIGRAM_CACHE: dict[str, bool] = {}


def _db_path(env: dict[str, str] | None = None) -> Path:
    return state_home(env) / "sandbox.db"


def _ensure_fts_table(conn: sqlite3.Connection) -> bool:
    """Ensure `chunks_fts` uses Porter stemming (`porter unicode61`), migrating if needed."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='chunks_fts'"
    ).fetchone()
    if row is not None:
        sql = str(row[0] or "").lower()
        if "porter" in sql:
            return True
        # Migrate legacy unstemmed FTS5 table in place
        try:
            conn.execute("DROP TABLE chunks_fts")
        except sqlite3.OperationalError:
            return True

    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                blob_id UNINDEXED,
                start_line UNINDEXED,
                end_line UNINDEXED,
                body,
                tokenize='porter unicode61'
            )
            """
        )
    except sqlite3.OperationalError:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chunks_plain (
                blob_id TEXT,
                start_line INTEGER,
                end_line INTEGER,
                body TEXT
            )
            """
        )
        return False

    # If we migrated an existing database with blobs, re-populate chunks_fts
    if row is not None:
        for bid, content in conn.execute("SELECT id, content FROM blobs").fetchall():
            chunks = _chunk_lines(str(content or "").splitlines())
            if chunks:
                conn.executemany(
                    "INSERT INTO chunks_fts (blob_id, start_line, end_line, body) VALUES (?, ?, ?, ?)",
                    [(str(bid), s, e, b) for s, e, b in chunks],
                )
    return True


def _connect(env: dict[str, str] | None = None) -> sqlite3.Connection:
    from runtime.sqlite_store import configure_hook_writer

    p = _db_path(env)
    key = str(p)
    cached_ver = _INITIALIZED_DBS.get(key)
    if cached_ver is not None and p.is_file():
        try:
            c = sqlite3.connect(key, timeout=0.25)
            row = c.execute("PRAGMA schema_version").fetchone()
            if row is not None and int(row[0]) == cached_ver:
                c.execute("PRAGMA busy_timeout=250")
                c.execute("PRAGMA synchronous=NORMAL")
                c.execute("PRAGMA temp_store=MEMORY")
                return c
            c.close()
        except sqlite3.DatabaseError:
            pass
        _INITIALIZED_DBS.pop(key, None)
        _HAS_FTS5_CACHE.pop(key, None)
        _HAS_TRIGRAM_CACHE.pop(key, None)

    p.parent.mkdir(parents=True, exist_ok=True)

    def _open_and_init() -> sqlite3.Connection:
        c = sqlite3.connect(key, timeout=0.25)
        try:
            configure_hook_writer(c, busy_ms=250)
        except sqlite3.Error:
            c.close()
            raise
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS blobs (
                id TEXT PRIMARY KEY,
                command TEXT,
                created_at REAL,
                total_lines INTEGER,
                total_bytes INTEGER,
                content TEXT
            )
            """
        )
        return c

    try:
        conn = _open_and_init()
    except sqlite3.DatabaseError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise
        heal_sqlite_db(p)
        conn = _open_and_init()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            workspace TEXT,
            kind TEXT,
            summary TEXT,
            created_at REAL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_events_ws_ts ON session_events (workspace, created_at DESC)"
    )
    has_fts = _ensure_fts_table(conn)
    _ensure_blob_session_column(conn)
    _ensure_blob_references(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS archive_occurrences (blob_id TEXT NOT NULL, session_id TEXT NOT NULL, workspace TEXT NOT NULL, command TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY(blob_id, session_id, workspace, command))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_archive_occurrences_scope ON archive_occurrences(workspace, session_id, created_at DESC)")
    conn.execute("CREATE TABLE IF NOT EXISTS archive_purge_barriers (scope TEXT NOT NULL, value TEXT NOT NULL, cutoff REAL NOT NULL, PRIMARY KEY(scope, value))")
    conn.execute("CREATE TABLE IF NOT EXISTS archive_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS archive_spool_watermark (id INTEGER PRIMARY KEY CHECK(id = 1), cutoff REAL NOT NULL)")
    # Durable event identities: a replayed spool item (crash after commit, before claim removal) is a no-op.
    conn.execute("CREATE TABLE IF NOT EXISTS spool_applied (eid TEXT PRIMARY KEY, applied_at REAL NOT NULL)")
    has_tri = _ensure_trigram_table(conn)
    ver_row = conn.execute("PRAGMA schema_version").fetchone()
    if ver_row is not None:
        _INITIALIZED_DBS[key] = int(ver_row[0])
    _HAS_FTS5_CACHE[key] = has_fts
    _HAS_TRIGRAM_CACHE[key] = has_tri
    return conn


def _ensure_blob_session_column(conn: sqlite3.Connection) -> None:
    """Add `blobs.session_id` to older databases so archives can be purged per session."""
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(blobs)").fetchall()}
        if "session_id" not in cols:
            conn.execute("ALTER TABLE blobs ADD COLUMN session_id TEXT DEFAULT ''")
    except sqlite3.Error:
        pass


def _ensure_blob_references(conn: sqlite3.Connection) -> None:
    """Migrate legacy ownership conservatively: older deduplication lost prior owners."""
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='blob_references'").fetchone()
    with conn:
        conn.execute("CREATE TABLE IF NOT EXISTS blob_references (blob_id TEXT NOT NULL, session_id TEXT NOT NULL, PRIMARY KEY (blob_id, session_id))")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_blob_references_session ON blob_references(session_id)")
        if not exists:
            conn.execute("INSERT OR IGNORE INTO blob_references SELECT id, COALESCE(session_id, '') FROM blobs")
            # The old schema recorded only the last owner; retain a legacy pin so
            # session purge cannot destroy references whose owners are unknowable.
            conn.execute("INSERT OR IGNORE INTO blob_references SELECT id, char(1) FROM blobs")
        else:
            # Repair blobs written by an interrupted migration or an older writer:
            # a blob with no owner at all gets the same conservative legacy pin.
            conn.execute(
                "INSERT OR IGNORE INTO blob_references SELECT id, char(1) FROM blobs "
                "WHERE id NOT IN (SELECT blob_id FROM blob_references)"
            )


def _ensure_trigram_table(conn: sqlite3.Connection) -> bool:
    """Ensure `chunks_tri` (FTS5 trigram, SQLite >= 3.34) exists; backfill it once from chunks_fts."""
    if _has_trigram(conn):
        return True
    if not _has_fts5(conn):
        return False
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS chunks_tri USING fts5(
                blob_id UNINDEXED,
                start_line UNINDEXED,
                end_line UNINDEXED,
                body,
                tokenize='trigram'
            )
            """
        )
    except sqlite3.OperationalError:
        return False
    try:
        with conn:
            rows = conn.execute(
                "SELECT blob_id, start_line, end_line, body FROM chunks_fts"
            ).fetchall()
            if rows:
                conn.executemany(
                    "INSERT INTO chunks_tri (blob_id, start_line, end_line, body) VALUES (?, ?, ?, ?)",
                    rows,
                )
    except sqlite3.Error:
        pass
    return True


def _has_trigram(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_tri'"
    ).fetchone()
    return row is not None


def _insert_chunks(conn: sqlite3.Connection, archive_id: str, chunks: list[tuple[int, int, str]]) -> None:
    """Write chunks to every search table that exists (Porter FTS5 or plain, plus trigram)."""
    if not chunks:
        return
    rows = [(archive_id, s, e, b) for s, e, b in chunks]
    table = "chunks_fts" if _has_fts5(conn) else "chunks_plain"
    conn.executemany(
        f"INSERT INTO {table} (blob_id, start_line, end_line, body) VALUES (?, ?, ?, ?)", rows
    )
    if _has_trigram(conn):
        conn.executemany(
            "INSERT INTO chunks_tri (blob_id, start_line, end_line, body) VALUES (?, ?, ?, ?)", rows
        )


def _session_from_env(env: dict[str, str] | None = None) -> str:
    src = env if env is not None else os.environ
    for key in ("TERSER_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID"):
        val = str(src.get(key) or "").strip()
        if val:
            return val[:80]
    return ""


def _has_fts5(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_fts'"
    ).fetchone()
    return row is not None


def _bump_epoch(conn: sqlite3.Connection) -> None:
    """Advance the archive epoch: any dedup/reference cache keyed to an older one is stale."""
    conn.execute(
        "INSERT INTO archive_meta(key, value) VALUES ('epoch', 1) "
        "ON CONFLICT(key) DO UPDATE SET value = value + 1"
    )


def archive_epoch(env: dict[str, str] | None = None) -> int | None:
    """Current archive epoch (bumped on delete, expiry, eviction and purge), or None if unknown.

    Callers that cache "this output equals archive X" (duplicate suppression) should
    store the epoch with the reference and treat a different or unknown value as stale.
    """
    try:
        with closing(_connect(env)) as conn:
            row = conn.execute("SELECT value FROM archive_meta WHERE key = 'epoch'").fetchone()
            return int(row[0]) if row else 0
    except (OSError, sqlite3.Error):
        return None


def archive_available(archive_id: str, env: dict[str, str] | None = None) -> bool:
    """True when ``archive_id`` can currently be expanded (live, unexpired, readable)."""
    try:
        return expand_output(archive_id, start_line=1, end_line=1, env=env) is not None
    except Exception:
        return False


def _delete_ids(conn: sqlite3.Connection, ids: list[str]) -> None:
    if not ids:
        return
    _bump_epoch(conn)
    use_fts = _has_fts5(conn)
    use_tri = _has_trigram(conn)
    for oid in ids:
        conn.execute("DELETE FROM archive_occurrences WHERE blob_id = ?", (oid,))
        conn.execute("DELETE FROM blob_references WHERE blob_id = ?", (oid,))
        conn.execute("DELETE FROM blobs WHERE id = ?", (oid,))
        if use_fts:
            conn.execute("DELETE FROM chunks_fts WHERE blob_id = ?", (oid,))
        else:
            conn.execute("DELETE FROM chunks_plain WHERE blob_id = ?", (oid,))
        if use_tri:
            conn.execute("DELETE FROM chunks_tri WHERE blob_id = ?", (oid,))


def _remove_archive_sidecars(ids: list[str], env: dict[str, str] | None) -> int:
    """Remove sidecars while the caller holds the database writer lock.

    An absent file is harmless; other errors must propagate so the database
    transaction retains ownership rather than reporting a successful purge.
    """
    removed = 0
    for directory in (_raw_archives_dir(env), state_home(env) / "archive"):
        for aid in ids:
            if not _ID_RE.fullmatch(aid):
                continue
            try:
                (directory / f"{aid}.txt").unlink()
                removed += 1
            except FileNotFoundError:
                pass
    return removed


def _prune_old(conn: sqlite3.Connection, now: float, max_bytes: int = _MAX_TOTAL_BYTES,
               env: dict[str, str] | None = None) -> None:
    cutoff = now - _TTL_SECONDS
    old_ids = [r[0] for r in conn.execute("SELECT id FROM blobs WHERE created_at < ?", (cutoff,)).fetchall()]
    _remove_archive_sidecars(old_ids, env)
    _delete_ids(conn, old_ids)

    # Sidecars can be created by the native executable or an earlier fallback
    # without ever being indexed. Retain a sidecar for any live database blob,
    # even if its own mtime is older than the blob's renewed retention time.
    for directory in (_raw_archives_dir(env), state_home(env) / "archive"):
        for path in directory.glob("*.txt"):
            if not _ID_RE.fullmatch(path.stem):
                continue
            try:
                stale = path.stat().st_mtime < cutoff
            except FileNotFoundError:
                continue
            if stale and conn.execute("SELECT 1 FROM blobs WHERE id = ?", (path.stem,)).fetchone() is None:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass

    row = conn.execute("SELECT COALESCE(SUM(total_bytes), 0) FROM blobs").fetchone()
    total = int(row[0] or 0) if row else 0
    if total > max_bytes:
        evict: list[str] = []
        for bid, bsz in conn.execute("SELECT id, total_bytes FROM blobs ORDER BY created_at ASC").fetchall():
            if total <= max_bytes:
                break
            evict.append(str(bid))
            total -= int(bsz or 0)
        _remove_archive_sidecars(evict, env)
        _delete_ids(conn, evict)

    # Also prune old session events
    conn.execute("DELETE FROM session_events WHERE created_at < ?", (cutoff,))


def _prepare_blob(text: str) -> tuple[str, str]:
    """Return (safe_text, content_id) via the Rust archive kernel, else the Python reference."""
    if not text:
        return "", hashlib.sha256(b"").hexdigest()[:12]
    try:
        from runtime import archive_native

        res = archive_native.prepare_archive_text(text, command=False)
        return res["safe_text"], res["id"]
    except Exception:
        safe = redact_text(text, is_command=False)
        return safe, hashlib.sha256(safe.encode("utf-8", errors="replace")).hexdigest()[:12]


def _raw_archives_dir(env: dict[str, str] | None = None) -> Path:
    return state_home(env) / "raw-archives"


def _ingest_raw_archive(conn: sqlite3.Connection, archive_id: str, env: dict[str, str] | None = None) -> bool:
    """Lazy-index a Rust `terser-fast exec` raw sidecar (`~/.terser/raw-archives/<id>.txt`) into sandbox.db."""
    if not _ID_RE.match(archive_id):
        return False
    p = _raw_archives_dir(env) / f"{archive_id}.txt"
    if not p.is_file():
        return False
    with conn:
        # Serialize sidecar reads against purge, so a stale pre-purge read
        # cannot re-create a blob after its explicit deletion.
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM blobs WHERE id = ?", (archive_id,)).fetchone():
            return True
        try:
            raw_text = p.read_text(encoding="utf-8", errors="replace")
            mtime = p.stat().st_mtime
        except OSError:
            return False
        if not raw_text or mtime < time.time() - _TTL_SECONDS:
            return False
        from runtime.redaction import blocks_sensitive_persistence
        if blocks_sensitive_persistence(raw_text, env=env):
            return False
        safe_text = redact_text(raw_text, is_command=False)
        lines = safe_text.splitlines()
        chunks = _chunk_lines(lines)
        conn.execute(
            "INSERT OR REPLACE INTO blobs (id, command, created_at, total_lines, total_bytes, content) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (archive_id, "terser-fast exec", mtime, len(lines), len(safe_text.encode("utf-8", errors="replace")), safe_text),
        )
        # A raw sidecar has no reliable session provenance. Retain an
        # unowned reference until explicit ID or global purge.
        conn.execute("INSERT OR IGNORE INTO blob_references (blob_id, session_id) VALUES (?, '')", (archive_id,))
        _insert_chunks(conn, archive_id, chunks)
    return True


def get_latest_archive_id(env: dict[str, str] | None = None) -> str | None:
    """Return the most recent ID across SQLite, native sidecars, and flat fallback files."""
    best_id: str | None = None
    best_ts: float = -1.0
    try:
        if _db_path(env).is_file():
            with closing(_connect(env)) as conn:
                row = conn.execute("SELECT id, created_at FROM blobs WHERE created_at >= ? ORDER BY created_at DESC LIMIT 1", (time.time() - _TTL_SECONDS,)).fetchone()
                if row:
                    best_id = str(row[0])
                    best_ts = float(row[1] or 0.0)
    except Exception:
        pass
    for directory in (_raw_archives_dir(env), state_home(env) / "archive"):
        try:
            for p in directory.glob("*.txt"):
                if not _ID_RE.fullmatch(p.stem):
                    continue
                try:
                    mt = p.stat().st_mtime
                except OSError:
                    continue
                if mt >= time.time() - _TTL_SECONDS and mt > best_ts:
                    best_ts = mt
                    best_id = p.stem
        except OSError:
            pass
    return best_id


def _resolve_id(archive_id: str, env: dict[str, str] | None = None) -> str | None:
    raw = str(archive_id or "").strip()
    if raw in ("--last", "last", "latest"):
        return get_latest_archive_id(env)
    return raw if _ID_RE.match(raw) else None


def _read_disk_archive(archive_id: str, env: dict[str, str] | None) -> str | None:
    if not _ID_RE.fullmatch(archive_id):
        return None
    for folder in (state_home(env) / "archive", _raw_archives_dir(env)):
        try:
            path = folder / f"{archive_id}.txt"
            with path.open("rb") as handle:
                if os.fstat(handle.fileno()).st_mtime < time.time() - _TTL_SECONDS:
                    continue
                text = handle.read().decode("utf-8", errors="replace")
            from runtime.redaction import blocks_sensitive_persistence

            if blocks_sensitive_persistence(text, env=env):
                return None  # strict mode: never serve content it would not persist
            return redact_text(text)
        except OSError:
            continue
    return None


def _sandbox_spool_dir(env: dict[str, str] | None = None) -> Path:
    return state_home(env) / "pending" / "sandbox"


def _advance_spool_watermark(conn: sqlite3.Connection, wall_time: float) -> float:
    """Expire old barriers without allowing clock rollback to revive old spools.

    The caller holds a SQLite writer transaction. Once a timestamp is below
    the persisted watermark it can never be replayed, even after a clock shift.
    """
    candidate = wall_time - _TTL_SECONDS
    conn.execute("INSERT INTO archive_spool_watermark(id, cutoff) VALUES (1, ?) "
                 "ON CONFLICT(id) DO UPDATE SET cutoff = MAX(cutoff, excluded.cutoff)", (candidate,))
    floor = float(conn.execute("SELECT cutoff FROM archive_spool_watermark WHERE id = 1").fetchone()[0])
    conn.execute("DELETE FROM archive_purge_barriers WHERE cutoff <= ?", (floor,))
    return floor


def _write_blob_conn(
    conn: sqlite3.Connection,
    aid: str,
    safe_cmd: str,
    now: float,
    safe_text: str,
    sess: str,
    env: dict[str, str] | None = None,
    *, from_spool: bool = False, workspace: str = "",
) -> None:
    encoded = safe_text.encode("utf-8", errors="replace")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        wall_time = time.time()
        floor = _advance_spool_watermark(conn, wall_time)
        if from_spool and (not math.isfinite(now) or now <= 0 or now <= floor or now > wall_time):
            return
        if from_spool and conn.execute(
            "SELECT 1 FROM archive_purge_barriers WHERE cutoff >= ? AND "
            "((scope = 'all' AND value = '') OR (scope = 'id' AND value = ?) OR "
            "(scope = 'session' AND value = ?)) LIMIT 1", (now, aid, sess),
        ).fetchone():
            return
        _prune_old(conn, wall_time, env=env)
        existing = conn.execute("SELECT content FROM blobs WHERE id = ?", (aid,)).fetchone()
        if existing is not None and existing[0] != safe_text:
            # IDs are truncated hashes. Never associate different content or a
            # new owner with an existing archive if their prefixes collide.
            raise ValueError("archive identifier collision")
        conn.execute("INSERT OR IGNORE INTO blob_references (blob_id, session_id) VALUES (?, ?)", (aid, sess))
        if workspace:
            conn.execute("INSERT INTO archive_occurrences(blob_id, session_id, workspace, command, created_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(blob_id, session_id, workspace, command) DO UPDATE SET created_at = MAX(created_at, excluded.created_at)", (aid, sess, workspace, safe_cmd, now))
        if existing is not None:
            conn.execute(
                "UPDATE blobs SET command = CASE WHEN ? >= created_at THEN ? ELSE command END, "
                "created_at = MAX(created_at, ?) WHERE id = ?",
                (now, safe_cmd, now, aid),
            )
            return
        lines = safe_text.splitlines()
        chunks = _chunk_lines(lines)
        conn.execute(
            "INSERT OR REPLACE INTO blobs (id, command, created_at, total_lines, total_bytes, content, session_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (aid, safe_cmd, now, len(lines), len(encoded), safe_text, sess),
        )
        _insert_chunks(conn, aid, chunks)


def _write_event_conn(
    conn: sqlite3.Connection,
    session_id: str,
    norm_ws: str,
    kind: str,
    clean_sum: str,
    now: float,
    eid: str = "",
) -> None:
    with conn:
        if eid:
            # Identity and event row commit atomically, so retries neither duplicate nor skip.
            if conn.execute("INSERT OR IGNORE INTO spool_applied(eid, applied_at) VALUES (?, ?)",
                            (eid[:64], now)).rowcount == 0:
                return
        conn.execute(
            "INSERT INTO session_events (session_id, workspace, kind, summary, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (str(session_id or "")[:80], norm_ws, str(kind or "event")[:16], clean_sum, now),
        )
        conn.execute(
            "DELETE FROM session_events WHERE workspace = ? AND id NOT IN "
            "(SELECT id FROM session_events WHERE workspace = ? ORDER BY created_at DESC LIMIT ?)",
            (norm_ws, norm_ws, _MAX_SESSION_EVENTS),
        )


def _drain_sandbox_spool(conn: sqlite3.Connection, env: dict[str, str] | None = None) -> int:
    from runtime.sqlite_store import drain_spool

    sdir = _sandbox_spool_dir(env)
    if not sdir.is_dir():
        return 0

    def _apply(item: dict[str, Any]) -> bool:
        from runtime.redaction import blocks_sensitive_persistence
        if blocks_sensitive_persistence(item, env=env):
            return True  # Discard queued material rather than persisting it again.
        op = item.get("op")
        if op == "blob":
            # Pending records may predate current redaction rules. Treat the
            # spool as untrusted input and apply today's privacy filter before
            # it becomes durable searchable content.
            aid = str(item.get("aid") or "")
            if not _ID_RE.fullmatch(aid):
                return True
            safe_text, expected_id = _prepare_blob(str(item.get("text") or ""))
            if aid != expected_id:
                # Redaction rules can change after a record was queued. Never
                # associate changed content with the previous content ID.
                return True
            _write_blob_conn(
                conn,
                aid,
                redact_text(str(item.get("cmd") or ""), is_command=True)[:200],
                float(item.get("ts") or 0),
                safe_text,
                redact_text(str(item.get("sess") or ""))[:80],
                env,
                from_spool=True,
            )
            return True
        if op == "event":
            _write_event_conn(
                conn,
                redact_text(str(item.get("sid") or "")),
                redact_text(str(item.get("ws") or "")),
                redact_text(str(item.get("kind") or "event")),
                redact_text(str(item.get("sum") or ""), is_command=True),
                float(item.get("ts") or time.time()),
                eid=str(item.get("eid") or "")[:64],
            )
            return True
        return True

    return drain_spool(sdir, _apply, limit=16)


def store_output(
    raw_text: str,
    *,
    command: str = "",
    env: dict[str, str] | None = None,
    require_exact: bool = False,
    session_id: str | None = None,
    workspace: str | None = None,
) -> str | None:
    """Redact credentials, chunk with structure awareness, and index into sandbox.db."""
    if not raw_text:
        return None
    from runtime.redaction import blocks_sensitive_persistence
    if blocks_sensitive_persistence({"output": raw_text, "command": command}, env=env):
        return None
    safe_text, aid = _prepare_blob(raw_text)
    if require_exact and safe_text != raw_text:
        return None
    safe_cmd = redact_text(command, is_command=True)[:200] if command else ""
    now = time.time()
    sess = (session_id if session_id is not None else _session_from_env(env))[:80]
    source_env = env if env is not None else os.environ
    raw_workspace = workspace if workspace is not None else (source_env.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    norm_workspace = normalize_workspace(str(raw_workspace)) if raw_workspace else ""
    # Content-addressed ID: identical archived outputs reuse the existing row & FTS5 chunks
    try:
        with closing(_connect(env)) as conn:
            _drain_sandbox_spool(conn, env)
            _write_blob_conn(conn, aid, safe_cmd, now, safe_text, sess, env, workspace=norm_workspace)
        return aid
    except sqlite3.OperationalError:
        # A queued write is not immediately retrievable while SQLite is locked,
        # so it cannot serve as a recovery guarantee for a shortened response.
        # Callers can retain the original or use the flat-file fallback.
        return None
    except Exception:
        return None


def read_stored_output(archive_id: str, *, env: dict[str, str] | None = None) -> str | None:
    """Get the original stored text, including whitespace, for delta generation."""
    if not _ID_RE.fullmatch(archive_id):
        return None
    try:
        with closing(_connect(env)) as conn:
            row = conn.execute("SELECT content FROM blobs WHERE id = ?", (archive_id,)).fetchone()
            return row[0] if row else None
    except (OSError, sqlite3.Error):
        return None


def index_file(
    file_path: str,
    *,
    max_bytes: int = 2 * 1024 * 1024,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Index a local document/log file into sandbox.db for BM25 FTS5 retrieval."""
    p = Path(file_path).expanduser()
    if not p.is_file():
        return {"error": f"File not found: {file_path}"}
    try:
        raw_bytes = p.read_bytes()
    except OSError as exc:
        return {"error": f"Unable to read {file_path}: {exc}"}
    if b"\x00" in raw_bytes[:8192]:
        return {"error": f"Refusing to index non-text file {p.name} (NUL bytes found)."}
    truncated = len(raw_bytes) > max_bytes
    text = raw_bytes[:max_bytes].decode("utf-8", errors="replace")
    aid = store_output(text, command=f"file:{p.name}", env=env)
    if not aid:
        return {"error": f"Failed to index {file_path} into sandbox.db"}
    lines = text.splitlines()
    return {
        "archive_id": aid,
        "path": str(p.resolve()),
        "lines": len(lines),
        "bytes": len(raw_bytes),
        "truncated": truncated,
        "chunks": len(_chunk_lines(lines)),
        "hint": f"Query via {retrieval_hint(aid, 'query', env=env)}",
    }


def _fts_or_query(terms: list[str]) -> str:
    """Quoted-token OR query, so punctuation never causes an FTS5 syntax error."""
    return " OR ".join('"' + t.replace('"', "") + '"' for t in terms[:8])


def _ranked(
    conn: sqlite3.Connection, table: str, archive_id: str, terms: list[str], depth: int
) -> list[tuple[int, int, str]]:
    if not terms:
        return []
    try:
        return conn.execute(
            f"SELECT start_line, end_line, body FROM {table} "
            f"WHERE blob_id = ? AND {table} MATCH ? ORDER BY bm25({table}) LIMIT ?",
            (archive_id, _fts_or_query(terms), depth),
        ).fetchall()
    except sqlite3.OperationalError:
        return []


def rrf_merge(
    rankings: list[list[tuple[int, int, str]]], limit: int, k: int = _RRF_K
) -> list[tuple[int, int, str]]:
    """Reciprocal rank fusion: each chunk scores sum(1 / (k + rank)), ranks starting at 1."""
    scores: dict[tuple[int, int], float] = {}
    bodies: dict[tuple[int, int], str] = {}
    first_seen: dict[tuple[int, int], int] = {}
    for ranking in rankings:
        for rank, (s_ln, e_ln, body) in enumerate(ranking, start=1):
            key = (int(s_ln), int(e_ln))
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            bodies.setdefault(key, body)
            first_seen.setdefault(key, len(first_seen))
    keys = sorted(scores, key=lambda x: (-scores[x], first_seen[x]))
    return [(key[0], key[1], bodies[key]) for key in keys[:limit]]


def _ensure_vocab_table(conn: sqlite3.Connection) -> bool:
    """Ensure `chunks_vocab` (`fts5vocab` virtual table) exists when SQLite supports it."""
    if not _has_fts5(conn):
        return False
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vocab USING fts5vocab(chunks_fts, row)")
        return True
    except sqlite3.Error:
        return False


def _search_chunks(conn: sqlite3.Connection, archive_id: str, query: str, limit: int) -> list[tuple[int, int, str]]:
    terms = [t for t in re.findall(r"[A-Za-z0-9_./:-]+|[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+", query) if len(t) >= 2]
    rankings: list[list[tuple[int, int, str]]] = []
    depth = max(limit * 4, 20)
    if _has_fts5(conn):
        rankings.append(_ranked(conn, "chunks_fts", archive_id, terms, depth))
    if _has_trigram(conn):
        # Trigram needs >= 3 characters per ASCII token to match anything.
        tri_terms = [t for t in terms if len(t) >= 3]
        if tri_terms:
            rankings.append(_ranked(conn, "chunks_tri", archive_id, tri_terms, depth))
    hits = rrf_merge([r for r in rankings if r], limit)
    if hits:
        return hits
    # 2-char / CJK bigram / short-term LIKE fallback when trigram cannot match
    table = "chunks_fts" if _has_fts5(conn) else "chunks_plain"
    short_terms = [t for t in terms if len(t) == 2 or any(ord(c) > 0x2E80 for c in t)]
    for sterm in short_terms[:3]:
        like_hits = conn.execute(
            f"SELECT start_line, end_line, body FROM {table} WHERE blob_id = ? AND body LIKE ? LIMIT ?",
            (archive_id, f"%{sterm}%", limit),
        ).fetchall()
        if like_hits:
            return like_hits
    return conn.execute(
        f"SELECT start_line, end_line, body FROM {table} WHERE blob_id = ? AND body LIKE ? LIMIT ?",
        (archive_id, f"%{query.strip()}%", limit),
    ).fetchall()


def build_line_units_with_ancestors(lines: list[str], *, max_units: int = 400) -> list[tuple[int, str]]:
    """Single-pass indent-stack builder preserving parent JSON/YAML/TAP context per line."""
    stack: list[tuple[int, str]] = []
    units: list[tuple[int, str]] = []
    for idx, raw in enumerate(lines[:max_units], 1):
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        stripped = raw.strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        anc = " > ".join(label for _, label in stack[-2:])
        text = f"[{anc}] {stripped}" if anc else stripped
        units.append((idx, text))
        if stripped.endswith((":", "{", "[")) or stripped.startswith("# "):
            stack.append((indent, stripped[:40]))
    return units


def suggest_correction(query: str, vocabulary: set[str]) -> str | None:
    """Swap each unknown query word for its closest indexed word; None when nothing changes."""
    if not vocabulary:
        return None
    lower_vocab: dict[str, str] = {}
    for w in sorted(vocabulary):
        lower_vocab.setdefault(w.lower(), w)
    changed = False
    out: list[str] = []
    for tok in re.split(r"(\s+)", query):
        if not tok or tok.isspace() or not _WORD_RE.fullmatch(tok) or tok.lower() in lower_vocab:
            out.append(tok)
            continue
        low = tok.lower()
        pool = [w for w in lower_vocab if abs(len(w) - len(low)) <= 2]
        best = difflib.get_close_matches(low, pool, n=1, cutoff=0.75)
        if best:
            out.append(lower_vocab[best[0]])
            changed = True
        else:
            out.append(tok)
    return "".join(out) if changed else None


def _archive_vocabulary(conn: sqlite3.Connection, archive_id: str) -> set[str]:
    row = conn.execute("SELECT content FROM blobs WHERE id = ?", (archive_id,)).fetchone()
    if row is not None and row[0]:
        return set(_WORD_RE.findall(str(row[0])[:_VOCAB_MAX_CHARS]))
    if _ensure_vocab_table(conn):
        try:
            vocab_rows = conn.execute(
                "SELECT term FROM chunks_vocab ORDER BY cnt DESC LIMIT 4000"
            ).fetchall()
            if vocab_rows:
                return {str(r[0]) for r in vocab_rows if r and r[0]}
        except sqlite3.Error:
            pass
    return set()


def query_output(
    archive_id: str,
    query: str,
    *,
    limit: int = 5,
    env: dict[str, str] | None = None,
    require_hit: bool = False,
) -> str | None:
    """Search one archive (see ``_query_output_impl``); logs the retrieved size for attribution."""
    out = _query_output_impl(archive_id, query, limit=limit, env=env, require_hit=require_hit)
    if out:
        _log_recovery(archive_id, len(out), "search", env)
    return out


def _query_output_impl(
    archive_id: str,
    query: str,
    *,
    limit: int = 5,
    env: dict[str, str] | None = None,
    require_hit: bool = False,
) -> str | None:
    """Search an archive: Porter + trigram FTS5 merged by reciprocal rank fusion.

    Falls back to a substring scan, then (unless `require_hit`) to one spelling
    correction drawn from the archive's own words.
    """
    resolved = _resolve_id(archive_id, env)
    if not resolved or not (query or "").strip():
        return None
    archive_id = resolved
    try:
        with closing(_connect(env)) as conn:
            meta = conn.execute(
                "SELECT command, total_lines, total_bytes, created_at FROM blobs WHERE id = ?",
                (archive_id,),
            ).fetchone()
            if meta is None and _ingest_raw_archive(conn, archive_id, env):
                meta = conn.execute(
                    "SELECT command, total_lines, total_bytes, created_at FROM blobs WHERE id = ?",
                    (archive_id,),
                ).fetchone()
            if meta is None:
                return _query_disk_archive(archive_id, query, limit, env, require_hit)
            cmd, total_lines, total_bytes, created_at = meta
            if created_at < time.time() - _TTL_SECONDS:
                return None
            hits = _search_chunks(conn, archive_id, query, limit)
            corrected: str | None = None
            if not hits and not require_hit:
                corrected = suggest_correction(query, _archive_vocabulary(conn, archive_id))
                if corrected:
                    hits = _search_chunks(conn, archive_id, corrected, limit)

            if not hits:
                if require_hit:
                    return None
                return (
                    f"[Terser Sandbox `{archive_id}` ({total_lines} lines, {total_bytes:,} B, cmd=`{cmd}`)]: "
                    f"no matches for `{query}`."
                )
            if corrected:
                head = (
                    f"[Terser Sandbox `{archive_id}`: no matches for `{query}`; "
                    f"{len(hits)} chunk(s) of {total_lines} lines for `{corrected}` (spelling corrected)]"
                )
            else:
                head = f"[Terser Sandbox `{archive_id}`: {len(hits)} matching chunk(s) of {total_lines} lines for `{query}`]"
            parts = [head]
            for s_ln, e_ln, body in hits:
                parts.append(f"--- L{s_ln}-L{e_ln} ---\n{body}")
            return "\n".join(parts)
    except Exception:
        return _query_disk_archive(archive_id, query, limit, env, require_hit)


_SEARCH_META_RESERVE = 400  # bytes reserved for the cursor/pagination envelope
_SEARCH_MAX_ROWS = 1000


def _restart(reason: str) -> dict[str, Any]:
    return {"error": "Cursor invalid or archive snapshot changed; restart the search.",
            "restart_required": True, "reason": reason}


def search_archives(
    query: str, *, workspace: str | list[str] | tuple[str, ...], session_id: str | None = None,
    source: str | None = None, limit: int = 10, cursor: str | None = None,
    max_bytes: int = 16384, allowed_workspaces: list[str] | tuple[str, ...] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Search known workspace occurrences across archives, sessions and commands.

    ``workspace`` is one workspace or several; ``allowed_workspaces`` (when given by
    the host) is an authorization list: every requested workspace must be in it or the
    call is refused. Archives without recorded occurrences (legacy / unknown owner)
    are excluded, and reported via ``legacy_scope_unknown_excluded``. Scope is an
    index filter, not an OS permission boundary.

    Pagination is stable: order is (created_at desc, archive, session, command); a
    cursor is bound to the query, filters and the current result snapshot, so any
    insert/delete/expiry between pages yields ``restart_required`` instead of silently
    skipping evidence. ``max_bytes`` bounds the serialized results; room is reserved
    for continuation metadata, an oversized hit is truncated (``excerpt_truncated``)
    rather than dropped, and the cursor only advances past rows already emitted or
    confirmed to have no match.
    """
    if not isinstance(query, str) or not query.strip() or len(query) > 512:
        return {"error": "A non-empty query of at most 512 characters is required."}
    raw_scopes = [workspace] if isinstance(workspace, str) else list(workspace) if isinstance(workspace, (list, tuple)) else None
    if not raw_scopes or len(raw_scopes) > 16 or not all(isinstance(w, str) and w for w in raw_scopes):
        return {"error": "An explicit workspace is required."}
    if type(limit) is not int or not 1 <= limit <= 50:
        return {"error": "Limit must be between 1 and 50."}
    if type(max_bytes) is not int or not 2048 <= max_bytes <= 262144:
        return {"error": "max_bytes must be between 2048 and 262144."}
    if session_id is not None and (not isinstance(session_id, str) or len(session_id) > 80):
        return {"error": "Invalid session filter."}
    if source is not None and (not isinstance(source, str) or len(source) > 200):
        return {"error": "Invalid source filter."}
    scopes = sorted({normalize_workspace(w) for w in raw_scopes})
    if not all(scopes):
        return {"error": "Invalid workspace."}
    if allowed_workspaces is not None:
        allowed = {normalize_workspace(str(w)) for w in allowed_workspaces}
        denied = [w for w in scopes if w not in allowed]
        if denied:
            return {"error": "Workspace not authorized for archive search.", "authorized": False}
    try:
        with closing(_connect(env)) as conn:
            conn.execute("BEGIN")
            now = time.time()
            marks = ",".join("?" for _ in scopes)
            sql = ("SELECT o.blob_id, o.session_id, o.command, o.created_at, o.workspace FROM archive_occurrences o "
                   "JOIN blobs b ON b.id=o.blob_id JOIN blob_references r ON r.blob_id=o.blob_id AND r.session_id=o.session_id "
                   f"WHERE o.workspace IN ({marks}) AND b.created_at>=? AND o.created_at>=?")
            args: list[Any] = [*scopes, now - _TTL_SECONDS, now - _TTL_SECONDS]
            if session_id is not None:
                sql += " AND o.session_id=?"
                args.append(session_id)
            if source is not None:
                sql += " AND o.command=?"
                args.append(source)
            sql += (" ORDER BY o.created_at DESC, o.blob_id, o.session_id, o.command, o.workspace LIMIT "
                    f"{_SEARCH_MAX_ROWS + 1}")
            rows = conn.execute(sql, args).fetchall()
            truncated = len(rows) > _SEARCH_MAX_ROWS
            rows = rows[:_SEARCH_MAX_ROWS]
            snapshot = hashlib.sha256(json.dumps([query, scopes, session_id, source, rows], ensure_ascii=False,
                                                 separators=(",", ":")).encode("utf-8")).hexdigest()
            position = 0
            if cursor:
                try:
                    if not isinstance(cursor, str) or len(cursor) > 512:
                        raise ValueError("cursor shape")
                    state = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
                    if state.get("snapshot") != snapshot:
                        return _restart("archive set or query changed since the cursor was issued")
                    if type(state.get("position")) is not int or not 0 <= state["position"] <= len(rows):
                        raise ValueError("position")
                    position = state["position"]
                except (ValueError, TypeError, UnicodeError, KeyError, AttributeError):
                    return _restart("malformed cursor")
            results: list[dict[str, Any]] = []
            budget = max_bytes - _SEARCH_META_RESERVE
            used = 0
            budget_stop = False
            while position < len(rows) and len(results) < limit:
                aid, sid, command, created, ws = rows[position]
                hits = _search_chunks(conn, aid, query, 1)
                if not hits:
                    position += 1
                    continue
                start, end, body = hits[0]
                raw = body.encode("utf-8")
                overhead = 320 + len(str(command)) + len(str(sid)) + len(str(ws))
                room = budget - used - overhead
                if room < 200 and results:
                    budget_stop = True  # stop *before* consuming this row; next page starts here
                    break
                cap = max(200, min(1200, room))
                excerpt = raw[:cap].decode("utf-8", errors="ignore")
                position += 1
                used += overhead + len(excerpt.encode("utf-8"))
                results.append({"archive_id": aid, "session_id": sid, "source": command, "workspace": ws,
                                "created_at": created, "start_line": start, "end_line": end,
                                "excerpt": excerpt, "excerpt_truncated": len(raw) > len(excerpt.encode("utf-8")),
                                "expand_with": {"archive_id": aid, "start_line": start, "end_line": end}})
            next_cursor = None
            if position < len(rows):
                next_cursor = base64.urlsafe_b64encode(json.dumps({"snapshot": snapshot, "position": position}, separators=(",", ":")).encode("utf-8")).decode("ascii")
            return {"results": results, "next_cursor": next_cursor, "scan_truncated": truncated,
                    "page_truncated_by_bytes": budget_stop, "scope": "workspace",
                    "workspaces": len(scopes), "legacy_scope_unknown_excluded": True}
    except (OSError, sqlite3.Error):
        return {"error": "Archive search unavailable."}


def _query_disk_archive(
    archive_id: str, query: str, limit: int, env: dict[str, str] | None, require_hit: bool,
) -> str | None:
    from itertools import islice

    content = _read_disk_archive(archive_id, env)
    if content is None:
        return None
    needle = query.strip().casefold()
    hits = list(islice(
        (f"L{index}: {line}" for index, line in enumerate(content.splitlines(), 1) if needle in line.casefold()),
        max(0, limit),
    ))
    if hits:
        return "\n".join([f"[Terser Sandbox `{archive_id}`]", *hits])
    return None if require_hit else f"[Terser Sandbox `{archive_id}`]: no matches for `{query}`."


def purge_archives(
    *,
    archive_id: str | None = None,
    session_id: str | None = None,
    everything: bool = False,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Delete archives by id (`--last` allowed), by session, or all of them.

    Explicit IDs and all remove every reference; session purge removes only that
    session's references, retaining content and sidecars while others exist.
    """
    if not (archive_id or session_id or everything):
        return {"error": "Provide `archive_id`, `session`, or `all: true`."}
    ids: list[str] = []
    raw_deleted = 0
    if archive_id:
        resolved = _resolve_id(archive_id, env)
        if not resolved:
            return {"error": f"Invalid or unknown archive id `{archive_id}`."}
        ids.append(resolved)
    try:
        with closing(_connect(env)) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                cutoff = time.time()
                _advance_spool_watermark(conn, cutoff)
                if everything:
                    scope, value = "all", ""
                elif archive_id:
                    scope, value = "id", ids[0]
                else:
                    scope, value = "session", str(session_id)[:80]
                conn.execute(
                    "INSERT INTO archive_purge_barriers(scope, value, cutoff) VALUES (?, ?, ?) "
                    "ON CONFLICT(scope, value) DO UPDATE SET cutoff=MAX(cutoff, excluded.cutoff)",
                    (scope, value, cutoff),
                )
                if everything:
                    ids = [str(r[0]) for r in conn.execute("SELECT id FROM blobs").fetchall()]
                elif session_id and not archive_id:
                    sid = str(session_id)[:80]
                    candidates = [str(r[0]) for r in conn.execute("SELECT blob_id FROM blob_references WHERE session_id = ?", (sid,))]
                    conn.execute("DELETE FROM archive_occurrences WHERE session_id = ?", (sid,))
                    conn.execute("DELETE FROM blob_references WHERE session_id = ?", (sid,))
                    ids = [i for i in candidates if not conn.execute("SELECT 1 FROM blob_references WHERE blob_id = ?", (i,)).fetchone()]
                ids = list(dict.fromkeys(ids))
                existing = [i for i in ids if conn.execute("SELECT 1 FROM blobs WHERE id = ?", (i,)).fetchone() is not None]
                # Keep the writer lock through unlinking. Otherwise a store can
                # recreate a live reference before its old sidecar is removed.
                if everything:
                    for directory in (_raw_archives_dir(env), state_home(env) / "archive"):
                        ids.extend(p.stem for p in directory.glob("*.txt") if _ID_RE.fullmatch(p.stem))
                    ids = list(dict.fromkeys(ids))
                raw_deleted = _remove_archive_sidecars(ids, env)
                _delete_ids(conn, existing)
    except Exception as exc:
        return {"error": f"Purge failed: {type(exc).__name__}"}
    return {"deleted": len(existing), "raw_deleted": raw_deleted, "ids": ids[:20]}


def expand_output(
    archive_id: str,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    """Return a targeted line range (or full text) from an archive; logs the recovery size."""
    out = _expand_output_impl(archive_id, start_line=start_line, end_line=end_line, env=env)
    if out:
        _log_recovery(archive_id, len(out), "expand", env)
    return out


def _log_recovery(archive_id: str, chars: int, kind: str, env: dict[str, str] | None) -> None:
    """Append an id-and-size-only recovery record (no content) for net-savings attribution."""
    try:
        from runtime.config import record_recovery
        record_recovery(_resolve_id(archive_id, env) or archive_id, chars, kind, env=env)
    except Exception:
        pass


def _expand_output_impl(
    archive_id: str,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    resolved = _resolve_id(archive_id, env)
    if not resolved:
        return None
    archive_id = resolved
    content = None
    try:
        with closing(_connect(env)) as conn:
            row = conn.execute("SELECT content, created_at FROM blobs WHERE id = ?", (archive_id,)).fetchone()
            if row is None and _ingest_raw_archive(conn, archive_id, env):
                row = conn.execute("SELECT content, created_at FROM blobs WHERE id = ?", (archive_id,)).fetchone()
            if row is not None:
                if row[1] < time.time() - _TTL_SECONDS:
                    return None
                content = str(row[0])
    except Exception:
        pass
    if content is None:
        content = _read_disk_archive(archive_id, env)
    if content is None or (start_line is None and end_line is None):
        return content
    lines = content.splitlines()
    s = max(0, (start_line - 1) if start_line else 0)
    e = min(len(lines), end_line) if end_line else len(lines)
    return "\n".join(f"L{idx}: {ln}" for idx, ln in enumerate(lines[s:e], start=s + 1))


def record_session_event(
    session_id: str,
    workspace: str,
    kind: str,
    summary: str,
    *,
    env: dict[str, str] | None = None,
) -> None:
    """Persist a lightweight structured event (edit, error, cmd) for compaction continuity."""
    norm_ws = normalize_workspace(workspace)
    clean_sum = " ".join(redact_text(str(summary or ""), is_command=(kind == "cmd")).split())[:180]
    if not norm_ws or not clean_sum:
        return
    from runtime.redaction import blocks_sensitive_persistence
    if blocks_sensitive_persistence({"kind": kind, "summary": summary}, env=env):
        return  # strict mode: never persist events (database or spool) it would not archive
    now = time.time()
    try:
        with closing(_connect(env)) as conn:
            _drain_sandbox_spool(conn, env)
            _write_event_conn(conn, session_id, norm_ws, kind, clean_sum, now)
    except sqlite3.OperationalError:
        from runtime.sqlite_store import spool_write

        spool_write(
            _sandbox_spool_dir(env),
            {"op": "event", "eid": uuid.uuid4().hex, "sid": str(session_id or "")[:80], "ws": norm_ws, "kind": str(kind or "event")[:16], "sum": clean_sum, "ts": now},
        )
    except Exception:
        pass


def session_episode_events(
    workspace: str,
    session_id: str,
    *,
    env: dict[str, str] | None = None,
) -> list[tuple[int, str, str]]:
    """Read the latest recorded edits and errors for this exact workspace and session."""
    norm_ws = normalize_workspace(workspace)
    if not norm_ws or not session_id or len(session_id) > 80 or not _db_path(env).is_file():
        return []
    with closing(_connect(env)) as conn:
        rows = conn.execute(
            "SELECT MAX(id), kind, summary FROM session_events "
            "WHERE workspace=? AND session_id=? AND kind IN ('edit','error') "
            "GROUP BY kind, summary ORDER BY MAX(created_at) DESC, kind, summary LIMIT 8",
            (norm_ws, session_id),
        ).fetchall()
    return [(int(event_id), str(kind), str(summary)) for event_id, kind, summary in rows]


def build_continuity_snapshot(
    workspace: str,
    *,
    exclude_session_id: str = "",
    max_chars: int = 500,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Return a compact, priority-tiered list of recent workspace edits & errors."""
    norm_ws = normalize_workspace(workspace)
    if not norm_ws or not _db_path(env).is_file():
        return []
    try:
        with closing(_connect(env)) as conn:
            cutoff = time.time() - 48 * 3600
            if exclude_session_id:
                rows = conn.execute(
                    "SELECT kind, summary FROM session_events "
                    "WHERE workspace = ? AND created_at >= ? AND session_id != ? "
                    "ORDER BY created_at DESC LIMIT 40",
                    (norm_ws, cutoff, exclude_session_id[:80]),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT kind, summary FROM session_events "
                    "WHERE workspace = ? AND created_at >= ? "
                    "ORDER BY created_at DESC LIMIT 40",
                    (norm_ws, cutoff),
                ).fetchall()
    except Exception:
        return []

    if not rows:
        return []

    edits: list[str] = []
    errors: list[str] = []
    for kind, summary in rows:
        s = str(summary or "").strip()
        if not s:
            continue
        if kind == "edit" and s not in edits and len(edits) < 6:
            edits.append(s)
        elif kind == "error" and s not in errors and len(errors) < 3:
            errors.append(s)

    out: list[str] = []
    if edits:
        out.append("- Recent edits: " + ", ".join(edits))
    if errors:
        out.append("- Recent errors: " + " | ".join(errors))

    # Enforce strict character budget
    trimmed: list[str] = []
    total = 0
    for ln in out:
        if total + len(ln) > max_chars:
            rem = max_chars - total - 3
            if rem > 20:
                trimmed.append(ln[:rem].rstrip() + "...")
            break
        trimmed.append(ln)
        total += len(ln) + 1
    return trimmed


_RECALL_STOP = frozenset(
    "the a an and or to of in on for with is it this that be do does did can you me my we our please "
    "what how why when where which there their them then than from into fix add make use just also now".split()
)


def _recall_terms(text: str) -> list[str]:
    import re as _re

    out = []
    for t in _re.findall(r"[a-z0-9]{3,}", (text or "").lower()):
        if t in _RECALL_STOP:
            continue
        for suf in ("ing", "ed", "es", "s"):
            if len(t) > len(suf) + 3 and t.endswith(suf):
                t = t[: -len(suf)]
                break
        out.append(t)
    return out


def recall_events(
    workspace: str,
    query: str,
    *,
    session_id: str = "",
    limit: int = 5,
    max_chars: int = 600,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Return logged edits/errors/commands that best match ``query`` (IDF-weighted term overlap).

    Used after compaction so a new prompt gets back the earlier facts it refers to.
    The current session's events rank first; other recent sessions in the workspace count too.
    """
    import math

    norm_ws = normalize_workspace(workspace)
    terms = set(_recall_terms(query))
    if not norm_ws or not terms or not _db_path(env).is_file():
        return []
    try:
        with closing(_connect(env)) as conn:
            rows = conn.execute(
                "SELECT session_id, kind, summary FROM session_events WHERE workspace = ? AND created_at >= ? "
                "ORDER BY created_at DESC LIMIT 300",
                (norm_ws, time.time() - 72 * 3600),
            ).fetchall()
    except Exception:
        return []
    docs = [(sid, kind, str(summary or ""), set(_recall_terms(str(summary or "")))) for sid, kind, summary in rows]
    if not docs:
        return []
    df: dict[str, int] = {}
    for *_, toks in docs:
        for t in toks & terms:
            df[t] = df.get(t, 0) + 1
    n = len(docs)
    scored = []
    for rank, (sid, kind, summary, toks) in enumerate(docs):
        hit = toks & terms
        if not hit:
            continue
        score = sum(math.log(1 + n / df[t]) for t in hit)
        score *= 1.5 if session_id and sid == session_id[:80] else 1.0
        score *= 1.2 if kind == "error" else 1.0
        scored.append((-score, rank, kind, summary))
    scored.sort()
    out: list[str] = []
    seen: set[str] = set()
    total = 0
    for _, _, kind, summary in scored:
        if summary in seen:
            continue
        line = f"- {kind}: {summary}"
        if total + len(line) > max_chars or len(out) >= limit:
            break
        seen.add(summary)
        out.append(line)
        total += len(line) + 1
    return out


def heal_sqlite_db(db_path: Path) -> dict[str, Any]:
    """Lossless SQLite integrity check & auto-heal via VACUUM INTO + REINDEX + atomic swap."""
    if not db_path.is_file():
        return {"status": "missing", "path": str(db_path)}
    try:
        with closing(sqlite3.connect(str(db_path), timeout=2.0)) as conn:
            row = conn.execute("PRAGMA quick_check").fetchone()
            if row and str(row[0]).lower() == "ok":
                return {"status": "ok", "path": str(db_path)}
    except sqlite3.Error:
        pass

    tmp = db_path.with_suffix(db_path.suffix + f".heal.{os.getpid()}.tmp")
    try:
        if tmp.exists():
            tmp.unlink()
        uri = f"file:{db_path.as_posix()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as src:
            src.execute(f"VACUUM INTO '{str(tmp).replace(chr(39), chr(39) * 2)}'")
        with closing(sqlite3.connect(str(tmp), timeout=2.0)) as dst:
            dst.execute("REINDEX")
            dst.execute("PRAGMA journal_mode=WAL")
            chk = dst.execute("PRAGMA quick_check").fetchone()
            if not chk or str(chk[0]).lower() != "ok":
                raise sqlite3.DatabaseError("healed db failed quick_check")
        for suffix in ("-wal", "-shm"):
            side = Path(str(db_path) + suffix)
            if side.exists():
                try:
                    side.unlink()
                except OSError:
                    pass
        os.replace(tmp, db_path)
        return {"status": "healed", "path": str(db_path)}
    except Exception as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        bak = db_path.with_suffix(f"{db_path.suffix}.corrupt.{int(time.time())}.bak")
        try:
            os.replace(db_path, bak)
            return {"status": "quarantined", "path": str(db_path), "backup": str(bak), "error": str(exc)}
        except OSError:
            return {"status": "failed", "path": str(db_path), "error": str(exc)}


def archive_integrity(*, repair: bool = False, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Report (and optionally repair) lifecycle gaps between archive tables.

    Checks blobs without an owner reference, references/occurrences whose blob is
    gone, and search chunks without a blob. Repair pins ownerless blobs with the
    conservative legacy owner (never deleting live content) and removes only rows
    that point at missing blobs.
    """
    try:
        with closing(_connect(env)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            ownerless = [str(r[0]) for r in conn.execute(
                "SELECT id FROM blobs WHERE id NOT IN (SELECT blob_id FROM blob_references)")]
            dangling_refs = int(conn.execute(
                "SELECT COUNT(*) FROM blob_references WHERE blob_id NOT IN (SELECT id FROM blobs)").fetchone()[0])
            dangling_occ = int(conn.execute(
                "SELECT COUNT(*) FROM archive_occurrences WHERE blob_id NOT IN (SELECT id FROM blobs)").fetchone()[0])
            table = "chunks_fts" if _has_fts5(conn) else "chunks_plain"
            orphan_chunks = int(conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE blob_id NOT IN (SELECT id FROM blobs)").fetchone()[0])
            if repair:
                for bid in ownerless:
                    conn.execute("INSERT OR IGNORE INTO blob_references VALUES (?, char(1))", (bid,))
                conn.execute("DELETE FROM blob_references WHERE blob_id NOT IN (SELECT id FROM blobs)")
                conn.execute("DELETE FROM archive_occurrences WHERE blob_id NOT IN (SELECT id FROM blobs)")
                conn.execute(f"DELETE FROM {table} WHERE blob_id NOT IN (SELECT id FROM blobs)")
                if _has_trigram(conn):
                    conn.execute("DELETE FROM chunks_tri WHERE blob_id NOT IN (SELECT id FROM blobs)")
            return {"ownerless_blobs": len(ownerless), "dangling_references": dangling_refs,
                    "dangling_occurrences": dangling_occ, "orphan_chunks": orphan_chunks, "repaired": bool(repair)}
    except (OSError, sqlite3.Error) as exc:
        return {"error": f"integrity check failed: {type(exc).__name__}"}
