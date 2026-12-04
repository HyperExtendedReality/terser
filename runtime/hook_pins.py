"""Terser - session pins and opt-in pin re-delivery (backlog 261).

Opt-in (``pin_redelivery: true``). Typed ``@terser pin <rule>`` / ``unpin`` lines in prompts become
session pins. Capped, byte-stable pin text is re-sent on the first prompt after compaction and every
``pin_redeliver_every`` (default 20) prompts. Identical pins always render identical bytes so
the prompt-cache prefix is not perturbed by re-ordering. Whether re-delivery improves adherence is
NOT measured here; ``paired_adherence`` summarises a manual A/B you run yourself.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from runtime.config import atomic_write_json, state_home

MAX_PINS = 8
DEFAULT_EVERY = 20
DEFAULT_MAX_CHARS = 400


def _p(sid: str, env: Any) -> Path:
    return state_home(env) / "session-pins" / f"{re.sub(r'[^0-9a-zA-Z_.-]', '_', sid)[:80]}.json"


def _load(sid: str, env: Any) -> dict[str, Any]:
    try:
        d = json.loads(_p(sid, env).read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {"pins": [], "turns": 0, "since": 0}


def accept_prompt(sid: str, prompt: str, *, env: Any = None) -> list[str]:
    """Apply typed pin/unpin lines; returns the active session pins."""
    from runtime import session_brief

    d = _load(sid, env)
    pins = list(d.get("pins") or [])
    for m in session_brief._PIN_CMD_RE.finditer(prompt or ""):
        rule = session_brief._clean_line(m.group(2))
        if not rule:
            continue
        if m.group(1).lower() == "pin" and rule not in pins:
            pins.append(rule)
        elif m.group(1).lower() == "unpin":
            pins = [r for r in pins if r.lower() != rule.lower()]
    d["pins"] = pins[-MAX_PINS:]
    atomic_write_json(_p(sid, env), d)
    return d["pins"]


def render(pins: list[str], max_chars: int = DEFAULT_MAX_CHARS) -> str:
    out, used = [], 0
    for r in pins:
        line = f"- {r}"
        if used + len(line) + 1 > max_chars:
            break
        out.append(line)
        used += len(line) + 1
    return "Pinned rules (re-sent):\n" + "\n".join(out) if out else ""


def redeliver(sid: str, workspace: str, cfg: dict[str, Any], *, post_compact: bool = False,
              env: Any = None) -> str:
    """Pin text to inject on this prompt, or ''. Counts the prompt either way."""
    if not sid or not cfg.get("pin_redelivery", False):
        return ""
    from runtime import session_brief

    d = _load(sid, env)
    d["turns"] = int(d.get("turns") or 0) + 1
    d["since"] = int(d.get("since") or 0) + 1
    every = max(2, int(cfg.get("pin_redeliver_every", DEFAULT_EVERY)))
    due = post_compact or d["since"] >= every
    text = ""
    if due:
        pins = list(session_brief._load_workspace_pins(workspace))
        pins += [p for p in d.get("pins") or [] if p not in pins]
        text = render(pins, int(cfg.get("pin_redeliver_max_chars", DEFAULT_MAX_CHARS)))
        if text:
            d["since"] = 0
    atomic_write_json(_p(sid, env), d)
    return text


def paired_adherence(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarise a manual paired experiment: rows ``{"arm": "redeliver"|"control", "followed": bool}``."""
    arms: dict[str, list[bool]] = {"redeliver": [], "control": []}
    for r in results:
        if r.get("arm") in arms:
            arms[r["arm"]].append(bool(r.get("followed")))
    rate = {k: (sum(v) / len(v) if v else None) for k, v in arms.items()}
    return {"n": {k: len(v) for k, v in arms.items()}, "rate": rate,
            "note": "small samples are not evidence; adherence benefit is unmeasured by default"}
