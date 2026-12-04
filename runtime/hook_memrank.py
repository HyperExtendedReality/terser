"""Terser - opt-in memory injection ranking by prompt and observed use (backlog 246).

``memory_rank: true`` enables it. Candidates come from ``MemoryStore.recall(query)`` and are re-ranked
by a bounded, decayed per-day *use* count. Use is recorded ONLY through :func:`record_use` (never when
a memory is merely injected). The store is FIFO-bounded (``MAX_DAYS`` days, ``MAX_IDS_PER_DAY`` ids/day).
The agent-side signal that calls ``record_use`` is not wired here (no reliable "memory used" event exists
in hook payloads); ``evaluate`` compares ranked vs recency order on held-out sessions offline.
"""
from __future__ import annotations

import json
import math
import time
from typing import Any, Callable

from runtime.config import atomic_write_json, state_home

MAX_DAYS = 14
MAX_IDS_PER_DAY = 200
_FILE = "memory-reinforcement.json"


def _day(now: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else now))


def _load(env: Any) -> dict[str, dict[str, int]]:
    try:
        d = json.loads((state_home(env) / _FILE).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def record_use(memory_ids: list[str], *, env: Any = None, now: float | None = None) -> None:
    try:
        d = _load(env)
        day = d.setdefault(_day(now), {})
        for mid in memory_ids:
            mid = str(mid)[:64]
            if mid in day or len(day) < MAX_IDS_PER_DAY:
                day[mid] = int(day.get(mid) or 0) + 1
        for old in sorted(d)[:-MAX_DAYS]:
            d.pop(old, None)
        atomic_write_json(state_home(env) / _FILE, d)
    except Exception:
        pass


def strength(memory_id: str, data: dict[str, dict[str, int]], now: float | None = None) -> float:
    today = time.mktime(time.strptime(_day(now), "%Y-%m-%d"))
    total = 0.0
    for day, ids in data.items():
        try:
            age = max(0, int((today - time.mktime(time.strptime(day, "%Y-%m-%d"))) // 86400))
        except ValueError:
            continue
        total += int(ids.get(str(memory_id), 0)) * (0.5 ** (age / 7.0))
    return math.log1p(total)


def rank(records: list[dict[str, Any]], env: Any = None, now: float | None = None) -> list[dict[str, Any]]:
    """Stable re-rank: keep recall order, boost by use strength."""
    data = _load(env)
    n = len(records)
    scored = [(strength(r.get("id", ""), data, now) + (n - i) / (n + 1) * 0.5, i, r) for i, r in enumerate(records)]
    return [r for _, _, r in sorted(scored, key=lambda t: (-t[0], t[1]))]


def evaluate(sessions: list[dict[str, Any]], rank_fn: Callable[[list[dict]], list[dict]], k: int = 4) -> dict[str, Any]:
    """Held-out comparison. Session: ``{"memories": [recency-ordered dicts], "used": [ids]}``."""
    base = ranked = total = 0
    for s in sessions:
        used = set(map(str, s.get("used") or []))
        mem = s.get("memories") or []
        if not used:
            continue
        total += len(used)
        base += len(used & {str(m.get("id")) for m in mem[:k]})
        ranked += len(used & {str(m.get("id")) for m in rank_fn(mem)[:k]})
    return {"used_total": total, "recency_hits": base, "ranked_hits": ranked,
            "sessions": len(sessions), "note": "offline replay; not a live measurement"}
