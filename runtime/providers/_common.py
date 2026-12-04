"""Shared helpers for provider adapters (stdlib only, offline)."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Dict, Iterable, List, Optional

# Unknown stays unknown: usage normalizers return None, never 0, for missing fields.


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()[:16]


def estimate_tokens(value: Any) -> int:
    """Rough ESTIMATE (~4 chars/token). Never present as provider-reported."""
    text = value if isinstance(value, str) else canonical_json(value)
    return max(1, len(text) // 4)


_VOLATILE = [
    ("iso_timestamp", re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?")),
    ("epoch_seconds", re.compile(r"\b1[5-9]\d{8}(\d{3})?\b")),
    ("uuid", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)),
]


def find_volatile(value: Any) -> List[str]:
    """Names of volatile-looking patterns (timestamps, ids) found in ``value``."""
    text = value if isinstance(value, str) else canonical_json(value)
    return [name for name, rx in _VOLATILE if rx.search(text)]


def sorted_tools(tools: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deterministic tool order (by name, then canonical JSON) for stable prefixes."""
    def key(t: Dict[str, Any]) -> tuple:
        name = t.get("name") or (t.get("function") or {}).get("name") or t.get("type") or ""
        return (str(name), canonical_json(t))
    return sorted((dict(t) for t in tools), key=key)


def first_int(raw: Optional[Dict[str, Any]], *names: str) -> Optional[int]:
    if not isinstance(raw, dict):
        return None
    for n in names:
        v = raw.get(n)
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            return v
    return None


def is_write_annotated(annotations: Optional[Dict[str, Any]]) -> bool:
    """MCP default: a tool is assumed able to write unless readOnlyHint is True."""
    ann = annotations or {}
    if ann.get("destructiveHint") is True:
        return True
    return ann.get("readOnlyHint") is not True


def authorize_tool(
    name: str,
    annotations: Optional[Dict[str, Any]] = None,
    arguments: Optional[Dict[str, Any]] = None,
    policy: Optional[Callable[..., Any]] = None,
    allow_writes: Iterable[str] = (),
) -> Dict[str, Any]:
    """Per-tool authorization. Returns ``{"allowed": bool, "reason": str}``.

    Order: injected ``policy`` -> ``runtime.mcp_policy.authorize`` (if the module
    exists; any error denies) -> deny-by-default for write-annotated tools unless
    named in ``allow_writes``. Read-only annotated tools are allowed.
    """
    if policy is None:
        try:
            from runtime import mcp_policy  # type: ignore

            dec = mcp_policy.authorize("provider", name, arguments or {}, annotations or {})
            allowed = bool(getattr(dec, "allowed", False))
            rule = str(getattr(dec, "rule", "") or "")
            reason = "mcp_policy: " + str(getattr(dec, "reason", ""))
            if allowed and not rule.startswith("rule:") and name not in set(allow_writes)                     and is_write_annotated(annotations):
                # no explicit allow rule: keep deny-by-default for write-capable tools
                return {"allowed": False, "reason": "write-capable or unannotated tool: no explicit allow rule"}
            return {"allowed": allowed or name in set(allow_writes), "reason": reason}
        except ImportError:
            pass
        except Exception as exc:  # fail closed
            return {"allowed": False, "reason": "mcp_policy error: %s" % type(exc).__name__}
    else:
        try:
            res = policy(name, annotations or {}, arguments or {}) if _takes3(policy) else policy(name, annotations or {})
        except Exception as exc:  # fail closed
            return {"allowed": False, "reason": "policy error: %s" % type(exc).__name__}
        if isinstance(res, dict):
            return {"allowed": bool(res.get("allowed", res.get("allow", False))), "reason": str(res.get("reason", "injected"))}
        return {"allowed": bool(res), "reason": "injected"}
    if name in set(allow_writes):
        return {"allowed": True, "reason": "explicitly allowed"}
    if is_write_annotated(annotations):
        return {"allowed": False, "reason": "write-capable or unannotated tool denied by default"}
    return {"allowed": True, "reason": "read-only annotation"}


def _takes3(fn: Callable[..., Any]) -> bool:
    try:
        import inspect

        params = [p for p in inspect.signature(fn).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        return len(params) >= 3 or any(
            p.kind == p.VAR_POSITIONAL for p in inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return False


def diff_components(prev: Dict[str, str], cur: Dict[str, str]) -> List[str]:
    return sorted(k for k in set(prev) | set(cur) if prev.get(k) != cur.get(k))


def cache_honesty_note() -> str:
    return ("Cache reads change price/latency, not the count of input tokens sent or "
            "processed; do not report them as reduced total input tokens.")
