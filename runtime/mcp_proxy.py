#!/usr/bin/env python3
"""Terser MCP proxy: wrap any stdio MCP server and shrink what it sends back.

Usage (in an MCP config, prefix the server's command):
    python runtime/mcp_proxy.py -- npx -y @modelcontextprotocol/server-github

With `--eager-tools` it changes only this:

* ``tools/list`` responses: each tool description is cut to its first paragraph (max
  300 chars); parameter descriptions to 160 chars; ``examples``/``title``
  keys are dropped from input schemas. Names, types, ``required`` and enums are kept,
  so every call the agent could make before is still valid.
* ``tools/call`` results: text items at least 600 characters go through Terser's output pipeline.
  Items up to 8 KB get lossless transforms only; larger ones may be windowed, with the
  full text archived locally and a retrieval hint attached. Error results
  (``isError: true``) and non-text items are never touched.

Everything else is forwarded byte-for-byte. Stdlib only; on any parse or compression
error the original line is forwarded unchanged (fail-open).

Flags (before ``--``):

* ``--lazy-tools``: cut every tool description to its first sentence (max 120 chars) and
  drop parameter descriptions, then add one ``terser_tool_help`` tool that returns any
  tool's original description and full input schema on demand. The proxy answers that
  call itself; the wrapped server never sees it. Servers that spend 10-40k tokens on
  ``tools/list`` shrink to names, types, and one line each.
* ``--no-desc``: leave ``tools/list`` untouched (results are still compressed).
* ``--defer-tools``: expose search and call; fetch schemas on demand. Host
  approvals apply to the wrapper, not the individual upstream tool.
* Default (also ``--no-desc``): expose upstream tools with full declarations.
* ``--eager-tools``: expose upstream tools by name with shortened schemas.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_THIS = Path(__file__).resolve()
if str(_THIS.parents[1]) not in sys.path:
    sys.path.insert(0, str(_THIS.parents[1]))

from runtime import mcp_deferred, mcp_policy

_DESC_MAX = 300
_PARAM_DESC_MAX = 160
_COMPRESS_MIN = 600
_LOSSLESS_MAX = 8000
_DISCOVERY_TIMEOUT_SECONDS = 30.0
_WORKFLOW_TIMEOUT_SECONDS = 60.0
_DROP_SCHEMA_KEYS = frozenset({"examples", "title", "$comment", "default"})
_SCHEMA_MAPS = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependencies"})
_SCHEMA_CHILDREN = frozenset({
    "additionalProperties", "additionalItems", "unevaluatedProperties", "unevaluatedItems",
    "items", "contains", "propertyNames", "not", "if", "then", "else", "allOf", "anyOf", "oneOf", "prefixItems",
})


def _cut(text: str, limit: int) -> str:
    text = str(text or "").strip()
    para = text.split("\n\n", 1)[0].strip()
    if len(para) <= limit:
        return para
    cut = para[:limit]
    dot = cut.rfind(". ")
    return (cut[: dot + 1] if dot > limit // 2 else cut.rstrip() + "...")


def _slim_schema(node: Any, *, lazy: bool = False, in_prefix_items: bool = False) -> Any:
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k in _DROP_SCHEMA_KEYS:
                continue
            if k == "description" and isinstance(v, str):
                if in_prefix_items or not lazy:
                    out[k] = v if in_prefix_items else _cut(v, _PARAM_DESC_MAX)
            elif k in _SCHEMA_MAPS and isinstance(v, dict):
                out[k] = {name: _slim_schema(child, lazy=lazy) for name, child in v.items()}
            elif k in _SCHEMA_CHILDREN:
                out[k] = _slim_schema(v, lazy=lazy, in_prefix_items=in_prefix_items or k == "prefixItems")
            else:
                out[k] = v
        return out
    if isinstance(node, list):
        return [_slim_schema(x, lazy=lazy, in_prefix_items=in_prefix_items) for x in node]
    return node


def slim_tools_list(result: dict[str, Any]) -> dict[str, Any]:
    tools = result.get("tools")
    if not isinstance(tools, list):
        return result
    slim = []
    for tool in tools:
        if not isinstance(tool, dict):
            slim.append(tool)
            continue
        t = dict(tool)
        if isinstance(t.get("description"), str):
            t["description"] = _cut(t["description"], _DESC_MAX)
        if isinstance(t.get("inputSchema"), dict):
            t["inputSchema"] = _slim_schema(t["inputSchema"])
        slim.append(t)
    return dict(result, tools=slim)


HELP_TOOL = "terser_tool_help"
_LAZY_DESC_MAX = 120


def _first_sentence(text: str, limit: int = _LAZY_DESC_MAX) -> str:
    para = _cut(text, 10_000)
    m = re.search(r"[.!?](?:\s|$)", para)
    sentence = para[: m.end()].strip() if m else para
    if len(sentence) <= limit:
        return sentence
    return sentence[:limit].rstrip() + "..."


def _strip_param_descriptions(node: Any) -> Any:
    return _slim_schema(node, lazy=True)


def lazy_tools_list(result: dict[str, Any], originals: dict[str, dict[str, Any]], *, add_help: bool = True) -> dict[str, Any]:
    """One-line descriptions + schema without descriptions; originals kept for `terser_tool_help`."""
    tools = result.get("tools")
    if not isinstance(tools, list):
        return result
    slim = []
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            slim.append(tool)
            continue
        originals[tool["name"]] = tool
        t = dict(tool)
        if isinstance(t.get("description"), str):
            t["description"] = _first_sentence(t["description"])
        if isinstance(t.get("inputSchema"), dict):
            t["inputSchema"] = _strip_param_descriptions(t["inputSchema"])
        slim.append(t)
    if add_help and not any(isinstance(t, dict) and t.get("name") == HELP_TOOL for t in slim):
        slim.append({
            "name": HELP_TOOL,
            "description": "Full description and parameter docs for any tool of this server (descriptions are shortened).",
            "inputSchema": {
                "type": "object",
                "properties": {"tool": {"type": "string"}},
                "required": ["tool"],
            },
        })
    return dict(result, tools=slim)


def tool_help_result(originals: dict[str, dict[str, Any]], name: str) -> dict[str, Any]:
    tool = originals.get(name)
    if tool is None:
        known = ", ".join(sorted(originals)[:8]) or "(tools/list not seen yet)"
        if len(originals) > 8:
            known += f" (+{len(originals) - 8} more)"
        return {"isError": True, "content": [{"type": "text", "text": f"Unknown tool `{name}`. Known: {known}"}]}
    body = [f"# {name}", str(tool.get("description") or "").strip()]
    schema = tool.get("inputSchema")
    if isinstance(schema, dict):
        body.append("Input schema:\n" + mcp_deferred.compact(schema))
    return {"content": [{"type": "text", "text": "\n\n".join(x for x in body if x)}]}


def compress_call_result(result: dict[str, Any], label: str) -> dict[str, Any]:
    # Only transform an unadorned, single-text response. Mixed content, structured
    # results and metadata may carry warnings or app state tied to exact text.
    # Preserve those responses intact rather than guessing at their semantics.
    if set(result) != {"content"} or not isinstance(result.get("content"), list):
        return result
    if len(result["content"]) != 1 or not isinstance(result["content"][0], dict):
        return result
    if set(result["content"][0]) != {"type", "text"} or result["content"][0].get("type") != "text":
        return result
    from runtime import output_compressor

    content = []
    changed = False
    for item in result["content"]:
        text = item.get("text") if isinstance(item, dict) and item.get("type") == "text" else None
        if not isinstance(text, str) or len(text) < _COMPRESS_MIN:
            content.append(item)
            continue
        try:
            served, _ = output_compressor.compress_output(
                text, command=label, lossless_only=len(text) <= _LOSSLESS_MAX, host="mcp-proxy"
            )
        except Exception:
            served = text
        if served and len(served) < len(text):
            item = dict(item, text=served)
            changed = True
        content.append(item)
    return dict(result, content=content) if changed else result


def _projection_sensitive(value: Any) -> bool:
    """Check decoded JSON layers as well as the outer protocol record.

    Tool text is often itself JSON: checking only the serialized MCP result
    escapes its quotes and can hide credential fields from text redaction.
    Bound nested decoding and fail closed for unusually deep/large structures.
    """
    from runtime import redaction

    remaining = 10000
    stack = [(value, 0)]
    try:
        while stack:
            item, depth = stack.pop()
            remaining -= 1
            if remaining < 0 or depth > 32:
                return True
            if isinstance(item, str):
                if redaction.redact(item, command=True) != item:
                    return True
                stripped = item.strip()
                if stripped.startswith(("{", "[", '"')):
                    if len(stripped) > 2_000_000:
                        return True
                    try:
                        decoded = json.loads(stripped)
                    except ValueError:
                        continue
                    stack.append((decoded, depth + 1))
            elif isinstance(item, dict):
                if redaction.contains_sensitive_data(item):
                    return True
                stack.extend((child, depth + 1) for child in item.values())
            elif isinstance(item, list):
                stack.extend((child, depth + 1) for child in item)
        return False
    except (TypeError, ValueError, RecursionError):
        return True


def _projection_has_diagnostics(text: str) -> bool:
    """Keep JSON warnings and partial failures visible, even when archived."""
    try:
        stack = [(json.loads(text), 0)]
        remaining = 10000
        while stack:
            value, depth = stack.pop()
            remaining -= 1
            if remaining < 0 or depth > 32:
                return True
            if isinstance(value, dict):
                for key, child in value.items():
                    name = str(key).replace("_", "").replace("-", "").casefold()
                    if name in {"warning", "warnings", "error", "errors", "iserror", "partial", "ispartial", "partialfailure", "partialfailures"} and child:
                        return True
                    if name in {"success", "ok"} and child is False:
                        return True
                    if name == "status" and isinstance(child, str) and child.strip().casefold() in {
                        "error", "failed", "failure", "partial", "partial_failure", "partial failure",
                    }:
                        return True
                    stack.append((child, depth + 1))
            elif isinstance(value, list):
                stack.extend((child, depth + 1) for child in value)
        return False
    except (TypeError, ValueError, RecursionError):
        return True


def project_call_result(result: dict[str, Any], pointer: str | list[str], label: str, transform: dict[str, Any] | None = None) -> dict[str, Any]:
    """Project only when the complete protocol result can be recovered exactly.

    Unknown result or content metadata may carry MCP App state or warnings, so
    only handle plain JSON text (with an optional matching structured value).
    A failed or redacting archive leaves the original response untouched.
    """
    if not set(result).issubset({"content", "structuredContent"}):
        return result
    items = result.get("content")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return result
    if set(items[0]) != {"type", "text"} or items[0].get("type") != "text":
        return result
    if not isinstance(items[0].get("text"), str):
        return result
    # Bound parsing for diagnostic inspection and optional transforms alike.
    text = items[0]["text"]
    if len(text) > 2_000_000 or len(text.encode("utf-8", errors="surrogatepass")) > 2_000_000 or _projection_has_diagnostics(text):
        return result
    if transform is not None:
        from runtime import mcp_transforms
        try:
            value = json.loads(items[0]["text"])
            # Python considers booleans and numbers equal (True == 1), but
            # they are distinct JSON values and may convey different results.
            if "structuredContent" in result and json.dumps(result["structuredContent"], sort_keys=True, separators=(",", ":")) != json.dumps(value, sort_keys=True, separators=(",", ":")):
                return result
            value = mcp_transforms.apply(value, transform)
            projected = dict(result, content=[{"type": "text", "text": mcp_deferred.compact(value)}])
            projected.pop("structuredContent", None)
        except (ValueError, TypeError, RecursionError):
            return result
    else:
        projected = mcp_deferred.select_result(result, pointer)
    if projected is result:
        return result
    if _projection_sensitive(result):
        return result
    from runtime import context_sandbox

    # Save the complete result, not only the displayed text, so matching
    # structuredContent can also be recovered. require_exact refuses secrets
    # and private regions that the persistence layer would redact.
    original = mcp_deferred.compact(result)
    # Check the complete response size before writing anything. store_output
    # uses a 12-character archive ID, so a placeholder yields the same hint
    # length without creating an archive that will never be returned.
    placeholder = "0" * 12
    preflight_hint = context_sandbox.retrieval_hint(placeholder, "raw")
    preflight = dict(projected, content=[*projected["content"], {"type": "text", "text":
                     "Full original tool result (may expire or be purged): " + preflight_hint}],
                     _meta={"terser": {"archive_id": placeholder, "recovery": preflight_hint}})
    if len(mcp_deferred.compact(preflight)) >= len(original):
        return result
    try:
        archive_id = context_sandbox.store_output(original, command=label, require_exact=True)
        if not archive_id or context_sandbox.read_stored_output(archive_id) != original:
            return result
        hint = context_sandbox.retrieval_hint(archive_id, "raw")
    except Exception:
        return result
    notice = "Full original tool result (may expire or be purged): " + hint
    recoverable = dict(projected, content=[*projected["content"], {"type": "text", "text": notice}],
                       _meta={"terser": {"archive_id": archive_id, "recovery": hint}})
    return recoverable if len(mcp_deferred.compact(recoverable)) < len(original) else result


@dataclass
class _Discovery:
    request_id: int | str
    arguments: dict[str, Any]
    generation: int
    deadline: float = 0.0
    catalog: dict[str, dict[str, Any]] = field(default_factory=dict)
    cursors: set[str] = field(default_factory=set)
    schema_bytes: int = 0


class _Workflow:
    """One in-flight programmatic workflow."""

    def __init__(self, request_id: int | str, spec: dict[str, Any]) -> None:
        self.request_id = request_id
        self.spec = spec
        self.outputs: list[Any] = []
        self.status: list[dict[str, Any]] = []
        self.index = 0
        self.current: str | None = None
        self.abort: str | None = None
        self.abort_result: dict[str, Any] | None = None
        self.deadline = 0.0


class _Proxy:
    def __init__(self, argv: list[str], *, lazy_tools: bool = False, keep_desc: bool = False,
                 defer_tools: bool = False) -> None:
        self.argv = argv
        self.label = Path(argv[0]).name
        self.lazy_tools = lazy_tools
        self.keep_desc = keep_desc
        self.defer_tools = defer_tools
        self.originals: dict[str, dict[str, Any]] = {}
        self.pending: dict[Any, tuple[str, str, bool]] = {}  # request id -> (method, tool name, first page)
        self.lock = threading.Lock()
        self.out_lock = threading.Lock()
        self.upstream_lock = threading.RLock()
        self.catalog_changed = threading.Condition(self.lock)
        self.catalog: dict[str, dict[str, Any]] | None = None
        self.catalog_generation = 0
        self.discovery_prefix = "terser-" + uuid.uuid4().hex + "-"
        self.discoveries: dict[str, _Discovery] = {}
        # Programmatic workflow state: internal id -> (workflow, step index).
        self.workflow_prefix = "terser-wf-" + uuid.uuid4().hex + "-"
        self.workflows: dict[str, "_Workflow"] = {}
        self.workflow_requests: dict[int | str, "_Workflow"] = {}
        self.workflow_timeout = _WORKFLOW_TIMEOUT_SECONDS
        self.workflow_watcher: threading.Thread | None = None
        self.discovery_timeout = _DISCOVERY_TIMEOUT_SECONDS
        self.discovery_watcher: threading.Thread | None = None
        self.selections: dict[int | str, Any] = {}
        self.server_name = os.environ.get("TERSER_MCP_SERVER_NAME", "").strip()[:64] or self.label

    def _authorize(self, tool: str, arguments: dict[str, Any]) -> "mcp_policy.Decision":
        """Per-tool gate for every upstream call made on behalf of a wrapper tool.

        Uses the annotations from the *current* catalog so a refreshed
        declaration changes the decision. Fails closed if the tool vanished.
        """
        with self.lock:
            declared = (self.catalog or {}).get(tool)
        return self._authorize_declared(tool, arguments, declared)

    def _authorize_declared(self, tool: str, arguments: dict[str, Any], declared: dict[str, Any] | None) -> "mcp_policy.Decision":
        if declared is None:
            return mcp_policy.Decision(mcp_policy.DENY, "tool is outside the current catalog", "catalog")
        try:
            policy = mcp_policy.load_policy()
            if policy.source == "default":
                # Nothing configured: keep the documented legacy behavior (the host
                # approves the wrapper tool). Any configured policy is enforced.
                policy = mcp_policy.Policy("off", (), "legacy-wrapper-approval")
            return mcp_policy.authorize(self.server_name, tool, arguments, declared.get("annotations"), policy=policy)
        except Exception:
            return mcp_policy.Decision(mcp_policy.ASK, "policy evaluation failed", "error", mcp_policy.FALLBACK_EXPOSE)

    # ------------------------------------------------------------------
    # Programmatic workflows (P1 A1): compose several upstream tool calls
    # while intermediates stay inside this process. Every step goes out as
    # a normal upstream tools/call; local policy is checked per step, and a
    # catalog change mid-run aborts. Wrapper approval is not per-tool approval.
    # ------------------------------------------------------------------

    def _start_workflow(self, request_id: int | str, spec: dict[str, Any], child: subprocess.Popen) -> None:
        from runtime import mcp_workflow

        with self.catalog_changed:
            catalog = self.catalog
        problem = mcp_workflow.validate(spec, catalog=catalog) if catalog is not None else "no catalog"
        if problem is not None:
            self._emit(self._reply(request_id, mcp_deferred.content(
                f"Workflow rejected: {problem} Run terser_tool_search first and use catalog tools.", error=True)))
            return
        wf = _Workflow(request_id, spec)
        with self.catalog_changed:
            self.workflow_requests[request_id] = wf
            wf.deadline = time.monotonic() + self.workflow_timeout
            if self.workflow_watcher is None:
                self.workflow_watcher = threading.Thread(target=self._watch_workflows, daemon=True)
                self.workflow_watcher.start()
            self.catalog_changed.notify_all()
        self._run_workflow_step(wf, 0, child)

    def _run_workflow_step(self, wf: "_Workflow", index: int, child: subprocess.Popen) -> None:
        from runtime import mcp_workflow

        with self.catalog_changed:
            if self.workflow_requests.get(wf.request_id) is not wf:
                return  # Cancelled or timed out.
            catalog = self.catalog
        steps = wf.spec["steps"]
        if index >= len(steps):
            self._finish_workflow(wf, child)
            return
        step = steps[index]
        if catalog is None or step["tool"] not in catalog:
            wf.abort = f"catalog changed before step {index}: tool {step['tool']!r} is no longer listed"
            self._finish_workflow(wf, child)
            return
        ids = mcp_workflow.ids_from_spec(wf.spec)
        resolved = mcp_workflow.resolve_arguments(step.get("arguments", {}), wf.outputs, ids, index,
                                                  dest_tool=step.get("tool"))
        if resolved is None:
            wf.abort = f"step {index} references an unavailable prior result"
            self._finish_workflow(wf, child)
            return
        decision = self._authorize(step["tool"], resolved)
        if not decision.allowed:
            wf.abort = f"step {index} ({step['tool']}) not authorized: {decision.message()}"
            self._finish_workflow(wf, child)
            return
        refusal = mcp_workflow.authority_refusal(step["tool"])
        if refusal:
            wf.abort = f"step {index} ({step['tool']}) refused: {refusal}"
            self._finish_workflow(wf, child)
            return
        internal = self.workflow_prefix + uuid.uuid4().hex
        with self.catalog_changed:
            self.workflows[internal] = wf
            wf.current = internal
            self.catalog_changed.notify_all()
        request = {"jsonrpc": "2.0", "id": internal, "method": "tools/call",
                   "params": {"name": step["tool"], "arguments": resolved}}
        try:
            self._send(child, self._line(request))
        except OSError:
            wf.abort = "upstream closed during workflow"
            self._finish_workflow(wf, child)

    def _workflow_response(self, msg: dict[str, Any], child: subprocess.Popen) -> tuple[bool, bytes]:
        """Consume one internal workflow step reply. True when consumed."""
        if "method" in msg or type(msg.get("id")) not in (str, int):
            return False, b""
        if not (isinstance(msg["id"], str) and msg["id"].startswith(self.workflow_prefix)):
            return False, b""
        from runtime import mcp_workflow

        with self.catalog_changed:
            wf = self.workflows.pop(msg["id"], None)
        consumed = (wf is not None)
        if wf is None or self.workflow_requests.get(wf.request_id) is not wf:
            return consumed, b""
        steps = wf.spec["steps"]
        index = wf.index
        result = msg.get("result") if isinstance(msg.get("result"), dict) else None
        if result is None or result.get("isError"):
            wf.abort = f"step {index} ({steps[index]['tool']}) failed"
            wf.abort_result = result
            if isinstance(result, dict):
                for item in result.get("content") or []:
                    if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                        wf.abort += ": " + item["text"][:200]
                        break
            self._finish_workflow(wf, child)
            return True, b""
        projected = mcp_workflow.apply_step_output(steps[index], result)
        if projected is result and (steps[index].get("select") or steps[index].get("transform") is not None):
            wf.abort = f"step {index} produced a result that could not be safely projected"
            wf.abort_result = result
            self._finish_workflow(wf, child)
            return True, b""
        if steps[index].get("outputHandle") is True and not wf.abort:
            # Keep the projected value out of every later argument: only the
            # opaque handle id can leave this process (P1 A7).
            hid = mcp_workflow.create_handle(projected)
            wf.status.append({"step": index, "tool": steps[index]["tool"], "ok": True,
                              "output": "handle", "handleExpires": True})
            wf.outputs.append({"__terserHandle": hid})
            wf.index = index + 1
            self._run_workflow_step(wf, index + 1, child)
            return True, b""
        wf.outputs.append(projected)
        wf.status.append({"step": index, "tool": steps[index]["tool"], "ok": True})
        wf.index = index + 1
        self._run_workflow_step(wf, index + 1, child)
        return True, b""

    def _finish_workflow(self, wf: "_Workflow", child: subprocess.Popen) -> None:
        from runtime import mcp_workflow

        with self.catalog_changed:
            self.workflow_requests.pop(wf.request_id, None)
            self.catalog_changed.notify_all()
        if wf.abort is not None:
            notice = f"Workflow aborted: {wf.abort}. Completed steps: {json.dumps(wf.status)}."
            if wf.abort_result is not None:
                reply = dict(wf.abort_result)
                existing = reply.get("content")
                if isinstance(existing, list):
                    reply["content"] = [{"type": "text", "text": notice}, *existing]
                else:
                    reply["content"] = [{"type": "text", "text": notice}]
                reply["isError"] = True
            else:
                reply = mcp_deferred.content(notice, error=True)
        else:
            final = mcp_workflow.final_result(wf.spec, wf.outputs)
            text = mcp_deferred.compact(final)
            result = compress_call_result(
                {"content": [{"type": "text", "text": text}]},
                f"mcp:{self.label}:workflow")
            audit = mcp_deferred.compact({"steps": wf.status})
            if isinstance(result, dict) and isinstance(result.get("content"), list):
                result = dict(result, content=[*result["content"],
                                               {"type": "text", "text": f"[workflow steps] {audit}"}])
            reply = result
        self._emit(self._reply(wf.request_id, reply))

    def _watch_workflows(self) -> None:
        while True:
            with self.catalog_changed:
                if not self.workflow_requests:
                    self.workflow_watcher = None
                    return
                now = time.monotonic()
                expired = [wf for wf in self.workflow_requests.values() if wf.deadline <= now]
                if not expired:
                    deadline = min(wf.deadline for wf in self.workflow_requests.values())
                    self.catalog_changed.wait(timeout=max(0.0, deadline - now))
                    continue
                for wf in expired:
                    self.workflow_requests.pop(wf.request_id, None)
                self.catalog_changed.notify_all()
            for wf in expired:
                wf.abort = "workflow timed out"
                self._emit(self._reply(wf.request_id, mcp_deferred.content(
                    "Workflow timed out. Completed steps: " + json.dumps(wf.status), error=True)))

    def _reply(self, request_id: int | str, result: dict[str, Any]) -> bytes:
        return self._line({"jsonrpc": "2.0", "id": request_id, "result": result})

    @staticmethod
    def _line(msg: dict[str, Any]) -> bytes:
        return (mcp_deferred.compact(msg) + "\n").encode("utf-8")

    def _send(self, child: subprocess.Popen, raw: bytes) -> None:
        assert child.stdin is not None
        with self.upstream_lock:
            child.stdin.write(raw)
            child.stdin.flush()

    def _watch_discoveries(self) -> None:
        """Bound total discovery time, including all pagination requests."""
        while True:
            with self.catalog_changed:
                if not self.discoveries:
                    self.discovery_watcher = None
                    return
                now = time.monotonic()
                expired = [(key, lookup) for key, lookup in self.discoveries.items()
                           if lookup.deadline <= now]
                if not expired:
                    deadline = min(lookup.deadline for lookup in self.discoveries.values())
                    self.catalog_changed.wait(timeout=max(0.0, deadline - now))
                    continue
                for key, _ in expired:
                    self.discoveries.pop(key, None)
                self.catalog_changed.notify_all()
            # Late internal responses are discarded by their private ID prefix.
            # Do not write a cancellation to a possibly blocked upstream pipe.
            for _, lookup in expired:
                self._emit(self._reply(lookup.request_id, mcp_deferred.content(
                    "Upstream tool discovery timed out. Search again.", error=True)))

    def _request_page(self, child: subprocess.Popen, discovery: _Discovery, cursor: str = "",
                      previous_id: str = "") -> None:
        request_id = self.discovery_prefix + uuid.uuid4().hex
        with self.upstream_lock:
            with self.catalog_changed:
                if previous_id and self.discoveries.pop(previous_id, None) is None:
                    return
                if not previous_id:
                    discovery.deadline = time.monotonic() + self.discovery_timeout
                self.discoveries[request_id] = discovery
                if self.discovery_watcher is None:
                    self.discovery_watcher = threading.Thread(target=self._watch_discoveries, daemon=True)
                    self.discovery_watcher.start()
                self.catalog_changed.notify_all()
            try:
                self._send(child, self._line({"jsonrpc": "2.0", "id": request_id, "method": "tools/list",
                                             "params": {"cursor": cursor} if cursor else {}}))
            except OSError:
                with self.catalog_changed:
                    if self.discoveries.pop(request_id, None) is not None and previous_id:
                        self.discoveries[previous_id] = discovery
                    self.catalog_changed.notify_all()
                raise

    def _deferred_request(self, msg: dict[str, Any], child: subprocess.Popen, raw: bytes) -> bytes | None:
        """Return the upstream request, or emit the local response and consume it."""
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "notifications/cancelled":
            cancelled = params.get("requestId")
            wf = None
            if isinstance(cancelled, (str, int)):
                with self.catalog_changed:
                    wf = self.workflow_requests.pop(cancelled, None)
            if wf is not None:
                wf.abort = "cancelled by client"
                self._finish_workflow(wf, child)
                return None
            with self.catalog_changed:
                upstream_id = next((key for key, lookup in self.discoveries.items()
                                    if lookup.request_id == cancelled), None)
                if upstream_id is not None:
                    del self.discoveries[upstream_id]
                    self.catalog_changed.notify_all()
                    return self._line(dict(msg, params=dict(params, requestId=upstream_id)))
                if type(cancelled) in (str, int):
                    self.pending.pop(cancelled, None)
                    self.selections.pop(cancelled, None)
            return raw
        if type(msg.get("id")) not in (str, int):
            return raw
        request_id = msg["id"]
        if method == "tools/list":
            self._emit(self._reply(request_id, {"tools": mcp_deferred.TOOLS}))
            return None
        if method != "tools/call":
            return raw
        name = params.get("name")
        args = params.get("arguments", {})
        error = "Expected tool arguments to be an object."
        if isinstance(args, dict) and name == mcp_deferred.SEARCH:
            query, exact, batch = args.get("query", ""), args.get("tool", ""), args.get("tools")
            limit, offset = args.get("limit", 6), args.get("offset", 0)
            error = "Use a tool name, tools list, or query, a limit from 1 to 12 and a non-negative offset."
            batch_ok = batch is None or (isinstance(batch, list) and len(batch) <= 8 and all(isinstance(t, str) for t in batch))
            if (isinstance(query, str) and len(query) <= 512 and isinstance(exact, str) and batch_ok
                    and type(limit) is int and 1 <= limit <= 12 and type(offset) is int and offset >= 0):
                with self.lock:
                    catalog, generation = self.catalog, self.catalog_generation
                    if catalog is not None:
                        # Serialize cache replies with list_changed invalidation so
                        # a reply cannot publish a stale snapshot afterwards.
                        self._emit(self._reply(request_id, mcp_deferred.search(catalog, args)))
                        return None
                if catalog is None:
                    try:
                        self._request_page(child, _Discovery(request_id, args, generation))
                        return None
                    except OSError:
                        error = "Upstream closed during tool discovery."
        elif isinstance(args, dict) and name == mcp_deferred.CALL:
            tool, arguments, pointer = args.get("tool"), args.get("arguments", {}), args.get("select", "")
            transform = args.get("transform")
            from runtime import mcp_transforms
            error = "Provide a tool name, arguments object, and optional JSON Pointer(s) (e.g. /items/*/id)."
            _ptr_re = re.compile(r"/(?:[^~]|~[01])*")
            ptr_ok = (
                (isinstance(pointer, str) and len(pointer) <= 512 and (not pointer or bool(_ptr_re.fullmatch(pointer))))
                or (isinstance(pointer, list) and 1 <= len(pointer) <= 12
                    and all(isinstance(p, str) and len(p) <= 512 and bool(_ptr_re.fullmatch(p)) for p in pointer))
            )
            if isinstance(tool, str) and tool and isinstance(arguments, dict) and ptr_ok and (transform is None or (not pointer and mcp_transforms.valid(transform))):
                from runtime import mcp_workflow as _wf
                usable = _wf.resolve_tool_arguments(arguments, tool)
                has_ref = any(True for _ in _wf._step_refs(arguments))
                if usable is None and has_ref:
                    error = "Arguments use $from (workflow-only) or an unknown/consumed handle."
                elif usable is not None:
                    with self.lock:
                        known = self.catalog is not None and tool in self.catalog
                        declaration = self.catalog.get(tool) if known else None
                        if known:
                            decision = self._authorize_declared(tool, usable, declaration)
                            if not decision.allowed:
                                error = decision.message()
                                known = False
                        if known:
                            self.pending[request_id] = ("tools/call", tool, True)
                            if pointer or transform is not None:
                                self.selections[request_id] = (pointer, transform)
                    if known:
                        return self._line(dict(msg, params=dict(params, name=tool, arguments=usable)))
                    if declaration is None:
                        error = "Tool is outside the current catalog. Run terser_tool_search first."
        elif isinstance(args, dict) and name == mcp_deferred.WORKFLOW:
            from runtime import mcp_workflow
            spec = args.get("workflow")
            error = "Provide a workflow: {steps: [{tool, arguments, select?, transform?, id?}], return?: {step, select?}}."
            if isinstance(spec, dict) and mcp_workflow.validate(spec) is None:
                with self.lock:
                    catalog = self.catalog
                if catalog is not None:
                    self._start_workflow(request_id, spec, child)
                    return None
                error = "Run terser_tool_search first; the catalog is not loaded yet."
        elif name not in (mcp_deferred.SEARCH, mcp_deferred.CALL, mcp_deferred.WORKFLOW):
            error = "Use terser_tool_search and terser_tool_call."
        self._emit(self._reply(request_id, mcp_deferred.content(error, error=True)))
        return None

    def _discovery_response(self, msg: dict[str, Any], child: subprocess.Popen) -> tuple[bool, bytes]:
        """Consume internal page responses and emit one result for the client search."""
        if "method" in msg or type(msg.get("id")) not in (str, int):
            return False, b""
        with self.catalog_changed:
            discovery = self.discoveries.get(msg["id"])
        if discovery is None:
            return (isinstance(msg["id"], str) and msg["id"].startswith(self.discovery_prefix)), b""
        result = msg.get("result")
        try:
            if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
                error = msg.get("error")
                detail = str(error.get("message", "")) if isinstance(error, dict) else ""
                if detail:
                    from runtime.redaction import redact
                    detail = redact(detail)[:200]
                raise ValueError("Upstream tool listing failed." + (f" {detail}" if detail else ""))
            if len(discovery.catalog) + len(result["tools"]) > 4096:
                raise ValueError("Upstream tool listing exceeded the 4096-tool discovery limit.")
            for tool in result["tools"]:
                if (not isinstance(tool, dict) or not isinstance(tool.get("name"), str)
                        or not tool["name"] or len(tool["name"]) > 512 or tool["name"] in discovery.catalog):
                    raise ValueError("Upstream tool listing contains an invalid or duplicate tool.")
                size = len(mcp_deferred.compact(tool).encode("utf-8"))
                if size > 1024 * 1024 or discovery.schema_bytes + size > 4 * 1024 * 1024:
                    raise ValueError("Upstream tool listing exceeded the schema byte limit.")
                discovery.schema_bytes += size
                discovery.catalog[tool["name"]] = tool
            cursor = result.get("nextCursor")
            if cursor is not None:
                if not isinstance(cursor, str) or not cursor or cursor in discovery.cursors or len(discovery.cursors) >= 127:
                    raise ValueError("Upstream tool listing exceeded pagination limits or returned an invalid cursor.")
                discovery.cursors.add(cursor)
                self._request_page(child, discovery, cursor, msg["id"])
                return True, b""
            reply = mcp_deferred.search(discovery.catalog, discovery.arguments)
            with self.catalog_changed:
                if self.discoveries.get(msg["id"]) is not discovery:
                    return True, b""  # Cancellation won the race with this page.
                if self.catalog_generation != discovery.generation:
                    raise ValueError("Tools changed during discovery. Search again.")
                self.catalog = discovery.catalog
                self.discoveries.pop(msg["id"])
                self.catalog_changed.notify_all()
                return True, self._reply(discovery.request_id, reply)
        except (ValueError, OSError, TypeError, RecursionError, UnicodeError) as exc:
            # Malformed schemas must not escape as an internal JSON-RPC reply or
            # leave a partial catalog active. Avoid echoing arbitrary parser data.
            detail = str(exc) if isinstance(exc, (ValueError, OSError)) else "Invalid upstream tool schema."
            reply = mcp_deferred.content(detail, error=True)
        finally:
            with self.catalog_changed:
                active = self.discoveries.pop(msg["id"], None)
                self.catalog_changed.notify_all()
        if active is None:
            return True, b""
        return True, self._reply(discovery.request_id, reply)

    def _emit(self, data: bytes) -> None:
        with self.out_lock:
            out = sys.stdout.buffer
            out.write(data)
            out.flush()

    def _answer_locally(self, msg: Any) -> bool:
        """Answer `terser_tool_help` here; return True when the request was consumed."""
        if not (self.lazy_tools and isinstance(msg, dict) and msg.get("method") == "tools/call" and "id" in msg):
            return False
        params = msg.get("params") or {}
        if not isinstance(params, dict) or params.get("name") != HELP_TOOL:
            return False
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        result = tool_help_result(self.originals, str(args.get("tool") or ""))
        reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        self._emit((json.dumps(reply, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        return True

    def _client_to_server(self, child: subprocess.Popen) -> None:
        assert child.stdin is not None
        for raw in sys.stdin.buffer:
            try:
                msg = json.loads(raw)
                if self.defer_tools and isinstance(msg, dict):
                    raw = self._deferred_request(msg, child, raw)
                    if raw is None:
                        continue
                if self._answer_locally(msg):
                    continue
                if not self.defer_tools and isinstance(msg, dict) and "id" in msg and msg.get("method") in ("tools/list", "tools/call"):
                    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                    tool = str(params.get("name") or "")
                    first_page = not params.get("cursor")
                    with self.lock:
                        self.pending[msg["id"]] = (msg["method"], tool, first_page)
            except (ValueError, TypeError):
                pass
            try:
                self._send(child, raw)
            except OSError:
                break
        if self.defer_tools:
            with self.catalog_changed:
                self.catalog_changed.wait_for(lambda: not self.discoveries, timeout=5)
        try:
            with self.upstream_lock:
                child.stdin.close()
        except OSError:
            pass

    def _rewrite(self, raw: bytes, child: subprocess.Popen | None = None) -> bytes:
        try:
            msg = json.loads(raw)
        except ValueError:
            return raw
        if not isinstance(msg, dict):
            return raw
        if self.defer_tools and child is not None:
            if msg.get("method") == "notifications/tools/list_changed" and "id" not in msg:
                with self.lock:
                    self.catalog = None
                    self.catalog_generation += 1
                return b""  # The two public tool definitions are stable.
            handled, reply = self._discovery_response(msg, child)
            if handled:
                return reply
            handled, reply = self._workflow_response(msg, child)
            if handled:
                return reply
        if "method" in msg or type(msg.get("id")) not in (int, str):
            return raw
        with self.lock:
            method, tool, first_page = self.pending.pop(msg["id"], ("", "", True))
            selection = self.selections.pop(msg["id"], None)
        if not isinstance(msg.get("result"), dict):
            return raw
        if method == "tools/list":
            if self.keep_desc:
                return raw
            if self.lazy_tools:
                new = lazy_tools_list(msg["result"], self.originals, add_help=first_page)
            else:
                new = slim_tools_list(msg["result"])
        elif method == "tools/call":
            result = msg["result"]
            if selection is not None:
                # A failed or unsafe selection must return the original result,
                # not run it through a potentially lossy compression fallback.
                pointer, transform = selection
                new = project_call_result(result, pointer, f"mcp:{self.label}:{tool}", transform)
            else:
                new = compress_call_result(result, f"mcp:{self.label}:{tool}")
        else:
            return raw
        if new is msg["result"]:
            return raw
        return (json.dumps(dict(msg, result=new), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    def run(self) -> int:
        from runtime.config import no_window_kwargs

        child = subprocess.Popen(
            self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None, **no_window_kwargs()
        )
        threading.Thread(target=self._client_to_server, args=(child,), daemon=True).start()
        assert child.stdout is not None
        for raw in child.stdout:
            try:
                line = self._rewrite(raw, child)
            except Exception as exc:
                from runtime.error_log import log_error

                log_error("mcp_proxy", exc, event="rewrite")
                line = raw
            if line:
                self._emit(line)
        with self.catalog_changed:
            unfinished = list(self.discoveries.values())
            self.discoveries.clear()
            self.catalog_changed.notify_all()
        for discovery in unfinished:
            self._emit(self._reply(discovery.request_id,
                                   mcp_deferred.content("Upstream exited during tool discovery.", error=True)))
        with self.catalog_changed:
            workflows = list(self.workflow_requests.values())
            self.workflow_requests.clear()
            pending = [rid for rid, (method, _t, _f) in self.pending.items() if method in ("tools/call", "tools/list")]
            for rid in pending:
                self.pending.pop(rid, None)
            self.catalog_changed.notify_all()
        for wf in workflows:
            self._emit(self._reply(wf.request_id, mcp_deferred.content(
                "Workflow aborted: upstream exited. Completed steps: " + json.dumps(wf.status), error=True)))
        for rid in pending:
            self._emit(self._line({"jsonrpc": "2.0", "id": rid,
                                   "error": {"code": -32000, "message": "Upstream MCP server exited before responding."}}))
        return child.wait()


def auto_tool_flag(log: Any = None) -> str:
    """Capability-aware exposure: defer only when Terser's per-tool policy preserves approval.

    Otherwise expose tools individually so host per-tool approval is never silently replaced."""
    try:
        from runtime import mcp_catalog_mode
        caps = {"accept_wrapper_approval": os.environ.get("TERSER_MCP_ACCEPT_WRAPPER_APPROVAL") == "1"}
        sel = mcp_catalog_mode.diagnostics(caps)["selection"]
        flag = "--defer-tools" if sel.get("mode") == mcp_catalog_mode.DEFERRED else "--eager-tools"
        note = f"{sel.get('mode')}: {sel.get('reason')}"
    except Exception as exc:  # fail toward individually exposed tools
        flag, note = "--eager-tools", f"eager: selection unavailable ({type(exc).__name__})"
    if log is not None:
        try:
            print(f"[terser mcp_proxy] auto-tools -> {note}", file=log)
        except Exception:
            pass
    return flag


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    flags: list[str] = []
    if "--" in args:
        flags = args[: args.index("--")]
        args = args[args.index("--") + 1 :]
    modes = {"--defer-tools", "--eager-tools", "--lazy-tools", "--no-desc", "--auto-tools"}
    if not args or set(flags) - modes or len(set(flags)) > 1:
        print("Usage: mcp_proxy.py [--auto-tools | --defer-tools | --eager-tools | --lazy-tools | --no-desc] -- <server command> [args...]", file=sys.stderr)
        return 2
    if "--auto-tools" in flags:
        flags = [auto_tool_flag(sys.stderr)]
    if os.environ.get("TERSER_DISABLE") == "1":
        from runtime.config import no_window_kwargs

        return subprocess.call(args, **no_window_kwargs())
    return _Proxy(args, lazy_tools="--lazy-tools" in flags, keep_desc=not flags or "--no-desc" in flags,
                  defer_tools="--defer-tools" in flags).run()


if __name__ == "__main__":
    sys.exit(main())
