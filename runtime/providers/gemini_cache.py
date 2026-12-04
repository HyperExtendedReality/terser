"""Gemini request-prefix and cache planning + invalidation diagnosis.

Pure logic; no network. Provider-reported usage is the only evidence of a cache
hit. A hit lowers price/latency; it does NOT reduce total input tokens, and this
module never reports it that way.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ._common import (cache_honesty_note, canonical_json, diff_components, digest, estimate_tokens,
                      find_volatile, first_int, sorted_tools)

ASSUMPTIONS = {
    "implicit_caching": "Implicit caching is automatic for supported models when a prefix repeats; no request field. REVALIDATE availability per model.",
    "explicit_cache": "Explicit caches are created separately, referenced by name, carry a TTL and may bill storage. REVALIDATE API + fees.",
    "min_tokens": "Minimum cacheable prefix is model-specific; configure via min_tokens (default None = unknown, no claim).",
    "cached_usage_field": "Usage reports cached tokens under USAGE_CACHED_ALIASES. REVALIDATE.",
    "invalidators": "Changing thinking config, output schema, tools, system instruction or ordering is assumed to change the prefix; the diagnosis only reports which component changed, and treats the provider's reported cached tokens as ground truth.",
}
USAGE_CACHED_ALIASES = ("total_cached_tokens", "cached_tokens", "cached_content_token_count")
USAGE_INPUT_ALIASES = ("total_input_tokens", "input_tokens", "prompt_token_count")

# Prefix order: things that change rarely come first.
COMPONENT_ORDER = ("tools", "system", "thinking", "output_schema", "content")


@dataclass
class PrefixPlan:
    components: Dict[str, Any]
    fingerprints: Dict[str, str]
    est_tokens: int  # ESTIMATE
    warnings: List[str]
    meets_min: Optional[bool]  # None == unknown minimum
    ordered_request: Dict[str, Any]


def plan_prefix(*, tools: Optional[List[Dict[str, Any]]] = None, system: Any = None,
                thinking: Any = None, output_schema: Any = None,
                stable_content: Optional[List[Any]] = None, min_tokens: Optional[int] = None,
                sort_tools: bool = True) -> PrefixPlan:
    comps: Dict[str, Any] = {
        "tools": sorted_tools(tools or []) if sort_tools else list(tools or []),
        "system": system,
        "thinking": thinking,
        "output_schema": output_schema,
        "content": list(stable_content or []),
    }
    warnings: List[str] = []
    for name in ("tools", "system", "content"):
        vol = find_volatile(comps[name])
        if vol:
            warnings.append("%s contains volatile-looking values (%s); move them after the stable prefix" % (name, ",".join(vol)))
    fps = {k: digest(comps[k]) for k in COMPONENT_ORDER}
    est = estimate_tokens([comps[k] for k in COMPONENT_ORDER])
    return PrefixPlan(comps, fps, est, warnings,
                      None if min_tokens is None else est >= min_tokens,
                      {k: comps[k] for k in COMPONENT_ORDER if comps[k] not in (None, [], {})})


def normalize_usage(raw: Optional[Dict[str, Any]]) -> Dict[str, Optional[int]]:
    return {"input": first_int(raw, *USAGE_INPUT_ALIASES), "cached": first_int(raw, *USAGE_CACHED_ALIASES)}


@dataclass
class ExplicitCacheHandle:
    name: str
    created_at: float
    ttl_seconds: int
    fingerprints: Dict[str, str] = field(default_factory=dict)

    def expired(self, now: Optional[float] = None) -> bool:
        return (now if now is not None else time.time()) >= self.created_at + self.ttl_seconds

    def usable_for(self, plan: PrefixPlan, now: Optional[float] = None) -> Dict[str, Any]:
        """Explicit caches only help when the prefix is identical and unexpired; otherwise go stateless."""
        if self.expired(now):
            return {"usable": False, "reason": "expired", "fallback": "resend full prefix (stateless)"}
        changed = diff_components(self.fingerprints, plan.fingerprints)
        if changed:
            return {"usable": False, "reason": "prefix changed: " + ",".join(changed), "fallback": "resend full prefix or recreate cache"}
        return {"usable": True, "reason": "fingerprints match", "fallback": None}


@dataclass
class CacheTracker:
    min_tokens: Optional[int] = None
    history: List[Dict[str, Any]] = field(default_factory=list)

    def record(self, plan: PrefixPlan, usage: Optional[Dict[str, Any]], *, store: Optional[bool] = None,
               cache_kind: str = "implicit") -> Dict[str, Any]:
        u = normalize_usage(usage)
        prev = self.history[-1] if self.history else None
        changed = diff_components(prev["fingerprints"], plan.fingerprints) if prev else []
        entry = {"fingerprints": dict(plan.fingerprints), "usage": u, "changed": changed, "kind": cache_kind,
                 "store": store, "est_tokens": plan.est_tokens}
        entry["diagnosis"] = self._diagnose(plan, u, changed, prev, store)
        entry["note"] = cache_honesty_note()
        self.history.append(entry)
        return entry

    def _diagnose(self, plan: PrefixPlan, u: Dict[str, Optional[int]], changed: List[str],
                  prev: Optional[Dict[str, Any]], store: Optional[bool]) -> str:
        cached = u["cached"]
        if cached is None:
            return "unknown: provider reported no cached-token field"
        if cached > 0:
            return "hit: provider reported %d cached tokens (price/latency effect only)" % cached
        if prev is None:
            return "miss: first request in this tracker (cache may still be warming)"
        if changed:
            return "miss, prefix component(s) changed since last request: " + ", ".join(changed)
        if self.min_tokens is not None and plan.est_tokens < self.min_tokens:
            return "miss, estimated prefix (%d, estimate) below configured minimum %d" % (plan.est_tokens, self.min_tokens)
        if store is False:
            return "miss, store=false: no server-side state retained"
        return "miss with unchanged prefix: cause not determinable offline (TTL, eviction, minimum, model support)"


def tool_order_stable(tools_a: List[Dict[str, Any]], tools_b: List[Dict[str, Any]]) -> bool:
    return canonical_json(sorted_tools(tools_a)) == canonical_json(sorted_tools(tools_b))
