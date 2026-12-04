"""Anthropic prompt-cache planner (prefix order: tools -> system -> messages).

Places cache breakpoints on a stable prefix, honoring configurable per-model
minimums, breakpoint limit and TTL ordering, and explains reported read/write
usage. Token counts in plans are ESTIMATES; only response ``usage`` is measured.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ._common import cache_honesty_note, canonical_json, digest, estimate_tokens, find_volatile, first_int, sorted_tools

ASSUMPTIONS = {
    "cache_control": "Breakpoint = {'cache_control': {'type': 'ephemeral', 'ttl': '5m'|'1h'}} on a content/tool block. REVALIDATE.",
    "min_tokens": "Model minimums are provider-published and change; default table is EMPTY (unknown) -- pass min_tokens_by_model from current docs.",
    "max_breakpoints": "Default 4 per request (configurable). REVALIDATE.",
    "ttl_order": "Longer-TTL breakpoints must precede shorter-TTL ones (assumed; planner enforces). REVALIDATE.",
    "usage_fields": "cache_creation_input_tokens, cache_read_input_tokens, input_tokens; optional nested cache_creation.{ephemeral_5m,ephemeral_1h}_input_tokens. REVALIDATE.",
    "billing": "Write/read price multipliers are NOT encoded; this module reports token counts only.",
}


@dataclass
class CachePlan:
    request: Dict[str, Any]
    breakpoints: List[str]
    skipped: List[str]
    warnings: List[str]
    fingerprints: List[str]  # per-block prefix chain, for divergence explanation


def _mark(block: Any, ttl: str) -> Any:
    cc: Dict[str, Any] = {"type": "ephemeral"}
    if ttl and ttl != "5m":
        cc["ttl"] = ttl
    block["cache_control"] = cc
    return block


def _blocks(request: Dict[str, Any]) -> List[Any]:
    seq: List[Any] = list(request.get("tools") or [])
    sys_ = request.get("system")
    seq += [sys_] if isinstance(sys_, str) else list(sys_ or [])
    for m in request.get("messages") or []:
        c = m.get("content")
        seq += [{"role": m.get("role"), "text": c}] if isinstance(c, str) else [{"role": m.get("role"), **b} if isinstance(b, dict) else b for b in c or []]
    return seq


def prefix_chain(request: Dict[str, Any]) -> List[str]:
    """Chained digests: element i identifies the prefix up to block i (cache_control stripped)."""
    chain, acc = [], ""
    for b in _blocks(request):
        if isinstance(b, dict):
            b = {k: v for k, v in b.items() if k != "cache_control"}
        acc = digest([acc, b])
        chain.append(acc)
    return chain


def plan_cache(model: str, *, tools: Optional[List[Dict[str, Any]]] = None, system: Any = None,
               stable_messages: Optional[List[Dict[str, Any]]] = None,
               volatile_messages: Optional[List[Dict[str, Any]]] = None,
               min_tokens_by_model: Optional[Dict[str, int]] = None, max_breakpoints: int = 4,
               ttl: str = "5m", system_ttl: Optional[str] = None, sort_tools: bool = True) -> CachePlan:
    """Stable content first, volatile content last; breakpoints at the end of each stable segment."""
    tools_l = sorted_tools(tools or []) if sort_tools else copy.deepcopy(tools or [])
    sys_blocks: Any = [{"type": "text", "text": system}] if isinstance(system, str) else copy.deepcopy(system or [])
    msgs = copy.deepcopy(stable_messages or [])
    warnings: List[str] = []
    for label, val in (("tools", tools_l), ("system", sys_blocks), ("stable_messages", msgs)):
        v = find_volatile(val)
        if v:
            warnings.append("%s contains volatile-looking values (%s): prefix will rarely be reused" % (label, ",".join(v)))
    minimum = (min_tokens_by_model or {}).get(model)
    if minimum is None:
        warnings.append("model minimum unknown for %r: cannot confirm the prefix is cacheable" % model)
    # candidate breakpoints in prefix order, with the TTL each wants
    cands: List[tuple] = []
    if tools_l:
        cands.append(("tools", tools_l[-1], ttl))
    if sys_blocks:
        cands.append(("system", sys_blocks[-1], system_ttl or ttl))
    last_msg_block = None
    if msgs:
        c = msgs[-1].get("content")
        if isinstance(c, str):
            msgs[-1]["content"] = [{"type": "text", "text": c}]
            c = msgs[-1]["content"]
        if c:
            last_msg_block = c[-1]
            cands.append(("stable_messages", last_msg_block, ttl))
    rank = {"1h": 0, "5m": 1}
    ordered_ttls = [rank.get(t, 1) for _, _, t in cands]
    if ordered_ttls != sorted(ordered_ttls):
        warnings.append("TTL order invalid (longer TTL must come first); shorter TTLs raised to the preceding TTL")
        floor = 1
        fixed = []
        for n, b, t in cands:
            r = min(rank.get(t, 1), floor)
            floor = r
            fixed.append((n, b, "1h" if r == 0 else "5m"))
        cands = fixed
    placed: List[str] = []
    skipped: List[str] = []
    cumulative = 0
    seg_tokens = {"tools": estimate_tokens(tools_l) if tools_l else 0,
                  "system": estimate_tokens(sys_blocks) if sys_blocks else 0,
                  "stable_messages": estimate_tokens(msgs) if msgs else 0}
    for i, (name, block, t) in enumerate(cands):
        cumulative += seg_tokens[name]
        last = i == len(cands) - 1
        if len(placed) >= max_breakpoints:
            skipped.append("%s: breakpoint limit" % name)
        elif minimum is not None and cumulative < minimum and not last:
            skipped.append("%s: est %d tokens < minimum %d (merged into later breakpoint)" % (name, cumulative, minimum))
        elif minimum is not None and cumulative < minimum:
            skipped.append("%s: est %d tokens < minimum %d (estimate; no breakpoint placed)" % (name, cumulative, minimum))
        else:
            _mark(block, t); placed.append(name)
    req: Dict[str, Any] = {"model": model}
    if tools_l:
        req["tools"] = tools_l
    if sys_blocks:
        req["system"] = sys_blocks
    req["messages"] = msgs + copy.deepcopy(volatile_messages or [])
    return CachePlan(req, placed, skipped, warnings, prefix_chain(req))


def normalize_usage(raw: Optional[Dict[str, Any]]) -> Dict[str, Optional[int]]:
    nested = (raw or {}).get("cache_creation") if isinstance((raw or {}).get("cache_creation"), dict) else None
    return {
        "input": first_int(raw, "input_tokens"),
        "cache_write": first_int(raw, "cache_creation_input_tokens"),
        "cache_read": first_int(raw, "cache_read_input_tokens"),
        "write_5m": first_int(nested, "ephemeral_5m_input_tokens"),
        "write_1h": first_int(nested, "ephemeral_1h_input_tokens"),
    }


@dataclass
class CacheTracker:
    history: List[Dict[str, Any]] = field(default_factory=list)

    def record(self, plan: CachePlan, usage: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        u = normalize_usage(usage)
        prev = self.history[-1]["chain"] if self.history else None
        div = None
        if prev is not None:
            n = min(len(prev), len(plan.fingerprints))
            div = next((i for i in range(n) if prev[i] != plan.fingerprints[i]), None)
            if div is None and len(prev) != len(plan.fingerprints):
                div = n
        entry = {"usage": u, "chain": list(plan.fingerprints), "first_divergent_block": div,
                 "explanation": self._explain(plan, u, prev, div), "note": cache_honesty_note()}
        self.history.append(entry)
        return entry

    @staticmethod
    def _explain(plan: CachePlan, u: Dict[str, Optional[int]], prev: Optional[List[str]], div: Optional[int]) -> str:
        if u["cache_read"] is None and u["cache_write"] is None:
            return "unknown: usage had no cache fields"
        if (u["cache_read"] or 0) > 0:
            return "read %d tokens from cache (reported)" % u["cache_read"]
        if (u["cache_write"] or 0) > 0:
            return "wrote %d tokens to cache (reported); no read yet" % u["cache_write"]
        if not plan.breakpoints:
            return "no breakpoint placed (%s)" % ("; ".join(plan.skipped) or "none requested")
        if div is not None:
            return "prefix diverged from previous request at block %d: earlier blocks were reusable, later ones were not" % div
        return "no read/write with unchanged prefix: below model minimum, TTL expired, or cache unavailable (not determinable offline)"
