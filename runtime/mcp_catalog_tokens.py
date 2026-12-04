"""Static token accounting for MCP tool declarations (estimates, not provider usage).

``declaration_cost`` measures what a host injects every turn for the deferred
proxy's public declarations versus eagerly exposing a catalog, and a simple
break-even. All numbers use ``config.estimate_tokens`` and are labelled
estimates; per-call discovery cost (search replies, hydrated schemas) is
reported separately only when the caller supplies sample replies.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from runtime import mcp_deferred
from runtime.config import estimate_tokens

MEASUREMENT = "local text estimate of serialized declarations; not provider usage"


def _tokens(value: Any) -> int:
    return estimate_tokens(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def proxy_declaration_tokens() -> dict[str, int]:
    """Estimated static cost of each tool the deferred proxy exposes."""
    out = {t["name"]: _tokens(t) for t in mcp_deferred.TOOLS}
    out["total"] = sum(out.values())
    return out


def declaration_cost(catalog: Iterable[dict[str, Any]] | None = None,
                     discovery_reply_tokens: int | None = None,
                     expected_calls: int | None = None) -> dict[str, Any]:
    """Compare deferred-proxy declarations with eager declarations of ``catalog``.

    ``break_even_turns`` is None when unknown (no catalog, or deferral costs at
    least as much as eager). Discovery cost per turn is unknown unless given.
    """
    proxy = proxy_declaration_tokens()
    report: dict[str, Any] = {"measurement": MEASUREMENT, "estimate": True,
                              "deferred_proxy_tokens": proxy["total"], "per_tool": {k: v for k, v in proxy.items() if k != "total"}}
    tools = [t for t in (catalog or []) if isinstance(t, dict)]
    if not tools:
        report.update(eager_tokens=None, saving_per_turn=None, break_even_turns=None, tool_count=0)
        return report
    eager = sum(_tokens(t) for t in tools)
    saving = eager - proxy["total"]
    report.update(eager_tokens=eager, tool_count=len(tools), saving_per_turn=saving)
    if discovery_reply_tokens is not None and expected_calls is not None and expected_calls >= 0:
        report["net_saving_per_turn"] = saving - discovery_reply_tokens * expected_calls
        report["discovery_assumption"] = {"reply_tokens": discovery_reply_tokens, "calls_per_turn": expected_calls}
    report["break_even_turns"] = (1 if saving > 0 else None)
    report["note"] = ("declarations are re-sent each turn, so a positive saving applies from the first turn; "
                      "it excludes search replies and hydrated schemas" if saving > 0 else
                      "deferral does not reduce declaration tokens for a catalog this small")
    return report
