"""Hook I/O protocol, host detection, and session/workspace helpers for Terser.

Extracted from :mod:`runtime.unified_hook` to keep hook transport/normalization
decoupled from per-event dispatch logic. All symbols are re-exported by
``runtime.unified_hook`` for backward compatibility.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any

_STDIN_MAX_BYTES = 5 * 1024 * 1024  # 5 MB safety cap


def _enforce_utf8() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _parse_payload_bytes(raw: bytes) -> dict[str, Any]:
    try:
        if not raw or len(raw) > _STDIN_MAX_BYTES:
            return {}
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_stdin_json() -> dict[str, Any]:
    """Read a JSON object from stdin, returning immediately once complete without hanging on EOF."""
    try:
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            chunks: list[bytes] = []
            total = 0
            reader = getattr(buf, "read1", None)
            while total <= _STDIN_MAX_BYTES:
                part = reader(65536) if callable(reader) else buf.read(_STDIN_MAX_BYTES + 1)
                if not part:
                    break
                chunks.append(part)
                total += len(part)
                if total > _STDIN_MAX_BYTES:
                    return {}
                raw = b"".join(chunks)
                if b"}" in raw:
                    parsed = _parse_payload_bytes(raw)
                    if parsed or raw.strip() == b"{}":
                        return parsed
            return _parse_payload_bytes(b"".join(chunks)) if chunks else {}

        text_chunks: list[str] = []
        total_chars = 0
        while total_chars <= _STDIN_MAX_BYTES:
            line = sys.stdin.readline(_STDIN_MAX_BYTES + 1)
            if not line:
                break
            text_chunks.append(line)
            total_chars += len(line)
            if total_chars > _STDIN_MAX_BYTES:
                return {}
            joined = "".join(text_chunks)
            if "}" in joined:
                try:
                    data = json.loads(joined)
                    if isinstance(data, dict):
                        return data
                except ValueError:
                    pass
        joined = "".join(text_chunks)
        if not joined or len(joined) > _STDIN_MAX_BYTES:
            return {}
        data = json.loads(joined)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _detect_host(payload: dict[str, Any], env: dict[str, str], hint: str | None) -> str:
    if hint in ("antigravity", "claude", "codex"):
        return hint
    if payload.get("conversationId") or payload.get("conversation_id") or "toolCall" in payload or "workspacePaths" in payload:
        return "antigravity"
    tp = str(payload.get("transcript_path") or "").replace("\\", "/")
    if "turn_id" in payload or "/.codex/" in tp or tp.rsplit("/", 1)[-1].startswith("rollout-"):
        return "codex"
    if env.get("ANTIGRAVITY_AGENT") == "1" or env.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"
    if env.get("CODEX_THREAD_ID") or env.get("CODEX_HOME"):
        return "codex"
    return "claude"


def _sanitize_sid_part(raw: str) -> str:
    return "".join(c if (c.isascii() and (c.isalnum() or c in "_.-")) else "_" for c in raw)


def _session_id(payload: dict[str, Any], host: str) -> str:
    if host == "antigravity":
        base = str(payload.get("conversationId") or payload.get("conversation_id") or "").strip()
    else:
        base = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
    agent = ""
    for key in ("agent_id", "subagent_id", "agentId"):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            agent = v.strip()
            break
    if base and agent and agent != base:
        b = _sanitize_sid_part(base)
        a = _sanitize_sid_part(agent)
        composed = f"{b}--{a}"
        if len(composed) > 78:
            composed = f"{b[:44]}--{a[:32]}"
        return composed
    return base


def _workspace(payload: dict[str, Any], env: dict[str, str]) -> str:
    ws = payload.get("workspacePaths")
    if isinstance(ws, list):
        for item in ws:
            if isinstance(item, str) and item.strip():
                return item.strip()
    for k in ("cwd",):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return env.get("CLAUDE_PROJECT_DIR") or os.getcwd()
