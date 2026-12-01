"""Progressive tool discovery and result selection for the stdio MCP proxy."""
from __future__ import annotations

import json
import re
from typing import Any

SEARCH = "terser_tool_search"
CALL = "terser_tool_call"
TOOLS = [
    {
        "name": SEARCH,
        "description": "Find tools by task keywords or get the full schema for an exact tool name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "tool": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 12},
                "offset": {"type": "integer", "minimum": 0},
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": CALL,
        "description": "Call a tool from terser_tool_search. Optionally return only a JSON Pointer selection from its result.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool": {"type": "string"},
                "arguments": {"type": "object"},
                "select": {"type": "string", "maxLength": 512},
            },
            "required": ["tool"],
        },
    },
]


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def content(text: str, *, error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        result["isError"] = True
    return result


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text).casefold()))


def ranked_names(descriptions: dict[str, str], query: str) -> list[str]:
    terms = _words(query)
    if not terms:
        return sorted(descriptions) if not query else []
    matches = []
    for name, description in descriptions.items():
        score = 4 * len(_words(name) & terms) + len(_words(description) & terms)
        if score:
            matches.append((-score, name))
    return [name for _, name in sorted(matches)]


def search(catalog: dict[str, dict[str, Any]], args: dict[str, Any]) -> dict[str, Any]:
    exact = args.get("tool")
    if exact:
        tool = catalog.get(exact)
        return content(compact(tool)) if tool is not None else content("Unknown tool. Search by query.", error=True)
    query = args.get("query", "")
    match = catalog.get(query)
    if match is not None:
        return content(compact(match))
    descriptions = {name: str(tool.get("description") or "") for name, tool in catalog.items()}
    ranked = ranked_names(descriptions, query)
    limit, offset = args.get("limit", 6), args.get("offset", 0)
    if query and len(ranked) == 1 and offset == 0:
        return content(compact(catalog[ranked[0]]))
    rows = []
    for name in ranked[offset:offset + limit]:
        desc = " ".join(descriptions[name].split())[:120]
        rows.append(f"{name} — {desc}" if desc else name)
    if len(ranked) > offset + limit:
        rows.append(f"Continue with offset={offset + limit}.")
    return content("\n".join(rows) if rows else "No matching tools.")


def select_result(result: dict[str, Any], pointer: str) -> dict[str, Any]:
    """Project successful JSON results. Preserve mixed content, errors, and metadata."""
    items = result.get("content", [])
    if result.get("isError") or not isinstance(items, list) or len(items) > 1:
        return result
    item = items[0] if items else {"type": "text", "text": ""}
    if not isinstance(item, dict) or item.get("type") != "text" or not isinstance(item.get("text"), str):
        return result
    try:
        if "structuredContent" in result:
            node = result["structuredContent"]
            if items and json.loads(item["text"]) != node:
                return result  # The text can contain independent warnings or other context.
        else:
            node = json.loads(item["text"])
        for segment in pointer[1:].split("/"):
            key = segment.replace("~1", "/").replace("~0", "~")
            if isinstance(node, dict):
                node = node[key]
            elif isinstance(node, list) and re.fullmatch(r"0|[1-9][0-9]*", key):
                node = node[int(key)]
            else:
                return result
        projected = dict(result, content=[dict(item, text=compact(node))])
        projected.pop("structuredContent", None)
        if len(compact(projected)) < len(compact(result)):
            return projected
    except (KeyError, IndexError, ValueError, RecursionError):
        pass
    return result
