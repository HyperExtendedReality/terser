"""Local, read-only probes for Terser's host entry points."""
from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping, Sequence

COUNTER_TOOLS = {"menu", "route", "order", "index_folder", "search_symbols", "get_symbol_source"}


def probe_mcp(
    command: Sequence[str], env: Mapping[str, str], cwd: str, *, expected_tools: set[str] | None = None,
) -> int:
    expected = COUNTER_TOOLS if expected_tools is None else expected_tools
    requests = (
        {"id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "terser-doctor", "version": "1"},
        }},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "ping"},
    )
    wire = "".join(json.dumps(dict(request, jsonrpc="2.0")) + "\n" for request in requests)
    from runtime.config import no_window_kwargs

    run = subprocess.run(command, input=wire, cwd=cwd, env={**os.environ, **env},
                         text=True, encoding="utf-8", capture_output=True, timeout=10,
                         **no_window_kwargs())
    if run.returncode:
        raise ValueError(f"MCP process exited with status {run.returncode}")
    messages = list(map(json.loads, run.stdout.splitlines()))
    if any(not isinstance(message, dict) for message in messages):
        raise ValueError("MCP returned a non-object message")
    replies = {message.get("id"): message for message in messages}
    results = {i: replies.get(i, {}).get("result") for i in (1, 2, 3)}
    hello, listing = results[1], results[2]
    server = hello.get("serverInfo") if isinstance(hello, dict) else None
    if not isinstance(server, dict) or server.get("name") != "terser-index" or results[3] != {}:
        raise ValueError("Unexpected MCP handshake")
    tools = listing.get("tools", []) if isinstance(listing, dict) else []
    if (
        not isinstance(tools, list) or len(tools) != len(expected)
        or any(
            not isinstance(tool, dict) or not isinstance(tool.get("name"), str)
            or not isinstance(tool.get("inputSchema"), dict) or tool["inputSchema"].get("type") != "object"
            for tool in tools
        )
        or {tool["name"] for tool in tools} != expected
    ):
        raise ValueError("Unexpected MCP tool surface or input schemas")
    return len(tools)
