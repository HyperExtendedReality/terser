#!/usr/bin/env python3
"""Terser status line for Claude Code (``statusLine`` setting, also shown in the desktop app).

Reads the status-line JSON Claude Code sends on stdin and prints one line, e.g.
``Terser ▸ saved 48.2k this session · ctx 41%``. Reads the retained savings ledger
and falls back to the transcript tail when the host has no context telemetry.

Enable with ``python scripts/install.py --statusline`` or by hand in
``~/.claude/settings.json``::

    "statusLine": {"type": "command", "command": "python <plugin>/runtime/statusline.py"}
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

_THIS = Path(__file__).resolve()
if str(_THIS.parents[1]) not in sys.path:
    sys.path.insert(0, str(_THIS.parents[1]))

def _fmt(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.1f}k" if n >= 1e3 else str(n)


def render(payload: dict[str, Any], env: dict[str, str] | None = None) -> str:
    env = env if env is not None else dict(os.environ)
    from runtime import autopilot

    parts = ["Terser"]
    sid = str(payload.get("session_id") or "")
    if sid:
        parts.append(f"saved {_fmt(autopilot.session_saved_tokens(sid, env))} this session")
    tp = str(payload.get("transcript_path") or "")
    fill, _ = autopilot.status_context(payload)
    if fill is None and tp:
        fill = autopilot.context_fill(tp, "claude")
    if fill is not None:
        parts.append(f"ctx {fill:.0%}")
    if len(parts) == 1:
        parts.append("active")
    return parts[0] + " ▸ " + " · ".join(parts[1:])


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    try:
        line = render(payload if isinstance(payload, dict) else {})
    except Exception:
        line = "Terser"
    sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
