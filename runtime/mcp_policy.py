"""Per-tool authorization policy for the deferred MCP proxy and programmatic broker.

``authorize(server, tool, args, annotations) -> Decision`` is the single choke
point every upstream call made *on behalf of a wrapper* must pass. The wrapper
tools (``terser_tool_call``, ``terser_workflow``) are approved by the host as a
unit, so without this gate the host's per-tool approval is bypassed. A
``Decision`` is one of:

* ``allow``: forward the call.
* ``deny``: refuse; the reason is safe to show to the model.
* ``ask``: the call needs a human approval this process cannot collect. The
  proxy refuses it and points at ``fallback`` ("expose_individually"): run the
  server in eager mode so the host's own per-tool approval applies.

Modes (``TERSER_MCP_POLICY`` env var, or ``mode`` in a policy file):

* ``rules`` (default): only explicitly allowed calls pass; unmatched calls
  require individual exposure so the host can enforce its own approvals.
* ``annotations``: additionally ``ask`` for tools that declare
  ``destructiveHint: true``.
* ``strict``: ``ask`` unless the tool explicitly declares ``readOnlyHint: true``.
* ``off``: allow everything (explicit deny rules are still honored).

Precedence: the most restrictive matching rule wins (deny > ask > allow); an
``allow`` rule may relax a mode-derived ``ask`` but never a ``deny``. An invalid
policy file fails closed to ``strict``. Annotations are untrusted hints from
the upstream server; absent hints stay unknown and are never treated as safe
in ``strict`` mode. Nothing here performs I/O except reading the policy file.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Mapping

ALLOW, DENY, ASK = "allow", "deny", "ask"
MODES = ("off", "rules", "annotations", "strict")
FALLBACK_EXPOSE = "expose_individually"
_MAX_POLICY_BYTES = 256 * 1024
_MAX_RULES = 256
_RANK = {ALLOW: 0, ASK: 1, DENY: 2}


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    rule: str | None = None
    fallback: str | None = None

    @property
    def allowed(self) -> bool:
        return self.action == ALLOW

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"action": self.action, "reason": self.reason}
        if self.rule is not None:
            out["rule"] = self.rule
        if self.fallback is not None:
            out["fallback"] = self.fallback
        return out

    def message(self) -> str:
        text = f"Tool call {'requires approval' if self.action == ASK else 'denied'}: {self.reason}"
        if self.fallback == FALLBACK_EXPOSE:
            text += " Use the server's tools exposed individually (eager mode) so the host's per-tool approval applies."
        return text


@dataclass(frozen=True)
class Policy:
    mode: str = "rules"
    rules: tuple[dict[str, Any], ...] = ()
    source: str = "default"
    problem: str | None = None


def _validate_rule(rule: Any) -> str | None:
    if not isinstance(rule, dict):
        return "rule must be an object"
    if rule.get("decision") not in _RANK:
        return "rule decision must be allow, deny or ask"
    for key in ("server", "tool"):
        if key in rule and (not isinstance(rule[key], str) or not rule[key] or len(rule[key]) > 256):
            return f"rule {key} must be a nonempty glob string"
    args = rule.get("args")
    if args is not None and (not isinstance(args, dict) or len(args) > 16
                             or any(not isinstance(k, str) or not isinstance(v, str) or len(v) > 256 for k, v in args.items())):
        return "rule args must map argument names to glob strings"
    if "reason" in rule and not isinstance(rule["reason"], str):
        return "rule reason must be a string"
    return None


def parse_policy(data: Any, source: str = "inline") -> Policy:
    """Validate a policy mapping; invalid input yields a fail-closed strict policy."""
    if isinstance(data, str):
        data = {"mode": data}
    if not isinstance(data, dict):
        return Policy("strict", (), source, "policy must be an object or mode name")
    mode = data.get("mode", "rules")
    rules = data.get("rules", [])
    if mode not in MODES:
        return Policy("strict", (), source, f"unknown mode {mode!r}")
    if not isinstance(rules, list) or len(rules) > _MAX_RULES:
        return Policy("strict", (), source, "rules must be a list of at most 256 entries")
    for index, rule in enumerate(rules):
        problem = _validate_rule(rule)
        if problem:
            return Policy("strict", (), source, f"rule {index}: {problem}")
    return Policy(mode, tuple(dict(r) for r in rules), source)


_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[Any, ...], Policy] = {}


def load_policy(env: Mapping[str, str] | None = None) -> Policy:
    """Resolve the active policy from ``TERSER_MCP_POLICY`` / ``TERSER_MCP_POLICY_FILE``."""
    env = os.environ if env is None else env
    path = env.get("TERSER_MCP_POLICY_FILE", "").strip()
    mode = env.get("TERSER_MCP_POLICY", "").strip().lower()
    # Never trust mtime/size for authorization decisions: replacement files can
    # retain both. Read a bounded snapshot on each call and cache by content.
    raw: bytes | None = None
    if path:
        try:
            with open(path, "rb") as handle:
                raw = handle.read(_MAX_POLICY_BYTES + 1)
            if len(raw) > _MAX_POLICY_BYTES:
                raise ValueError("policy file exceeds the size limit")
        except (OSError, ValueError) as exc:
            return Policy("strict", (), "file", f"policy file unreadable or invalid ({type(exc).__name__})")
    stamp: tuple[Any, ...] = (path, mode, hashlib.sha256(raw).digest() if raw is not None else None)
    with _CACHE_LOCK:
        cached = _CACHE.get(stamp)
    if cached is not None:
        return cached
    if path:
        try:
            if mode and mode not in MODES:
                raise ValueError("invalid policy override")
            data = json.loads(raw.decode("utf-8"))
            if mode in MODES and isinstance(data, dict):
                data = dict(data, mode=mode)
            policy = parse_policy(data, source="file")
        except (OSError, ValueError) as exc:
            policy = Policy("strict", (), "file", f"policy file unreadable or invalid ({type(exc).__name__})")
    elif mode:
        policy = parse_policy(mode, source="env") if mode in MODES else Policy("strict", (), "env", f"unknown mode {mode!r}")
    else:
        policy = Policy()
    with _CACHE_LOCK:
        if len(_CACHE) > 16:
            _CACHE.clear()
        _CACHE[stamp] = policy
    return policy


def _hint(annotations: Any, key: str) -> bool | None:
    if isinstance(annotations, dict) and isinstance(annotations.get(key), bool):
        return annotations[key]
    return None


def _rule_matches(rule: dict[str, Any], server: str, tool: str, args: dict[str, Any]) -> bool:
    if "server" in rule and not fnmatch.fnmatchcase(server, rule["server"]):
        return False
    if "tool" in rule and not fnmatch.fnmatchcase(tool, rule["tool"]):
        return False
    for name, pattern in (rule.get("args") or {}).items():
        value = args.get(name)
        if not isinstance(value, str) or not fnmatch.fnmatchcase(value, pattern):
            return False
    return True


def authorize(server: str, tool: str, args: Any = None, annotations: Any = None, *,
              policy: Policy | None = None) -> Decision:
    """Decide whether one upstream tool call may proceed. Pure and thread-safe."""
    if not isinstance(tool, str) or not tool:
        return Decision(DENY, "tool name missing", "invalid")
    server = server if isinstance(server, str) else ""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return Decision(DENY, "arguments must be an object", "invalid")
    pol = policy if policy is not None else load_policy()
    if pol.problem:
        return Decision(ASK, f"policy invalid, failing closed: {pol.problem}", "invalid-policy", FALLBACK_EXPOSE)
    matched = [r for r in pol.rules if _rule_matches(r, server, tool, args)]
    explicit = max(matched, key=lambda r: _RANK[r["decision"]], default=None)
    if explicit is not None and explicit["decision"] == DENY:
        return Decision(DENY, explicit.get("reason") or "denied by policy rule", f"rule:{pol.rules.index(explicit)}")
    derived = (Decision(ASK, "no explicit authorization rule matched", "mode:rules", FALLBACK_EXPOSE)
               if pol.mode == "rules" else Decision(ALLOW, "allowed", "default"))
    read_only, destructive = _hint(annotations, "readOnlyHint"), _hint(annotations, "destructiveHint")
    if pol.mode == "strict" and read_only is not True:
        derived = Decision(ASK, "tool is not declared read-only", "mode:strict", FALLBACK_EXPOSE)
    elif pol.mode == "annotations" and destructive is True and read_only is not True:
        derived = Decision(ASK, "tool declares destructiveHint", "mode:annotations", FALLBACK_EXPOSE)
    if explicit is None:
        return derived
    index = f"rule:{pol.rules.index(explicit)}"
    action = explicit["decision"]  # allow or ask here; an allow rule may relax a mode-derived ask
    fallback = FALLBACK_EXPOSE if action == ASK else None
    return Decision(action, explicit.get("reason") or f"{action} by policy rule", index, fallback)


def describe(policy: Policy | None = None) -> dict[str, Any]:
    """Diagnostic summary for doctor: no rule bodies, only counts and mode."""
    pol = policy if policy is not None else load_policy()
    return {"mode": pol.mode, "rules": len(pol.rules), "source": pol.source, "valid": pol.problem is None,
            "problem": pol.problem, "enforces_per_tool_approval": False,
            "local_per_tool_policy": True}
