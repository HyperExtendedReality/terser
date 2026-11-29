"""Bounded checkout watcher and process-local editor buffers."""
from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Any

from runtime import index_queue

DEFAULT_MAX_FILES = 5000
POLL_INTERVAL = 15
IDLE_TIMEOUT = 120
_OVERLAY_TTL = 30 * 60
_MAX_OVERLAYS = 32

SOURCE_EXTENSIONS = frozenset({
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".kts", ".cs", ".cpp", ".cc", ".cxx", ".c", ".h", ".hpp",
    ".rb", ".php", ".swift", ".scala", ".lua", ".dart", ".zig", ".gd", ".sql",
    # Extended languages (structural regex per language, see _EXTRA_SYM_PATTERNS)
    ".ex", ".exs", ".erl", ".hrl", ".hs", ".ml", ".mli", ".fs", ".fsx", ".clj", ".cljs", ".cljc",
    ".lisp", ".el", ".scm", ".r", ".jl", ".nim", ".cr", ".sol", ".proto", ".graphql", ".gql",
    ".tf", ".hcl", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".pl", ".pm", ".groovy", ".gradle",
    ".hx", ".d", ".pas", ".pp", ".f90", ".f95", ".vue", ".svelte", ".mm", ".elm", ".vb", ".cmake",
    ".m", ".cu", ".cuh", ".hlsl", ".glsl", ".wgsl", ".v", ".sv", ".vhd", ".vhdl", ".odin", ".mojo",
})

ACTIONS = {
    "index_status": {
        "args": '{"repo": "<name>"}',
        "desc": "Show queued changes, watch activity, and the last checkout reconciliation",
    },
    "overlay_update": {
        "args": '{"repo": "<name>", "overlay_session": "<id>", "file_path": "<relative path>", "version": 1, "text": "<buffer>"}',
        "desc": "Supply an unsaved editor buffer to this index server",
    },
    "overlay_clear": {
        "args": '{"repo": "<name>", "overlay_session": "<id>", "file_path": "<relative path>", "version": 2}',
        "desc": "Discard an editor buffer after a save or close",
    },
}


def run_worker(
    repo: str,
    token: str,
    *,
    env: dict[str, str] | None = None,
    initial_root: Path | None = None,
    max_files: int = DEFAULT_MAX_FILES,
    interval: float = POLL_INTERVAL,
    idle_timeout: float = IDLE_TIMEOUT,
) -> bool:
    """Share the dirty queue's lease across hook edits and checkout scans."""
    from runtime import index_mcp

    folder = index_mcp.index_dir(env) / "dirty"
    source = initial_root

    def reconcile() -> str:
        nonlocal source
        root = source
        source = None
        if root is None:
            resolved = index_mcp._resolve_repo_slug(repo, env=env)
            if resolved is None or resolved[0] != repo or not index_mcp._db_path(repo, env).is_file():
                return "missing_index"
            root = Path(resolved[1]["source_root"])
        if not root.is_dir():
            return "missing_checkout"
        try:
            result = index_mcp.index_folder(str(root), env=env, max_files=max_files)
        except (OSError, sqlite3.Error):
            return "failed"
        if result.get("error"):
            return "failed"
        return str(result.get("skipped") or "ready")

    return index_queue.drain(
        folder, repo, token,
        lambda slug, paths: index_mcp.reindex_files(slug, paths, env=env),
        reconcile=reconcile,
        reconcile_first=initial_root is not None,
        interval=interval,
        idle_timeout=idle_timeout,
    )


def run_auto_index(root: Path, max_files: int, *, env: dict[str, str] | None = None) -> bool:
    from runtime import index_mcp

    folder = index_mcp.index_dir(env) / "dirty"
    repo = index_mcp._repo_slug(root)
    token = index_queue.enqueue(folder, repo, ())
    if token is None:
        return True
    return run_worker(repo, token, initial_root=root, max_files=max_files, env=env)


@dataclass(frozen=True)
class _Buffer:
    version: int
    text: str | None
    updated: float


_buffers: dict[tuple[str, str, str, str], _Buffer] = {}
_buffer_lock = RLock()


def buffer_path(root: Path, raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    try:
        path = Path(raw.replace("\\", "/"))
        if path.is_absolute() or path.anchor or ".." in path.parts:
            return None
        resolved = (root / path).resolve().relative_to(root.resolve()).as_posix()
        return None if resolved == "." else resolved
    except (OSError, RuntimeError, ValueError):
        return None


def _prune(now: float) -> None:
    for key in [key for key, value in _buffers.items() if now - value.updated > _OVERLAY_TTL]:
        del _buffers[key]


def _scope(repo: str, env: dict[str, str] | None, session: str) -> tuple[str, str, str]:
    from runtime.index_mcp import index_dir

    return (os.path.normcase(str(index_dir(env).resolve())), repo, session)


def overlay_texts(repo: str, args: dict, env: dict[str, str] | None) -> dict[str, str]:
    """Copy this request's active overlays without exposing buffers from other sessions."""
    session = args.get("overlay_session")
    if not isinstance(session, str) or not session:
        return {}
    scope = _scope(repo, env, session)
    with _buffer_lock:
        _prune(time.monotonic())
        return {key[3]: value.text for key, value in _buffers.items() if key[:3] == scope and value.text is not None}


def forget_repo(repo: str, env: dict[str, str] | None) -> None:
    from runtime.index_mcp import index_dir

    index_queue.cancel(index_dir(env) / "dirty", repo)
    scope = _scope(repo, env, "")[:2]
    with _buffer_lock:
        for key in [key for key in _buffers if key[:2] == scope]:
            del _buffers[key]


def dispatch(action: str, args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    from runtime import index_analysis, index_mcp, user_filters

    resolved = index_mcp._resolve_repo_slug(str(args.get("repo") or ""), env=env)
    if resolved is None:
        return {"error": "Repository is not indexed. Call index_folder first."}
    repo, metadata = resolved
    if action == "index_status":
        return {
            "repo": repo,
            "indexed_at": metadata.get("indexed_at"),
            **index_queue.status(index_mcp.index_dir(env) / "dirty", repo),
        }
    session = args.get("overlay_session")
    version = args.get("version")
    if not isinstance(session, str) or not session.strip() or len(session) > 128:
        return {"error": "Provide an overlay_session of 1 to 128 characters."}
    if type(version) is not int or not 0 <= version < 2**63:
        return {"error": "Provide a nonnegative integer buffer version."}
    root = Path(metadata["source_root"])
    rel = buffer_path(root, args.get("file_path"))
    if rel is None:
        return {"error": "Provide a relative file_path within the indexed checkout."}
    content = args.get("text") if action == "overlay_update" else None
    if action == "overlay_update":
        skip, extensions = index_analysis.index_rules(root)
        if (
            Path(rel).suffix.lower() not in index_mcp._CODE_EXTS | extensions
            or index_mcp._skip_rel(rel)
            or any(index_analysis.glob_match(rel, rule) for rule in skip)
            or user_filters.ignored_by(str(root / rel), str(root), env=env)
        ):
            return {"error": "The file is excluded from this checkout's index."}
        try:
            if not isinstance(content, str) or "\x00" in content or len(content.encode("utf-8")) > index_mcp._MAX_FILE_BYTES:
                return {"error": "Provide a UTF-8 text buffer within the index file-size limit."}
        except UnicodeError:
            return {"error": "Provide valid UTF-8 text."}
    now = time.monotonic()
    key = (*_scope(repo, env, session), rel)
    with _buffer_lock:
        _prune(now)
        current = _buffers.get(key)
        if current and (version < current.version or (version == current.version and content != current.text)):
            return {"error": "Buffer version is older than the current state.", "version": current.version}
        if len(_buffers) >= _MAX_OVERLAYS and key not in _buffers:
            oldest = min(_buffers, key=lambda item: _buffers[item].updated)
            del _buffers[oldest]
        _buffers[key] = _Buffer(version, content, now)
    return {"repo": repo, "file": rel, "version": version, "active": content is not None}
