"""Versioned operational-knowledge records: authority, scope and source evidence (advisory only).

A record is a *candidate* until explicitly promoted. Retrieved text, model extractions and
user statements never become authoritative on their own: promotion requires a source type
from a configured trusted hierarchy and is a separate, logged step. Every change appends an
immutable revision. Absence of a matching record is "unknown", never permission, and any
internal error fails closed to "unknown". Results are advisory; host per-tool approvals
still apply and nothing here authorizes an action."""
from __future__ import annotations

import json
import time
from typing import Any

RECORD_TYPES = ("rule", "decision", "permission", "prohibition", "obligation", "condition", "dependency")
_EFFECT = {"permission": "allow", "prohibition": "deny", "obligation": "require", "condition": "require",
           "dependency": "require"}
# Never promotable, regardless of configuration: text the agent merely read or generated.
NEVER_TRUSTED = frozenset({"retrieved_text", "model_extraction", "tool_output", "web", "unknown"})
DEFAULT_TRUSTED = ("user_instruction", "repo_rule_file", "config")
_MAX_LIST = 20


def trusted_sources(env=None) -> tuple[str, ...]:
    """Inspectable source hierarchy: TERSER_MEMORY_TRUSTED_SOURCES (comma list) minus NEVER_TRUSTED."""
    import os
    raw = (env if env is not None else os.environ).get("TERSER_MEMORY_TRUSTED_SOURCES")
    names = [n.strip().casefold() for n in raw.split(",")] if raw else list(DEFAULT_TRUSTED)
    return tuple(n for n in dict.fromkeys(names) if n and n not in NEVER_TRUSTED)


def _norm(value: str | None, limit: int = 128) -> str:
    from runtime.memory import _clean
    return _clean(value or "", limit).casefold().strip() if value else ""


def _scope(value: str | None, limit: int = 128) -> str:
    """Reject overlong scope identifiers instead of conflating truncated values."""
    from runtime.memory import _clean
    result = _clean(value or "", limit + 1).casefold().strip() if value else ""
    if len(result) > limit:
        raise ValueError("authority scope exceeds maximum length")
    return result


def _snapshot(row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys() if k != "memory_id"}


def _validate_times(start: int | None, end: int | None) -> None:
    for name, value in (("effective_from_ns", start), ("expires_at_ns", end)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            raise ValueError(f"{name} must be an integer or None")
    if start is not None and end is not None and end <= start:
        raise ValueError("expires_at must be after effective_from")


def _log(db, memory_id: str, reason: str) -> int:
    row = db.execute("SELECT * FROM memory_authority WHERE memory_id=?", (memory_id,)).fetchone()
    rev = db.execute("SELECT COALESCE(MAX(revision),0)+1 FROM memory_authority_revisions WHERE memory_id=?",
                     (memory_id,)).fetchone()[0]
    db.execute("INSERT INTO memory_authority_revisions VALUES (?,?,?,?,?)",
               (memory_id, rev, json.dumps(_snapshot(row), sort_keys=True), reason[:256], time.time_ns()))
    return rev


def declare(store, memory_id: str, record_type: str, *, source_type: str, source_ref: str = "",
            source_revision: str | None = None, actor: str = "*", resource: str = "*", action: str = "*",
            effective_from_ns: int | None = None, expires_at_ns: int | None = None) -> dict[str, Any] | None:
    """Attach authority metadata to an existing memory. Always created as a *candidate*."""
    if record_type not in RECORD_TYPES:
        raise ValueError(f"record_type must be one of {', '.join(RECORD_TYPES)}")
    stype = _norm(source_type)
    if not stype:
        raise ValueError("A source type is required")
    _validate_times(effective_from_ns, expires_at_ns)
    now = time.time_ns()
    with store._connect(write=True) as db:
        if not db.execute("SELECT 1 FROM memories WHERE id=?", (memory_id,)).fetchone():
            return None
        if db.execute("SELECT 1 FROM memory_authority WHERE memory_id=?", (memory_id,)).fetchone():
            raise ValueError("Authority metadata already exists; use correct")
        db.execute("INSERT INTO memory_authority VALUES (?,?,?,?,?,?,?,?,?,?,?,'candidate','active',NULL,?)",
                   (memory_id, record_type, _EFFECT.get(record_type, ""), stype, _norm(source_ref, 256),
                    _norm(source_revision) or None, _scope(actor) or "*", _scope(resource, 256) or "*",
                    _scope(action) or "*", effective_from_ns, expires_at_ns, now))
        _log(db, memory_id, "declare")
    return inspect(store, memory_id)


def correct(store, memory_id: str, **changes: Any) -> dict[str, Any] | None:
    """Change scope fields. Resets authority to candidate (a corrected claim must be re-promoted)."""
    allowed = {"actor", "resource", "action", "source_ref", "source_revision", "effective_from_ns", "expires_at_ns"}
    if not changes or set(changes) - allowed:
        raise ValueError(f"correct accepts only: {', '.join(sorted(allowed))}")
    with store._connect(write=True) as db:
        row = db.execute("SELECT * FROM memory_authority WHERE memory_id=?", (memory_id,)).fetchone()
        if row is None or row["status"] == "revoked":
            return None
        _validate_times(changes.get("effective_from_ns", row["effective_from"]),
                        changes.get("expires_at_ns", row["expires_at"]))
        for key, value in changes.items():
            column = {"effective_from_ns": "effective_from", "expires_at_ns": "expires_at"}.get(key, key)
            if not key.endswith("_ns"):
                value = (_scope(value, 256 if key == "resource" else 128) if key in ("actor", "resource", "action")
                         else _norm(value, 256)) or ("*" if key in ("actor", "resource", "action") else "" if key == "source_ref" else None)
            db.execute(f"UPDATE memory_authority SET {column}=?, authority='candidate', promoted_by=NULL, "
                       "updated_at=? WHERE memory_id=?", (value, time.time_ns(), memory_id))
        _log(db, memory_id, "correct:" + ",".join(sorted(changes)))
    return inspect(store, memory_id)


def promote(store, memory_id: str, *, promoted_by: str, verify: bool = False) -> dict[str, Any] | None:
    """Explicit trusted promotion; refused unless the source type is in the trusted hierarchy.

    With ``verify=True`` a file-backed source must still exist in the workspace and match its recorded
    revision, otherwise promotion is refused (and the record goes stale)."""
    who = _norm(promoted_by)
    if not who:
        raise ValueError("promoted_by is required")
    if verify:
        checked = validate_source(store, memory_id)
        if checked is not None and checked["valid"] is False:
            raise ValueError(f"Source verification failed: {checked['reason']}")
    with store._connect(write=True) as db:
        row = db.execute("SELECT * FROM memory_authority WHERE memory_id=?", (memory_id,)).fetchone()
        if row is None or row["status"] != "active":
            return None
        if row["source_type"] not in trusted_sources(store._env):
            raise ValueError(f"Source type '{row['source_type']}' is not in the trusted hierarchy; "
                             "text read or generated by the agent cannot be promoted")
        db.execute("UPDATE memory_authority SET authority='trusted', promoted_by=?, updated_at=? WHERE memory_id=?",
                   (who, time.time_ns(), memory_id))
        _log(db, memory_id, "promote")
    return inspect(store, memory_id)


def revoke(store, memory_id: str, *, reason: str = "") -> bool:
    with store._connect(write=True) as db:
        row = db.execute("SELECT status FROM memory_authority WHERE memory_id=?", (memory_id,)).fetchone()
        if row is None or row["status"] == "revoked":
            return False
        db.execute("UPDATE memory_authority SET status='revoked', updated_at=? WHERE memory_id=?",
                   (time.time_ns(), memory_id))
        _log(db, memory_id, "revoke:" + reason)
        return True


def refresh_source(store, source_ref: str, current_revision: str) -> list[str]:
    """Mark active records from `source_ref` stale when their recorded revision differs."""
    ref, cur = _norm(source_ref, 256), _norm(current_revision)
    out: list[str] = []
    with store._connect(write=True) as db:
        for row in db.execute("SELECT memory_id FROM memory_authority WHERE source_ref=? AND status='active' "
                              "AND COALESCE(source_revision,'')!=?", (ref, cur)).fetchall():
            db.execute("UPDATE memory_authority SET status='stale', updated_at=? WHERE memory_id=?",
                       (time.time_ns(), row[0]))
            _log(db, row[0], "stale:source revision changed")
            out.append(row[0])
    return out


FILE_SOURCE_TYPES = frozenset({"repo_rule_file", "config"})
_MAX_SOURCE_BYTES = 2_000_000


def file_revision(data: bytes) -> str:
    """Revision label for file-backed sources: first 16 hex chars of SHA-256 of the bytes."""
    import hashlib
    return hashlib.sha256(data).hexdigest()[:16]


def _resolve_source(root: str, ref: str):
    """Resolve a recorded (case-folded) workspace-relative reference to a real file inside `root`.

    Returns (path|None, problem|None). Absolute paths, `..` escapes and symlink escapes are refused."""
    import os
    from pathlib import Path
    if not ref or os.path.isabs(ref) or ref.startswith(("/", "\\")) or (len(ref) > 1 and ref[1] == ":"):
        return None, "source reference must be workspace-relative"
    base = Path(root).resolve()
    cur = base
    for part in Path(ref.replace("\\", "/")).parts:
        if part in ("", ".", ".."):
            return None, "source reference escapes workspace" if part == ".." else "invalid source reference"
        try:
            names = os.listdir(cur)
        except OSError:
            return None, "source inaccessible"
        hit = next((n for n in sorted(names) if n.casefold() == part.casefold()), None)
        if hit is None:
            return None, "source inaccessible"
        cur = cur / hit
    try:
        real = cur.resolve()
        real.relative_to(base)
    except (OSError, ValueError):
        return None, "source escapes workspace"
    return (real, None) if real.is_file() else (None, "source inaccessible")


def validate_source(store, memory_id: str) -> dict[str, Any] | None:
    """Verify a file-backed record's source still exists in the workspace and matches its recorded revision.

    On any mismatch (missing, unreadable, escaping, oversized, or changed) the active record becomes `stale`
    and stops governing; nothing is promoted or granted. Non-file sources are reported as `unverifiable`."""
    info = inspect(store, memory_id)
    if info is None:
        return None
    if info["source_type"] not in FILE_SOURCE_TYPES:
        return {"memory_id": memory_id, "valid": None, "reason": "unverifiable: source type is not file-backed"}
    path, problem = _resolve_source(store.workspace, info["source_ref"])
    if path is not None:
        try:
            if path.stat().st_size > _MAX_SOURCE_BYTES:
                problem = "source too large to verify"
            else:
                current = file_revision(path.read_bytes())
                if (info["source_revision"] or "") != current:
                    problem = "source revision changed"
        except OSError:
            problem = "source inaccessible"
    if problem is None:
        return {"memory_id": memory_id, "valid": True, "reason": "source matches recorded revision"}
    if info["status"] == "active":
        with store._connect(write=True) as db:
            db.execute("UPDATE memory_authority SET status='stale', updated_at=? WHERE memory_id=? AND status='active'",
                       (time.time_ns(), memory_id))
            _log(db, memory_id, "stale:" + problem)
    return {"memory_id": memory_id, "valid": False, "reason": problem}


def supersede(store, old_id: str, new_id: str) -> bool:
    """Mark `old_id` superseded by `new_id` (same workspace store). Superseded records never govern."""
    if old_id == new_id:
        raise ValueError("a record cannot supersede itself")
    with store._connect(write=True) as db:
        new = db.execute("SELECT status FROM memory_authority WHERE memory_id=?", (new_id,)).fetchone()
        old = db.execute("SELECT status FROM memory_authority WHERE memory_id=?", (old_id,)).fetchone()
        if new is None or old is None or new["status"] != "active" or old["status"] in ("revoked", "superseded"):
            return False
        db.execute("UPDATE memory_authority SET status='superseded', updated_at=? WHERE memory_id=?",
                   (time.time_ns(), old_id))
        _log(db, old_id, "superseded_by:" + new_id)
        return True


def inspect(store, memory_id: str, *, history: bool = False) -> dict[str, Any] | None:
    from runtime.memory import has_table
    with store._connect() as db:
        if db is None or not has_table(db, "memory_authority"):
            return None
        row = db.execute("SELECT * FROM memory_authority WHERE memory_id=?", (memory_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["trusted_source_hierarchy"] = list(trusted_sources(store._env))
        revs = db.execute("SELECT revision, snapshot, reason, created_at FROM memory_authority_revisions "
                          "WHERE memory_id=? ORDER BY revision", (memory_id,)).fetchall()
        out["revision_count"] = len(revs)
        if history:
            out["revisions"] = [{**dict(r), "snapshot": json.loads(r["snapshot"])} for r in revs]
    out["evidence"] = store.provenance(memory_id)
    return out


def explain(store, memory_id: str) -> dict[str, Any] | None:
    info = inspect(store, memory_id)
    if info is None:
        return None
    reasons = []
    if info["status"] != "active":
        reasons.append(f"not governing: status is {info['status']}")
    elif info["effective_from"] is not None and time.time_ns() < info["effective_from"]:
        reasons.append("not governing: not yet effective")
    elif info["expires_at"] is not None and time.time_ns() >= info["expires_at"]:
        reasons.append("not governing: expired")
    elif info["authority"] != "trusted":
        reasons.append("not governing: candidate, never explicitly promoted from a trusted source")
    elif info["source_type"] not in trusted_sources(store._env):
        reasons.append("not governing: source type is no longer trusted")
    else:
        reasons.append(f"governing: promoted by {info['promoted_by']} from trusted source type {info['source_type']}")
    return {**info, "why": reasons, "advisory": True}


def _match(field: str, wanted: str) -> bool:
    return field == "*" or wanted == "*" or field == wanted


def check(store, *, actor: str = "*", resource: str = "*", action: str = "*",
          now_ns: int | None = None) -> dict[str, Any]:
    """Advisory lookup for a proposed action. Decision is one of deny | permit_advisory | conflict | unknown.

    permit_advisory requires a trusted, active, in-effect permission, no matching prohibition, and no
    unresolved obligation/condition/dependency. No match is `unknown`, never permission. Any error is `unknown`."""
    base = {"decision": "unknown", "advisory": True, "governing": [], "candidates": [], "excluded": [],
            "unresolved": [], "conflicts": [], "missing": [],
            "notice": "Advisory only; not authorization. Host approvals still apply."}
    try:
        from runtime.memory import has_table
        now = time.time_ns() if now_ns is None else now_ns
        a, r, x = _scope(actor) or "*", _scope(resource, 256) or "*", _scope(action) or "*"
        with store._connect() as db:
            if db is None or not has_table(db, "memory_authority"):
                base["missing"].append("no authority records")
                return base
            rows = db.execute("SELECT * FROM memory_authority").fetchall()
            for row in rows:
                if not (_match(row["actor"], a) and _match(row["resource"], r) and _match(row["action"], x)):
                    continue
                item = {"id": row["memory_id"], "record_type": row["record_type"], "effect": row["effect"],
                        "source_type": row["source_type"], "source_ref": row["source_ref"],
                        "source_revision": row["source_revision"]}
                if row["status"] != "active":
                    base["excluded"].append({**item, "reason": row["status"]})
                elif row["effective_from"] is not None and now < row["effective_from"]:
                    base["excluded"].append({**item, "reason": "not yet effective"})
                elif row["expires_at"] is not None and now >= row["expires_at"]:
                    base["excluded"].append({**item, "reason": "expired"})
                elif row["authority"] != "trusted" or row["source_type"] not in trusted_sources(store._env):
                    base["candidates"].append(item)
                else:
                    base["governing"].append(item)
        # Decide from the complete result set, not the bounded display. Otherwise a
        # prohibition beyond the display limit can disappear from the decision.
        counts = {key: len(base[key]) for key in ("governing", "candidates", "excluded")}
        eff = {g["effect"] for g in base["governing"]}
        if "allow" in eff and "deny" in eff:
            base["conflicts"] = [{"type": "allow_vs_deny", "ids": [g["id"] for g in base["governing"] if g["effect"] in ("allow", "deny")]}]
            base["decision"] = "conflict"
        elif "deny" in eff:
            base["decision"] = "deny"
        else:
            base["unresolved"] = [g["id"] for g in base["governing"] if g["effect"] == "require"]
            stale = any(item["reason"] == "stale" for item in base["excluded"])
            if "allow" in eff and not base["unresolved"] and not base["candidates"] and not stale and "*" not in (a, r, x):
                base["decision"] = "permit_advisory"
            if stale:
                base["missing"].append("matching stale records require source review")
            elif not base["governing"]:
                base["missing"].append("no trusted governing record matched; absence is not permission")
        if base["candidates"]:
            base["missing"].append("matching candidates are unpromoted and were not used")
        if "*" in (a, r, x):
            base["missing"].append("actor, resource and action must be specified for an advisory permission")
        base["counts"] = counts
        base["truncated"] = any(count > _MAX_LIST for count in counts.values())
        for key in counts:
            base[key] = base[key][:_MAX_LIST]
        for item in base["governing"]:  # evidence for each displayed governing record (bounded)
            item["evidence"] = store.provenance(item["id"])[:5]
        base["unresolved"] = base["unresolved"][:_MAX_LIST]
        for conflict in base["conflicts"]:
            conflict["ids"] = conflict["ids"][:_MAX_LIST]
        return base
    except Exception as error:  # fail closed
        return {**base, "decision": "unknown", "missing": [f"check failed closed: {type(error).__name__}"]}
