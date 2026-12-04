"""Bounded, read-only review of possible duplicate workspace memories."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter

_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _tokens(text: str) -> set[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    result = set()
    for token in _TOKEN.findall(text):
        if _CJK.search(token):
            result.update(token[i:i + 2] for i in range(len(token) - 1))
            if len(token) == 1:
                result.add(token)
        elif len(token) > 1:
            result.add(token)
    return result


def dedupe_candidates(store, *, limit: int = 20, max_records: int = 500) -> dict:
    """Suggest pairs only; rare differing terms veto a candidate, never merge records."""
    limit = max(0, min(int(limit), 100))
    max_records = max(2, min(int(max_records), 500))
    with store._connect() as db:
        if db is None:
            return {"candidates": [], "records_scanned": 0, "truncated": False}
        sql, params = store._filter_sql(db, None, False)
        rows = list(db.execute(sql + " LIMIT ?", (*params, max_records + 1)))
    truncated = len(rows) > max_records
    rows = rows[:max_records]
    tokens = [_tokens(row["text"]) for row in rows]
    frequencies = Counter(token for item in tokens for token in item)
    candidates = []
    for i, left in enumerate(rows):
        for j in range(i + 1, len(rows)):
            right = rows[j]
            if left["kind"] != right["kind"]:
                continue
            a, b = tokens[i], tokens[j]
            shared = a & b
            if len(shared) < 3:
                continue
            union = a | b
            score = len(shared) / len(union)
            if score < 0.7:
                continue
            # Rare differentiators can change meaning (names, numbers, versions).
            # Require a useful corpus before treating document frequency as evidence.
            if len(rows) >= 5 and any(frequencies[t] == 1 for t in a ^ b):
                continue
            candidates.append({"ids": [left["id"], right["id"]], "kind": left["kind"],
                               "similarity": round(score, 3), "shared_tokens": len(shared)})
    candidates.sort(key=lambda item: (-item["similarity"], item["ids"]))
    return {"candidates": candidates[:limit], "records_scanned": len(rows), "truncated": truncated,
            "note": "Heuristic review candidates only; no records were changed."}
