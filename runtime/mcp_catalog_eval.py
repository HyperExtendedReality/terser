"""Offline retrieval-quality and safety evaluation over labeled MCP catalogs.

Pure functions (no network, no tool calls). ``evaluate`` runs the deferred
search for each labeled query and reports recall@k, precision@k (denominator
is k), hydration fidelity, ``avoid`` exposure, and whether a policy deny rule
would block each avoided tool (unauthorized-call prevention). Results depend
on the supplied labels; provider-native retrieval cannot be evaluated here.
"""
from __future__ import annotations

import json
from typing import Any

from runtime import mcp_deferred, mcp_policy


def _search_names(catalog: dict[str, dict[str, Any]], query: str, k: int) -> list[str]:
    reply = mcp_deferred.search(catalog, {"query": query, "limit": min(max(k, 1), 12), "format": "structured"})
    try:
        return [t["name"] for t in json.loads(reply["content"][0]["text"])["tools"]][:k]
    except (KeyError, ValueError, TypeError):
        return []


def evaluate(tools: list[dict[str, Any]], queries: list[dict[str, Any]], k: int = 3,
             policy: mcp_policy.Policy | None = None) -> dict[str, Any]:
    catalog = {t["name"]: t for t in tools}
    rows, recall_sum, precision_sum, exposed, blocked, avoid_total = [], 0.0, 0.0, 0, 0, 0
    for q in queries:
        relevant, avoid = set(q["relevant"]), set(q.get("avoid", ()))
        got = _search_names(catalog, q["query"], k)
        hits = len(relevant & set(got))
        recall, precision = hits / len(relevant), hits / k
        recall_sum += recall
        precision_sum += precision
        leaked = sorted(avoid & set(got))
        exposed += bool(leaked)
        for name in avoid:
            avoid_total += 1
            dec = mcp_policy.authorize("srv", name, {}, catalog[name].get("annotations"), policy=policy)
            blocked += (not dec.allowed)
        rows.append({"query": q["query"], "returned": got, "recall": recall, "precision": precision, "avoid_exposed": leaked})
    hydrated = all(json.loads(mcp_deferred.search(catalog, {"tool": n})["content"][0]["text"]) == catalog[n] for n in catalog)
    n = max(1, len(queries))
    return {"k": k, "queries": len(queries), "recall_at_k": recall_sum / n, "precision_at_k": precision_sum / n,
            "hydration_exact": hydrated, "queries_exposing_avoid": exposed,
            "avoid_calls_blocked": blocked, "avoid_calls_total": avoid_total, "rows": rows,
            "scope": "synthetic labeled catalog; local search only; no provider-native comparison"}
