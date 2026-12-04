"""Stable, query-bound pagination for memory recall with explicit invalidation."""
from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

_MAX_SCAN = 5_000
_MAX_CURSOR_BYTES = 4096


def snapshot_token(db) -> str:
    from runtime.memory import has_table
    generation = 0
    if has_table(db, "memory_meta"):
        row = db.execute("SELECT value FROM memory_meta WHERE key='generation'").fetchone()
        generation = row[0] if row else 0
    count, newest = db.execute("SELECT COUNT(*), COALESCE(MAX(updated_at), 0) FROM memories").fetchone()
    return f"{generation}:{count}:{newest}"


def _encode(payload: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode(cursor: str) -> dict[str, Any] | None:
    try:
        if not isinstance(cursor, str) or len(cursor) > _MAX_CURSOR_BYTES:
            return None
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        key = data.get("k") if isinstance(data, dict) else None
        if (not isinstance(key, list) or len(key) != 6
                or any(type(x) is not int for x in key[:5]) or not isinstance(key[5], str)):
            return None
        return data if data.get("v") == 1 else None
    except (ValueError, TypeError):
        return None


def recall_page(store, query: str = "", *, limit: int = 8, cursor: str | None = None,
                max_bytes: int | None = None, kind: str | None = None) -> dict[str, Any]:
    """One page of preview results in a total order (score, updated_at, id).

    status: "ok" | "restart_required" (snapshot changed, cursor invalid or for another query).
    A returned `next_cursor` either continues without skipping eligible results of the same
    snapshot or the next call reports restart_required; nothing is silently dropped.
    `max_bytes` budgets the indented JSON response, including continuation metadata; a single
    hit larger than the budget is truncated and flagged `truncated_hit`. If even the required
    metadata and an empty preview do not fit, return `budget_too_small` without advancing.
    The error response itself can exceed an impossibly small budget."""
    from runtime.memory import MemoryStore, _label
    query_norm, terms, substrings = MemoryStore._query_terms(query)
    kind = _label(kind, "kind") if kind is not None else None
    limit = max(1, min(50, int(limit)))
    qid = hashlib.sha256(json.dumps([query_norm, kind]).encode()).hexdigest()[:16]
    base = {"results": [], "next_cursor": None, "truncated_hit": False, "scan_truncated": False}
    if query_norm and not terms:
        return {**base, "status": "ok", "snapshot": None}
    with store._connect() as db:
        if db is None:
            return {**base, "status": "ok", "snapshot": None}
        # Keep the generation token and candidate rows in the same SQLite snapshot.
        # Otherwise a concurrent commit between these reads can make a cursor skip rows.
        db.execute("BEGIN")
        snap = snapshot_token(db)
        after = None
        if cursor:
            data = _decode(cursor)
            if data is None or data.get("q") != qid:
                return {**base, "status": "restart_required", "reason": "invalid_or_foreign_cursor", "snapshot": snap}
            if data.get("s") != snap:
                return {**base, "status": "restart_required", "reason": "snapshot_changed", "snapshot": snap}
            after = tuple(data["k"])
        sql, params = store._filter_sql(db, kind, False)
        scan_truncated = db.execute("SELECT COUNT(*) FROM (" + sql + " LIMIT ?)",
                                    (*params, _MAX_SCAN + 1)).fetchone()[0] > _MAX_SCAN
        sql = sql + " LIMIT ?"
        params = (*params, _MAX_SCAN)
        if query_norm:
            found = [((int(not s[0]), -s[1], -s[2], -s[3], -row["updated_at"], row["id"]), row)
                     for s, row in store._iter_matches(db, sql, params, query_norm, terms, substrings)]
        else:
            found = [((0, 0, 0, 0, -row["updated_at"], row["id"]), row) for row in db.execute(sql, params)]
    found.sort(key=lambda item: item[0])
    if after is not None:
        found = [item for item in found if item[0] > after]
    page, truncated_hit = [], False

    def response(items, truncated=False):
        more = len(found) > len(items)
        return {"results": [item for _, item in items], "status": "ok", "snapshot": snap,
                "next_cursor": _encode({"v": 1, "q": qid, "s": snap, "k": list(items[-1][0])}) if more and items else None,
                "truncated_hit": truncated, "scan_truncated": scan_truncated}

    def size(result):
        return len(json.dumps(result, ensure_ascii=True, indent=2).encode("utf-8"))

    for key, row in found[:limit]:
        item = store.preview({"id": row["id"], "kind": row["kind"], "created_at": row["created_at"], "text": row["text"]})
        if max_bytes is not None and size(response(page + [(key, item)])) > max_bytes:
            if not page:  # an oversized single hit must still advance the cursor
                preview = item["preview"]
                item["truncated"] = True
                item["preview"] = ""
                minimum = size(response([(key, item)], True))
                if minimum > max_bytes:
                    return {**base, "status": "budget_too_small", "snapshot": snap,
                            "scan_truncated": scan_truncated, "required_bytes": minimum}
                lo, hi = 0, len(preview)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    item["preview"] = preview[:mid]
                    if size(response([(key, item)], True)) <= max_bytes:
                        lo = mid
                    else:
                        hi = mid - 1
                item["preview"] = preview[:lo]
                truncated_hit = True
                page.append((key, item))
            break
        page.append((key, item))
    result = response(page, truncated_hit)
    if max_bytes is not None and size(result) > max_bytes:
        return {**base, "status": "budget_too_small", "snapshot": snap,
                "scan_truncated": scan_truncated, "required_bytes": size(result)}
    return result
