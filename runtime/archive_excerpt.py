"""Intent-aware excerpts selected at archive time, with a conservative fallback.

``select_excerpt`` picks a small, source-ordered set of lines from *already
sanitized* output: every status/error/warning/summary line is always kept, plus the
lines (with a little context) that best match the available intent (tool command and
optionally the user's prompt). Anything unreliable (no intent, no hits, ranking error,
empty text) returns ``None`` so the caller falls back to its normal head/tail view.
The excerpt is a view; the complete sanitized output stays recoverable by archive id.
``archive_with_excerpt`` stores first and builds the excerpt from the *stored* text so
redaction and ``<private>`` stripping always apply, and reports archive failure.
"""
from __future__ import annotations

import re
from typing import Any

_SIGNAL_RE = re.compile(
    r"(?i)\b(error|errors|failed|failure|fatal|exception|traceback|panic|warning|warn|denied|"
    r"timeout|timed out|exit code|exited|passed|summary|assert\w*|critical|deprecated)\b|^\s*(?:E\s|FAIL|ERROR|WARN)"
)
_TERM_RE = re.compile(r"[A-Za-z0-9_./:-]{3,}")
_STOP = frozenset("the and for with that this from into what how why when where please can you run use get set show".split())
_MAX_LINE = 240


def _terms(*texts: str) -> list[str]:
    seen: dict[str, None] = {}
    for text in texts:
        for t in _TERM_RE.findall((text or "").lower()):
            if t not in _STOP:
                seen.setdefault(t, None)
    return list(seen)[:24]


def select_excerpt(
    text: str, *, command: str = "", prompt: str = "", max_chars: int = 1500,
    context: int = 1, head_lines: int = 2,
) -> dict[str, Any] | None:
    """Return ``{"text", "lines", "signal_lines", "intent_hits", "omitted_lines"}`` or None."""
    try:
        lines = (text or "").splitlines()
        terms = _terms(command, prompt)
        if not lines or not terms or max_chars < 200:
            return None
        df: dict[str, int] = {}
        lowered = [ln.lower() for ln in lines]
        for t in terms:
            df[t] = sum(1 for ln in lowered if t in ln)
        keep: dict[int, str] = {}  # line index -> reason
        signal = [i for i, ln in enumerate(lines) if _SIGNAL_RE.search(ln)]
        scored = []
        for i, ln in enumerate(lowered):
            score = sum(1.0 / (1 + df[t]) for t in terms if df[t] and t in ln)
            if score > 0:
                scored.append((-score, i))
        if not scored:
            return None  # no intent hits: conservative fallback
        scored.sort()
        for i in signal:
            keep.setdefault(i, "signal")
        for i in range(min(head_lines, len(lines))):
            keep.setdefault(i, "head")
        # Signal lines are mandatory; intent hits fill remaining budget, best first.
        def size() -> int:
            return sum(min(len(lines[i]), _MAX_LINE) + 8 for i in keep)
        if size() > max_chars:
            return None  # cannot honour "keep all signals" within budget -> fall back
        hits = 0
        for _, i in scored:
            add = {j: "intent" if j == i else "context"
                   for j in range(max(0, i - context), min(len(lines), i + context + 1)) if j not in keep}
            trial = size() + sum(min(len(lines[j]), _MAX_LINE) + 8 for j in add)
            if trial > max_chars:
                continue
            keep.update(add)
            hits += 1
        if not hits:
            return None
        out: list[str] = []
        prev = -2
        for i in sorted(keep):
            if prev != -2 and i != prev + 1:
                out.append(f"... [{i - prev - 1} line(s) omitted]")
            ln = lines[i]
            out.append(f"L{i + 1}: " + (ln if len(ln) <= _MAX_LINE else ln[:_MAX_LINE] + " ...[line truncated]"))
            prev = i
        if prev < len(lines) - 1:
            out.append(f"... [{len(lines) - 1 - prev} line(s) omitted]")
        return {"text": "\n".join(out), "lines": len(lines), "signal_lines": len(signal),
                "intent_hits": hits, "omitted_lines": len(lines) - len(keep)}
    except Exception:
        return None


def archive_with_excerpt(
    raw_text: str, *, command: str = "", prompt: str = "", max_chars: int = 1500,
    env: dict[str, str] | None = None, **store_kwargs: Any,
) -> dict[str, Any]:
    """Archive ``raw_text`` and return ``{"archive_id", "excerpt", "fallback"}``.

    ``fallback`` names why no excerpt is offered (``archive_failed``,
    ``no_intent_match``, ``stored_text_unavailable``) so the caller can use its
    default view; it is None when an excerpt is returned.
    """
    from runtime import context_sandbox

    aid = context_sandbox.store_output(raw_text, command=command, env=env, **store_kwargs)
    if not aid:
        return {"archive_id": None, "excerpt": None, "fallback": "archive_failed"}
    stored = context_sandbox.read_stored_output(aid, env=env)
    if stored is None:
        return {"archive_id": aid, "excerpt": None, "fallback": "stored_text_unavailable"}
    ex = select_excerpt(stored, command=command, prompt=prompt, max_chars=max_chars)
    if ex is None:
        return {"archive_id": aid, "excerpt": None, "fallback": "no_intent_match"}
    return {"archive_id": aid, "excerpt": ex, "fallback": None}
