"""Capability-aware MCP exposure mode selection (pure; no I/O).

Chooses among ``native`` (host/provider tool search), ``deferred-proxy``
(Terser's local search/call proxy) and ``eager`` (every tool exposed
individually). The deferred proxy approves upstream tools at wrapper level, so
it is only chosen when per-tool authorization is preserved by Terser's policy
(``mcp_policy``) or the user explicitly accepted wrapper-level approval.
Unknown capabilities (``None``/missing) are treated as unavailable and reported
as such; they are never assumed true. Selection never silently drops per-tool
approval: when it cannot be kept, the result is ``eager`` with the reason.
"""
from __future__ import annotations

from typing import Any, Mapping

NATIVE, DEFERRED, EAGER = "native", "deferred-proxy", "eager"
SMALL_CATALOG_TOKENS = 3000


def _flag(caps: Mapping[str, Any], key: str) -> bool | None:
    value = caps.get(key)
    return value if isinstance(value, bool) else None


def select_mode(capabilities: Mapping[str, Any] | None, *, requested: str | None = None) -> dict[str, Any]:
    """Return ``{mode, reason, fallbacks, per_tool_approval, unknown}``.

    Recognized capability keys: ``native_tool_search``, ``native_preserves_approval``,
    ``host_per_tool_approval`` (host approves each upstream tool even via wrapper? normally False),
    ``policy_enforced`` (Terser mcp_policy active), ``accept_wrapper_approval`` (user opt-in),
    ``supports_list_changed``, ``tool_count`` (int), ``catalog_tokens`` (int).
    """
    caps: Mapping[str, Any] = capabilities if isinstance(capabilities, Mapping) else {}
    unknown = sorted(k for k in ("native_tool_search", "policy_enforced", "accept_wrapper_approval")
                     if _flag(caps, k) is None)
    fallbacks: list[dict[str, str]] = []
    tokens = caps.get("catalog_tokens")
    small = isinstance(tokens, int) and not isinstance(tokens, bool) and tokens < SMALL_CATALOG_TOKENS

    def done(mode: str, reason: str, approval: str) -> dict[str, Any]:
        return {"mode": mode, "reason": reason, "fallbacks": fallbacks, "per_tool_approval": approval,
                "unknown_capabilities": unknown, "requested": requested}

    if requested == EAGER:
        return done(EAGER, "eager mode requested", "host")
    if requested in (NATIVE, DEFERRED) or requested is None:
        if _flag(caps, "native_tool_search") is True and _flag(caps, "native_preserves_approval") is True and not small:
            return done(NATIVE, "host-native retrieval available and preserves per-tool approval", "host")
        if _flag(caps, "native_tool_search") is True and requested != DEFERRED:
            fallbacks.append({"mode": NATIVE, "reason": "native retrieval does not preserve per-tool approval or catalog is small"
                              if _flag(caps, "native_preserves_approval") is not True else "catalog is small"})
        elif _flag(caps, "native_tool_search") is not True:
            fallbacks.append({"mode": NATIVE, "reason": "native tool search unavailable" if _flag(caps, "native_tool_search") is False
                              else "native tool search capability unknown"})
    if small:
        fallbacks.append({"mode": DEFERRED, "reason": "catalog too small for deferral to save tokens"})
        return done(EAGER, "catalog is small; eager declarations are cheaper than discovery round trips", "host")
    approval_ok = _flag(caps, "policy_enforced") is True
    opted_in = _flag(caps, "accept_wrapper_approval") is True
    if approval_ok or opted_in:
        return done(DEFERRED, "local deferred proxy with Terser per-tool policy" if approval_ok
                    else "local deferred proxy; user accepted wrapper-level approval",
                    "policy" if approval_ok else "wrapper-only")
    fallbacks.append({"mode": DEFERRED, "reason": "would replace per-tool approval with wrapper-level approval; "
                      "enable an mcp_policy mode or accept_wrapper_approval"})
    return done(EAGER, "per-tool approval cannot be preserved in deferred mode", "host")


def diagnostics(capabilities: Mapping[str, Any] | None, *, requested: str | None = None) -> dict[str, Any]:
    """Dict for ``doctor``: selected mode, reasons, policy summary and cache sizes."""
    from runtime import mcp_deferred, mcp_policy

    caps = dict(capabilities or {})
    if "policy_enforced" not in caps:
        info = mcp_policy.describe()
        caps["policy_enforced"] = bool(info["enforces_per_tool_approval"] and info["valid"])
    selection = select_mode(caps, requested=requested)
    return {"selection": selection, "policy": mcp_policy.describe(), "caches": mcp_deferred.cache_info(),
            "silent_approval_replacement": False}
