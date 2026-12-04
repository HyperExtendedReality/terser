"""Prompt-aware ranked recall, opt-in reinforcement-on-use, and expansion-cost estimates."""
from __future__ import annotations

import json
import math
import os
import re
import time
import unicodedata
from collections import Counter
from typing import Any

_TERMS = re.compile(r"\w+", re.UNICODE)
_CJK_RUN = re.compile(r"[㐀-鿿豈-﫿぀-ヿ가-힯]{2,}")
_STOP = frozenset("a an and are at be for from in is of on or that the this to was were with it as by".split())
_DAY_NS = 86_400_000_000_000
_HALF_LIFE_DAYS = 14.0
_REINFORCE_WEIGHT = 0.25
_TRUTHY = {"1", "true", "yes", "on"}


def _tokens(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    out = [t for t in _TERMS.findall(text) if t not in _STOP and not _CJK_RUN.fullmatch(t)]
    for run in _CJK_RUN.findall(text):
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return out


def expansion_estimate(store, ids: list[str]) -> tuple[dict[str, int], dict[str, Any]]:
    """Per-id and aggregate estimates of the serialized `show` payload (bytes/4 heuristic)."""
    per: dict[str, int] = {}
    total = 0
    found: set[str] = set()
    for offset in range(0, len(ids), 20):
        batch = ids[offset:offset + 20]
        records = store.details(batch) if batch else []
        by_id = {r["id"]: r for r in records}
        found.update(by_id)
        for record in records:
            payload = json.dumps({"records": [record], "missing": []}, ensure_ascii=True, indent=2)
            per[record["id"]] = math.ceil(len(payload.encode("utf-8")) / 4)
        payload = json.dumps({"records": [by_id[i] for i in batch if i in by_id],
                              "missing": [i for i in batch if i not in by_id]}, ensure_ascii=True, indent=2)
        total += math.ceil(len(payload.encode("utf-8")) / 4)
    return per, {"estimated_tokens": total,
                 "assumption": "Serialized JSON UTF-8 bytes divided by 4; heuristic, not a model tokenizer",
                 "missing_ids": [i for i in ids if i not in found],
                 "note": "Estimates are snapshots and can change when records are edited or deleted"}


def _enabled(store, enabled: bool | None) -> bool:
    if enabled is not None:
        return bool(enabled)
    env = store._env if store._env is not None else os.environ
    return str(env.get("TERSER_MEMORY_REINFORCEMENT", "")).strip().lower() in _TRUTHY


def record_use(store, ids: list[str], *, enabled: bool | None = None, now_ns: int | None = None,
               max_days: int = 30, max_rows: int = 5_000) -> int:
    """Count one *use* (a record actually opened/applied, never mere injection) per id for today.

    Opt-in: no-op returning 0 unless enabled=True or TERSER_MEMORY_REINFORCEMENT=1. Per-memory
    day rows are FIFO-bounded to `max_days`, and the table to `max_rows` (oldest day first)."""
    if not _enabled(store, enabled):
        return 0
    ids = list(dict.fromkeys(ids))
    if not ids:
        return 0
    day = (time.time_ns() if now_ns is None else now_ns) // _DAY_NS
    counted = 0
    with store._connect(write=True) as db:
        for memory_id in ids:
            if not db.execute("SELECT 1 FROM memories WHERE id=?", (memory_id,)).fetchone():
                continue
            db.execute("INSERT INTO memory_reinforcement VALUES (?, ?, 1) "
                       "ON CONFLICT(memory_id, day) DO UPDATE SET uses=uses+1", (memory_id, day))
            db.execute("DELETE FROM memory_reinforcement WHERE memory_id=? AND day NOT IN "
                       "(SELECT day FROM memory_reinforcement WHERE memory_id=? ORDER BY day DESC LIMIT ?)",
                       (memory_id, memory_id, max(1, max_days)))
            counted += 1
        excess = db.execute("SELECT COUNT(*) FROM memory_reinforcement").fetchone()[0] - max_rows
        if excess > 0:
            db.execute("DELETE FROM memory_reinforcement WHERE rowid IN (SELECT rowid FROM memory_reinforcement "
                       "ORDER BY day, memory_id LIMIT ?)", (excess,))
    return counted


def ranked_recall(store, prompt: str, *, limit: int = 4, reinforcement: bool | None = None,
                  now_ns: int | None = None, max_candidates: int = 2_000) -> list[dict[str, Any]]:
    """Prompt-aware recall for injection (signature: ranked_recall(store, prompt, *, limit, reinforcement,
    now_ns, max_candidates) -> records with a `ranking` explanation).

    BM25-style IDF-weighted overlap of the prompt with record text+evidence (CJK as bigrams),
    plus an optional bounded reinforcement boost. Reinforcement can reorder but never admits a
    record with zero lexical match. With no usable prompt terms it degrades to recency, labelled."""
    from runtime.memory import ACTIVE_SQL, _clean, _public, has_column, has_table
    limit = max(0, min(50, int(limit)))
    if not limit:
        return []
    query_terms = sorted(set(_tokens(_clean(prompt or "", 2_000))), key=lambda t: (-len(t), t))[:32]
    use_reinforcement = _enabled(store, reinforcement)
    now_day = (time.time_ns() if now_ns is None else now_ns) // _DAY_NS
    with store._connect() as db:
        if db is None:
            return []
        active = " WHERE " + ACTIVE_SQL if has_column(db, "memories", "superseded_by") else ""
        rows = db.execute("SELECT * FROM memories" + active + " ORDER BY updated_at DESC, id LIMIT ?",
                          (max_candidates,)).fetchall()
        boosts: dict[str, float] = {}
        if use_reinforcement and has_table(db, "memory_reinforcement"):
            for item in db.execute("SELECT memory_id, day, uses FROM memory_reinforcement"):
                age = max(0, now_day - item["day"])
                boosts[item["memory_id"]] = boosts.get(item["memory_id"], 0.0) + \
                    item["uses"] * 0.5 ** (age / _HALF_LIFE_DAYS)
    if not query_terms:
        return [{**_public(r), "ranking": {"mode": "recency (no usable prompt terms)"}} for r in rows[:limit]]
    docs = [Counter(_tokens(r["text"] + " " + r["evidence"])) for r in rows]
    lengths = [sum(d.values()) or 1 for d in docs]
    avg = sum(lengths) / max(1, len(lengths))
    df = Counter(t for d in docs for t in d)
    n = len(rows)
    scored = []
    for row, doc, length in zip(rows, docs, lengths):
        lex, matched = 0.0, []
        for term in query_terms:
            tf = doc.get(term, 0)
            if not tf:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            lex += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / avg))
            matched.append(term)
        if lex > 0:
            scored.append((lex, row, matched))
    if not scored:
        return []
    top = max(s[0] for s in scored)
    results = []
    for lex, row, matched in scored:
        boost = min(1.0, math.log1p(boosts.get(row["id"], 0.0)) / math.log(11)) if use_reinforcement else 0.0
        results.append((lex / top + _REINFORCE_WEIGHT * boost, row, matched, lex / top, boost))
    results.sort(key=lambda r: (-r[0], -r[1]["updated_at"], r[1]["id"]))
    return [{**_public(row), "ranking": {"mode": "prompt-ranked", "score": round(score, 4),
                                         "lexical": round(lex, 4), "reinforcement": round(boost, 4),
                                         "matched_terms": sorted(matched)}}
            for score, row, matched, lex, boost in results[:limit]]
