"""Terser - context-pressure gating of Terser's own injections (backlog 236).

Each injection carries a class:

* ``essential``     loop-guard redirects, safety text, recovery pointers, verification problems. Never shed.
* ``token_saving``  advice that reduces future context use (fill nudges, edit-miss hints). Shed only when
                    fill is known and at or above ``pressure_shed_all_fill`` (default 0.95).
* ``informational`` hints, index-ready notices, anchors. Shed when fill is known and at or above
                    ``pressure_shed_fill`` (default 0.75).

Unknown fill never sheds anything. Shed counts are reported through the raw-reason counters.
"""
from __future__ import annotations

import time
from typing import Any

ESSENTIAL = "essential"
TOKEN_SAVING = "token_saving"
INFORMATIONAL = "informational"
CLASSES = (ESSENTIAL, TOKEN_SAVING, INFORMATIONAL)

DEFAULT_SHED_FILL = 0.75
DEFAULT_SHED_ALL_FILL = 0.95
_FILL_TTL_S = 900.0


def _thresholds(cfg: dict[str, Any] | None) -> tuple[float, float]:
    cfg = cfg or {}
    out = []
    for key, default in (("pressure_shed_fill", DEFAULT_SHED_FILL), ("pressure_shed_all_fill", DEFAULT_SHED_ALL_FILL)):
        try:
            out.append(float(cfg.get(key, default)))
        except (TypeError, ValueError):
            out.append(default)
    return out[0], out[1]


def shed(parts: list[tuple[str, str]], fill: float | None, cfg: dict[str, Any] | None = None) -> tuple[list[str], int]:
    """Filter ``(text, class)`` pairs by fill. Returns ``(kept_texts, shed_count)``.

    Unknown classes are treated as essential (never silently dropped).
    """
    if not parts:
        return [], 0
    if (cfg or {}).get("pressure_gating", True) is False or not isinstance(fill, (int, float)) or not 0.0 <= fill <= 1.0:
        return [text for text, _ in parts], 0
    info_at, all_at = _thresholds(cfg)
    kept: list[str] = []
    dropped = 0
    for text, klass in parts:
        if (klass == INFORMATIONAL and fill >= info_at) or (klass == TOKEN_SAVING and fill >= all_at):
            dropped += 1
            continue
        kept.append(text)
    return kept, dropped


def classify_autopilot(text: str) -> str:
    """Class of an autopilot prompt-context line.

    Fill warnings are the pressure response itself, so they are essential; index notices and intent hints are informational.
    """
    low = (text or "").lower()
    if "context >=" in low or ("context is" in low and "full" in low):
        return ESSENTIAL
    return INFORMATIONAL


def remember_fill(sid: str, fill: float | None, env: dict[str, str], set_flag: Any) -> None:
    """Cache the last measured fill so tool events can gate without re-reading the transcript."""
    if sid and isinstance(fill, (int, float)) and 0.0 <= fill <= 1.0:
        try:
            set_flag(sid, "ctx_fill", env, {"v": round(float(fill), 3), "ts": round(time.time(), 1)})
        except Exception:
            pass


def known_fill(sid: str, env: dict[str, str], get_flag: Any, *, now: float | None = None) -> float | None:
    """Recently measured fill for the session, or None (unknown stays unknown)."""
    try:
        raw = get_flag(sid, "ctx_fill", env)
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    try:
        age = (time.time() if now is None else now) - float(raw.get("ts") or 0.0)
        value = float(raw.get("v"))
    except (TypeError, ValueError):
        return None
    return value if 0.0 <= age <= _FILL_TTL_S and 0.0 <= value <= 1.0 else None
