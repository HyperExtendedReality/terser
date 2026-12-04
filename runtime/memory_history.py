"""Bounded revision history for workspace memory."""
from __future__ import annotations

import json
import sqlite3
import time

_MAX_REVISIONS = 20


def snapshot_revision(db, row, *, reason: str) -> None:
    memory_id = row["id"]
    claims = [dict(item) for item in db.execute("SELECT topic, value FROM memory_claims WHERE memory_id=? ORDER BY topic", (memory_id,))]
    provenance = [dict(item) for item in db.execute("SELECT source_type, reference, source_revision FROM memory_provenance WHERE memory_id=? ORDER BY source_type, reference", (memory_id,))]
    revision = db.execute("SELECT COALESCE(MAX(revision), 0) + 1 FROM memory_revisions WHERE memory_id=?", (memory_id,)).fetchone()[0]
    db.execute("INSERT INTO memory_revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (memory_id, revision, row["text"], row["evidence"], json.dumps(claims), json.dumps(provenance), reason, time.time_ns()))
    db.execute("DELETE FROM memory_revisions WHERE memory_id=? AND revision <= ?", (memory_id, revision - _MAX_REVISIONS))


def history(store, memory_id: str, *, full: bool = False) -> list[dict]:
    with store._connect() as db:
        if db is None:
            return []
        from runtime.memory import has_table
        if not has_table(db, "memory_revisions"):
            return []
        rows = db.execute("SELECT revision, text, evidence, claims, provenance, reason, created_at FROM memory_revisions WHERE memory_id=? ORDER BY revision DESC", (memory_id,))
        from runtime.memory import _clean
        # Re-apply current redaction on the way out (parity with live records).
        return [{**dict(row), "text": _clean(row["text"], 4_000), "evidence": _clean(row["evidence"], 2_000),
                 "claims": json.loads(row["claims"]), "provenance": json.loads(row["provenance"])} for row in rows]


def restore(store, memory_id: str, revision: int):
    from runtime.memory import _fingerprint, _public
    with store._connect(write=True) as db:
        current = db.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        old = db.execute("SELECT * FROM memory_revisions WHERE memory_id=? AND revision=?", (memory_id, revision)).fetchone()
        if current is None or old is None:
            return None
        store._guard_write({"text": old["text"], "evidence": old["evidence"]})
        fingerprint = _fingerprint(current["kind"], current["source"], current["session_id"], old["text"], old["evidence"])
        if db.execute("SELECT 1 FROM memories WHERE fingerprint=? AND id!=?", (fingerprint, memory_id)).fetchone():
            raise ValueError("An equivalent memory already exists")
        snapshot_revision(db, current, reason="restore")
        db.execute("UPDATE memories SET text=?, evidence=?, fingerprint=?, updated_at=? WHERE id=?", (old["text"], old["evidence"], fingerprint, time.time_ns(), memory_id))
        db.execute("DELETE FROM memory_claims WHERE memory_id=?", (memory_id,))
        db.execute("DELETE FROM memory_provenance WHERE memory_id=?", (memory_id,))
        for item in json.loads(old["claims"]):
            db.execute("INSERT INTO memory_claims(memory_id, topic, value) VALUES (?, ?, ?)", (memory_id, item["topic"], item["value"]))
        for item in json.loads(old["provenance"]):
            db.execute("INSERT INTO memory_provenance(memory_id, source_type, reference, source_revision) VALUES (?, ?, ?, ?)", (memory_id, item["source_type"], item["reference"], item.get("source_revision")))
        return _public(db.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone())


_CHUNK = 25
_DIGEST_NOTE = ("Source records were deleted after this digest was written; "
                "their full text cannot be recovered from it.")


def _week(created_ns: int) -> str:
    from datetime import datetime, timezone
    iso = datetime.fromtimestamp(created_ns / 1e9, timezone.utc).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def consolidate(store, *, older_than_days: float, kind: str = "episode", apply: bool = False,
                min_group: int = 2, now_ns: int | None = None) -> dict:
    """Opt-in deterministic digest by (source, ISO week); sources are pruned only after the
    digest row is verified in the same transaction. Idempotent: a second run finds no sources.
    Tombstones are written for pruned episodes/events so replays cannot resurrect them."""
    import math
    from runtime.memory import ACTIVE_SQL, _label, forget_rows, has_column
    if not math.isfinite(older_than_days) or older_than_days <= 0:
        raise ValueError("Retention age must be a positive finite number of days")
    kind = _label(kind, "kind")
    if kind == "digest":
        raise ValueError("Digests are not consolidated again")
    now = time.time_ns() if now_ns is None else now_ns
    cutoff = int(now - older_than_days * 86_400_000_000_000)
    with store._connect(write=apply) as db:
        if db is None:
            return {"groups": [], "digests": [], "pruned": 0, "applied": apply}
        active = " AND " + ACTIVE_SQL if has_column(db, "memories", "superseded_by") else ""
        rows = db.execute("SELECT id, source, text, created_at FROM memories WHERE kind=? AND updated_at<?"
                          + active + " ORDER BY created_at, id", (kind, cutoff)).fetchall()
        groups: dict[tuple[str, str], list] = {}
        for row in rows:
            groups.setdefault((row["source"], _week(row["created_at"])), []).append(row)
        plan, digests, pruned = [], [], 0
        for (source, week), members in sorted(groups.items()):
            if len(members) < max(2, min_group):
                continue
            offset = 0
            while offset < len(members):
                remaining = len(members) - offset
                # Leave two records in the final digest without repeating an
                # earlier source (e.g. 26 records become 24 + 2, not 25 + 2).
                count = _CHUNK - 1 if remaining == _CHUNK + 1 else min(_CHUNK, remaining)
                chunk = members[offset:offset + count]
                offset += count
                ids = [row["id"] for row in chunk]
                plan.append({"source": source, "week": week, "count": len(ids), "ids": ids})
                if not apply:
                    continue
                lines = [f"Digest of {len(ids)} {kind} records, source={source}, week={week}. {_DIGEST_NOTE}"]
                lines += [f"- {row['id']} {' '.join(row['text'].split())[:60]}" for row in chunk]
                prepared = store._prepare(chr(10).join(lines), "digest", "consolidate",
                                          f"consolidated source={source} week={week} ids={','.join(ids)}", "")
                digest = store._insert(db, prepared)
                if digest is None or not db.execute("SELECT 1 FROM memories WHERE id=?", (digest["id"],)).fetchone():
                    raise sqlite3.OperationalError("Digest write could not be verified; sources kept")
                pruned += forget_rows(db, [i for i in ids if i != digest["id"]])
                digests.append(digest["id"])
        return {"groups": plan, "digests": digests, "pruned": pruned, "applied": apply,
                "note": _DIGEST_NOTE if apply else "Preview only; pass apply to write digests and prune sources"}
