"""Persisted (cross-process, HUD-visible) advisory retrieval budget plus plan-estimate calibration.

Complements the process-local per-call option in ``runtime.retrieval_budget`` (``session_retrieval_budget``):
this module adds a config/env default budget, files readable by the HUD, and calibration of ``assemble_task_context``
plans against what was served.

All figures are estimates (serialized chars / 4), never provider usage. The budget is opt-in
(`TERSER_RETRIEVAL_SESSION_BUDGET` tokens or config `retrieval_session_budget_tokens`; 0/unset = off),
only annotates responses (`_meta.session_budget`) and never withholds requested evidence. Plan
estimates (``assemble_task_context`` token budgets) are calibrated against what was actually served
only after ``MIN_SAMPLES`` local plans; before that the raw plan is reported with ``calibrated: False``.
State is one small JSON file per session (counts only, no queries or content).
"""
from __future__ import annotations

import json
import re
import statistics
import time
from pathlib import Path
from typing import Any

MIN_SAMPLES = 20
_RATIO_CLAMP = (0.25, 4.0)
_MAX_PLANS = 200


def _path(session: str, env: dict[str, str] | None) -> Path:
    from runtime.config import state_home
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session or "default")[:96] or "default"
    return state_home(env) / "retrieval-budget" / f"{safe}.json"


def _load(session: str, env: dict[str, str] | None) -> dict[str, Any]:
    try:
        data = json.loads(_path(session, env).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"ops": {}, "plans": [], "total_est_tokens": 0, "started": round(time.time(), 1)}


def _save(session: str, data: dict[str, Any], env: dict[str, str] | None) -> None:
    from runtime.config import atomic_write_json
    atomic_write_json(_path(session, env), data)


def budget_tokens(env: dict[str, str] | None = None) -> int:
    import os
    raw = (env or os.environ).get("TERSER_RETRIEVAL_SESSION_BUDGET")
    if raw is None:
        try:
            from runtime.config import load_config
            raw = load_config(env).get("retrieval_session_budget_tokens")
        except Exception:
            raw = None
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def record(session: str, action: str, est_tokens: int, env: dict[str, str] | None = None) -> None:
    data = _load(session, env)
    op = data["ops"].setdefault(str(action)[:64], {"calls": 0, "est_tokens": 0})
    op["calls"] += 1
    op["est_tokens"] += max(0, int(est_tokens))
    data["total_est_tokens"] = sum(o["est_tokens"] for o in data["ops"].values())
    _save(session, data, env)


def record_plan(session: str, action: str, planned: int, actual: int, env: dict[str, str] | None = None) -> None:
    if planned <= 0 or actual < 0:
        return
    data = _load(session, env)
    data["plans"] = (data.get("plans", []) + [[str(action)[:64], int(planned), int(actual)]])[-_MAX_PLANS:]
    _save(session, data, env)


def calibration(session_or_all: str | None = None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Median actual/planned ratio over this session's plans; uncalibrated below ``MIN_SAMPLES``."""
    plans = _load(session_or_all or "default", env).get("plans", [])
    n = len(plans)
    if n < MIN_SAMPLES:
        return {"calibrated": False, "samples": n, "needed": MIN_SAMPLES, "factor": None,
                "basis": "estimated; too few local samples to calibrate"}
    ratio = statistics.median(a / p for _, p, a in plans if p)
    factor = min(max(ratio, _RATIO_CLAMP[0]), _RATIO_CLAMP[1])
    return {"calibrated": True, "samples": n, "needed": MIN_SAMPLES, "factor": round(factor, 3),
            "basis": "estimated; median served/planned over local plans, not provider usage"}


def status(session: str, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Advisory view for responses and HUD; None when no budget is configured."""
    limit = budget_tokens(env)
    if not limit:
        return None
    data = _load(session, env)
    used = int(data.get("total_est_tokens", 0))
    return {"budget_tokens": limit, "used_est_tokens": used, "remaining_est_tokens": max(0, limit - used),
            "over_budget": used > limit, "blocking": False, "basis": "estimated serialized chars/4, not provider usage",
            "by_operation": {k: dict(v) for k, v in sorted(data["ops"].items(), key=lambda kv: -kv[1]["est_tokens"])[:8]},
            "note": "Advisory only: requested evidence is never withheld."}


def reset(session: str, env: dict[str, str] | None = None) -> None:
    try:
        _path(session, env).unlink()
    except OSError:
        pass
