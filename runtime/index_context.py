"""Revision-aware navigation and bounded source reads for the local index."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from runtime import index_mcp, user_filters

ACTIONS = frozenset({"get_context_manifest", "search_context", "fetch_context", "recut_context"})
_MAX_RESULTS = 40
_DEFAULT_LINES = 80
_MAX_LINES = 200
_MAX_SOURCE_BYTES = 24_000
_SCAN_FILES = 200
_CURSOR_VERSION = 1


def _bounded_int(args: dict[str, Any], key: str, default: int, maximum: int) -> int:
    value = args.get(key)
    if value is None:
        return default
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{key} must be an integer from 1 to {maximum}.")
    return value


def _relative(root: Path, value: str) -> str:
    path = Path(value.replace("\\", "/"))
    if path.is_absolute() or path.drive or ".." in path.parts:
        raise ValueError("Use a repository-relative path.")
    logical = root / path
    try:
        logical.resolve().relative_to(root)
    except ValueError as exc:
        raise ValueError("Path must stay within the indexed repository.") from exc
    return path.as_posix()


def _usable(root: Path, rel: str, env: dict[str, str] | None) -> Path:
    rel = _relative(root, rel)
    logical = root / rel
    resolved = logical.resolve()
    if any(user_filters.ignored_by(str(path), str(root), env=env) for path in (logical, resolved)):
        raise ValueError("Path is excluded by repository filters.")
    return resolved


def _read(root: Path, rel: str, env: dict[str, str] | None) -> bytes:
    return index_mcp._read_indexable_file(_usable(root, rel, env))


def _revision(digest: str, start: int, end: int) -> str:
    return hashlib.sha256(f"{digest}:{start}:{end}".encode("ascii")).hexdigest()


def _cursor(repo: str, path: str, start: int, end: int, digest: str) -> str:
    raw = json.dumps([_CURSOR_VERSION, repo, path, start, end, digest], separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _parse_cursor(token: Any) -> tuple[str, str, int, int, str]:
    try:
        if not isinstance(token, str) or len(token) > 8192:
            raise ValueError
        data = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
        if not isinstance(data, list) or len(data) != 6:
            raise ValueError
        version, repo, rel, start, end, digest = data
        if (
            type(version) is not int or version != _CURSOR_VERSION
            or not isinstance(repo, str) or not isinstance(rel, str)
            or type(start) is not int or type(end) is not int or not 1 <= start <= end
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ValueError
        return repo, rel, start, end, digest
    except (ValueError, binascii.Error, RecursionError) as exc:
        raise ValueError("Invalid context cursor.") from exc


def _page(lines: list[str], start: int, end: int, limit: int) -> list[str]:
    parts = []
    used = 0
    for line in lines[start - 1:min(end, start + limit - 1)]:
        size = len(line.encode("utf-8")) + bool(parts)
        if used + size > _MAX_SOURCE_BYTES:
            break
        parts.append(line)
        used += size
    return parts


def _fetch(
    repo: str, root: Path, files: list[str], args: dict[str, Any], env: dict[str, str] | None,
) -> dict[str, Any]:
    limit = _bounded_int(args, "limit", _DEFAULT_LINES, _MAX_LINES)
    pinned = None
    if args.get("cursor") is not None:
        cursor_repo, rel, start, end, pinned = _parse_cursor(args["cursor"])
        if cursor_repo != repo:
            raise ValueError("Context cursor belongs to a different repository.")
        if any(args.get(key) is not None for key in ("path", "start_line", "end_line")):
            raise ValueError("Provide a cursor or a path and range.")
    else:
        path = args.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("Provide a repository-relative path or a cursor.")
        rel = _relative(root, path)
        start = _bounded_int(args, "start_line", 1, index_mcp._MAX_FILE_BYTES)
        explicit_empty = type(args.get("end_line")) is int and args["end_line"] == 0
        end = 0 if explicit_empty else _bounded_int(
            args, "end_line", index_mcp._MAX_FILE_BYTES, index_mcp._MAX_FILE_BYTES,
        )
    if rel not in files:
        raise ValueError("Path is absent from the repository index.")
    if start > end and (start, end) != (1, 0):
        raise ValueError("end_line must be at least start_line.")

    raw = _read(root, rel, env)
    digest = hashlib.sha256(raw).hexdigest()
    if pinned is not None and pinned != digest:
        raise ValueError("Context changed since this cursor was issued. Fetch a fresh range.")
    lines = raw.decode("utf-8", errors="replace").splitlines()
    end = min(end, len(lines))
    base = {"repo": repo, "path": rel}
    if start > end:
        if not lines and start == 1:
            revision = _revision(digest, 1, 0)
            payload = {**base, "revision": revision, "start_line": 1, "end_line": 0}
            if args.get("if_revision") == revision:
                return {**payload, "unchanged": True}
            return {**payload, "source": ""}
        raise ValueError("Requested range is outside the current file.")
    parts = _page(lines, start, end, limit)
    if not parts:
        raise ValueError("The first requested line exceeds the context byte limit.")
    page_end = start + len(parts) - 1
    revision = _revision(digest, start, page_end)
    payload = {**base, "start_line": start, "end_line": page_end, "revision": revision}
    if page_end < end:
        payload["next_cursor"] = _cursor(repo, rel, page_end + 1, end, digest)
    if args.get("if_revision") == revision:
        return {**payload, "unchanged": True}
    return {**payload, "source": "\n".join(parts)}


def _ranked_matches(
    repo: str, root: Path, files: list[str], scope: str, query: str, limit: int,
    env: dict[str, str] | None,
) -> tuple[list[dict[str, Any]], bool]:
    terms = index_mcp._task_search_terms(query)
    if not terms:
        terms = sorted(set(re.findall(r"\w+", query.lower())))[:12]
    symbol_rows = index_mcp._db_query_search_symbols(repo, terms, _MAX_RESULTS * 4, scope=scope, env=env)
    if symbol_rows is None:
        symbol_rows = index_mcp.dispatch_action(
            "search_symbols", {"repo": repo, "query": " ".join(terms), "limit": _MAX_RESULTS * 4, "path": scope}, env=env,
        ).get("matches", [])
    ranked: dict[tuple[str, int], dict[str, Any]] = {}
    for position, row in enumerate(symbol_rows, 1):
        rel, start = row["file"], row["start_line"]
        try:
            _usable(root, rel, env)
        except (OSError, ValueError, RuntimeError):
            continue
        ranked.setdefault(
            (rel, start),
            {"path": rel, "start_line": start, "end_line": row["end_line"], "symbol_id": row["id"],
             "name": row["qualified_name"], "matches": ["symbol"], "_score": 2 / (20 + position)},
        )

    candidates = set()
    for needle in dict.fromkeys([query, *terms[:3]]):
        candidates.update(index_mcp._text_candidates(repo, root, files, needle, env=env))
    phrase = query.lower()
    hits = []
    for rel in sorted(candidates)[:_SCAN_FILES]:
        try:
            raw = _read(root, rel, env)
        except (OSError, ValueError, RuntimeError):
            continue
        for line_number, text in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            lower = text.lower()
            position = lower.find(phrase)
            weights = sum(term in lower for term in terms)
            if position < 0 and weights == 0:
                continue
            if position < 0:
                position = next(lower.index(term) for term in terms if term in lower)
            offset = max(0, position - 48) if position >= 160 else 0
            quality = 3 * (phrase in lower) + weights
            hits.append((quality, rel, line_number, text[offset:offset + 160]))
        # Keep a bounded ranked prefix while reading files of any allowed shape.
        hits = sorted(hits, key=lambda hit: (-hit[0], hit[1], hit[2]))[:_MAX_RESULTS * 4]
    for position, (_, rel, line, preview) in enumerate(hits, 1):
        entry = ranked.setdefault((rel, line), {"path": rel, "start_line": line, "end_line": line,
                                                "matches": [], "_score": 0.0})
        entry["_score"] += 1 / (20 + position)
        entry["matches"].append("text")
        entry["preview"] = preview
    results = sorted(ranked.values(), key=lambda row: (-row["_score"], row["path"], row["start_line"]))
    for row in results[:limit]:
        del row["_score"]
    return results[:limit], len(results) > limit or len(candidates) > _SCAN_FILES


def _manifest(
    repo: str, root: Path, candidates: list[dict[str, Any]], limit: int, env: dict[str, str] | None,
) -> list[dict[str, Any]]:
    snapshots: dict[str, tuple[str, bytes, list[str]]] = {}
    entries = []
    for row in candidates:
        rel = row["path"]
        if rel not in snapshots:
            try:
                raw = _read(root, rel, env)
            except (OSError, ValueError, RuntimeError):
                continue
            snapshots[rel] = (hashlib.sha256(raw).hexdigest(), raw, raw.decode("utf-8", errors="replace").splitlines())
        digest, raw, lines = snapshots[rel]
        total = len(lines)
        start = row.get("start_line", 1)
        end = min(total, row.get("end_line", total))
        symbol_id = row.get("symbol_id")
        if symbol_id:
            _, symbols, _ = index_mcp._source_snapshot(rel, raw)
            current = [symbol for symbol in symbols if symbol["id"] == symbol_id]
            if len(current) != 1 or current[0]["qualified_name"] != row["name"]:
                continue
            start, end = current[0]["start_line"], min(current[0]["end_line"], total)
        if start > end and ("start_line" in row or total):
            continue
        parts = _page(lines, start, end, _DEFAULT_LINES)
        if not parts and total:
            continue
        page_end = start + len(parts) - 1
        entry = {"path": rel, "start_line": start, "end_line": page_end, "revision": _revision(digest, start, page_end)}
        if page_end < end:
            entry["range_end_line"] = end
            entry["next_cursor"] = _cursor(repo, rel, page_end + 1, end, digest)
        if symbol_id:
            entry.update(symbol_id=symbol_id, name=row["name"])
        entries.append(entry)
        if len(entries) == limit:
            break
    return entries


def dispatch(action: str, args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        repo_arg = args.get("repo")
        if repo_arg is not None and (not isinstance(repo_arg, str) or any(ch in repo_arg for ch in "/\\:")):
            raise ValueError("Provide an indexed repository name.")
        repo_arg = (repo_arg or "").strip()
        cursor_arg = args.get("cursor")
        if action in {"fetch_context", "recut_context"} and not repo_arg and cursor_arg is not None:
            repo_arg, _, _, _, _ = _parse_cursor(cursor_arg)
            if any(ch in repo_arg for ch in "/\\:"):
                raise ValueError("Invalid context cursor repository.")
        resolved = index_mcp._resolve_repo_slug(repo_arg, env=env)
        files = None
        if resolved:
            repo, doc = resolved
            files = index_mcp._db_query_files(repo, env=env)
        if files is None:
            doc = index_mcp._load_repo(repo_arg, env=env)
            repo = str(doc["repo"]) if doc else ""
            files = doc.get("source_files") if doc else None
        if doc is None or files is None or not doc.get("source_root"):
            return {"error": "Repository index is unavailable. Index the repository first."}
        root = Path(doc["source_root"]).resolve()
        if action in {"fetch_context", "recut_context"}:
            return _fetch(repo, root, files, args, env)

        limit = _bounded_int(args, "limit", 12, _MAX_RESULTS)
        scope = _relative(root, str(args.get("path") or "."))
        scoped = [rel for rel in files if scope == "." or rel == scope or rel.startswith(scope + "/")]
        query = str(args.get("query") or args.get("task") or "").strip()
        if len(query) > 512:
            raise ValueError("Context query must be at most 512 characters.")
        if query:
            result_limit = limit if action == "search_context" else _MAX_RESULTS * 4
            matches, truncated = _ranked_matches(repo, root, scoped, scope, query, result_limit, env)
        elif action == "search_context":
            raise ValueError("Provide a query.")
        else:
            matches = [{"path": rel} for rel in scoped[:_SCAN_FILES]]
            truncated = len(scoped) > _SCAN_FILES
        if action == "search_context":
            return {"repo": repo, "matches": matches, "truncated": truncated}
        entries = _manifest(repo, root, matches, limit + 1, env)
        return {"repo": repo, "entries": entries[:limit], "truncated": truncated or len(entries) > limit}
    except (ValueError, OSError, RuntimeError) as exc:
        return {"error": str(exc)}
