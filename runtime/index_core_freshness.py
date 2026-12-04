"""Index coverage/freshness contract, retrieval telemetry ledger and evidence receipts.

* ``coverage_contract`` states what an index can and cannot support: generation, indexed vs live
  revision, pending/rebuilding changes, missing sources, scan limits.  ``absence_assertable`` is
  True only when every check passed; otherwise "no matches" means *unknown*, not "absent".
* ``Ledger`` counts, per session, symbols served by search, subsequently fetched or edited, and
  repeat deliveries of the same revision under different queries.  Advisory and non-causal.
* Receipts attest exactly which bytes of which file range were returned, at which source hash,
  index generation and live revision.  They never attest that a conclusion is true.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import RLock
from typing import Any

MISSING_SAMPLE = 400
RECEIPT_TTL_DEFAULT = 900
RECEIPT_TTL_MAX = 3600
RECEIPT_MAX_BYTES = 256 * 1024


def _git_head(root: Path) -> str | None:
    from runtime import index_mcp

    try:
        out = index_mcp._git(root, ["rev-parse", "HEAD"])
    except Exception:
        return None
    out = (out or "").strip()
    return out if len(out) >= 7 else None


def coverage_contract(slug: str, env: dict[str, str] | None = None, *, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Describe index coverage for ``slug``.  Never raises; unknown fields are ``None``."""
    from runtime import index_mcp, index_queue

    resolved = index_mcp._resolve_repo_slug(slug, env=env) if meta is None else (slug, meta)
    if resolved is None:
        return {"state": "unknown", "absence_assertable": False, "reasons": ["repo_not_indexed"]}
    slug, meta = resolved
    root = Path(str(meta.get("source_root") or ""))
    reasons: list[str] = []
    info: dict[str, Any] = {"repo": slug, "indexed_at": meta.get("indexed_at"), "indexed_files": meta.get("file_count"),
                            "indexed_symbols": meta.get("symbol_count"), "indexed_revision": meta.get("indexed_head"),
                            "verification_limitations": "Point-in-time checks are not an atomic filesystem snapshot; files can change during or after verification.",
                            "scan_limits": {"max_file_bytes": index_mcp._MAX_FILE_BYTES,
                                            "skipped_dirs": sorted(index_mcp._SKIP_DIRS)[:40],
                                            "skips_hidden_dirs": True, "binary_and_oversized_files_omitted": True}}
    if meta.get("truncated") or meta.get("size_withheld"):
        reasons.append("index_truncated")
        info["truncated"] = bool(meta.get("truncated"))
        info["size_withheld"] = int(meta.get("size_withheld") or 0)
    # generation = hash of extractor tag + file digests (changes on any content or parser change)
    generation = None
    missing = None
    changed = None
    dbp = index_mcp._db_path(slug, env)
    if dbp.is_file():
        try:
            with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
                tag = conn.execute("SELECT v FROM meta WHERE k='extractor'").fetchone()
                indexed_extractor = tag[0] if tag else None
                info["indexed_extractor"] = indexed_extractor
                try:
                    live_extractor = index_mcp._extractor_tag()
                except (OSError, ValueError, ImportError):
                    live_extractor = None
                info["live_extractor"] = live_extractor
                if not indexed_extractor or not live_extractor:
                    reasons.append("extractor_generation_unknown")
                elif indexed_extractor != live_extractor:
                    reasons.append("extractor_changed_since_index")
                digests = conn.execute("SELECT path, digest FROM file_digests ORDER BY path").fetchall()
                h = hashlib.sha256((tag[0] if tag else "").encode())
                for path, digest in digests:
                    h.update(f"{path}\0{digest}\0".encode())
                generation = h.hexdigest()[:16]
                if root.is_dir():
                    indexed = [str(r[0]) for r in conn.execute("SELECT path FROM files ORDER BY path")]
                    sample = indexed[:MISSING_SAMPLE]
                    digest_map = dict(digests)
                    missing = sum(1 for p in sample if not (root / p).is_file())
                    changed = sum(1 for p in sample if (root / p).is_file()
                                  and (not digest_map.get(p) or
                                       index_mcp._current_digest(root / p) != digest_map[p]))
                    info["missing_sample_size"] = len(sample)
                    info["verified_source_files"] = len(sample)
                    if len(indexed) > len(sample):
                        reasons.append("source_verification_incomplete")
                    # HEAD alone misses eligible files added since the last refresh.
                    try:
                        current = set(index_mcp._list_source_files(root))
                        if current - set(indexed):
                            reasons.append("source_files_added")
                    except (OSError, ValueError):
                        reasons.append("source_enumeration_unavailable")
        except sqlite3.Error:
            reasons.append("index_unreadable")
    else:
        reasons.append("index_database_missing")
    info["generation"] = generation
    info["missing_source_files"] = missing
    info["changed_source_files"] = changed
    if missing:
        reasons.append("source_files_missing")
    if changed:
        reasons.append("source_content_changed_or_unverifiable")
    if not root.is_dir():
        reasons.append("source_root_missing")
    live = _git_head(root) if root.is_dir() else None
    info["live_revision"] = live
    if live is None:
        reasons.append("live_revision_unknown")
    elif info["indexed_revision"] is None:
        reasons.append("indexed_revision_unknown")
    elif live != info["indexed_revision"]:
        reasons.append("revision_changed_since_index")
    queue = index_queue.status(index_mcp.index_dir(env) / "dirty", slug) if True else {}
    pending = queue.get("pending")
    info["pending_changes"] = pending
    info["refresh_worker_running"] = bool(queue.get("worker_running"))
    if pending is None:
        reasons.append("pending_changes_unknown")
    elif pending:
        reasons.append("pending_changes")
    if queue.get("worker_running"):
        reasons.append("rebuild_in_progress")
    if "index_database_missing" in reasons or "index_unreadable" in reasons:
        state = "unknown"
    elif "rebuild_in_progress" in reasons:
        state = "rebuilding"
    elif {"pending_changes", "source_files_missing", "source_files_added", "source_content_changed_or_unverifiable", "revision_changed_since_index", "extractor_changed_since_index"} & set(reasons):
        state = "stale"
    elif "index_truncated" in reasons:
        state = "partial"
    elif reasons:
        state = "unverified"
    else:
        state = "complete"
    info.update(state=state, reasons=reasons, absence_assertable=state == "complete")
    return info


def annotate(payload: dict[str, Any], contract: dict[str, Any], *, empty: bool) -> None:
    """Attach flat top-level scalars (they survive GCX1 meta) plus the nested contract in `_meta`."""
    payload["coverage_state"] = contract["state"]
    payload["absence_assertable"] = contract["absence_assertable"]
    if contract.get("generation"):
        payload["index_generation"] = contract["generation"]
    if empty:
        payload["no_match_meaning"] = ("complete_search_over_indexed_corpus" if contract["absence_assertable"]
                                       else "unknown_coverage_do_not_infer_absence")
    meta = payload.setdefault("_meta", {})
    if isinstance(meta, dict):
        meta["coverage"] = {k: contract.get(k) for k in ("state", "generation", "indexed_revision", "live_revision",
                                                         "pending_changes", "missing_source_files", "changed_source_files",
                                                         "verified_source_files", "indexed_extractor", "live_extractor", "reasons")}


# --- telemetry ---------------------------------------------------------------------

class Ledger:
    """Per-session retrieval ledger (in memory).  Counts only; stores no query text."""

    MAX_ENTRIES = 5000

    def __init__(self) -> None:
        self._lock = RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._envs: dict[str, dict[str, str] | None] = {}

    def _s(self, session: str) -> dict[str, Any]:
        s = self._sessions.get(session)
        if s is None:
            s = self._sessions[session] = {"served": {}, "queries": 0, "fetched": set(), "edited": set(),
                                           "redelivered": 0, "invalidated": 0, "sig_chars": 0, "unknown_revision": 0}
        return s

    def served(self, session: str, query_key: str, rows: list[dict[str, Any]], revisions: dict[str, str | None],
               env: dict[str, str] | None = None) -> None:
        with self._lock:
            self._envs[session or "default"] = env
            s = self._s(session or "default")
            s["queries"] += 1
            for r in rows:
                sid = str(r.get("id") or "")
                rev = revisions.get(str(r.get("file") or ""))
                if rev is None:
                    s["unknown_revision"] += 1
                s["sig_chars"] += len(str(r.get("signature") or ""))  # signature only; never counted as body tokens
                entry = s["served"].get(sid)
                if entry and entry["rev"] == rev and rev is not None and query_key not in entry["queries"]:
                    s["redelivered"] += 1
                if entry is None and len(s["served"]) < self.MAX_ENTRIES:
                    s["served"][sid] = {"rev": rev, "queries": {query_key}, "file": r.get("file")}
                elif entry is not None:
                    entry["queries"].add(query_key)
                    entry["rev"] = rev
        self.persist(session or "default")

    def fetched(self, session: str, symbol_id: str, env: dict[str, str] | None = None) -> None:
        with self._lock:
            self._envs[session or "default"] = env
            self._s(session or "default")["fetched"].add(symbol_id)
        self.persist(session or "default")

    def persist(self, session: str) -> None:
        """Write the counts-only report so HUD/analytics (other processes) can read it. No query text."""
        try:
            import re
            from runtime.config import atomic_write_json, state_home
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session)[:96] or "default"
            atomic_write_json(state_home(self._envs.get(session)) / "retrieval-telemetry" / f"{safe}.json",
                              dict(self.report(session), updated_at=round(time.time(), 1)))
        except Exception:
            pass

    def edited(self, files: list[str]) -> None:
        """Invalidate served entries for edited files in every session."""
        want = set(files)
        with self._lock:
            for s in self._sessions.values():
                for sid, e in list(s["served"].items()):
                    if e.get("file") in want:
                        s["edited"].add(sid)
                        s["fetched"].discard(sid)
                        del s["served"][sid]
                        s["invalidated"] += 1
        for name in list(self._sessions):
            self.persist(name)

    def report(self, session: str = "default") -> dict[str, Any]:
        with self._lock:
            s = self._sessions.get(session or "default")
            if not s:
                return {"session_known": False, "note": "No retrieval recorded for this session; counts unknown, not zero."}
            served = len(s["served"])
            fetched = len(s["fetched"] & set(s["served"]))
            return {"session_known": True, "queries": s["queries"], "unique_symbols_served": served,
                    "served_then_fetched": fetched, "fetch_rate": round(fetched / served, 3) if served else None,
                    "redelivered_same_revision": s["redelivered"], "invalidated_by_edit": s["invalidated"],
                    "served_without_known_revision": s["unknown_revision"],
                    "signature_chars_served_estimate": s["sig_chars"],
                    "denominators": {"served": served, "queries": s["queries"]},
                    "note": "Non-causal and per-process. An unfetched search result can still have answered the question; "
                            "repetition is not shown to affect task success. Signatures are not body-token estimates."}

    def reset(self, session: str | None = None) -> None:
        with self._lock:
            if session is None:
                self._sessions.clear()
            else:
                self._sessions.pop(session, None)


LEDGER = Ledger()


def revisions_for(slug: str, files: list[str], env: dict[str, str] | None) -> dict[str, str | None]:
    from runtime import index_mcp

    out: dict[str, str | None] = {f: None for f in files}
    dbp = index_mcp._db_path(slug, env)
    if not files or not dbp.is_file():
        return out
    try:
        with closing(sqlite3.connect(str(dbp), timeout=3.0)) as conn:
            for f in set(files):
                row = conn.execute("SELECT digest FROM file_digests WHERE path=?", (f,)).fetchone()
                out[f] = str(row[0]) if row else None
    except sqlite3.Error:
        pass
    return out


# --- evidence receipts -------------------------------------------------------------

def _canon(d: dict[str, Any]) -> str:
    return json.dumps(d, sort_keys=True, separators=(",", ":"))


def issue_receipt(ctx_root: Path, slug: str, path: str, start_line: int, end_line: int, *, operation: str,
                  env: dict[str, str] | None = None, session: str = "", ttl: int = RECEIPT_TTL_DEFAULT,
                  symbol_id: str = "") -> dict[str, Any]:
    from runtime.index_live import buffer_path

    safe = buffer_path(ctx_root, path)
    if safe is None:
        return {"error": "path must be repo-relative and inside the repository"}
    try:
        raw = (ctx_root / safe).read_bytes()[:RECEIPT_MAX_BYTES * 4]
    except OSError:
        return {"error": "source_unavailable"}
    lines = raw.decode("utf-8", errors="replace").splitlines()
    s, e = max(1, int(start_line)), int(end_line)
    if e < s or s > len(lines):
        return {"error": "range_outside_file", "file_lines": len(lines)}
    e = min(e, len(lines))
    segment = "\n".join(lines[s - 1:e])
    if len(segment.encode("utf-8")) > RECEIPT_MAX_BYTES:
        return {"error": "range_too_large"}
    now = int(time.time())
    contract = coverage_contract(slug, env)
    body = {"schema": 1, "operation": operation, "repo": slug, "file": safe, "start_line": s, "end_line": e,
            "symbol_id": symbol_id or None, "range_sha256": hashlib.sha256(segment.encode("utf-8")).hexdigest(),
            "file_sha256": hashlib.sha256(raw).hexdigest(), "index_generation": contract.get("generation"),
            "indexed_revision": contract.get("indexed_revision"), "live_revision": contract.get("live_revision"),
            "coverage_state": contract.get("state"),
            "session": hashlib.sha256(session.encode()).hexdigest()[:12] if session else None,
            "issued_at": now, "expires_at": now + max(1, min(int(ttl), RECEIPT_TTL_MAX)),
            "limitations": "Attests only that these bytes were at this range with this hash when issued. "
                           "It does not verify any conclusion drawn from them."}
    body["receipt_id"] = hashlib.sha256(_canon(body).encode()).hexdigest()[:24]
    return body


def verify_receipt(receipt: dict[str, Any], ctx_root: Path, *, session: str = "", now: int | None = None) -> dict[str, Any]:
    from runtime.index_live import buffer_path

    if not isinstance(receipt, dict) or "receipt_id" not in receipt:
        return {"status": "invalid_receipt"}
    body = {k: v for k, v in receipt.items() if k != "receipt_id"}
    if hashlib.sha256(_canon(body).encode()).hexdigest()[:24] != receipt["receipt_id"]:
        return {"status": "tampered_or_corrupt"}
    if int(now if now is not None else time.time()) > int(receipt.get("expires_at") or 0):
        return {"status": "expired"}
    if receipt.get("session") and hashlib.sha256(session.encode()).hexdigest()[:12] != receipt["session"]:
        return {"status": "session_mismatch"}
    safe = buffer_path(ctx_root, receipt.get("file"))
    if safe is None:
        return {"status": "unavailable", "reason": "path_outside_repository"}
    try:
        raw = (ctx_root / safe).read_bytes()[:RECEIPT_MAX_BYTES * 4]
    except OSError:
        return {"status": "unavailable", "reason": "source_missing"}
    lines = raw.decode("utf-8", errors="replace").splitlines()
    s, e = int(receipt["start_line"]), int(receipt["end_line"])
    if e > len(lines):
        return {"status": "range_mismatch"}
    seg_ok = hashlib.sha256("\n".join(lines[s - 1:e]).encode("utf-8")).hexdigest() == receipt["range_sha256"]
    file_ok = hashlib.sha256(raw).hexdigest() == receipt["file_sha256"]
    if seg_ok and file_ok:
        return {"status": "valid", "scope": "range_and_file_unchanged"}
    if seg_ok:
        return {"status": "valid_range_file_changed", "scope": "range_unchanged_elsewhere_edited"}
    return {"status": "source_changed"}


# --- actions -----------------------------------------------------------------------

def _a_coverage(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    return coverage_contract(ctx.slug, ctx.env)


def _a_telemetry(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    return {"repo": ctx.slug, **LEDGER.report(str(args.get("session_id") or "default"))}


def _a_issue(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    return issue_receipt(Path(ctx.root), ctx.slug, str(args.get("path") or ""), int(args.get("start_line") or 1),
                         int(args.get("end_line") or args.get("start_line") or 1), operation=str(args.get("operation") or "fetch_context"),
                         env=ctx.env, session=str(args.get("session_id") or ""), ttl=int(args.get("ttl") or RECEIPT_TTL_DEFAULT),
                         symbol_id=str(args.get("symbol_id") or ""))


def _a_verify(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    rec = args.get("receipt")
    if isinstance(rec, str):
        try:
            rec = json.loads(rec)
        except ValueError:
            return {"status": "invalid_receipt"}
    return verify_receipt(rec, Path(ctx.root), session=str(args.get("session_id") or ""))


ACTIONS = {
    "get_index_coverage": {"handler": _a_coverage, "args": '{"repo": "<name>"}',
                           "desc": "Coverage contract: generation, indexed vs live revision, pending/missing sources, whether absence may be asserted"},
    "get_retrieval_telemetry": {"handler": _a_telemetry, "args": '{"repo": "<name>", "session_id": "<id>"}',
                                "desc": "Session-scoped counts of symbols served, fetched, edited and redelivered (advisory, non-causal)"},
    "issue_evidence_receipt": {"handler": _a_issue, "args": '{"repo": "<name>", "path": "<file>", "start_line": 1, "end_line": 20, "ttl": 900}',
                               "desc": "Short-lived receipt binding an exact line range to its source hash, index generation and live revision"},
    "verify_evidence_receipt": {"handler": _a_verify, "args": '{"repo": "<name>", "receipt": {}}',
                                "desc": "Check a receipt against current source: valid, source_changed, expired, session_mismatch or unavailable"},
}
