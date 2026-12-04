"""Short-lived opaque handles for intermediate values in broker workflows.

A handle stands in for a value that should move between authorized tool calls without
entering model context or logs.  Each handle is bound to a session, the tool that
produced it and the single (server, tool) destination allowed to consume it, and it
expires, can be revoked, and is single-use by default (replay protection).

Limits, stated plainly: handles live in this process's memory only (never persisted,
never logged); ``repr``/``str`` of a handle id reveal nothing; a destination that is
allowed to consume the value can of course read it, so this limits routing, not what
an authorized destination does with the data.  Token savings are not assumed.
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

HANDLE_PREFIX = "vh_"
_DEFAULT_TTL = 300.0
_MAX_TTL = 3600.0


class HandleError(Exception):
    """Handle could not be resolved; ``code`` is stable for callers/tests."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class _Record:
    value: Any
    session: str
    source_tool: str
    destination: tuple[str, str]
    expires: float
    uses_left: int
    size: int
    revoked: bool = False


class HandleStore:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic, max_handles: int = 256,
                 max_value_chars: int = 4_000_000) -> None:
        self._clock = clock
        self._records: dict[str, _Record] = {}
        self._lock = threading.Lock()
        self._max_handles = max_handles
        self._max_chars = max_value_chars

    def issue(self, value: Any, *, session: str, source_tool: str, destination: tuple[str, str],
              ttl: float = _DEFAULT_TTL, max_uses: int = 1) -> str:
        if not session or not source_tool or len(destination) != 2 or not all(destination):
            raise HandleError("unbound", "a handle must be bound to a session, source tool and destination")
        ttl = max(0.001, min(float(ttl), _MAX_TTL))
        size = len(value) if isinstance(value, (str, bytes)) else len(repr(value))
        if size > self._max_chars:
            raise HandleError("too_large", f"value exceeds {self._max_chars} characters")
        with self._lock:
            self._sweep()
            if len(self._records) >= self._max_handles:
                raise HandleError("capacity", "too many live handles; revoke or wait for expiry")
            hid = HANDLE_PREFIX + secrets.token_urlsafe(24)
            self._records[hid] = _Record(value, session, source_tool, (destination[0], destination[1]),
                                         self._clock() + ttl, max(1, int(max_uses)), size)
            return hid

    def resolve(self, handle: str, *, session: str, destination: tuple[str, str]) -> Any:
        """Return the value if (and only if) every binding holds; consume one use."""
        with self._lock:
            rec = self._lookup(handle)
            if rec is None:
                raise HandleError("unknown", "unknown or already consumed handle")
            if rec.revoked:
                raise HandleError("revoked", "handle was revoked")
            if self._clock() >= rec.expires:
                del self._records[handle]
                raise HandleError("expired", "handle expired")
            if not hmac.compare_digest(rec.session.encode(), session.encode()):
                raise HandleError("wrong_session", "handle belongs to a different session")
            if rec.destination != (destination[0], destination[1]):
                raise HandleError("wrong_destination", "handle is not valid for this server/tool")
            rec.uses_left -= 1
            if rec.uses_left <= 0:
                del self._records[handle]
            return rec.value

    def revoke(self, handle: str) -> bool:
        with self._lock:
            return self._records.pop(handle, None) is not None

    def revoke_session(self, session: str) -> int:
        with self._lock:
            doomed = [h for h, r in self._records.items() if r.session == session]
            for h in doomed:
                del self._records[h]
            return len(doomed)

    def live(self) -> int:
        with self._lock:
            self._sweep()
            return len(self._records)

    def describe(self, handle: str) -> dict[str, Any] | None:
        """Metadata only (never the value) for diagnostics."""
        with self._lock:
            rec = self._lookup(handle)
            if rec is None:
                return None
            return {"source_tool": rec.source_tool, "destination": list(rec.destination), "size": rec.size,
                    "expires_in": max(0.0, rec.expires - self._clock()), "uses_left": rec.uses_left}

    def _lookup(self, handle: str) -> _Record | None:
        if not isinstance(handle, str) or not handle.startswith(HANDLE_PREFIX):
            return None
        return self._records.get(handle)

    def _sweep(self) -> None:
        now = self._clock()
        for h in [h for h, r in self._records.items() if now >= r.expires]:
            del self._records[h]


def is_handle(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(HANDLE_PREFIX) and len(value) > len(HANDLE_PREFIX) + 16


def substitute(args: Any, store: HandleStore, *, session: str, destination: tuple[str, str]) -> Any:
    """Replace handle strings anywhere inside ``args`` with their values (deep copy)."""
    if is_handle(args):
        return store.resolve(args, session=session, destination=destination)
    if isinstance(args, dict):
        return {k: substitute(v, store, session=session, destination=destination) for k, v in args.items()}
    if isinstance(args, list):
        return [substitute(v, store, session=session, destination=destination) for v in args]
    return args
