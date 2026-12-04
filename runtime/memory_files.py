"""File-scoped memory: link records to workspace files and inject previews on Read."""
from __future__ import annotations

import math
import os
import time
from collections.abc import Mapping
from typing import Any

_MAX_PREVIEWS = 5
_MAX_CHARS = 1_200
_GATE_ROWS = 500


def normalize_path(workspace: str, file_path: str, env: Mapping[str, str] | None = None) -> str | None:
    """Workspace-relative, forward-slash, case-normalised key; None when outside the workspace."""
    from runtime.memory import MemoryStore
    root = MemoryStore(workspace, dict(env) if env is not None else None).workspace
    full = os.path.normcase(os.path.realpath(os.path.join(root, file_path)))
    try:
        if os.path.commonpath([root, full]) != root:
            return None
    except ValueError:
        return None
    rel = os.path.relpath(full, root).replace("\\", "/")
    return None if rel == "." or rel.startswith("..") else rel


def _entries(files: list[Any]) -> list[tuple[str, str | None]]:
    out = []
    for item in files:
        if isinstance(item, Mapping):
            out.append((str(item.get("path", "")), item.get("hash") or item.get("file_hash")))
        else:
            out.append((str(item), None))
    return out


def link_files_in_txn(store, db, memory_id: str, files: list[Any]) -> int:
    from runtime.memory import _clean
    count = 0
    for path, file_hash in _entries(files):
        key = normalize_path(store.workspace, _clean(path, 1024), store._env)
        if key is None:
            raise ValueError("File link must be inside the workspace")
        digest = _clean(str(file_hash), 128) if file_hash else None
        db.execute("INSERT INTO memory_files(memory_id, path, file_hash) VALUES (?, ?, ?) "
                   "ON CONFLICT(memory_id, path) DO UPDATE SET file_hash=excluded.file_hash",
                   (memory_id, key, digest or None))
        count += 1
    return count


def link_file(store, memory_id: str, path: str, file_hash: str | None = None) -> bool:
    with store._connect(write=True) as db:
        if not db.execute("SELECT 1 FROM memories WHERE id=?", (memory_id,)).fetchone():
            return False
        link_files_in_txn(store, db, memory_id, [{"path": path, "hash": file_hash}])
        return True


def unlink_file(store, memory_id: str, path: str) -> bool:
    key = normalize_path(store.workspace, path, store._env)
    with store._connect(write=True) as db:
        return db.execute("DELETE FROM memory_files WHERE memory_id=? AND path=?", (memory_id, key)).rowcount > 0


def injection_cost(text: str | None, file_bytes: int | None) -> dict[str, Any]:
    """Estimated (UTF-8 bytes / 4) cost of the injection versus the Read it accompanies."""
    inject = math.ceil(len((text or "").encode("utf-8")) / 4)
    read = math.ceil(file_bytes / 4) if file_bytes is not None and file_bytes >= 0 else None
    return {"injection_tokens": inject, "read_tokens": read,
            "cheaper_than_read": None if read is None else inject < read,
            "assumption": "UTF-8 bytes / 4 heuristic; read size unknown stays None"}


def file_context(workspace: str, file_path: str, revision: str, session_id: str,
                 *, env: Mapping[str, str] | None = None, mark: bool = True) -> str | None:
    from runtime.memory import ACTIVE_SQL, MemoryStore, _clean, has_column, has_table
    store = MemoryStore(workspace, dict(env) if env is not None else None)
    key = normalize_path(workspace, file_path, env)
    if key is None:
        return None
    revision = (revision or "").strip()
    with store._connect() as db:
        if db is None or not has_table(db, "memory_files"):
            return None
        active = " AND " + ACTIVE_SQL.replace("superseded_by", "memories.superseded_by") \
            if has_column(db, "memories", "superseded_by") else ""
        rows = db.execute(
            "SELECT memories.id, memories.kind, memories.created_at, memories.text, memory_files.file_hash "
            "FROM memory_files JOIN memories ON memories.id=memory_files.memory_id "
            "WHERE memory_files.path=?" + active + " ORDER BY memories.updated_at DESC, memories.id LIMIT ?",
            (key, _MAX_PREVIEWS)).fetchall()
    if not rows:
        return None
    session_id = (session_id or "").strip()
    if mark and session_id:
        with store._connect(write=True) as db:
            if db.execute("SELECT 1 FROM memory_file_injections WHERE session_id=? AND path=? AND revision=?",
                          (session_id, key, revision)).fetchone():
                return None
            db.execute("INSERT INTO memory_file_injections VALUES (?, ?, ?, ?)",
                       (session_id, key, revision, time.time_ns()))
            db.execute("DELETE FROM memory_file_injections WHERE rowid NOT IN "
                       "(SELECT rowid FROM memory_file_injections ORDER BY injected_at DESC LIMIT ?)", (_GATE_ROWS,))
    lines = [f"[Terser memory: HISTORICAL notes linked to {key}; previews only, not verified against the "
             "current file. Use `memory show <id>` for detail.]"]
    for row in rows:
        text = " ".join(_clean(row["text"], 400).split())
        if not text:
            continue
        text = text if len(text) <= 160 else text[:157] + "..."
        recorded = row["file_hash"]
        if not revision:
            label = "current revision unknown"
        elif recorded is None:
            label = "no file revision recorded"
        elif recorded == revision:
            label = "recorded at this file revision"
        else:
            label = f"file changed since recorded ({recorded[:8]} vs {revision[:8]})"
        lines.append(f"- {row['id']} ({row['kind']}, {label}): {text}")
    if len(lines) == 1:
        return None
    out = "\n".join(lines)
    return out if len(out) <= _MAX_CHARS else out[:_MAX_CHARS - 3] + "..."
