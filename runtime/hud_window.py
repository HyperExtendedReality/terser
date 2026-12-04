"""Effective context-window resolution for the HUD context meter.

Claude Code auto-compacts at a user-configurable window: the environment
variable ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` or the ``autoCompactWindow``
setting (also readable from a settings ``env`` block). Valid values lie in
100K-1M tokens and never exceed the model window. When the effective window
cannot be determined the result is ``None`` (unknown), never a guessed number.
A one-launch ``--autocompact`` CLI flag is invisible to Terser; the label says
the source, so users can tell when it may be in play.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any, Mapping

MIN_WINDOW = 100_000
MAX_WINDOW = 1_000_000
ENV_NAME = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
SETTING_NAME = "autoCompactWindow"

SOURCE_ENV = "env CLAUDE_CODE_AUTO_COMPACT_WINDOW"
SOURCE_SETTINGS_ENV = "settings env block"
SOURCE_SETTING = "settings autoCompactWindow"
SOURCE_MODEL = "model window"
SOURCE_UNKNOWN = "unknown"


def _parse(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        return None
    try:
        n = int(str(value).strip().replace("_", "")) if not isinstance(value, (int, float)) else int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n > 0 else None


def settings_files(env: Mapping[str, str] | None = None, cwd: str = "") -> list[Path]:
    """Claude settings files, lowest precedence first (user, project, local)."""
    e = env if env is not None else os.environ
    cfg = (e.get("CLAUDE_CONFIG_DIR") or "").strip()
    base = Path(cfg).expanduser() if cfg else Path.home() / ".claude"
    paths = [base / "settings.json"]
    if cwd:
        paths += [Path(cwd) / ".claude" / "settings.json", Path(cwd) / ".claude" / "settings.local.json"]
    return paths


def _read_settings(paths: list[Path]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    env_block: dict[str, Any] = {}
    for p in paths:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            continue
        if not isinstance(data, dict):
            continue
        if SETTING_NAME in data:
            merged[SETTING_NAME] = data[SETTING_NAME]
        if isinstance(data.get("env"), dict) and ENV_NAME in data["env"]:
            env_block[ENV_NAME] = data["env"][ENV_NAME]
    if env_block:
        merged["env"] = env_block
    return merged


def resolve(model_window: int | None, env: Mapping[str, str] | None = None, cwd: str = "",
            settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return ``{window, source, requested, note}``; ``window`` is None when unknown."""
    e = env if env is not None else os.environ
    st = dict(settings) if settings is not None else _read_settings(settings_files(e, cwd))
    candidates = [
        (SOURCE_ENV, e.get(ENV_NAME)),
        (SOURCE_SETTINGS_ENV, (st.get("env") or {}).get(ENV_NAME) if isinstance(st.get("env"), dict) else None),
        (SOURCE_SETTING, st.get(SETTING_NAME)),
    ]
    mw = model_window if isinstance(model_window, int) and not isinstance(model_window, bool) and model_window > 0 else None
    note = ""
    for source, raw in candidates:
        if raw in (None, ""):
            continue
        n = _parse(raw)
        if n is None or not MIN_WINDOW <= n <= MAX_WINDOW:
            note = f"{source} ignored: value must be an integer within {MIN_WINDOW:,}-{MAX_WINDOW:,}"
            continue
        if mw is None:
            return {"window": None, "source": SOURCE_UNKNOWN, "requested": n,
                    "note": "model window unknown; cannot bound the compact window"}
        if n > mw:
            return {"window": mw, "source": source, "requested": n,
                    "note": f"capped to the model window ({mw:,})"}
        return {"window": n, "source": source, "requested": n, "note": note}
    if mw is None:
        return {"window": None, "source": SOURCE_UNKNOWN, "requested": None, "note": note}
    return {"window": mw, "source": SOURCE_MODEL, "requested": None, "note": note}


def effective_fill(fill_vs_model: float | None, model_window: int | None, resolved: Mapping[str, Any]) -> float | None:
    """Re-express a fill ratio (measured against the model window) against the effective window."""
    window = resolved.get("window")
    if fill_vs_model is None or not window or not model_window:
        return None
    return round(min(1.0, max(0.0, fill_vs_model * model_window / window)), 4)
