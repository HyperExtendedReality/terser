"""Bounded programmatic MCP workflows: compose multiple upstream tool calls
without placing intermediate results in model context (P1 backlog item A1).

A workflow spec is a declarative list of steps. The proxy executes each step
as a normal upstream ``tools/call`` subject to Terser's local per-tool policy.
Host approval generally applies to the wrapper, not individual upstream calls.
The executor resolves ``$from`` references between steps
locally, and returns only the requested projection. Intermediates never
reach the client.

Spec shape (JSON)::

    {
      "steps": [                        # 1-8 steps, executed in order
        {"id": "search", "tool": "name", "arguments": {...},
         "select": "/items/*/id",       # optional JSON Pointer(s) per step
         "transform": {...}},           # optional bounded array transform
        {"tool": "other", "arguments": {"page": {"$from": {"step": 0, "select": "/nextPage"}}}}
      ],
      "return": {"step": 1, "select": "/rows"}   # optional final projection
    }

``step`` in a ``$from`` is the 0-based index of a *prior* step, or its
string ``id``. This module only validates and resolves specs; the proxy
executor in ``mcp_proxy.py`` performs the calls.
"""
from __future__ import annotations

import json
import re
from typing import Any

from . import mcp_deferred, mcp_transforms

MAX_STEPS = 8


def authority_refusal(tool: str, workspace: str | None = None, env: Any = None) -> str | None:
    """Optional memory-authority gate (TERSER_MEMORY_AUTHORITY_GATE) for one workflow step.

    Returns a refusal explanation for a trusted deny/conflict record, else None. Never grants
    permission; disabled or absent records mean None."""
    import os
    from runtime import authority_gate
    merged = {**os.environ, **(env or {})}
    if authority_gate.mode(merged) == "off":
        return None
    verdict = authority_gate.evaluate(workspace or os.getcwd(), [(str(tool).casefold(), "call_tool")], env=merged)
    return None if verdict["allowed"] else verdict["reason"]
_MAX_SPEC_CHARS = 64 * 1024

# ---------------------------------------------------------------------------
# Scoped intermediate-value handles (P1 A7): short-lived opaque tokens that
# carry large or sensitive values between authorized tool calls without the
# value ever entering prompts or logs. Handles are process-local, single-use,
# and expire; the store holds only the projected value, never its JSON text
# in any log. A handle id alone is random and reveals nothing.
# ---------------------------------------------------------------------------

import secrets
import threading
import time

_HANDLE_TTL_SECONDS = 300.0
_MAX_HANDLES = 64


class _Handle:
    __slots__ = ("value", "dest", "expires", "uses", "created")

    def __init__(self, value: Any, dest: str | None, ttl: float) -> None:
        self.value = value
        self.dest = dest  # destination tool recorded at first use
        self.expires = time.monotonic() + ttl
        self.uses = 0
        self.created = time.time()


_HANDLES: dict[str, _Handle] = {}
_HANDLE_LOCK = threading.Lock()


def sweep_handles(now: float | None = None) -> int:
    """Drop expired handles. Returns how many were removed."""
    now = time.monotonic() if now is None else now
    with _HANDLE_LOCK:
        expired = [hid for hid, h in _HANDLES.items() if h.expires <= now]
        for hid in expired:
            _HANDLES.pop(hid, None)
        return len(expired)


def create_handle(value: Any, ttl: float = _HANDLE_TTL_SECONDS) -> str:
    sweep_handles()
    hid = secrets.token_hex(16)
    with _HANDLE_LOCK:
        if len(_HANDLES) >= _MAX_HANDLES:
            oldest = min(_HANDLES, key=lambda k: _HANDLES[k].expires)
            _HANDLES.pop(oldest, None)
        _HANDLES[hid] = _Handle(value, None, ttl)
    return hid


def peek_handle(hid: str) -> dict[str, Any] | None:
    """Describe a handle without consuming it (id, expiry, destination)."""
    with _HANDLE_LOCK:
        h = _HANDLES.get(hid)
        if h is None or h.expires <= time.monotonic() or h.uses:
            return None
        return {"expiresAt": h.expires, "uses": h.uses, "dest": h.dest}


def resolve_handle(hid: str, dest_tool: str | None = None) -> Any | None:
    """Consume one handle for one destination tool. Single use, TTL-bound.

    Returns the value, or None when the handle is unknown, expired, already
    used, or already bound to a different destination tool. The value never
    appears in any log or returned text; only the caller sees it in-process.
    """
    if not isinstance(hid, str) or not hid:
        return None
    now = time.monotonic()
    with _HANDLE_LOCK:
        h = _HANDLES.get(hid)
        if h is None or h.expires <= now or h.uses:
            _HANDLES.pop(hid, None)
            return None
        if h.dest is not None and dest_tool is not None and h.dest != dest_tool:
            return None
        h.uses += 1
        if dest_tool is not None and h.dest is None:
            h.dest = dest_tool
        value = h.value
        _HANDLES.pop(hid, None)  # single use: consumed
        return value


def revoke_handle(hid: str) -> bool:
    with _HANDLE_LOCK:
        return _HANDLES.pop(hid, None) is not None


def _step_refs(value: Any):
    """Yield every (container, key) holding a ``$from`` reference."""
    if isinstance(value, dict):
        if isinstance(value.get("$from"), (dict, int, str)) and len(value) <= 2:
            yield value
            return
        if isinstance(value.get("$handle"), str) and len(value) <= 2:
            yield value
            return
        for sub in value.values():
            yield from _step_refs(sub)
    elif isinstance(value, list):
        for sub in value:
            yield from _step_refs(sub)


def _parse_json_result(result: Any) -> Any:
    """Parse only a plain, unambiguous JSON result for local reduction."""
    if not isinstance(result, dict):
        return None
    if result.get("isError") or set(result) - {"content", "structuredContent", "isError"}:
        return None
    items = result.get("content")
    if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict) \
            and set(items[0]) == {"type", "text"} and items[0].get("type") == "text" and isinstance(items[0].get("text"), str):
        try:
            from .mcp_proxy import _projection_has_diagnostics
            text = items[0]["text"]
            if _projection_has_diagnostics(text):
                return None
            node = json.loads(text)
            if "structuredContent" in result and json.dumps(node, sort_keys=True, separators=(",", ":")) != json.dumps(result["structuredContent"], sort_keys=True, separators=(",", ":")):
                return None
            return node
        except (ValueError, TypeError, RecursionError):
            return None
    return None


class _SelectionError(ValueError):
    pass


def _select(node: Any, pointer: str | list[str] | None) -> Any:
    if pointer in (None, "", []):
        return node
    try:
        pointers = pointer if isinstance(pointer, list) else [pointer]
        if not pointers or any(not isinstance(p, str) or not p.startswith("/") for p in pointers):
            raise _SelectionError("invalid JSON pointer")
        values = {p: mcp_deferred._resolve_pointer(node, p[1:].split("/")) for p in pointers}
        return values if isinstance(pointer, list) else values[pointer]
    except (KeyError, IndexError, ValueError, RecursionError) as exc:
        raise _SelectionError("unresolved JSON pointer") from exc


def _resolve_index(ref: Any, ids: dict[str, int], current: int) -> int | None:
    if isinstance(ref, dict):
        ref = ref.get("step")
    if isinstance(ref, bool):
        return None
    if isinstance(ref, int):
        return ref if 0 <= ref < current else None
    if isinstance(ref, str):
        idx = ids.get(ref)
        return idx if idx is not None and idx < current else None
    return None


def resolve_arguments(arguments: dict[str, Any], outputs: list[Any], ids: dict[str, int], current: int,
                      dest_tool: str | None = None) -> dict[str, Any] | None:
    """Resolve ``$from`` and ``$handle`` references in one step's arguments.

    ``$from`` pulls a prior step's projected output. ``$handle`` consumes a
    scoped single-use handle, bound to this step's destination tool.
    """
    resolved = json.loads(json.dumps(arguments))  # deep copy
    for ref in _step_refs(resolved):
        if isinstance(ref.get("$handle"), str):
            node = resolve_handle(ref["$handle"], dest_tool)
            if node is None:
                return None
            ref.clear()
            if isinstance(node, dict):
                ref.update(node)
            else:
                ref["value"] = node
            continue
        source = ref.get("$from")
        idx = _resolve_index(source, ids, current)
        if idx is None:
            return None
        if isinstance(outputs[idx], dict) and "__terserHandle" in outputs[idx]:
            return None  # a handle output must be consumed via $handle, not $from
        pointer = source.get("select") if isinstance(source, dict) else None
        try:
            node = _select(outputs[idx], pointer) if pointer else outputs[idx]
        except _SelectionError:
            return None
        # Inline dict payloads directly; wrap everything else in {"value": ...}
        # so any referenced shape survives one argument slot.
        ref.clear()
        if isinstance(node, dict):
            ref.update(node)
        else:
            ref["value"] = node
    return resolved


def apply_step_output(step: dict[str, Any], result: Any) -> Any:
    """Project one step's upstream result with its select/transform."""
    node = _parse_json_result(result)
    if node is None:
        return result
    out = node
    if isinstance(step.get("transform"), dict) and isinstance(out, list):
        try:
            out = mcp_transforms.apply(out, step["transform"])
        except Exception:
            return result
    if step.get("select"):
        try:
            out = _select(out, step["select"])
        except _SelectionError:
            return result
    return out


def _step_id_index(ref: Any, ids: dict[str, int], default: int) -> int | None:
    if isinstance(ref, dict):
        ref = ref.get("step")
    if isinstance(ref, bool) or ref is None:
        return default if isinstance(default, int) else None
    if isinstance(ref, int):
        return ref
    if isinstance(ref, str):
        return ids.get(ref)
    return None


def ids_from_spec(spec: dict[str, Any]) -> dict[str, int]:
    """Map step ids to indices (collect before execution)."""
    ids: dict[str, int] = {}
    for i, step in enumerate(spec.get("steps") or []):
        if isinstance(step, dict) and isinstance(step.get("id"), str):
            ids[step["id"]] = i
    return ids


def final_result(spec: dict[str, Any], outputs: list[Any]) -> Any:
    """Compute the workflow's returned projection from step outputs."""
    ret = spec.get("return")
    if isinstance(ret, dict):
        idx = _step_id_index(ret, ids_from_spec(spec), -1)
        if idx is None or idx < 0 or idx >= len(outputs):
            return {"error": "return step is outside the workflow"}
        node = outputs[idx]
        if isinstance(node, dict) and "__terserHandle" in node:
            meta = peek_handle(node["__terserHandle"])
            return {"handle": node["__terserHandle"], "expiresAt": (meta or {}).get("expiresAt"),
                    "hint": "Pass {\"$handle\": <id>} as a terser_tool_call argument value; single use."}
        try:
            projected = _select(node, ret.get("select"))
        except _SelectionError:
            return {"error": "return selection could not be resolved"}
        return {"value": projected} if not isinstance(projected, dict) else projected
    node = outputs[-1] if outputs else None
    if isinstance(node, dict) and "__terserHandle" in node:
        meta = peek_handle(node["__terserHandle"])
        return {"handle": node["__terserHandle"], "expiresAt": (meta or {}).get("expiresAt"),
                "hint": "Pass {\"$handle\": <id>} as a terser_tool_call argument value; single use."}
    return node


def resolve_tool_arguments(arguments: dict[str, Any], dest_tool: str) -> dict[str, Any] | None:
    """Resolve ``$handle`` references in a terser_tool_call's arguments.

    ``$from`` step references are not valid here; a workflow step must own
    them. Returns None when any handle is unknown, expired, or consumed."""
    resolved = resolve_arguments(arguments, [], {}, 0, dest_tool=dest_tool)
    if resolved is None:
        # Distinguish: $from refs are also rejected by the same path.
        return None
    return resolved


_POINTER = re.compile(r"/(?:[^~]|~[01])*")
_STEP_KEYS = frozenset({"id", "tool", "arguments", "outputHandle", "select", "transform"})


def _pointer_ok(value: Any) -> bool:
    if isinstance(value, str):
        return len(value) <= 512 and (value == "" or bool(_POINTER.fullmatch(value)))
    return (isinstance(value, list) and 1 <= len(value) <= 12
            and all(isinstance(v, str) and len(v) <= 512 and bool(_POINTER.fullmatch(v)) for v in value))


def _depth_ok(value: Any, limit: int = 16) -> bool:
    stack = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > limit:
            return False
        if isinstance(node, dict):
            stack.extend((v, depth + 1) for v in node.values())
        elif isinstance(node, list):
            stack.extend((v, depth + 1) for v in node)
    return True


def validate(spec: Any, *, catalog: dict[str, Any] | None = None) -> str | None:
    """Return an error string, or None when the spec is executable."""
    if not isinstance(spec, dict):
        return "Workflow must be an object."
    if set(spec) - {"steps", "return"}:
        return "Workflow has unknown keys."
    try:
        if len(json.dumps(spec)) > _MAX_SPEC_CHARS:
            return "Workflow spec exceeds the size limit."
    except (TypeError, ValueError):
        return "Workflow must be JSON serializable."
    if not _depth_ok(spec):
        return "Workflow nesting is too deep."
    steps = spec.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        return f"Workflow must contain 1 to {MAX_STEPS} steps."
    ids: dict[str, int] = {}
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            return f"Step {i} must be an object."
        if set(step) - _STEP_KEYS:
            return f"Step {i} has unknown keys."
        if "outputHandle" in step and type(step["outputHandle"]) is not bool:
            return f"Step {i} outputHandle must be a boolean."
        if "id" in step:
            sid = step["id"]
            if not isinstance(sid, str) or not sid or sid.isdigit() or sid in ids:
                return f"Step {i} id must be a unique non-numeric string."
            ids[sid] = i
    for i, step in enumerate(steps):
        tool = step.get("tool")
        if not isinstance(tool, str) or not tool:
            return f"Step {i} needs a tool name."
        if catalog is not None and tool not in catalog:
            return f"Step {i}: tool {tool!r} is outside the current catalog."
        args = step.get("arguments", {})
        if not isinstance(args, dict):
            return f"Step {i} arguments must be an object."
        for ref in _step_refs(args):
            if isinstance(ref.get("$handle"), str):
                continue  # validated by shape only; resolution enforces scope
            if _resolve_index(ref.get("$from"), ids, i) is None:
                return f"Step {i} references an unknown, later, or same step."
        for ref in _step_refs(args):
            if isinstance(ref.get("$from"), dict) and "select" in ref["$from"] and not _pointer_ok(ref["$from"]["select"]):
                return f"Step {i} $from select is not a valid JSON Pointer."
        sel = step.get("select")
        if sel not in (None, "") and not _pointer_ok(sel):
            return f"Step {i} select must be a valid JSON Pointer or pointer list."
        transform = step.get("transform")
        if transform is not None and (step.get("select") or not mcp_transforms.valid(transform)):
            return f"Step {i} transform is invalid or combined with select."
    ret = spec.get("return")
    if ret is not None:
        if not isinstance(ret, dict) or set(ret) - {"step", "select"} or _resolve_index(ret, ids, len(steps)) is None:
            return "return must reference an existing step."
        if "select" in ret and ret["select"] not in (None, "") and not _pointer_ok(ret["select"]):
            return "return select must be a valid JSON Pointer or pointer list."
    return None
