"""MCP tool schema definitions for Terser's AST index server.

Extracted from :mod:`runtime.index_mcp` to keep schema metadata separated from
symbol indexing and graph query logic. Re-exported by ``runtime.index_mcp``.
"""
from __future__ import annotations

from typing import Any

_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "menu",
        "description": "Find Terser index actions and args by task keywords or exact action name.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "offset": {"type": "integer"}},
        },
    },
    {
        "name": "route",
        "description": "Recommend best index action for a task.",
        "inputSchema": {
            "type": "object",
            "properties": {"task": {"type": "string"}, "repo": {"type": "string"}},
            "required": ["task"],
        },
    },
    {
        "name": "order",
        "description": "Run any Terser index action (see `menu`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "args": {"type": "object"},
                "allow_state_change": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "index_folder",
        "description": "Index a local repo folder.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "search_symbols",
        "description": "Search indexed symbols by name (repo optional if cwd or sole repo is indexed).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_symbol_source",
        "description": "Fetch exact symbol source, optionally restricted to inclusive file lines.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "symbol_id": {"type": "string"},
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            "required": ["symbol_id"],
        },
    },
]

_HUD_APP_URI = "ui://terser/hud.html"
_HUD_APP_MIME = "text/html;profile=mcp-app"
_HUD_APP_META = {"ui": {"prefersBorder": False}}

_HUD_CONFIG_BOOL_KEYS = frozenset({
    "enabled", "shadow", "read_cache", "delta_diff", "outline_first", "form_repair",
    "bash_compress", "cmd_delta", "fts_sandbox", "loop_guard", "mcp_refetch_guard",
    "repo_map", "index_auto_reindex",
    "subagent_model_routing", "subagent_auto_spawn", "subagent_verify",
})
_HUD_CONFIG_STR_KEYS = frozenset({
    "subagent_cheap_model",
    "subagent_cheap_effort",
    "subagent_cheap_model_antigravity",
    "subagent_cheap_effort_antigravity",
    "toolprune",
    "code_discipline",
})
_HUD_CONFIG_FLOAT_KEYS = frozenset({
    "price_input_per_mtok", "price_output_per_mtok", "cache_write_mult", "cache_read_mult",
})

_ANTIGRAVITY_APP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "terser_hud",
        "title": "Terser HUD",
        "description": "Open the live Terser HUD (token savings, API usage, costs, context fill, quality grade, router & engine controls).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "view": {"type": "string", "description": "Initial view: 'hud' or 'details'."},
                "cwd": {"type": "string"},
                "session_id": {"type": "string"},
            },
        },
        "_meta": {
            "ui": {"resourceUri": _HUD_APP_URI, "visibility": ["model", "app"]},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Terser HUD"},
                    {"type": "global", "title": "Terser Dashboard"},
                ]
            },
        },
    },
    {
        "name": "terser_hud_snapshot",
        "title": "Refresh Terser HUD",
        "description": "Fetch a fresh Terser HUD telemetry snapshot for the UI.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string"},
                "session_id": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "terser_hud_set_config",
        "title": "Update Terser HUD Setting",
        "description": "Update an allowlisted Terser setting from the HUD UI and return a fresh snapshot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "updates": {"type": "object"},
                "cwd": {"type": "string"},
                "session_id": {"type": "string"},
            },
            "required": ["updates"],
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]
