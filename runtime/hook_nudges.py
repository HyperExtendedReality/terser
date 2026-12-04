"""Terser - nudge follow-through log (backlog 255).

Every nudge Terser injects (loop-guard redirects, fill nudges) is logged with a categorical kind
and the tool signature it targeted. For the next ``N`` tool events (default 3) we observe whether the
same signature was repeated. This is NON-CAUSAL: "repeated" does not prove the nudge was ignored and
"changed" does not prove it worked. Data is per-session, bounded, and holds only kind names, SHA-based
signature keys and counters (no command text). ``ignored_kinds`` lists persistently repeated kinds and
``is_muted`` (opt-in via ``nudge_autotune``) lets callers stop sending them.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from runtime.config import atomic_write_json, state_home

DEFAULT_WINDOW = 3
MAX_OPEN = 8
_SID = re.compile(r"[^0-9a-zA-Z_.-]")
_AGG = "nudge-followthrough.json"
MIN_DECIDED = 5
IGNORED_RATE = 0.8


def classify(text: str) -> str:
    low = (text or "").lower()
    if "changing errors" in low:
        return "burn"
    if "in a row" in low:
        return "fail_streak"
    if "identically" in low:
        return "same_streak"
    if "heredoc" in low:
        return "heredoc"
    if "context >=" in low:
        return "fill"
    return "other"


def _p(sid: str, env: Any) -> Path:
    return state_home(env) / "nudges" / f"{_SID.sub('_', sid)[:80]}.json"


def _load(path: Path) -> dict[str, Any]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {}


def _agg_add(kind: str, outcome: str, env: Any) -> None:
    path = state_home(env) / _AGG
    d = _load(path)
    slot = d.setdefault("kinds", {}).setdefault(kind, {"logged": 0, "repeated": 0, "changed": 0})
    slot[outcome] = int(slot.get(outcome) or 0) + 1
    atomic_write_json(path, d)


def log_nudge(sid: str, text: str, sig: str | None = None, *, window: int = DEFAULT_WINDOW,
              env: Any = None) -> str:
    """Log a delivered nudge; returns its kind. Fail-open."""
    kind = classify(text)
    try:
        if not sid:
            return kind
        path = _p(sid, env)
        d = _load(path)
        d.setdefault("open", []).append({"kind": kind, "sig": sig or d.get("last_sig"), "left": int(window),
                                         "repeated": 0, "ts": round(time.time(), 1)})
        d["open"] = d["open"][-MAX_OPEN:]
        atomic_write_json(path, d)
        _agg_add(kind, "logged", env)
    except Exception:
        pass
    return kind


def observe(sid: str, sig: str | None, *, env: Any = None) -> None:
    """Record one tool event (its signature key) against open nudges. Fail-open."""
    try:
        if not sid or not sig:
            return
        path = _p(sid, env)
        d = _load(path)
        d["last_sig"] = sig
        still = []
        for n in d.get("open", []):
            n["left"] = int(n.get("left") or 0) - 1
            if n.get("sig") == sig:
                n["repeated"] = int(n.get("repeated") or 0) + 1
            if n["left"] <= 0:
                _agg_add(str(n.get("kind")), "repeated" if n["repeated"] else "changed", env)
            else:
                still.append(n)
        d["open"] = still
        atomic_write_json(path, d)
    except Exception:
        pass


def report(env: Any = None) -> dict[str, Any]:
    kinds = _load(state_home(env) / _AGG).get("kinds", {})
    out = {}
    for k, s in kinds.items():
        decided = int(s.get("repeated") or 0) + int(s.get("changed") or 0)
        out[k] = dict(s, decided=decided, repeat_rate=(s["repeated"] / decided) if decided else None)
    return {"label": "non-causal: same tool signature repeated within the next N tool events", "kinds": out}


def ignored_kinds(env: Any = None) -> list[str]:
    return [k for k, s in report(env)["kinds"].items()
            if s["decided"] >= MIN_DECIDED and s["repeat_rate"] is not None and s["repeat_rate"] >= IGNORED_RATE]


def is_muted(kind: str, cfg: dict[str, Any] | None, env: Any = None) -> bool:
    return bool((cfg or {}).get("nudge_autotune", False)) and kind in ignored_kinds(env)
