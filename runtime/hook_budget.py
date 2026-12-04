"""Terser - cooperative per-event hook budget (backlog 193) and raw-output reason counters (235).

A hook event gets a wall-clock budget. Optional steps ask ``allow(step)`` before they start;
once the budget is spent they are skipped and the skip is recorded. Essential steps (permission
decisions, recovery pointers, loop-guard redirects, the host-protocol reply itself) are never
skipped. The budget is cooperative: it never interrupts a running step, so durable writes are
never cut short, and a step that has already started may overrun it. ``over_budget`` is reported.

Counters hold only categorical names (event, step, reason, host). No command text, paths or
output are stored. Counts are best-effort (concurrent hook processes may lose an increment).
Raw-reason counters describe *opportunity* (output left uncompressed), never savings.
"""
from __future__ import annotations

import contextvars
import os
import time
from typing import Any, Callable

from runtime.config import atomic_write_json, state_home

# Host timeouts in hooks/hooks.json are 10s for tool events and 5-15s for the rest; keep margin.
_DEFAULT_BUDGET_S = {
    "pretooluse": 6.0, "posttooluse": 6.0, "posttoolusefailure": 6.0,
    "subagentstart": 6.0, "subagentstop": 3.0, "stopfailure": 8.0,
}
_FALLBACK_BUDGET_S = 9.0
_MAX_KEYS = 64
_BUDGET_FILE = "hook-budget.json"
_REASON_FILE = "hook-raw-reasons.json"

RAW_REASONS = frozenset({
    "short", "failed", "unsafe", "under_threshold", "deadline_skip", "excluded", "no_gain",
    "archive_failed", "disabled", "shadow", "recovery_bypass", "lost_bet", "pressure_shed",
    "host_unsupported", "other",
})
TOOL_CLASSES = frozenset({"bash", "mcp", "read", "web", "search", "other"})

_current: contextvars.ContextVar["HookBudget | None"] = contextvars.ContextVar("terser_hook_budget", default=None)


def event_budget_s(event: str, cfg: dict[str, Any] | None = None, env: dict[str, str] | None = None) -> float:
    """Budget seconds for an event; ``0`` (cfg or env) disables budgeting (returns infinity)."""
    env = env if env is not None else os.environ
    low = (event or "").lower().replace("-", "").replace("_", "")
    raw: Any = env.get("TERSER_HOOK_BUDGET_S")
    if raw in (None, ""):
        conf = (cfg or {}).get("hook_budget_s")
        if isinstance(conf, dict):
            raw = conf.get(low, conf.get("default"))
        else:
            raw = conf
    try:
        value = float(raw) if raw not in (None, "") else _DEFAULT_BUDGET_S.get(low, _FALLBACK_BUDGET_S)
    except (TypeError, ValueError):
        value = _DEFAULT_BUDGET_S.get(low, _FALLBACK_BUDGET_S)
    return float("inf") if value <= 0 else value


class HookBudget:
    """Deadline tracker for one hook event."""

    def __init__(self, event: str, total_s: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.event = event
        self.total_s = float(total_s)
        self._clock = clock
        self._start = clock()
        self.skipped: list[str] = []
        self.ran: list[str] = []

    def elapsed(self) -> float:
        return self._clock() - self._start

    def remaining(self) -> float:
        return self.total_s - self.elapsed()

    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def allow(self, step: str, *, essential: bool = False, needs_s: float = 0.0) -> bool:
        """True when ``step`` may start. Skips are recorded once per step name."""
        if essential or self.remaining() > max(0.0, float(needs_s)):
            self.ran.append(step)
            return True
        if step not in self.skipped:
            self.skipped.append(step)
        return False

    def run(self, step: str, fn: Callable[..., Any], *args: Any, default: Any = None,
            essential: bool = False, needs_s: float = 0.0, **kwargs: Any) -> Any:
        """Run ``fn`` if allowed; a failing optional step returns ``default`` (fail open)."""
        if not self.allow(step, essential=essential, needs_s=needs_s):
            return default
        try:
            return fn(*args, **kwargs)
        except Exception:
            return default

    def summary(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "budget_s": None if self.total_s == float("inf") else round(self.total_s, 3),
            "elapsed_ms": int(self.elapsed() * 1000),
            "over_budget": self.expired(),
            "skipped": list(self.skipped),
        }


def start(event: str, cfg: dict[str, Any] | None = None, env: dict[str, str] | None = None) -> contextvars.Token:
    return _current.set(HookBudget(event, event_budget_s(event, cfg, env)))


def finish(token: contextvars.Token, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Close the active budget, persist its counters, and return the summary."""
    budget = _current.get()
    try:
        _current.reset(token)
    except (ValueError, LookupError):
        pass
    if budget is None:
        return None
    summary = budget.summary()
    try:
        record(summary, env)
    except Exception:
        pass
    return summary


def current() -> HookBudget | None:
    return _current.get()


def allow(step: str, *, essential: bool = False, needs_s: float = 0.0) -> bool:
    """Module-level gate: always True when no budget is active."""
    budget = _current.get()
    return True if budget is None else budget.allow(step, essential=essential, needs_s=needs_s)


def _bump(path: Any, mutate: Callable[[dict[str, Any]], None]) -> None:
    import json

    data: dict[str, Any] = {}
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
    except (OSError, ValueError):
        data = {}
    mutate(data)
    atomic_write_json(path, data)


def _safe_key(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "_-." else "_" for ch in str(value or ""))[:48] or "unknown"


def record(summary: dict[str, Any], env: dict[str, str] | None = None) -> None:
    """Aggregate one event summary into ``hook-budget.json`` (counts only)."""
    event = _safe_key(summary.get("event") or "")
    steps = [_safe_key(s) for s in summary.get("skipped") or []]
    over = bool(summary.get("over_budget"))
    if not steps and not over:
        return

    def mutate(data: dict[str, Any]) -> None:
        events = data.setdefault("events", {})
        slot = events.setdefault(event, {"over_budget": 0, "skipped": {}})
        if over:
            slot["over_budget"] = int(slot.get("over_budget") or 0) + 1
        skipped = slot.setdefault("skipped", {})
        for step in steps:
            if step in skipped or len(skipped) < _MAX_KEYS:
                skipped[step] = int(skipped.get(step) or 0) + 1
        data["updated"] = round(time.time(), 1)

    _bump(state_home(env) / _BUDGET_FILE, mutate)


def budget_report(env: dict[str, str] | None = None) -> dict[str, Any]:
    import json

    try:
        data = json.loads((state_home(env) / _BUDGET_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# 235: why output stayed raw (opportunity counters, never savings)
# ---------------------------------------------------------------------------

def record_raw_reason(reason: str, tool_class: str, *, host: str = "unknown",
                      env: dict[str, str] | None = None) -> None:
    """Count one output left uncompressed. Only categorical names are stored."""
    reason = reason if reason in RAW_REASONS else "other"
    tool_class = tool_class if tool_class in TOOL_CLASSES else "other"
    host = _safe_key(host)
    key = f"{tool_class}:{reason}"

    def mutate(data: dict[str, Any]) -> None:
        hosts = data.setdefault("hosts", {})
        slot = hosts.setdefault(host, {})
        slot[key] = int(slot.get(key) or 0) + 1
        data["updated"] = round(time.time(), 1)

    try:
        _bump(state_home(env) / _REASON_FILE, mutate)
    except Exception:
        pass


def raw_reason_report(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Counts of outputs left raw, grouped by reason. Labelled opportunity, not savings."""
    import json

    try:
        data = json.loads((state_home(env) / _REASON_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    totals: dict[str, int] = {}
    for slot in (data.get("hosts") or {}).values() if isinstance(data, dict) else []:
        for key, count in (slot or {}).items():
            totals[key] = totals.get(key, 0) + int(count or 0)
    return {
        "label": "opportunity (outputs left uncompressed), not savings",
        "totals": dict(sorted(totals.items(), key=lambda kv: -kv[1])),
        "hosts": (data.get("hosts") if isinstance(data, dict) else {}) or {},
        "note": "deadline_skip here counts outputs left raw; hook-budget.json counts skipped steps. Do not add them.",
    }


def doctor_summary(env: dict[str, str] | None = None) -> list[str]:
    """Doctor row: categorical counts of outputs left raw (opportunity, never savings)."""
    totals = raw_reason_report(env).get("totals") or {}
    if not totals:
        return ["no raw-output reasons recorded yet (opportunity counters; not savings)"]
    top = ", ".join(f"{k}={v}" for k, v in list(totals.items())[:6])
    return [f"left uncompressed: {top} (opportunity, not savings)"]
