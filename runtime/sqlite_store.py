"""Write settings and non-blocking hook spooling shared by the local archive and source index."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable


def journal_mode(version: tuple[int, ...] = sqlite3.sqlite_version_info) -> str:
    # SQLite documents a WAL-reset race in earlier releases, with two backport branches.
    fixed = (version >= (3, 51, 3) or (3, 44, 6) <= version < (3, 45, 0)
             or (3, 50, 7) <= version < (3, 51, 0))
    return "WAL" if fixed else "DELETE"


def configure_writer(connection: sqlite3.Connection, *, busy_ms: int = 250) -> None:
    timeout = max(50, int(busy_ms))
    # Journal-mode probes and transitions can report SQLITE_BUSY immediately,
    # even with busy_timeout set (notably while another process initializes the
    # database). Retry only lock contention, within the original hook budget;
    # never proceed in an unverified or unsafe journal mode.
    connection.execute(f"PRAGMA busy_timeout={min(timeout, 25)}")
    deadline = time.monotonic() + timeout / 1000
    try:
        mode = journal_mode()
        while True:
            try:
                current = connection.execute("PRAGMA journal_mode").fetchone()[0]
                if current.upper() != mode:
                    actual = connection.execute(f"PRAGMA journal_mode={mode}").fetchone()[0]
                    if actual.upper() != mode:
                        raise sqlite3.OperationalError(f"Could not select SQLite {mode} journaling")
                break
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                if code is None or (code & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.005, remaining))
    finally:
        connection.execute(f"PRAGMA busy_timeout={timeout}")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA temp_store=MEMORY")


def configure_hook_writer(connection: sqlite3.Connection, *, busy_ms: int = 250) -> None:
    """Fast non-stalling SQLite settings for short-lived hook processes."""
    configure_writer(connection, busy_ms=busy_ms)


def spool_write(spool_dir: Path, payload: dict[str, Any]) -> Path | None:
    """Atomically spool a pending SQLite write as `<ts_ns>_<rand>.json`."""
    try:
        from runtime.config import _mkstemp

        spool_dir.mkdir(parents=True, exist_ok=True)
        stamp = f"{time.time_ns()}_{os.urandom(4).hex()}"
        dest = spool_dir / f"{stamp}.json"
        fd, tmp = _mkstemp(prefix=".spool.", suffix=".tmp", dir=str(spool_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, separators=(",", ":"), ensure_ascii=False)
            os.replace(tmp, str(dest))
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return None
        return dest
    except OSError:
        return None


def drain_spool(
    spool_dir: Path,
    handler: Callable[[dict[str, Any]], bool],
    *,
    stale_claim_s: float = 30.0,
    limit: int = 32,
) -> int:
    """Drain spooled JSON items oldest-first using `.claim` rename locking."""
    if not spool_dir.is_dir():
        return 0
    now = time.time()
    try:
        for claim in spool_dir.glob("*.claim"):
            try:
                if now - claim.stat().st_mtime > stale_claim_s:
                    restored = claim.with_suffix(".json")
                    if not restored.exists():
                        os.replace(str(claim), str(restored))
                    else:
                        claim.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        return 0

    drained = 0
    try:
        items = sorted(spool_dir.glob("*.json"), key=lambda p: p.name)[:limit]
    except OSError:
        return 0
    for item in items:
        claim = item.with_suffix(".claim")
        try:
            os.replace(str(item), str(claim))
        except OSError:
            continue
        ok = False
        try:
            try:
                raw = json.loads(claim.read_text(encoding="utf-8"))
            except (ValueError, UnicodeDecodeError):
                # Corrupt item: quarantine it so it cannot block every later item forever.
                os.replace(str(claim), str(item.with_suffix(".corrupt")))
                continue
            if isinstance(raw, dict):
                ok = bool(handler(raw))
        except Exception:
            ok = False
        if ok:
            drained += 1
            try:
                claim.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            try:
                os.replace(str(claim), str(item))
            except OSError:
                pass
            break
    return drained
