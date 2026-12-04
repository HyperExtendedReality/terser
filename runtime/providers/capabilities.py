"""Capability detection with documented fallback.

Native provider features (server-side tool search, programmatic calling, ...)
are used only when *explicitly known* to be available for a model. Resolution
order for a feature:

1. caller ``overrides`` (``{"gemini": {"tool_search": True}}``)
2. a capability report from the injected client (``client.capabilities()`` returning
   ``{feature: bool}``), if the client offers one
3. a configured model allow-list (glob patterns) in ``config``
4. otherwise UNKNOWN -> fallback

Fallback chain: ``native`` -> ``proxy`` (existing Terser two-tool MCP proxy:
``terser_tool_search`` / ``terser_tool_call``) -> ``eager`` (all tools, full
declarations). Unknown never silently becomes native.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

ASSUMPTIONS = {
    "capabilities_method": "Injected clients MAY expose capabilities() -> dict[str,bool]; Terser does not assume any vendor SDK does.",
    "model_patterns": "No model allow-lists are shipped; supply them via config after checking provider docs.",
}

FEATURES = (
    "tool_search", "client_tool_search", "programmatic_calling", "prompt_cache",
    "explicit_cache", "file_slicing", "interaction_chaining", "compaction",
)
MODES = ("native", "proxy", "eager")


@dataclass
class Resolution:
    provider: str
    model: str
    feature: str
    supported: Optional[bool]  # None == unknown
    source: str
    notes: List[str] = field(default_factory=list)

    def mode(self, proxy_available: bool = True) -> str:
        if self.supported is True:
            return "native"
        return "proxy" if proxy_available else "eager"


def _client_report(client: Any) -> Dict[str, Any]:
    fn = getattr(client, "capabilities", None)
    if not callable(fn):
        return {}
    try:
        rep = fn()
    except Exception:
        return {}
    return rep if isinstance(rep, dict) else {}


def resolve(provider: str, model: str, feature: str, *, client: Any = None,
            config: Optional[Dict[str, Any]] = None,
            overrides: Optional[Dict[str, Dict[str, bool]]] = None) -> Resolution:
    """Resolve one feature. ``config`` = ``{provider: {feature: {"models": [globs]}}}``."""
    ov = ((overrides or {}).get(provider) or {})
    if feature in ov:
        return Resolution(provider, model, feature, bool(ov[feature]), "override")
    rep = _client_report(client) if client is not None else {}
    if feature in rep and isinstance(rep[feature], bool):
        return Resolution(provider, model, feature, rep[feature], "client")
    pats = (((config or {}).get(provider) or {}).get(feature) or {}).get("models") or []
    for pat in pats:
        if fnmatch.fnmatchcase(model or "", pat):
            return Resolution(provider, model, feature, True, "config:" + pat)
    note = "unknown capability; using fallback" + (" (no allow-list for model)" if not pats else " (model not in allow-list)")
    return Resolution(provider, model, feature, None, "unknown", [note])


def choose_tool_mode(provider: str, model: str, *, client: Any = None,
                     config: Optional[Dict[str, Any]] = None,
                     overrides: Optional[Dict[str, Dict[str, bool]]] = None,
                     proxy_available: bool = True,
                     feature: str = "tool_search") -> Dict[str, Any]:
    r = resolve(provider, model, feature, client=client, config=config, overrides=overrides)
    return {"mode": r.mode(proxy_available), "source": r.source, "supported": r.supported, "notes": r.notes}


def version_at_least(version: Optional[str], minimum: Optional[str]) -> Optional[bool]:
    """Numeric dotted-version compare. None when either side is unknown/unparsable."""
    def parse(v: Optional[str]) -> Optional[tuple]:
        if not v:
            return None
        parts = []
        for p in str(v).lstrip("v").split("."):
            digits = "".join(ch for ch in p if ch.isdigit())
            if not digits:
                return None
            parts.append(int(digits))
        return tuple(parts)
    a, b = parse(version), parse(minimum)
    if a is None or b is None:
        return None
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) >= b + (0,) * (n - len(b))
