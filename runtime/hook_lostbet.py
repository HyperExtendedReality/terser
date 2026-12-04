"""Terser - per-session "lost bet" record for compressed shell output (backlog 233).

When Terser replaces a command's output and the agent runs the *same command again* soon after
with no edit in between, the replacement evidently did not satisfy it. The next output is then
served raw (no replacement) and the command stays raw until PreCompact/clear, or an edit counts
as progress. Only a SHA-256 fingerprint of the whitespace-normalised command is stored - never
command text. Redaction is unaffected: serving raw means Terser does not rewrite the output, and
recovery archives are redacted at write time as before.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from runtime.config import atomic_write_json, state_home

DEFAULT_WINDOW_S = 300.0
_MAX_ENTRIES = 128
_SID_RE = re.compile(r"[^0-9a-zA-Z_.-]")
_CD_PREFIX = re.compile(r"^\s*cd\s+(?:\"[^\"]+\"|'[^']+'|\S+)\s*(?:&&|;)\s*")


def fingerprint(command: str, workspace: str = "") -> str:
    norm = " ".join(_CD_PREFIX.sub("", str(command or "")).split())
    return hashlib.sha256(f"{workspace}\0{norm}".encode("utf-8", errors="replace")).hexdigest()[:20]


def _path(sid: str, env: dict[str, str] | None) -> Path:
    return state_home(env) / "lostbet" / f"{_SID_RE.sub('_', sid)[:80]}.json"


def _load(sid: str, env: dict[str, str] | None) -> dict[str, Any]:
    try:
        data = json.loads(_path(sid, env).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("cmds", {})
            data.setdefault("edit_seq", 0)
            return data
    except (OSError, ValueError):
        pass
    return {"cmds": {}, "edit_seq": 0}


def _save(sid: str, data: dict[str, Any], env: dict[str, str] | None) -> None:
    cmds = data.get("cmds")
    if isinstance(cmds, dict) and len(cmds) > _MAX_ENTRIES:
        keep = sorted(cmds.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True)[:_MAX_ENTRIES]
        data["cmds"] = dict(keep)
    atomic_write_json(_path(sid, env), data)


def note_edit(sid: str, env: dict[str, str] | None = None) -> None:
    """An edit happened: a later re-run is progress, not a lost bet."""
    if not sid:
        return
    data = _load(sid, env)
    data["edit_seq"] = int(data.get("edit_seq") or 0) + 1
    _save(sid, data, env)


def should_serve_raw(sid: str, command: str, *, workspace: str = "", cfg: dict[str, Any] | None = None,
                     env: dict[str, str] | None = None, now: float | None = None) -> bool:
    """True when this run is a quick re-run of a command Terser already replaced (a lost bet).

    Marks the command lost so later runs also stay raw until :func:`clear` or an edit.
    """
    cfg = cfg or {}
    if not sid or not command or cfg.get("lost_bet_backoff", True) is False:
        return False
    now = time.time() if now is None else now
    window = float(cfg.get("lost_bet_window_s", DEFAULT_WINDOW_S))
    data = _load(sid, env)
    entry = data["cmds"].get(fingerprint(command, workspace))
    if not isinstance(entry, dict):
        return False
    if int(entry.get("edit_seq") or 0) != int(data.get("edit_seq") or 0):
        data["cmds"].pop(fingerprint(command, workspace), None)  # edit in between: progress
        _save(sid, data, env)
        return False
    if entry.get("lost"):
        return True
    if now - float(entry.get("ts") or 0.0) <= window:
        entry["lost"] = True
        entry["lost_ts"] = now
        _save(sid, data, env)
        return True
    return False


def note_replaced(sid: str, command: str, *, workspace: str = "", env: dict[str, str] | None = None,
                  now: float | None = None) -> None:
    if not sid or not command:
        return
    data = _load(sid, env)
    data["cmds"][fingerprint(command, workspace)] = {
        "ts": time.time() if now is None else now,
        "edit_seq": int(data.get("edit_seq") or 0),
    }
    _save(sid, data, env)


def clear(sid: str, env: dict[str, str] | None = None) -> None:
    """Forget every bet (PreCompact, /clear, new session): context was reset."""
    if not sid:
        return
    try:
        _path(sid, env).unlink(missing_ok=True)
    except OSError:
        pass


def stats(sid: str, env: dict[str, str] | None = None) -> dict[str, int]:
    data = _load(sid, env)
    cmds = [v for v in data["cmds"].values() if isinstance(v, dict)]
    return {"tracked": len(cmds), "lost": sum(1 for v in cmds if v.get("lost"))}
