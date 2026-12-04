"""Unified, redacted, rotating local error logger for Terser internals.

All Terser subsystems (hooks, warm worker, MCP index server, MCP proxy, sandbox,
and native Rust fast-path) append structured JSONL records to ``~/.terser/errors.jsonl``
(override via ``TERSER_HOME``). Secrets are scrubbed via :mod:`runtime.redaction`,
files rotate at 1 MiB (keeping one ``.1`` backup), and per-process rate limiting
prevents hot loops from flooding disk.

Fail-open contract: ``log_error`` must never raise.
"""
from __future__ import annotations

import json
import time
import traceback
from collections import deque
from pathlib import Path
from typing import Any

from runtime.config import state_home
from runtime.redaction import redact

MAX_LOG_BYTES = 1024 * 1024
_RATE_WINDOW_S = 60.0
_RATE_MAX_PER_KEY = 5
_TRACEBACK_MAX_LINES = 12
_TRACEBACK_MAX_CHARS = 1600
_MESSAGE_MAX_CHARS = 500

# In-process rate-limit buckets: (component, exc_type) -> deque[timestamp]
_rate_buckets: dict[tuple[str, str], deque[float]] = {}


def _reset_rate_limits() -> None:
    """Clear in-process rate-limit state (for unit tests)."""
    _rate_buckets.clear()


def _allow_log(component: str, exc_type: str, now: float) -> bool:
    key = (component, exc_type)
    bucket = _rate_buckets.get(key)
    if bucket is None:
        bucket = deque()
        _rate_buckets[key] = bucket
    cutoff = now - _RATE_WINDOW_S
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    if len(bucket) >= _RATE_MAX_PER_KEY:
        return False
    bucket.append(now)
    return True


def _format_traceback(exc: BaseException | None) -> str:
    if exc is None:
        return ""
    try:
        lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        joined = "".join(lines).strip()
        if not joined:
            return ""
        tail = "\n".join(joined.splitlines()[-_TRACEBACK_MAX_LINES:])
        if len(tail) > _TRACEBACK_MAX_CHARS:
            tail = tail[-_TRACEBACK_MAX_CHARS:]
        return redact(tail)
    except Exception:
        return ""


def log_error(
    component: str,
    exc: BaseException | None = None,
    *,
    event: str = "",
    host: str = "",
    session_id: str = "",
    message: str = "",
    env: dict[str, str] | None = None,
) -> None:
    """Append a redacted, rate-limited JSONL error record to ``errors.jsonl``."""
    try:
        from runtime.redaction import blocks_sensitive_persistence
        if blocks_sensitive_persistence({"component": component, "event": event, "message": message,
                                         "exception": str(exc) if exc else "",
                                         "traceback": _format_traceback(exc)}, env=env):
            return
        comp = redact(str(component or "terser"))[:80]
        exc_type = type(exc).__name__ if exc is not None else "Error"
        now = time.time()
        if not _allow_log(comp, exc_type, now):
            return
        raw_msg = message or (str(exc) if exc is not None else "")
        clean_msg = redact(str(raw_msg))[:_MESSAGE_MAX_CHARS]
        tb = _format_traceback(exc)
        entry: dict[str, Any] = {
            "ts": round(now, 3),
            "component": comp,
            "event": redact(str(event or ""))[:80],
            "host": redact(str(host or ""))[:40],
            "session_id": redact(str(session_id or ""))[:96],
            "exc_type": exc_type[:80],
            "message": clean_msg,
        }
        if tb:
            entry["traceback"] = tb
        log = state_home(env) / "errors.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.exists() and log.stat().st_size >= MAX_LOG_BYTES:
            try:
                log.replace(log.with_suffix(".jsonl.1"))
            except OSError:
                pass
        line = (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")
        with log.open("ab") as fh:
            fh.write(line)
    except Exception:
        pass


def recent_errors(
    limit: int = 20,
    *,
    since_s: float | None = None,
    component: str | None = None,
    env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return up to ``limit`` most recent error records (newest first)."""
    if limit <= 0:
        return []
    log = state_home(env) / "errors.jsonl"
    cutoff = (time.time() - since_s) if since_s is not None else None
    comp_filter = (component or "").strip().lower()
    rows: deque[dict[str, Any]] = deque(maxlen=limit)
    for path in (log.with_suffix(".jsonl.1"), log):
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    if cutoff is not None:
                        try:
                            if float(row.get("ts") or 0.0) < cutoff:
                                continue
                        except (TypeError, ValueError):
                            continue
                    if comp_filter and comp_filter not in str(row.get("component") or "").lower():
                        continue
                    rows.append(row)
        except OSError:
            continue
    return list(reversed(rows))


def error_summary(
    since_s: float = 86400.0,
    *,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Summarize errors within the last ``since_s`` seconds."""
    rows = recent_errors(limit=500, since_s=since_s, env=env)
    by_comp: dict[str, int] = {}
    latest_ts: float | None = None
    for r in rows:
        comp = str(r.get("component") or "unknown")
        by_comp[comp] = by_comp.get(comp, 0) + 1
        try:
            ts = float(r.get("ts") or 0.0)
            if latest_ts is None or ts > latest_ts:
                latest_ts = ts
        except (TypeError, ValueError):
            pass
    return {
        "total": len(rows),
        "by_component": dict(sorted(by_comp.items(), key=lambda kv: (-kv[1], kv[0]))),
        "latest_ts": latest_ts,
    }


def error_log_path(env: dict[str, str] | None = None) -> Path:
    return state_home(env) / "errors.jsonl"
