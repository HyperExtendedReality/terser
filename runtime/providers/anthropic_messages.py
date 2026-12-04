"""Anthropic Messages adapter: native tool search + programmatic tool calling.

SDK-free: inject ``transport(request: dict) -> dict`` (the raw Messages response
as a dict). Tool-search / code-execution tool type strings and beta flags are
version-specific, so they are *config* (``ToolConfig``), not hard-coded truths.
Loop control never assumes a fixed stop reason: it keys off the presence of
client ``tool_use`` blocks, and treats an unknown stop reason with no tool use as
"stop" unless listed in ``continue_stop_reasons``.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional

from ._common import authorize_tool

ASSUMPTIONS = {
    "tool_search_type": "Server tool entry type string (default 'tool_search_tool_bm25'); versioned name MUST be set from docs. REVALIDATE.",
    "defer_loading": "Per-tool 'defer_loading': true. REVALIDATE.",
    "programmatic": "Tools opt in with 'allowed_callers' (default ['code_execution']); the code-execution tool entry type is config. REVALIDATE.",
    "caller": "tool_use blocks may carry 'caller' and responses a 'container' with 'id' that must be passed back as request 'container'. REVALIDATE.",
    "blocks": "Assistant content may include server_tool_use / tool_search_tool_result / tool_reference blocks that must be echoed back verbatim. REVALIDATE names.",
    "stop_reasons": "Stop-reason vocabulary is API-version specific; default continue set {'tool_use','pause_turn'} is configurable and NOT authoritative.",
    "beta_headers": "Any beta header is passed through request['betas'] by the caller; none is added here.",
}


@dataclass
class ToolConfig:
    tool_search_type: str = "tool_search_tool_bm25"
    tool_search_name: str = "tool_search_tool_bm25"
    code_execution_type: str = "code_execution"
    code_execution_name: str = "code_execution"
    allowed_callers: tuple = ("code_execution",)
    continue_stop_reasons: tuple = ("tool_use", "pause_turn")
    max_turns: int = 12
    max_pause_continuations: int = 3


def build_tools(tools: List[Dict[str, Any]], mode: str, cfg: Optional[ToolConfig] = None, *,
                always_loaded: Iterable[str] = (), programmatic: Iterable[str] = (),
                proxy_tools: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """FULL tool definitions are kept in every request; deferral is a flag, not omission.

    mode: native | proxy | eager. ``programmatic`` names get ``allowed_callers`` (native only).
    """
    cfg = cfg or ToolConfig()
    if mode == "eager":
        return copy.deepcopy(tools)
    if mode == "proxy":
        return copy.deepcopy(proxy_tools or [])
    if mode != "native":
        raise ValueError("unknown mode %r" % mode)
    keep, prog = set(always_loaded), set(programmatic)
    out: List[Dict[str, Any]] = [{"type": cfg.tool_search_type, "name": cfg.tool_search_name}]
    if prog:
        out.append({"type": cfg.code_execution_type, "name": cfg.code_execution_name})
    for t in tools:
        d = copy.deepcopy(t)
        if d.get("name") not in keep:
            d["defer_loading"] = True
        if d.get("name") in prog:
            d["allowed_callers"] = list(cfg.allowed_callers)
        out.append(d)
    return out


@dataclass
class LoopState:
    """Response-loop state preserved across turns."""
    messages: List[Dict[str, Any]] = field(default_factory=list)
    container_id: Optional[str] = None
    turns: int = 0
    pause_continuations: int = 0
    denied: List[str] = field(default_factory=list)
    usage: List[Dict[str, Any]] = field(default_factory=list)
    callers: Dict[str, Any] = field(default_factory=dict)  # tool_use id -> caller


def client_tool_uses(response: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Client-executed calls only (type tool_use); server_tool_use blocks run server-side."""
    return [b for b in response.get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use"]


def next_request(state: LoopState, base: Dict[str, Any]) -> Dict[str, Any]:
    req = copy.deepcopy(base)
    req["messages"] = copy.deepcopy(state.messages)
    if state.container_id:
        req["container"] = state.container_id
    return req


def step(state: LoopState, response: Dict[str, Any], executor: Callable[[Dict[str, Any]], Any], *,
         cfg: Optional[ToolConfig] = None, annotations: Optional[Dict[str, Dict[str, Any]]] = None,
         policy: Optional[Callable[..., Any]] = None) -> str:
    """Absorb one response; returns 'continue' or 'done'. Assistant content is echoed verbatim."""
    cfg = cfg or ToolConfig()
    state.turns += 1
    if isinstance(response.get("usage"), dict):
        state.usage.append(dict(response["usage"]))
    cont = response.get("container")
    if isinstance(cont, dict) and cont.get("id"):
        state.container_id = cont["id"]
    content = response.get("content") or []
    state.messages.append({"role": "assistant", "content": copy.deepcopy(content)})
    uses = client_tool_uses(response)
    if uses:
        results = []
        for u in uses:
            name = u.get("name", "")
            if u.get("caller") is not None:
                state.callers[u.get("id")] = u["caller"]
            verdict = authorize_tool(name, (annotations or {}).get(name), u.get("input"), policy)
            if verdict["allowed"]:
                try:
                    out, err = executor(u), False
                except Exception as exc:
                    out, err = "tool error: %s" % type(exc).__name__, True
            else:
                state.denied.append(name)
                out, err = "denied: " + verdict["reason"], True
            block = {"type": "tool_result", "tool_use_id": u.get("id"),
                     "content": out if isinstance(out, (str, list)) else str(out)}
            if err:
                block["is_error"] = True
            results.append(block)
        state.messages.append({"role": "user", "content": results})
        return "continue"
    sr = response.get("stop_reason")
    if sr in cfg.continue_stop_reasons and sr != "tool_use" and state.pause_continuations < cfg.max_pause_continuations:
        state.pause_continuations += 1  # e.g. paused server-tool turn: resend, no new user content
        return "continue"
    return "done"


def run_loop(transport: Callable[[Dict[str, Any]], Dict[str, Any]], base_request: Dict[str, Any],
             executor: Callable[[Dict[str, Any]], Any], *, cfg: Optional[ToolConfig] = None,
             annotations: Optional[Dict[str, Dict[str, Any]]] = None,
             policy: Optional[Callable[..., Any]] = None) -> LoopState:
    cfg = cfg or ToolConfig()
    state = LoopState(messages=copy.deepcopy(base_request.get("messages", [])))
    while state.turns < cfg.max_turns:
        resp = transport(next_request(state, base_request))
        if step(state, resp, executor, cfg=cfg, annotations=annotations, policy=policy) == "done":
            break
    return state


def total_reported_usage(state: LoopState) -> Dict[str, Optional[int]]:
    out: Dict[str, Optional[int]] = {}
    for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        vals = [u[k] for u in state.usage if isinstance(u.get(k), int)]
        out[k] = sum(vals) if vals else None
    return out
