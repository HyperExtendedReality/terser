"""Opt-in lossy output transforms (backlog items 230 and 231).

* :func:`dedupe_log_lines` - normalized, non-adjacent log de-duplication (size-gated, opt-in).
  Keeps the first occurrence and the order, appends ``[xN, last seen line M]``, and never
  merges a signal (error/warning/failure) line.
* :func:`json_structure_view` - keys-only / type view of a JSON document.
* :func:`project_bookkeeping` - conservative projection that drops exact-name bookkeeping
  fields and empty collections while protecting pagination/id/token keys.

Both JSON helpers and the log pass are LOSSY and say so in their output; callers archive the
original first and append the recovery reference (see ``compress_output`` wiring). Each one
prefers the Rust kernel in ``runtime.native_kernels`` when it exists and falls back to the
reference implementation here. Config keys (all default off): ``log_dedupe`` /
``TERSER_LOG_DEDUPE`` and ``json_view`` (``off|structure|project``) / ``TERSER_JSON_VIEW``.
"""
from __future__ import annotations

import json
import re
from typing import Any

from runtime.filter_pipeline import is_signal

LOG_DEDUPE_MIN_LINES = 200

_NORM_RES = (
    (re.compile(r"\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?\b"), "<TS>"),
    (re.compile(r"\b\d\d:\d\d:\d\d(?:[.,]\d+)?\b"), "<TIME>"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<UUID>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<HEX>"),
    (re.compile(r"\b[0-9a-f]{12,64}\b"), "<HASH>"),
    (re.compile(r"(?:[A-Za-z]:)?(?:[\\/][\w.\-]+){3,}"), "<PATH>"),
    (re.compile(r"\b\d{4,}\b"), "<N>"),
)


def _norm(line: str) -> str:
    s = line.strip()[:2000]
    for rx, rep in _NORM_RES:
        s = rx.sub(rep, s)
    return s


def dedupe_log_lines(
    text: str,
    *,
    min_repeats: int = 2,
    min_lines: int = LOG_DEDUPE_MIN_LINES,
    protect_pattern: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Merge lines that repeat after normalization anywhere in the output. Never raises."""
    stats: dict[str, Any] = {"merged": 0, "groups": 0, "lossy": True, "engine": "python", "applied": False}
    lines = text.splitlines() if text else []
    if len(lines) < max(2, min_lines):
        return text, stats
    try:
        from runtime import native_kernels

        fn = getattr(native_kernels, "dedupe_log_lines", None)
        if fn is not None:
            out, rep = fn(text, min_repeats, protect_pattern)
            if isinstance(out, str) and isinstance(rep, dict) and all(
                ln[:80] in out for ln in lines if ln.strip() and is_signal(ln)
            ):
                if out != text:
                    out = out.rstrip("\n") + "\n[terser: repeated line(s) merged by normalized shape (lossy); numbers/ids/timestamps may differ]\n"
                return out, dict(stats, **rep, engine="native", applied=out != text)
    except Exception:
        pass
    protect = None
    if protect_pattern:
        try:
            from runtime.filter_pipeline import is_safe_pattern

            protect = re.compile(protect_pattern) if is_safe_pattern(protect_pattern) else None
        except re.error:
            protect = None
    keys: list[str | None] = []
    count: dict[str, int] = {}
    last: dict[str, int] = {}
    for i, ln in enumerate(lines):
        if not ln.strip() or is_signal(ln) or (protect is not None and protect.search(ln)):
            keys.append(None)
            continue
        k = _norm(ln)
        keys.append(k)
        count[k] = count.get(k, 0) + 1
        last[k] = i + 1
    seen: set[str] = set()
    out: list[str] = []
    merged = groups = 0
    for i, ln in enumerate(lines):
        k = keys[i]
        if k is None or count[k] < min_repeats:
            out.append(ln)
            continue
        if k in seen:
            merged += 1
            continue
        seen.add(k)
        groups += 1
        out.append(f"{ln}  [x{count[k]}, last seen line {last[k]}]")
    if not merged:
        return text, stats
    out.append(f"[terser: {merged} repeated line(s) merged by normalized shape (lossy); numbers/ids/timestamps may differ]")
    stats.update(merged=merged, groups=groups, applied=True)
    return "\n".join(out) + ("\n" if text.endswith("\n") else ""), stats


# ---------------------------------------------------------------------------
# JSON views
# ---------------------------------------------------------------------------

PROTECTED_KEY_RE = re.compile(
    r"(?i)^(?:id|ids|uuid|cursor|next|prev|previous|page|pages|per_page|page_size|pagesize|offset|limit|total|"
    r"total_count|count|has_more|hasmore|next_page|nextpage|next_cursor|nextcursor|after|before|links|"
    r"next_page_token|nextpagetoken|continuation|continue|token|key|name)$|(?:_id|Id|_token|Token|_cursor|Cursor)$"
)
BOOKKEEPING_KEYS = frozenset({
    "_links", "_meta", "__typename", "node_id", "etag", "_etag", "request_id", "requestId", "trace_id",
    "traceId", "span_id", "spanId", "x-request-id",
})
_STRUCT_MIN_CHARS = 600


def _load_json(text: str) -> Any:
    s = (text or "").strip()
    if len(s) < 2 or s[0] not in "{[":
        raise ValueError("not json")
    return json.loads(s)


def _shape(node: Any, depth: int, max_depth: int, max_items: int) -> Any:
    if isinstance(node, dict):
        if depth >= max_depth:
            return f"<object, {len(node)} keys>"
        items = list(node.items())
        out = {str(k): _shape(v, depth + 1, max_depth, max_items) for k, v in items[:max_items * 4]}
        if len(items) > max_items * 4:
            out["..."] = f"+{len(items) - max_items * 4} more keys"
        return out
    if isinstance(node, list):
        if not node:
            return []
        if depth >= max_depth:
            return f"<array, {len(node)} items>"
        first = _shape(node[0], depth + 1, max_depth, max_items)
        return [first, f"<{len(node)} items>"] if len(node) > 1 else [first]
    if node is None:
        return "<null>"
    if isinstance(node, bool):
        return "<bool>"
    if isinstance(node, (int, float)):
        return "<number>"
    return "<string>"


def json_structure_view(text: str, max_depth: int = 6, max_items: int = 8, *, archive_hint: str = "") -> str | None:
    """Keys-only/type view of a JSON document, or ``None`` when ``text`` is not (large) JSON.

    LOSSY: values are replaced by type names (only the first array element is expanded). The
    result carries a ``_terser`` marker; ``archive_hint`` (the recovery call) is appended.
    """
    if len((text or "").strip()) < _STRUCT_MIN_CHARS:
        return None
    view: str | None = None
    try:
        from runtime import native_kernels

        fn = getattr(native_kernels, "json_structure_view", None)
        if fn is not None:
            got = fn(text, max_depth, max_items)
            if isinstance(got, str) and got:
                view = got
    except Exception:
        view = None
    if view is None:
        try:
            view = json.dumps(_shape(_load_json(text), 0, max_depth, max_items), ensure_ascii=False, separators=(",", ":"))
        except (ValueError, RecursionError):
            return None
    if len(view) >= len(text.strip()) * 0.8:
        return None
    note = "[terser: structure-only view (lossy: values replaced by types)"
    return f"{view}\n{note}{'; original: ' + archive_hint if archive_hint else ''}]"


def _project(node: Any, dropped: dict[str, int]) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            key = str(k)
            if key in BOOKKEEPING_KEYS:  # exact curated names only; none overlaps the protected exact names
                dropped[key] = dropped.get(key, 0) + 1
                continue
            v = _project(v, dropped)
            if (v == [] or v == {}) and not PROTECTED_KEY_RE.search(key):
                dropped["<empty>"] = dropped.get("<empty>", 0) + 1
                continue
            out[k] = v
        return out
    if isinstance(node, list):
        return [_project(x, dropped) for x in node]
    return node


def project_bookkeeping(text: str, *, archive_hint: str = "") -> tuple[str, dict[str, Any]] | None:
    """Drop exact-name bookkeeping keys and empty collections; ``None`` when nothing worthwhile changes.

    LOSSY and labelled. Pagination/cursor/id/token keys and everything not on the exact-name
    list are never touched; nulls are kept (null and absent differ). Round trip: the
    projected document equals the original minus the reported keys.
    """
    try:
        data = _load_json(text)
    except (ValueError, RecursionError):
        return None
    dropped: dict[str, int] = {}
    projected = _project(data, dropped)
    if not dropped:
        return None
    body = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
    if len(body) >= len(text.strip()) * 0.9:
        return None
    names = ", ".join(f"{k}x{n}" for k, n in sorted(dropped.items()))
    note = f"[terser: lossy JSON projection dropped {names}{'; original: ' + archive_hint if archive_hint else ''}]"
    return f"{body}\n{note}", {"lossy": True, "dropped": dropped}
