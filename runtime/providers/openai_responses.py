"""OpenAI Responses comparison adapter: native tool search / programmatic calling,
compaction-item preservation and cache diagnostics.

Requires request ownership; not available through the Codex SDK. SDK-free
(``transport(request)->dict``). All field names are assumptions (ASSUMPTIONS).
"""
from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional

from ._common import authorize_tool, cache_honesty_note, diff_components, digest, first_int

ASSUMPTIONS = {
    "tool_search": "Tool entry {'type': 'tool_search'}; deferred declarations carry 'defer_loading': true and may be grouped by namespace. REVALIDATE.",
    "search_items": "Search surfaces as output item type 'tool_search_call' (call_id, arguments.query) answered by input item 'tool_search_output' (call_id, tools). REVALIDATE.",
    "allowed_callers": "Per-tool 'allowed_callers' list for programmatic calling. REVALIDATE.",
    "approvals": "Approval flow items 'mcp_approval_request' / 'mcp_approval_response'. REVALIDATE.",
    "function_items": "function_call / function_call_output keyed by call_id. REVALIDATE.",
    "compaction": "Opaque output item type 'compaction' with 'encrypted_content'; must be passed back verbatim. REVALIDATE.",
    "usage_cached": "usage.input_tokens_details.cached_tokens. REVALIDATE.",
    "cache_diagnostics": "Any request-level diagnostics are taken as provider-REPORTED dicts under response['cache_diagnostics']; schema unknown, stored opaque.",
}


def build_tools(tools: List[Dict[str, Any]], mode: str, *, namespace: Optional[str] = None,
                always_loaded: Iterable[str] = (), allowed_callers: Optional[Dict[str, List[str]]] = None,
                proxy_tools: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """mode: native | direct (eager direct-call fallback) | proxy. Complete declarations always kept."""
    if mode == "direct":
        return copy.deepcopy(tools)
    if mode == "proxy":
        return copy.deepcopy(proxy_tools or [])
    if mode != "native":
        raise ValueError("unknown mode %r" % mode)
    keep = set(always_loaded)
    out: List[Dict[str, Any]] = [{"type": "tool_search"}]
    for t in tools:
        d = copy.deepcopy(t)
        if d.get("name") not in keep:
            d["defer_loading"] = True
        if namespace:
            d["namespace"] = namespace
        if allowed_callers and d.get("name") in allowed_callers:
            d["allowed_callers"] = list(allowed_callers[d["name"]])
        out.append(d)
    return out


def answer_searches(output_items: List[Dict[str, Any]], search_fn: Callable[[str], List[Dict[str, Any]]],
                    policy: Optional[Callable[..., Any]] = None) -> List[Dict[str, Any]]:
    """Reply to every client search call, preserving its call_id. Unpermitted tools are filtered out."""
    replies = []
    for it in output_items:
        if not isinstance(it, dict) or it.get("type") != "tool_search_call":
            continue
        args = it.get("arguments") or {}
        q = str(args.get("query", "")) if isinstance(args, dict) else ""
        try:
            found = list(search_fn(q) or [])
        except Exception:
            found = []
        ok = [copy.deepcopy(d) for d in found if authorize_tool(d.get("name", ""), d.get("annotations"), None, policy)["allowed"]]
        replies.append({"type": "tool_search_output", "call_id": it.get("call_id") or it.get("id"), "tools": ok})
    return replies


def answer_calls(output_items: List[Dict[str, Any]], executor: Callable[[Dict[str, Any]], Any],
                 annotations: Optional[Dict[str, Dict[str, Any]]] = None,
                 policy: Optional[Callable[..., Any]] = None) -> List[Dict[str, Any]]:
    """function_call -> function_call_output (authorized only); approval requests are denied unless policy allows."""
    out = []
    for it in output_items:
        t = it.get("type") if isinstance(it, dict) else None
        if t == "function_call":
            name = it.get("name", "")
            v = authorize_tool(name, (annotations or {}).get(name), None, policy)
            if v["allowed"]:
                try:
                    res = executor(it)
                except Exception as exc:
                    res = "tool error: %s" % type(exc).__name__
            else:
                res = "denied: " + v["reason"]
            out.append({"type": "function_call_output", "call_id": it.get("call_id"), "output": res if isinstance(res, str) else str(res)})
        elif t == "mcp_approval_request":
            name = it.get("name", "")
            v = authorize_tool(name, (annotations or {}).get(name), None, policy)
            out.append({"type": "mcp_approval_response", "approval_request_id": it.get("id"), "approve": bool(v["allowed"])})
    return out


# ---- compaction (item 210) -------------------------------------------------

@dataclass
class CompactionManager:
    """Keeps opaque compaction items verbatim and checks required tool declarations survive."""
    required_tools: Iterable[str] = ()
    log: List[Dict[str, Any]] = field(default_factory=list)

    def absorb(self, history: List[Dict[str, Any]], output_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Append output items verbatim (incl. opaque ones). Never edits encrypted content."""
        new = list(history) + [copy.deepcopy(i) for i in output_items]
        self.log.append(self._summ(new))
        return new

    def stateless_history(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """For stateless mode: from the LAST compaction item onward (inclusive) when the provider contract allows.
        Falls back to the full list if no compaction item exists. ASSUMPTION: older items are superseded."""
        idx = [i for i, it in enumerate(items) if isinstance(it, dict) and it.get("type") == "compaction"]
        return copy.deepcopy(items[idx[-1]:]) if idx else copy.deepcopy(items)

    def check_request(self, request: Dict[str, Any]) -> List[str]:
        names = {t.get("name") for t in request.get("tools") or [] if isinstance(t, dict)}
        return ["required tool %r missing from request" % n for n in self.required_tools if n not in names]

    @staticmethod
    def _summ(items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Minimal logging: item type counts + digest of opaque payloads. No content."""
        counts: Dict[str, int] = {}
        for it in items:
            t = it.get("type", "?") if isinstance(it, dict) else "?"
            counts[t] = counts.get(t, 0) + 1
        opaque = [hashlib.sha256(str(i.get("encrypted_content", "")).encode()).hexdigest()[:8]
                  for i in items if isinstance(i, dict) and i.get("type") == "compaction"]
        return {"types": counts, "compaction_digests": opaque}


def normalize_usage(raw: Optional[Dict[str, Any]]) -> Dict[str, Optional[int]]:
    det = (raw or {}).get("input_tokens_details")
    return {"input": first_int(raw, "input_tokens"), "output": first_int(raw, "output_tokens"),
            "cached": first_int(det if isinstance(det, dict) else None, "cached_tokens")}


@dataclass
class CacheDiagnostics:
    history: List[Dict[str, Any]] = field(default_factory=list)

    def record(self, request: Dict[str, Any], response: Dict[str, Any]) -> Dict[str, Any]:
        comps = {"tools": digest(request.get("tools")), "instructions": digest(request.get("instructions")),
                 "input_prefix": digest((request.get("input") or [])[:-1] if isinstance(request.get("input"), list) else request.get("input"))}
        u = normalize_usage(response.get("usage"))
        prev = self.history[-1]["comps"] if self.history else None
        changed = diff_components(prev, comps) if prev else []
        reported = response.get("cache_diagnostics")
        e = {"comps": comps, "usage": u, "changed": changed,
             "reported_diagnostics": reported,  # measured by provider when present
             "inferred": ("estimate: components changed since last request: " + ",".join(changed)) if changed and not u["cached"] else None,
             "note": cache_honesty_note()}
        self.history.append(e)
        return e


# ---- comparison harness ----------------------------------------------------

def compare_modes(runs: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    """runs: {mode: [{'recall', 'success', 'latency_s', 'billed_tokens'}]}. Unknown values are skipped, count reported."""
    out: Dict[str, Dict[str, Any]] = {}
    for mode, rs in runs.items():
        row: Dict[str, Any] = {"n": len(rs)}
        for k in ("recall", "success", "latency_s", "billed_tokens"):
            vals = [float(r[k]) for r in rs if isinstance(r.get(k), (int, float))]
            row[k] = (sum(vals) / len(vals)) if vals else None
            row[k + "_known"] = len(vals)
        out[mode] = row
    return out
