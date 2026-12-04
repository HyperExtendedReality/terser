"""Bounded background jobs for Terser-owned work (indexing, search, benchmarks).

Scope and limits (deliberate):

* Only handlers registered with ``register_kind`` can run; arbitrary user commands are never
  accepted, and nothing here grants or bypasses host permissions. Built-in kind: ``index``.
* Job ids are random, workspace-scoped (``get``/``cancel``/``result`` of another workspace's id
  behaves like an unknown id) and persisted in ``<state>/jobs/jobs.db`` (SQLite, WAL).
* Limits: ``MAX_ACTIVE_PER_WORKSPACE`` and ``MAX_ACTIVE_TOTAL`` queued+running jobs, a wall-clock
  deadline per job, a bounded stored result (``MAX_RESULT_BYTES``), and retention cleanup.
* Duplicate requests (same workspace, kind and canonical params) while one is active return the
  existing job id.
* Handlers run on daemon threads in the calling process and receive a ``JobContext``. Cancellation
  and deadlines are cooperative (``ctx.cancelled()``); a non-cooperative handler is detached and
  its late result is discarded, because every terminal transition is a conditional update
  (``WHERE state IN (...)``), so cancel/finish races have exactly one winner.
* Restart recovery: a job whose owner process is gone (or whose heartbeat is stale) is marked
  ``interrupted`` by ``recover()``; it is never silently re-run.
* Params are redacted/private-stripped before persistence and rejected when the opt-in strict
  sensitive-persistence guard flags them.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

MAX_ACTIVE_PER_WORKSPACE = 2
MAX_ACTIVE_TOTAL = 8
MAX_RESULT_BYTES = 16 * 1024
MAX_PARAMS_BYTES = 4 * 1024
DEFAULT_DEADLINE_S = 600.0
MAX_DEADLINE_S = 3600.0
RETENTION_S = 24 * 3600.0
MAX_RETAINED = 200
HEARTBEAT_STALE_S = 60.0
ACTIVE = ("queued", "running")
TERMINAL = ("succeeded", "failed", "cancelled", "interrupted")

_ID_PREFIX = "job_"
_KINDS: dict[str, Callable[["JobContext"], Any]] = {}
_LIVE: dict[str, "JobContext"] = {}
_LIVE_LOCK = threading.Lock()


def register_kind(name: str, handler: Callable[["JobContext"], Any]) -> None:
    if not name.isidentifier():
        raise ValueError("job kind must be an identifier")
    _KINDS[name] = handler


def kinds() -> list[str]:
    return sorted(_KINDS)


def _db(env: dict[str, str] | None) -> sqlite3.Connection:
    from runtime.config import state_home

    d = state_home(env) / "jobs"
    d.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(d / "jobs.db", timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, workspace TEXT NOT NULL, kind TEXT NOT NULL, "
        "params TEXT NOT NULL, dedup TEXT NOT NULL, state TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0, "
        "message TEXT NOT NULL DEFAULT '', result TEXT, error TEXT, owner_pid INTEGER NOT NULL, "
        "heartbeat REAL NOT NULL, created REAL NOT NULL, started REAL, finished REAL, deadline REAL NOT NULL, "
        "cancel_requested INTEGER NOT NULL DEFAULT 0)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_ws ON jobs(workspace, state)")
    return conn


def _ws(workspace: str) -> str:
    from runtime.config import normalize_workspace

    return normalize_workspace(workspace)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
        k32.CloseHandle(ctypes.c_void_p(h))
        return bool(ok) and code.value == 259
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class JobContext:
    def __init__(self, job_id: str, workspace: str, params: dict[str, Any], deadline: float,
                 env: dict[str, str] | None) -> None:
        self.job_id = job_id
        self.workspace = workspace
        self.params = params
        self.deadline = deadline
        self.env = env
        self._event = threading.Event()
        self._last_check = 0.0

    def cancel(self) -> None:
        self._event.set()

    def cancelled(self) -> bool:
        """True after cancel/deadline. Cheap: the database flag is polled at most every 0.2s."""
        if self._event.is_set():
            return True
        now = time.time()
        if now >= self.deadline:
            self._event.set()
            return True
        if now - self._last_check >= 0.2:
            self._last_check = now
            try:
                with closing(_db(self.env)) as conn:
                    row = conn.execute("SELECT cancel_requested, state FROM jobs WHERE id = ?", (self.job_id,)).fetchone()
                    if row is None or row[0] or row[1] not in ACTIVE:
                        self._event.set()
                    else:
                        conn.execute("UPDATE jobs SET heartbeat = ? WHERE id = ?", (now, self.job_id))
                        conn.commit()
            except sqlite3.Error:
                pass
        return self._event.is_set()

    def progress(self, fraction: float, message: str = "") -> None:
        from runtime.redaction import redact

        try:
            with closing(_db(self.env)) as conn, conn:
                conn.execute("UPDATE jobs SET progress = ?, message = ?, heartbeat = ? WHERE id = ? AND state = 'running'",
                             (max(0.0, min(1.0, float(fraction))), redact(str(message))[:200], time.time(), self.job_id))
        except sqlite3.Error:
            pass


def _sanitize_params(params: dict[str, Any], env: dict[str, str] | None) -> dict[str, Any] | None:
    from runtime import redaction

    if not isinstance(params, dict):
        return None
    clean: dict[str, Any] = {}
    for key, val in params.items():
        if not isinstance(key, str) or not isinstance(val, (str, int, float, bool, type(None))):
            return None
        clean[key] = redaction.redact(val) if isinstance(val, str) else val
    if redaction.blocks_sensitive_persistence(clean, env=env):
        return None
    if len(json.dumps(clean, sort_keys=True).encode("utf-8")) > MAX_PARAMS_BYTES:
        return None
    return clean


def _public(row: sqlite3.Row | tuple, *, with_result: bool = False) -> dict[str, Any]:
    (jid, kind, state, progress, message, error, created, started, finished, cancel, result) = row
    out: dict[str, Any] = {"id": jid, "kind": kind, "state": state, "progress": round(float(progress), 3),
                           "message": message, "created": created, "started": started, "finished": finished,
                           "cancel_requested": bool(cancel)}
    if error:
        out["error"] = error
    if with_result and result is not None:
        try:
            out["result"] = json.loads(result)
        except ValueError:
            out["result"] = None
    return out


_COLS = "id, kind, state, progress, message, error, created, started, finished, cancel_requested, result"


def cleanup(*, env: dict[str, str] | None = None, now: float | None = None) -> int:
    """Drop terminal jobs past retention, and the oldest terminal jobs beyond ``MAX_RETAINED``."""
    now = time.time() if now is None else now
    with closing(_db(env)) as conn, conn:
        n = conn.execute("DELETE FROM jobs WHERE state IN ('succeeded','failed','cancelled','interrupted') "
                         "AND finished IS NOT NULL AND finished < ?", (now - RETENTION_S,)).rowcount
        extra = conn.execute("SELECT COUNT(*) FROM jobs WHERE state NOT IN ('queued','running')").fetchone()[0] - MAX_RETAINED
        if extra > 0:
            n += conn.execute("DELETE FROM jobs WHERE id IN (SELECT id FROM jobs WHERE state NOT IN ('queued','running') "
                              "ORDER BY finished ASC LIMIT ?)", (extra,)).rowcount
    return n


def recover(*, env: dict[str, str] | None = None) -> list[str]:
    """Mark jobs whose owner died (or went silent) ``interrupted``. Never re-runs them."""
    now = time.time()
    done: list[str] = []
    with closing(_db(env)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT id, owner_pid, heartbeat FROM jobs WHERE state IN ('queued','running')").fetchall()
        for jid, pid, beat in rows:
            with _LIVE_LOCK:
                live = jid in _LIVE
            if live:
                continue
            if not _pid_alive(int(pid)) or (int(pid) == os.getpid()) or now - float(beat) > HEARTBEAT_STALE_S * 5:
                if conn.execute("UPDATE jobs SET state='interrupted', finished=?, error='owner process ended' "
                                "WHERE id=? AND state IN ('queued','running')", (now, jid)).rowcount:
                    done.append(jid)
    return done


def submit(kind: str, params: dict[str, Any] | None, *, workspace: str, deadline_s: float = DEFAULT_DEADLINE_S,
           env: dict[str, str] | None = None, start: bool = True) -> dict[str, Any]:
    """Queue a job. Returns ``{"id", "state", "duplicate"}`` or ``{"error"}``."""
    handler = _KINDS.get(kind)
    if handler is None:
        return {"error": f"unknown job kind `{kind}`", "kinds": kinds()}
    ws = _ws(workspace)
    if not ws:
        return {"error": "workspace required"}
    clean = _sanitize_params(params or {}, env)
    if clean is None:
        return {"error": "params rejected (non-scalar, too large, or flagged by the strict persistence guard)"}
    if not (0 < float(deadline_s) <= MAX_DEADLINE_S):
        return {"error": f"deadline_s must be in (0, {MAX_DEADLINE_S:g}]"}
    dedup = hashlib.sha256(json.dumps([ws, kind, clean], sort_keys=True).encode("utf-8")).hexdigest()
    recover(env=env)
    cleanup(env=env)
    now = time.time()
    jid = _ID_PREFIX + uuid.uuid4().hex[:16]
    with closing(_db(env)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        dup = conn.execute("SELECT id, state FROM jobs WHERE dedup = ? AND state IN ('queued','running')", (dedup,)).fetchone()
        if dup:
            return {"id": dup[0], "state": dup[1], "duplicate": True}
        per_ws = conn.execute("SELECT COUNT(*) FROM jobs WHERE workspace = ? AND state IN ('queued','running')", (ws,)).fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]
        if per_ws >= MAX_ACTIVE_PER_WORKSPACE or total >= MAX_ACTIVE_TOTAL:
            return {"error": "too many active jobs", "limit": {"per_workspace": MAX_ACTIVE_PER_WORKSPACE, "total": MAX_ACTIVE_TOTAL}}
        conn.execute(
            "INSERT INTO jobs (id, workspace, kind, params, dedup, state, owner_pid, heartbeat, created, deadline) "
            "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)",
            (jid, ws, kind, json.dumps(clean, sort_keys=True), dedup, os.getpid(), now, now, now + float(deadline_s)))
    if start:
        ctx = JobContext(jid, ws, clean, now + float(deadline_s), env)
        with _LIVE_LOCK:
            _LIVE[jid] = ctx
        threading.Thread(target=_run, args=(handler, ctx), name=f"terser-{jid}", daemon=True).start()
    return {"id": jid, "state": "queued", "duplicate": False}


def set_owner(job_id: str, pid: int, *, env: dict[str, str] | None = None) -> None:
    """Hand a queued job to another process (used by the detached CLI worker)."""
    with closing(_db(env)) as conn, conn:
        conn.execute("UPDATE jobs SET owner_pid = ?, heartbeat = ? WHERE id = ? AND state IN ('queued','running')",
                     (int(pid), time.time(), job_id))


def run_queued(job_id: str, *, workspace: str, env: dict[str, str] | None = None) -> bool:
    """Run an already-submitted (``start=False``) job synchronously in this process."""
    ws = _ws(workspace)
    with closing(_db(env)) as conn, conn:
        row = conn.execute("SELECT kind, params, deadline, state FROM jobs WHERE id = ? AND workspace = ?",
                           (str(job_id), ws)).fetchone()
        if row is None or row[3] != "queued" or row[0] not in _KINDS:
            return False
        conn.execute("UPDATE jobs SET owner_pid = ?, heartbeat = ? WHERE id = ?", (os.getpid(), time.time(), job_id))
    ctx = JobContext(job_id, ws, json.loads(row[1]), float(row[2]), env)
    with _LIVE_LOCK:
        _LIVE[job_id] = ctx
    _run(_KINDS[row[0]], ctx)
    return True


def _finish(ctx: JobContext, state: str, result: Any = None, error: str = "") -> None:
    payload = None
    if result is not None:
        try:
            payload = json.dumps(result, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            payload = json.dumps({"unserializable": True})
        if len(payload.encode("utf-8")) > MAX_RESULT_BYTES:
            payload = json.dumps({"truncated": True, "bytes": len(payload.encode("utf-8")),
                                  "preview": payload[:MAX_RESULT_BYTES // 4]})
        from runtime.redaction import redact

        payload = redact(payload)
    try:
        with closing(_db(ctx.env)) as conn, conn:
            conn.execute("UPDATE jobs SET state = ?, result = ?, error = ?, finished = ?, progress = CASE WHEN ? = 'succeeded' "
                         "THEN 1 ELSE progress END WHERE id = ? AND state IN ('queued','running')",
                         (state, payload, error[:300] or None, time.time(), state, ctx.job_id))
    finally:
        with _LIVE_LOCK:
            _LIVE.pop(ctx.job_id, None)


def _run(handler: Callable[[JobContext], Any], ctx: JobContext) -> None:
    try:
        with closing(_db(ctx.env)) as conn, conn:
            if not conn.execute("UPDATE jobs SET state='running', started=?, heartbeat=? WHERE id=? AND state='queued' "
                                "AND cancel_requested=0", (time.time(), time.time(), ctx.job_id)).rowcount:
                _finish(ctx, "cancelled")
                return
        result = handler(ctx)
        if time.time() >= ctx.deadline:
            _finish(ctx, "failed", error="deadline exceeded")
        elif ctx.cancelled():
            _finish(ctx, "cancelled", result=result)
        else:
            _finish(ctx, "succeeded", result=result)
    except Exception as exc:  # handler failure never escapes the thread
        _finish(ctx, "failed", error=f"{type(exc).__name__}: {exc}")


def get(job_id: str, *, workspace: str, env: dict[str, str] | None = None, with_result: bool = False) -> dict[str, Any] | None:
    with closing(_db(env)) as conn:
        row = conn.execute(f"SELECT {_COLS} FROM jobs WHERE id = ? AND workspace = ?", (str(job_id), _ws(workspace))).fetchone()
    return _public(row, with_result=with_result) if row else None


def list_jobs(*, workspace: str, env: dict[str, str] | None = None, limit: int = 20) -> list[dict[str, Any]]:
    with closing(_db(env)) as conn:
        rows = conn.execute(f"SELECT {_COLS} FROM jobs WHERE workspace = ? ORDER BY created DESC LIMIT ?",
                            (_ws(workspace), max(1, min(100, int(limit))))).fetchall()
    return [_public(r) for r in rows]


def cancel(job_id: str, *, workspace: str, env: dict[str, str] | None = None) -> dict[str, Any]:
    ws = _ws(workspace)
    with closing(_db(env)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT state FROM jobs WHERE id = ? AND workspace = ?", (str(job_id), ws)).fetchone()
        if row is None:
            return {"error": "unknown job"}
        if row[0] not in ACTIVE:
            return {"id": job_id, "state": row[0], "cancelled": False}
        conn.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
        if row[0] == "queued":
            conn.execute("UPDATE jobs SET state='cancelled', finished=? WHERE id=? AND state='queued'", (time.time(), job_id))
    with _LIVE_LOCK:
        ctx = _LIVE.get(job_id)
    if ctx is not None:
        ctx.cancel()
    state = get(job_id, workspace=ws, env=env)
    if state and state["state"] == "running":
        # A running job ends when its handler observes the flag; a handler that never checks is
        # detached by recording the terminal state now so callers are not left waiting.
        with closing(_db(env)) as conn, conn:
            conn.execute("UPDATE jobs SET state='cancelled', finished=? WHERE id=? AND state='running'", (time.time(), job_id))
        state = get(job_id, workspace=ws, env=env)
    return {"id": job_id, "state": state["state"] if state else "unknown", "cancelled": True}


def wait(job_id: str, *, workspace: str, timeout: float = 30.0, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    end = time.monotonic() + timeout
    while True:
        info = get(job_id, workspace=workspace, env=env, with_result=True)
        if info is None or info["state"] in TERMINAL or time.monotonic() >= end:
            return info
        time.sleep(0.02)


# --- built-in kinds ----------------------------------------------------------------------------

def _index_handler(ctx: JobContext) -> Any:
    from runtime import index_mcp

    target = Path(str(ctx.params.get("path") or ctx.workspace)).expanduser()
    root = Path(ctx.workspace).resolve()
    resolved = (root / target).resolve() if not target.is_absolute() else target.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError("index path must stay inside the job's workspace")
    ctx.progress(0.05, "indexing")
    if ctx.cancelled():
        return {"cancelled_before_start": True}
    max_files = ctx.params.get("max_files")
    res = index_mcp.index_folder(str(resolved), env=ctx.env, max_files=int(max_files) if max_files else None)
    return {k: res[k] for k in list(res)[:12]}


register_kind("index", _index_handler)
