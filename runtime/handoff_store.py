"""Persistence and wiring helpers for ``handoff_schema`` records (advisory, local-only).

SubagentStop hooks append one normalized record to ``<state>/handoffs.jsonl`` (bounded, rotated).
Token usage keeps its provenance: counts read from a host transcript are ``provider``; when no
transcript usage exists the result text is estimated and marked ``estimate``; otherwise ``unknown``.
Nothing here messages another host or enforces a budget.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from runtime import handoff_schema

FILE_NAME = "handoffs.jsonl"
MAX_BYTES = 512 * 1024
KEEP_LINES = 400
_TRANSCRIPT_MAX = 4 * 1024 * 1024
_TRUTHY = {"1", "true", "yes", "on"}


def detect_lane(payload: dict[str, Any], env: dict[str, str] | None = None) -> str | None:
    """Worker-lane label or None for the primary lane. Mirrors native ``session_cache::detect_lane``."""
    e = env if env is not None else os.environ
    if str(e.get("TERSER_WORKER_LANE", "")).strip().lower() in _TRUTHY:
        return "env:TERSER_WORKER_LANE"
    for key in ("agent_id", "agent_type"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return f"payload:{key}"
    return None


def path(env: dict[str, str] | None = None) -> Path:
    from runtime.config import state_home

    return state_home(env) / FILE_NAME


def provider_usage_from_transcript(transcript: str, max_bytes: int = _TRANSCRIPT_MAX) -> dict[str, Any] | None:
    """Sum ``message.usage`` over assistant records (deduplicated by message id). None if absent."""
    try:
        p = Path(transcript)
        if not transcript or not p.is_file() or p.stat().st_size > max_bytes:
            return None
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    seen: dict[str, dict[str, int]] = {}
    for n, line in enumerate(text.splitlines()):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        msg = rec.get("message") if isinstance(rec, dict) else None
        use = msg.get("usage") if isinstance(msg, dict) else None
        if not isinstance(use, dict):
            continue
        key = str(msg.get("id") or f"line{n}")
        seen[key] = {k: int(use[k]) for k in (
            "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            if isinstance(use.get(k), int) and not isinstance(use.get(k), bool) and use[k] >= 0}
    if not seen:
        return None
    tot = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
    for u in seen.values():
        tot["input_tokens"] += u.get("input_tokens", 0)
        tot["output_tokens"] += u.get("output_tokens", 0)
        tot["cache_read_tokens"] += u.get("cache_read_input_tokens", 0)
        tot["cache_write_tokens"] += u.get("cache_creation_input_tokens", 0)
    return dict(tot, source="provider")


def _usage_for(result: str, transcript: str, model: str) -> dict[str, Any]:
    used = provider_usage_from_transcript(transcript)
    if used:
        return used
    if result:
        try:
            from runtime import token_estimator

            est = token_estimator.estimate_batch_detailed([result], model or None, token_estimator.load_table())[0]
            return {"output_tokens": int(est["tokens"]), "source": "estimate"}
        except Exception:
            pass
    return {}


def _append(record: dict[str, Any], env: dict[str, str] | None) -> None:
    p = path(env)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    try:
        if p.stat().st_size > MAX_BYTES:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-KEEP_LINES:]
            tmp = p.with_suffix(".tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.replace(tmp, p)
    except OSError:
        pass


def record_subagent_stop(host: str, payload: dict[str, Any], workspace: str, *, parent_known: bool,
                         env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Build and persist the handoff record for a finished subagent. None when there is no agent id."""
    agent_id = payload.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id.strip():
        return None
    parent = str(payload.get("session_id") or "") or None
    result = str(payload.get("last_assistant_message") or "")
    usage_text = result
    # Persist only a private-stripped, redacted result; strict mode drops it entirely.
    from runtime.redaction import blocks_sensitive_persistence, redact, strip_private_regions
    result = redact(strip_private_regions(result))[:2000]
    if blocks_sensitive_persistence(usage_text, env=env):
        result = ""
    transcript = str(payload.get("agent_transcript_path") or "")
    raw = {
        "task_id": agent_id, "worker_id": agent_id, "scope": str(payload.get("agent_type") or ""),
        "workspace": workspace, "parent_id": parent, "host": host, "result": result or None,
        "usage": _usage_for(usage_text[:2000], transcript, str(payload.get("model") or "")),
    }
    rec = handoff_schema.build(raw, known_ids={parent} if parent and parent_known else set())
    rec["ts"] = round(time.time(), 1)
    _append(rec, env)
    return rec


def load(*, since: float = 0.0, host: str | None = None, env: dict[str, str] | None = None) -> list[dict[str, Any]]:
    p = path(env)
    if not p.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and float(rec.get("ts") or 0) >= since and (host in (None, "all") or rec.get("host") == host):
            out.append(rec)
    return out


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts plus usage totals with provider and estimated tokens kept apart."""
    return {"count": len(records), "incomplete_links": sum(r.get("parent_link") == "incomplete" for r in records),
            "usage": handoff_schema.sum_usage(records)}
