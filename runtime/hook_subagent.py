"""Terser - agent-type-aware subagent briefs (backlog 248).

Full brief for unknown types (safe default), a shorter read-only variant for Explore/Plan style
agents, and no brief for agents that cannot use Read/Bash/MCP tools. If the payload lists tools
(``tools``/``allowed_tools``) and none is Read/Bash/Grep/Glob/MCP, the brief is skipped.
Tool availability of host-defined agent types is otherwise unknown: only configured names are skipped.
"""
from __future__ import annotations

from typing import Any

SKIP_TYPES = frozenset({"browser", "image-generator", "statusline-setup"})
READ_ONLY_TYPES = frozenset({"explore", "plan", "claude-code-guide"})
_USEFUL = ("read", "bash", "powershell", "grep", "glob", "mcp__", "shell")
READ_ONLY_BRIEF = (
    "[Terser Subagent] Read-only: use `terser-index` (`order`/`route`, if available) or ranged reads "
    "(`offset`/`limit`); batch reads; return a concise summary with file paths and line spans."
)


def _names(cfg: dict[str, Any], key: str, default: frozenset) -> frozenset:
    extra = cfg.get(key)
    return frozenset(str(x).lower() for x in extra) if isinstance(extra, (list, tuple)) else default


def brief_for(payload: dict[str, Any], cfg: dict[str, Any], full_brief: str) -> str | None:
    agent = str(payload.get("agent_type") or payload.get("subagent_type") or "").strip().lower()
    if agent in _names(cfg, "subagent_brief_skip_types", SKIP_TYPES):
        return None
    tools = payload.get("tools") or payload.get("allowed_tools")
    if isinstance(tools, (list, tuple)) and tools:
        if not any(any(u in str(t).lower() for u in _USEFUL) for t in tools):
            return None
    if agent in ("explore", "plan"):
        return full  # unified_hook._subagent_brief already selected the read-only variant for these
    if agent in _names(cfg, "subagent_brief_readonly_types", READ_ONLY_TYPES):
        return READ_ONLY_BRIEF
    return full_brief
