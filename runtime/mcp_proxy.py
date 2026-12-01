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
* Default (also ``--defer-tools``): expose search and call; fetch schemas on demand.
* ``--eager-tools``: expose upstream tools by name with shortened schemas.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_THIS = Path(__file__).resolve()
if str(_THIS.parents[1]) not in sys.path:
    sys.path.insert(0, str(_THIS.parents[1]))

from runtime import mcp_deferred

_DESC_MAX = 300
_PARAM_DESC_MAX = 160
_COMPRESS_MIN = 600
_LOSSLESS_MAX = 8000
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
    if result.get("isError") or not isinstance(result.get("content"), list):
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


@dataclass
class _Discovery:
    request_id: int | str
    arguments: dict[str, Any]
    generation: int
    catalog: dict[str, dict[str, Any]] = field(default_factory=dict)
    cursors: set[str] = field(default_factory=set)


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
        self.selections: dict[int | str, str] = {}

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

    def _request_page(self, child: subprocess.Popen, discovery: _Discovery, cursor: str = "",
                      previous_id: str = "") -> None:
        request_id = self.discovery_prefix + uuid.uuid4().hex
        with self.upstream_lock:
            with self.catalog_changed:
                if previous_id and self.discoveries.pop(previous_id, None) is None:
                    return
                self.discoveries[request_id] = discovery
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
                if catalog is None:
                    try:
                        self._request_page(child, _Discovery(request_id, args, generation))
                        return None
                    except OSError:
                        error = "Upstream closed during tool discovery."
                else:
                    self._emit(self._reply(request_id, mcp_deferred.search(catalog, args)))
                    return None
        elif isinstance(args, dict) and name == mcp_deferred.CALL:
            tool, arguments, pointer = args.get("tool"), args.get("arguments", {}), args.get("select", "")
            error = "Provide a tool name, arguments object, and optional JSON Pointer(s) (e.g. /items/*/id)."
            _ptr_re = re.compile(r"/(?:[^~]|~[01])*")
            ptr_ok = (
                (isinstance(pointer, str) and len(pointer) <= 512 and (not pointer or bool(_ptr_re.fullmatch(pointer))))
                or (isinstance(pointer, list) and 1 <= len(pointer) <= 12
                    and all(isinstance(p, str) and len(p) <= 512 and bool(_ptr_re.fullmatch(p)) for p in pointer))
            )
            if isinstance(tool, str) and tool and isinstance(arguments, dict) and ptr_ok:
                with self.lock:
                    known = self.catalog is not None and tool in self.catalog
                    if known:
                        self.pending[request_id] = ("tools/call", tool, True)
                        if pointer:
                            self.selections[request_id] = pointer
                if known:
                    return self._line(dict(msg, params=dict(params, name=tool, arguments=arguments)))
                error = "Tool is outside the current catalog. Run terser_tool_search first."
        elif name not in (mcp_deferred.SEARCH, mcp_deferred.CALL):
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
                detail = str(error.get("message", ""))[:200] if isinstance(error, dict) else ""
                raise ValueError("Upstream tool listing failed." + (f" {detail}" if detail else ""))
            for tool in result["tools"]:
                if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                    discovery.catalog[tool["name"]] = tool
            if cursor := result.get("nextCursor"):
                if not isinstance(cursor, str) or cursor in discovery.cursors or len(discovery.cursors) >= 127:
                    raise ValueError("Upstream tool listing exceeded pagination limits or returned an invalid cursor.")
                discovery.cursors.add(cursor)
                self._request_page(child, discovery, cursor, msg["id"])
                return True, b""
            with self.lock:
                if self.catalog_generation != discovery.generation:
                    raise ValueError("Tools changed during discovery. Search again.")
                self.catalog = discovery.catalog
            reply = mcp_deferred.search(discovery.catalog, discovery.arguments)
        except (ValueError, OSError) as exc:
            reply = mcp_deferred.content(str(exc), error=True)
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
        if "method" in msg or type(msg.get("id")) not in (int, str):
            return raw
        with self.lock:
            method, tool, first_page = self.pending.pop(msg["id"], ("", "", True))
            pointer = self.selections.pop(msg["id"], "")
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
            if pointer:
                result = mcp_deferred.select_result(result, pointer)
            new = result if result is not msg["result"] else compress_call_result(result, f"mcp:{self.label}:{tool}")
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
        return child.wait()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    flags: list[str] = []
    if "--" in args:
        flags = args[: args.index("--")]
        args = args[args.index("--") + 1 :]
    modes = {"--defer-tools", "--eager-tools", "--lazy-tools", "--no-desc"}
    if not args or set(flags) - modes or len(set(flags)) > 1:
        print("Usage: mcp_proxy.py [--defer-tools | --eager-tools | --lazy-tools | --no-desc] -- <server command> [args...]", file=sys.stderr)
        return 2
    if os.environ.get("TERSER_DISABLE") == "1":
        from runtime.config import no_window_kwargs

        return subprocess.call(args, **no_window_kwargs())
    return _Proxy(args, lazy_tools="--lazy-tools" in flags, keep_desc="--no-desc" in flags,
                  defer_tools=not flags or "--defer-tools" in flags).run()


if __name__ == "__main__":
    sys.exit(main())
