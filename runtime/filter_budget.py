"""Byte budget, search throttling and context ordering policies (backlog items 61, 262, 263).

All three are pure/deterministic and default OFF; hosts' real inline limits are unknown and
must be measured per host/version before anything is enabled.

* :func:`fit_inline_budget` - UTF-8-safe byte-aware fit that keeps signal lines, the final
  status line and a recovery reference. Config: ``inline_budget_bytes`` (int, or a
  ``{host: bytes}`` map; unset/0 = off) and ``inline_budget_overhead_bytes`` (bytes the host
  wrapper adds around the payload; default 0), env ``TERSER_INLINE_BUDGET_BYTES``.
* :class:`ThrottleTracker` / :func:`throttle_policy` - progressive throttling of repeated,
  identical searches within one session. Never withholds output the session has not seen
  (a changed result fingerprint resets the count) and always offers a full-output bypass.
* :func:`reorder_litm` - lost-in-the-middle ordering of INDEPENDENT sections behind a flag,
  with provenance labels and a deterministic A/B arm. Evidence for the benefit is thin.
"""
from __future__ import annotations

import hashlib
import os
import time
from typing import Any

from runtime.filter_pipeline import is_signal

_GAP = "[terser: {n} line(s) omitted to fit the inline budget]"


def _blen(s: str) -> int:
    return len(s.encode("utf-8", errors="replace"))


def _cut_bytes(s: str, limit: int) -> str:
    if limit <= 0:
        return ""
    b = s.encode("utf-8", errors="replace")
    return s if len(b) <= limit else b[:limit].decode("utf-8", errors="ignore")


def resolve_inline_budget(host: str, env: dict[str, str] | None = None) -> tuple[int | None, int]:
    """Return ``(budget_bytes or None, overhead_bytes)`` from env/config. ``None`` = off."""
    e = env if env is not None else os.environ
    raw: Any = (e.get("TERSER_INLINE_BUDGET_BYTES") or "").strip() or None
    overhead: Any = 0
    if raw is None:
        try:
            from runtime.config import load_config

            cfg = load_config(e)
            raw = cfg.get("inline_budget_bytes")
            overhead = cfg.get("inline_budget_overhead_bytes", 0)
        except Exception:
            raw = None
    if isinstance(raw, dict):
        raw = raw.get((host or "").lower()) or raw.get("default")
    try:
        budget = int(raw) if raw else None
        overhead = max(0, int(overhead or 0))
    except (TypeError, ValueError):
        return None, 0
    return (budget if budget and budget > 0 else None), overhead


def fit_inline_budget(
    text: str,
    max_bytes: int,
    *,
    wrapper_overhead: int = 0,
    recovery_ref: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Fit ``text`` into ``max_bytes - wrapper_overhead`` UTF-8 bytes.

    Pinned, in priority order: the recovery reference (always kept whole), signal lines
    (errors/failures/warnings, truncated per line only if they alone exceed the budget) and the
    last non-empty line (status/summary). Remaining space goes to head (60%) and tail (40%) lines;
    original order is preserved and gaps are counted. Output is never over budget and never
    splits a multi-byte character. Returns ``(text, report)``.
    """
    report: dict[str, Any] = {"fit": True, "bytes_before": _blen(text), "budget": max_bytes - wrapper_overhead,
                              "omitted_lines": 0, "truncated": False}
    available = max(0, max_bytes - max(0, wrapper_overhead))
    if report["bytes_before"] <= available:
        report["bytes_after"] = report["bytes_before"]
        return text, report
    # A lossy excerpt is useful only when the complete original is recoverable.
    # Never emit a clipped or absent reference merely to satisfy a byte budget.
    if not recovery_ref or _blen(recovery_ref) > available:
        report.update(fit=False, bytes_after=report["bytes_before"], reason="recovery_unavailable")
        return text, report
    ref = f"\n{recovery_ref}" if recovery_ref else ""
    budget = max_bytes - max(0, wrapper_overhead) - _blen(ref)
    if report["bytes_before"] <= budget:
        report["bytes_after"] = report["bytes_before"]
        return text, report
    if budget < 64:
        # Not even room for a useful excerpt: the reference alone (if any) is the best answer.
        out = recovery_ref
        report.update(fit=_blen(out) <= max(0, max_bytes - wrapper_overhead), truncated=True, bytes_after=_blen(out))
        return out, report
    lines = text.splitlines()
    n = len(lines)
    gap_cost = _blen(_GAP.format(n=n)) + 1
    last = next((i for i in range(n - 1, -1, -1) if lines[i].strip()), -1)
    pinned = [i for i in range(n) if i == last or (lines[i].strip() and is_signal(lines[i]))]
    avail = budget - gap_cost
    chosen: dict[int, str] = {}
    per_line = max(40, avail // max(1, len(pinned)))
    used = 0
    for i in sorted(pinned, key=lambda k: (k != last, k)):  # status line first, then signals in order
        cost = _blen(lines[i]) + 1
        if used + cost > avail:
            cut = _cut_bytes(lines[i], min(per_line, max(0, avail - used - 1)))
            if not cut:
                continue
            chosen[i] = cut
            report["truncated"] = True
            used += _blen(cut) + 1
        else:
            chosen[i] = lines[i]
            used += cost
    rest = [i for i in range(n) if i not in chosen]
    head_budget = int(max(0, avail - used) * 0.6)
    tail_budget = max(0, avail - used) - head_budget
    spent = 0
    for i in rest:
        c = _blen(lines[i]) + 1
        if spent + c > head_budget:
            break
        chosen[i] = lines[i]
        spent += c
    spent = 0
    for i in reversed(rest):
        if i in chosen:
            break
        c = _blen(lines[i]) + 1
        if spent + c > tail_budget:
            break
        chosen[i] = lines[i]
        spent += c
    out: list[str] = []
    gap = 0
    for i in range(n):
        if i in chosen:
            if gap:
                out.append(_GAP.format(n=gap))
                gap = 0
            out.append(chosen[i])
        else:
            gap += 1
    if gap:
        out.append(_GAP.format(n=gap))
    result = "\n".join(out) + ref
    while _blen(result) > max_bytes - wrapper_overhead and len(out) > 1:  # safety net, drops from the middle
        out.pop(len(out) // 2)
        result = "\n".join(out) + ref
    report.update(omitted_lines=n - len(chosen), bytes_after=_blen(result),
                  fit=_blen(result) <= max_bytes - wrapper_overhead)
    return result, report


# ---------------------------------------------------------------------------
# Progressive throttling for repeated identical searches (backlog 262)
# ---------------------------------------------------------------------------

def throttle_policy(repeat_count: int, *, base_limit: int, bypass: bool = False, min_limit: int = 5) -> dict[str, Any]:
    """Pure policy: how many results a call may return after ``repeat_count`` identical repeats.

    0-1 repeats: full ``base_limit``; then halves per repeat down to ``min_limit``. A bypass
    always returns the full limit. The hint points at ``code_search_batch`` from the 2nd repeat.
    """
    base = max(1, int(base_limit))
    if bypass or repeat_count <= 1:
        return {"limit": base, "throttled": False, "hint": ""}
    limit = max(min(min_limit, base), base >> (repeat_count - 1))
    throttled = limit < base
    hint = ""
    if throttled:
        hint = ("[terser: identical search repeated; showing fewer results. Batch distinct queries with "
                "`code_search_batch`, or pass full_output=true for the complete list.]")
    return {"limit": limit, "throttled": throttled, "hint": hint}


class ThrottleTracker:
    """Per-session memory of the last result fingerprint per query; bounded and TTL-expired."""

    def __init__(self, max_entries: int = 256, ttl_seconds: float = 1800.0) -> None:
        self._max, self._ttl = max_entries, ttl_seconds
        self._seen: dict[tuple[str, str], tuple[str, int, float]] = {}

    def observe(self, session: str, key: str, fingerprint: str, now: float | None = None) -> int:
        """Record a result; returns consecutive identical-result repeats (0 for the first sighting)."""
        t = time.time() if now is None else now
        for k in [k for k, v in self._seen.items() if t - v[2] > self._ttl]:
            self._seen.pop(k, None)
        if len(self._seen) >= self._max:
            self._seen.pop(next(iter(self._seen)), None)
        slot = (session or "", key)
        prev = self._seen.get(slot)
        repeats = prev[1] + 1 if prev and prev[0] == fingerprint else 0
        self._seen[slot] = (fingerprint, repeats, t)
        return repeats


def fingerprint(items: list[Any]) -> str:
    return hashlib.sha256(repr(items).encode("utf-8", errors="replace")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Lost-in-the-middle ordering (backlog 263)
# ---------------------------------------------------------------------------

def assign_arm(key: str, treatment_rate: float = 0.5) -> str:
    """Deterministic A/B arm (``litm`` or ``control``) for a stable key such as a session id."""
    h = int(hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "litm" if h < treatment_rate else "control"


def reorder_litm(
    sections: list[dict[str, Any]],
    *,
    enabled: bool = False,
    label: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Put the highest-priority independent sections first and last, lowest in the middle.

    Each section: ``{"id", "text", "priority": float, "independent": bool}``. Sections with
    ``independent`` falsy keep their exact slot. Disabled (default) returns the input order
    untouched and unlabelled. Labels carry provenance (``[ctx:<id> was:<n> now:<m>]``).
    """
    meta: dict[str, Any] = {"enabled": bool(enabled), "arm": "litm" if enabled else "control", "moved": 0}
    if not enabled or len(sections) < 3:
        return list(sections), meta
    slots = [i for i, s in enumerate(sections) if s.get("independent")]
    movable = sorted((sections[i] for i in slots), key=lambda s: (-float(s.get("priority", 0)), str(s.get("id"))))
    order: list[Any] = [None] * len(movable)
    lo, hi = 0, len(movable) - 1
    for k, sec in enumerate(movable):  # alternate: front, back, front, back ...
        if k % 2 == 0:
            order[lo] = sec
            lo += 1
        else:
            order[hi] = sec
            hi -= 1
    result = list(sections)
    for slot, sec in zip(slots, order):
        result[slot] = sec
    out = []
    for now, sec in enumerate(result):
        was = next(i for i, s in enumerate(sections) if s is sec)
        moved = was != now
        meta["moved"] += moved
        item = dict(sec)
        if label:
            item["label"] = f"[ctx:{sec.get('id')} was:{was} now:{now}]"
        out.append(item)
    return out, meta
