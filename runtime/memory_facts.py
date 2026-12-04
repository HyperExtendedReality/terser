"""Learned-fact lifecycle, conflict detection/resolution and explainable recall (advisory, reversible)."""
from __future__ import annotations

import re
import time
import unicodedata
import uuid
from typing import Any

_DAY_NS = 86_400_000_000_000
_POLARITY = ("confirm", "contradict")


def _key(value: str) -> str:
    from runtime.memory import _clean
    key = unicodedata.normalize("NFKC", _clean(value, 128)).casefold().strip()
    if not key:
        raise ValueError("An independence key is required")
    return key


def observe(store, memory_id: str, *, independence_key: str, polarity: str = "confirm",
            source_revision: str | None = None, observed_at_ns: int | None = None) -> bool:
    """Record that an independent source confirmed/contradicted a record.

    Evidence is keyed by (record, independence_key): repeated copies from one source (same
    session, same file revision, ...) collapse to the latest observation, so they never count
    as independent evidence. Reversible with retract_observation."""
    from runtime.memory import _clean
    if polarity not in _POLARITY:
        raise ValueError("polarity must be confirm or contradict")
    key = _key(independence_key)
    revision = (_clean(source_revision, 128) or None) if source_revision else None
    with store._connect(write=True) as db:
        if not db.execute("SELECT 1 FROM memories WHERE id=?", (memory_id,)).fetchone():
            return False
        db.execute("INSERT INTO memory_observations VALUES (?, ?, ?, ?, ?) ON CONFLICT(memory_id, independence_key) "
                   "DO UPDATE SET polarity=excluded.polarity, source_revision=excluded.source_revision, "
                   "observed_at=excluded.observed_at",
                   (memory_id, key, polarity, revision, time.time_ns() if observed_at_ns is None else observed_at_ns))
        return True


def retract_observation(store, memory_id: str, independence_key: str) -> bool:
    with store._connect(write=True) as db:
        return db.execute("DELETE FROM memory_observations WHERE memory_id=? AND independence_key=?",
                          (memory_id, _key(independence_key))).rowcount > 0


def fact_status(store, memory_id: str, *, now_ns: int | None = None, half_life_days: float = 30.0,
                current_revision: str | None = None, min_independent: int = 2) -> dict[str, Any] | None:
    """Confidence with decay. confidence = support / (support + contradiction + 1), each source
    weighted 0.5**(age/half_life): a heuristic score in [0, 1), not a probability. status:
    contradicted | stale (source revision differs) | disputed | established | unverified."""
    from runtime.memory import has_table
    now = time.time_ns() if now_ns is None else now_ns
    with store._connect() as db:
        if db is None:
            return None
        row = db.execute("SELECT id, source_revision FROM memories WHERE id=?", (memory_id,)).fetchone()
        if row is None:
            return None
        obs = db.execute("SELECT polarity, observed_at FROM memory_observations WHERE memory_id=?",
                         (memory_id,)).fetchall() if has_table(db, "memory_observations") else []
    support = contra = 0.0
    confirms = contradicts = 0
    for item in obs:
        weight = 0.5 ** (max(0, now - item["observed_at"]) / _DAY_NS / half_life_days)
        if item["polarity"] == "confirm":
            support, confirms = support + weight, confirms + 1
        else:
            contra, contradicts = contra + weight, contradicts + 1
    confidence = support / (support + contra + 1)
    if contra > support:
        status = "contradicted"
    elif row["source_revision"] and current_revision and row["source_revision"] != current_revision:
        status = "stale"
    elif contradicts:
        status = "disputed"
    elif confirms >= min_independent and confidence >= 0.5:
        status = "established"
    else:
        status = "unverified"
    return {"id": memory_id, "status": status, "confidence": round(confidence, 4),
            "independent_confirmations": confirms, "independent_contradictions": contradicts,
            "source_revision": row["source_revision"], "current_revision": current_revision,
            "basis": "heuristic decayed independent-source score; not a probability"}


# ---- conflict detection (heuristic, advisory) -------------------------------------------
_STOP = frozenset("a an the this that our we it do does did".split())
_FACT = re.compile(r"^(?P<subject>[^=:\n]{3,80}?)\s*(?:\bis\b|\bare\b|=|:|\buses\b|\blistens on\b|\bruns on\b)\s*(?P<value>[^\n]{1,120})$",
                   re.IGNORECASE)
_NEG = re.compile(r"\b(?:not|never|no longer|isn't|doesn't|don't|cannot|can't)\b", re.IGNORECASE)


def _norm(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).rstrip(" .;")


def _subject(text: str) -> str:
    return " ".join(w for w in re.findall(r"\w+", _norm(text)) if w not in _STOP)


def detect_conflicts(store, *, kind: str | None = None, max_records: int = 500,
                     max_pairs: int = 100) -> list[dict[str, Any]]:
    """Advisory conflict candidates among active records of one workspace. Never resolves anything.

    inferred_value_mismatch: same subject, different value ("X is A" vs "X is B").
    inferred_negation: identical text except for a negation marker. Both are heuristics."""
    from runtime.memory import _label
    kind = _label(kind, "kind") if kind is not None else None
    with store._connect() as db:
        if db is None:
            return []
        sql, params = store._filter_sql(db, kind, False)
        rows = db.execute(sql + " LIMIT ?", (*params, max_records)).fetchall()
    out: list[dict[str, Any]] = []
    by_subject: dict[str, list] = {}
    by_core: dict[str, list] = {}
    for row in rows:
        line = " ".join(row["text"].split())
        negated = bool(_NEG.search(line))
        core = " ".join(w for w in re.findall(r"\w+", _norm(_NEG.sub(" ", line))) if w not in _STOP)
        by_core.setdefault(core, []).append((row["id"], negated))
        match = _FACT.match(line)
        if match and not negated:
            by_subject.setdefault(_subject(match.group("subject")), []).append((row["id"], _norm(match.group("value"))))
    for subject, items in sorted(by_subject.items()):
        for i, (a, va) in enumerate(items):
            for b, vb in items[i + 1:]:
                if va != vb and subject:
                    out.append({"type": "inferred_value_mismatch", "topic": subject, "ids": sorted([a, b]),
                                "confidence": "heuristic"})
    for core, items in sorted(by_core.items()):
        pos = [i for i, n in items if not n]
        neg = [i for i, n in items if n]
        for a in pos:
            for b in neg:
                if core:
                    out.append({"type": "inferred_negation", "topic": core, "ids": sorted([a, b]), "confidence": "heuristic"})
    return out[:max_pairs]


def resolve_conflict(store, topic: str, keep_id: str, *, reason: str = "") -> list[str]:
    """Hide the other explicitly-claimed records for `topic` behind `keep_id` (superseded_by).
    Nothing is deleted; unresolve restores each. Returns resolution IDs."""
    from runtime.memory import _clean
    topic = _clean(topic, 128).casefold()
    reason = _clean(reason, 256)
    with store._connect(write=True) as db:
        if not db.execute("SELECT 1 FROM memory_claims WHERE memory_id=? AND topic=?", (keep_id, topic)).fetchone():
            raise ValueError("The kept record must carry an explicit claim for this topic")
        others = [r[0] for r in db.execute(
            "SELECT memory_id FROM memory_claims WHERE topic=? AND memory_id!=? AND memory_id IN "
            "(SELECT id FROM memories WHERE superseded_by IS NULL)", (topic, keep_id))]
        ids = []
        for other in others:
            rid = uuid.uuid4().hex
            db.execute("UPDATE memories SET superseded_by=? WHERE id=?", (keep_id, other))
            db.execute("INSERT INTO memory_resolutions VALUES (?, ?, ?, ?, ?, ?, NULL)",
                       (rid, topic, keep_id, other, reason, time.time_ns()))
            ids.append(rid)
        return ids


def unresolve(store, resolution_id: str) -> bool:
    with store._connect(write=True) as db:
        row = db.execute("SELECT * FROM memory_resolutions WHERE id=? AND reverted_at IS NULL", (resolution_id,)).fetchone()
        if row is None:
            return False
        db.execute("UPDATE memories SET superseded_by=NULL WHERE id=? AND superseded_by=?",
                   (row["superseded_id"], row["kept_id"]))
        db.execute("UPDATE memory_resolutions SET reverted_at=? WHERE id=?", (time.time_ns(), resolution_id))
        return True


def explain_record(store, memory_id: str, *, current_revision: str | None = None) -> dict[str, Any] | None:
    """Evidence links, source revisions, claims, conflicts, supersession and confidence for one record."""
    from runtime.memory import has_table
    refs = store.provenance(memory_id)
    status = fact_status(store, memory_id, current_revision=current_revision)
    if status is None:
        return None
    with store._connect() as db:
        row = db.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        claims = [dict(r) for r in db.execute("SELECT topic, value FROM memory_claims WHERE memory_id=?", (memory_id,))]
        resolutions = [dict(r) for r in db.execute(
            "SELECT id, topic, kept_id, superseded_id, reverted_at FROM memory_resolutions "
            "WHERE kept_id=? OR superseded_id=?", (memory_id, memory_id))] if has_table(db, "memory_resolutions") else []
        revisions = db.execute("SELECT COUNT(*) FROM memory_revisions WHERE memory_id=?", (memory_id,)).fetchone()[0] \
            if has_table(db, "memory_revisions") else 0
    return {"id": memory_id, "provenance": refs, "claims": claims, "fact_status": status,
            "conflicting_topics": [c["topic"] for c in claims if store.conflicts(c["topic"])],
            "superseded_by": row["superseded_by"] if "superseded_by" in row.keys() else None,
            "resolutions": resolutions, "history_revisions": revisions}
