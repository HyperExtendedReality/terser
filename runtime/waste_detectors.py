"""Terser - advisory post-hoc waste detectors for the coach (backlog 234).

Pure functions over normalised records; each returns ``None`` below its minimum sample size, else a
finding dict ``{detector, window, sample_size, estimate, message, advisory: True}``. Estimates are
labelled estimates (chars/4 token proxy), never measurements. Model strings are sanitised.
``analytics.py`` (another owner) should call :func:`run_all` and render findings; wiring is not done here.

Records: turns ``{"thinking_tokens": int, "output_tokens": int}``; tool events
``{"tool": str, "input_hash": str, "error": bool}``.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

MIN_TURNS = 8
MIN_EVENTS = 10
_MODEL_RE = re.compile(r"[^A-Za-z0-9._:\-\[\]/]")
_READ_ONLY = {"read", "grep", "glob", "webfetch", "websearch", "ls"}
_WEB = {"websearch", "webfetch"}


def sanitize_model(model: Any) -> str:
    return _MODEL_RE.sub("", str(model or ""))[:64]


def _finding(name: str, window: dict, n: int, estimate: str, message: str) -> dict[str, Any]:
    return {"detector": name, "window": window, "sample_size": n, "estimate": estimate + " (estimate)",
            "message": message, "advisory": True}


def thinking_ratio(turns: list[dict[str, Any]], *, ratio: float = 4.0) -> dict[str, Any] | None:
    rows = [t for t in turns if isinstance(t, dict) and int(t.get("output_tokens") or 0) > 0]
    if len(rows) < MIN_TURNS:
        return None
    think = sum(int(t.get("thinking_tokens") or 0) for t in rows)
    out = sum(int(t.get("output_tokens") or 0) for t in rows)
    if out <= 0 or think / out < ratio:
        return None
    return _finding("thinking_ratio", {"turns": len(rows)}, len(rows), f"{think / out:.1f}x thinking per output token",
                    "Thinking dominates output; consider a lower reasoning effort for routine steps.")


def retry_cascades(events: list[dict[str, Any]], *, min_repeat: int = 3) -> dict[str, Any] | None:
    if len(events) < MIN_EVENTS:
        return None
    errs: dict[str, int] = {}
    for e in events:
        if e.get("error") and e.get("input_hash"):
            errs[e["input_hash"]] = errs.get(e["input_hash"], 0) + 1
    worst = max(errs.values(), default=0)
    streak = best = 0
    for e in events:
        streak = streak + 1 if e.get("error") else 0
        best = max(best, streak)
    if worst < min_repeat and best < min_repeat + 2:
        return None
    return _finding("retry_cascade", {"events": len(events)}, len(events),
                    f"same input failed {worst}x; longest error run {best}",
                    "Repeated failures with identical input or a long error run: diagnose before retrying.")


def web_heavy(events: list[dict[str, Any]], *, share: float = 0.4) -> dict[str, Any] | None:
    if len(events) < MIN_EVENTS:
        return None
    n = sum(1 for e in events if str(e.get("tool", "")).lower() in _WEB)
    if n / len(events) < share:
        return None
    return _finding("web_heavy", {"events": len(events)}, len(events), f"{n / len(events):.0%} of tool calls are web",
                    "Web-heavy main context: delegate research to a subagent so pages stay out of this context.")


def overpowered_model(model: Any, turns: list[dict[str, Any]], events: list[dict[str, Any]]) -> dict[str, Any] | None:
    m = sanitize_model(model)
    if "opus" not in m.lower() or len(turns) < MIN_TURNS or len(events) < MIN_EVENTS:
        return None
    ro = sum(1 for e in events if str(e.get("tool", "")).lower() in _READ_ONLY) / len(events)
    avg_out = sum(int(t.get("output_tokens") or 0) for t in turns) / len(turns)
    if ro < 0.7 or avg_out > 400:
        return None
    return _finding("overpowered_model", {"turns": len(turns), "events": len(events)}, len(events),
                    f"{ro:.0%} read-only calls, avg {avg_out:.0f} output tokens/turn",
                    f"Session on `{m}` looks like lookup work; a smaller model may suffice.")


def run_all(model: Any, turns: list[dict[str, Any]], events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found = [thinking_ratio(turns), retry_cascades(events), web_heavy(events), overpowered_model(model, turns, events)]
    return [f for f in found if f]


def load_claude_transcript(path: str, max_bytes: int = 1_000_000) -> tuple[str, list[dict], list[dict]]:
    """Best-effort ``(model, turns, events)`` from the tail of a Claude JSONL transcript (fail-open)."""
    model, turns, events, results = "", [], [], {}
    try:
        p = Path(path)
        size = p.stat().st_size
        with p.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return model, turns, events
    import hashlib

    for ln in lines:
        try:
            o = json.loads(ln)
        except ValueError:
            continue
        msg = o.get("message") if isinstance(o, dict) else None
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        if msg.get("role") == "assistant":
            model = msg.get("model") or model
            think = sum(len(str(b.get("thinking") or "")) for b in msg["content"] if isinstance(b, dict)) // 4
            out = int((msg.get("usage") or {}).get("output_tokens") or 0)
            turns.append({"thinking_tokens": think, "output_tokens": out})
            for b in msg["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    h = hashlib.sha256(json.dumps(b.get("input"), sort_keys=True, default=str).encode()).hexdigest()[:12]
                    events.append({"tool": b.get("name", ""), "input_hash": h, "error": False, "_id": b.get("id")})
        else:
            for b in msg["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error"):
                    results[b.get("tool_use_id")] = True
    for e in events:
        e["error"] = bool(results.get(e.pop("_id", None)))
    return sanitize_model(model), turns, events


def doctor_summary(env: dict[str, str] | None = None) -> list[str]:
    """Advisory rows for ``doctor``: run the detectors over the newest local Claude transcript tail.

    Read-only and fail-open; no transcript text or paths are emitted, only finding messages (which
    carry window, sample size and an estimate label).
    """
    import os

    try:
        env = env if env is not None else os.environ
        base = Path(env.get("TERSER_CLAUDE_PROJECTS") or (Path(env.get("USERPROFILE") or env.get("HOME") or "~").expanduser() / ".claude" / "projects"))
        newest, newest_mtime = None, 0.0
        for i, p in enumerate(base.glob("*/*.jsonl")):
            if i >= 400:
                break
            try:
                m = p.stat().st_mtime
            except OSError:
                continue
            if m > newest_mtime:
                newest, newest_mtime = p, m
        if newest is None:
            return ["no local transcript found; advisory detectors skipped"]
        model, turns, events = load_claude_transcript(str(newest))
        found = run_all(model, turns, events)
        if not found:
            return [f"no waste signals in the latest session ({len(turns)} turns, {len(events)} tool calls; advisory)"]
        return [f"{f['detector']}: {f['message']} [window={f['window']}, n={f['sample_size']}, {f['estimate']}]" for f in found]
    except Exception:
        return ["advisory detectors failed unexpectedly (ignored)"]
