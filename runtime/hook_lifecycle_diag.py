"""Terser - diagnostics for the vendored pruning/fold lifecycle per host (backlog 181).

Reports which lifecycle events Terser's hook config registers for each host, whether the vendored
fold/toolprune entry points exist, and stale background-fold leases. A registered event proves only
that the host *is configured* to call us; it does not prove the host calls it (that needs a live host).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from runtime.config import state_home

_ROOT = Path(__file__).resolve().parent.parent
_NEEDED = {"claude": ("SessionStart", "Stop", "PreCompact", "SessionEnd", "SubagentStop")}


def configured_events(root: Path | None = None) -> dict[str, list[str]]:
    try:
        d = json.loads(((root or _ROOT) / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        return {"claude": sorted((d.get("hooks") or d).keys())}
    except (OSError, ValueError):
        return {"claude": []}


def stale_leases(env: Any = None, max_age_s: float = 3600.0, now: float | None = None) -> list[str]:
    out = []
    now = time.time() if now is None else now
    try:
        for p in state_home(env).glob("*lease*"):
            if now - p.stat().st_mtime > max_age_s:
                out.append(p.name)
    except OSError:
        pass
    return out


def diagnose(env: Any = None, root: Path | None = None) -> dict[str, Any]:
    root = root or _ROOT
    events = configured_events(root)
    rows = []
    for host, need in _NEEDED.items():
        missing = [e for e in need if e not in events.get(host, [])]
        rows.append({"host": host, "missing_events": missing, "status": "warn" if missing else "configured"})
    vendored = {name: (root / rel).is_file() for name, rel in
                (("fold", "vendor/tokeneconomizer/plugin/fold.py"), ("toolprune_codex", "vendor/tokeneconomizer/toolprune/codex.py"))}
    return {"hosts": rows, "vendored_present": vendored, "stale_leases": stale_leases(env),
            "caveat": "configured != invoked: host invocation is unverified without a live host session"}
