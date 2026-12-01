"""Progressive tool discovery, BM25 retrieval, schema compaction, and result projection for the stdio MCP proxy."""
from __future__ import annotations

import json
import math
import re
from typing import Any

SEARCH = "terser_tool_search"
CALL = "terser_tool_call"
TOOLS = [
    {
        "name": SEARCH,
        "description": "Find tools by task keywords or get compact full schemas for one or more exact tool names.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "tool": {"type": "string"},
                "tools": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
                "limit": {"type": "integer", "minimum": 1, "maximum": 12},
                "offset": {"type": "integer", "minimum": 0},
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": CALL,
        "description": "Call a tool from terser_tool_search. Optionally project its JSON result via JSON Pointer(s) (supports * array wildcard).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool": {"type": "string"},
                "arguments": {"type": "object"},
                "select": {
                    "oneOf": [
                        {"type": "string", "maxLength": 512},
                        {"type": "array", "items": {"type": "string", "maxLength": 512}, "maxItems": 12},
                    ]
                },
            },
            "required": ["tool"],
        },
    },
]

_SYNONYMS: dict[str, tuple[str, ...]] = {
    "get": ("read", "fetch", "show", "load", "retrieve"),
    "read": ("get", "fetch", "open", "view"),
    "fetch": ("get", "read", "retrieve", "pull"),
    "delete": ("remove", "rm", "destroy", "drop", "purge"),
    "remove": ("delete", "rm", "drop"),
    "list": ("find", "search", "query", "browse", "ls"),
    "find": ("search", "list", "query", "lookup"),
    "search": ("find", "query", "list", "lookup", "grep"),
    "edit": ("update", "patch", "modify", "write", "set"),
    "update": ("edit", "patch", "modify", "set"),
    "create": ("add", "new", "make", "insert", "post"),
    "add": ("create", "new", "insert", "append"),
}


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def content(text: str, *, error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        result["isError"] = True
    return result


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text).casefold()))


def _expand_terms(terms: set[str]) -> tuple[set[str], set[str]]:
    expanded: set[str] = set()
    for t in terms:
        expanded.update(_SYNONYMS.get(t, ()))
    expanded -= terms
    return terms, expanded


def compact_schema(tool: dict[str, Any]) -> dict[str, Any]:
    """Losslessly compact a tool schema: strip $schema/redundant titles/empty examples, cap verbose prose."""
    out = dict(tool)
    if isinstance(out.get("description"), str) and len(out["description"]) > 240:
        out["description"] = out["description"][:237].rstrip() + "..."
    schema = out.get("inputSchema")
    if isinstance(schema, dict):
        out["inputSchema"] = _compact_json_schema(schema)
    return out


def _compact_json_schema(node: Any, prop_name: str = "") -> Any:
    if not isinstance(node, dict):
        return node
    cleaned: dict[str, Any] = {}
    for k, v in node.items():
        if k == "$schema":
            continue
        if k == "examples" and (not v or v == []):
            continue
        if k == "title" and isinstance(v, str) and prop_name and v.replace(" ", "_").lower() == prop_name.lower():
            continue
        if k == "description" and isinstance(v, str) and len(v) > 160:
            cleaned[k] = " ".join(v.split())[:157].rstrip() + "..."
        elif k == "properties" and isinstance(v, dict):
            cleaned[k] = {pk: _compact_json_schema(pv, pk) for pk, pv in v.items()}
        elif k == "items" and isinstance(v, dict):
            cleaned[k] = _compact_json_schema(v)
        elif k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
            cleaned[k] = [_compact_json_schema(sub) for sub in v]
        else:
            cleaned[k] = v
    return cleaned


def _param_terms(tool: dict[str, Any]) -> tuple[set[str], set[str]]:
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict):
        return set(), set()
    props = schema.get("properties")
    if not isinstance(props, dict):
        return set(), set()
    p_names: set[str] = set()
    p_descs: set[str] = set()
    for pk, pv in props.items():
        p_names.update(_words(str(pk)))
        if isinstance(pv, dict) and isinstance(pv.get("description"), str):
            p_descs.update(_words(pv["description"]))
    return p_names, p_descs


def ranked_names(
    descriptions: dict[str, str],
    query: str,
    *,
    catalog: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    terms = _words(query)
    if not terms:
        return sorted(descriptions) if not query else []
    exact_terms, syn_terms = _expand_terms(terms)
    all_docs = list(descriptions.keys())
    n_docs = max(1, len(all_docs))
    df: dict[str, int] = {}
    doc_fields: dict[str, tuple[set[str], set[str], set[str], set[str]]] = {}
    for name in all_docs:
        nw = _words(name)
        dw = _words(descriptions[name])
        pn, pd = _param_terms(catalog[name]) if (catalog and name in catalog) else (set(), set())
        doc_fields[name] = (nw, dw, pn, pd)
        for tok in nw | dw | pn | pd:
            df[tok] = df.get(tok, 0) + 1

    def idf(tok: str) -> float:
        return math.log(1.0 + (n_docs - df.get(tok, 0) + 0.5) / (df.get(tok, 0) + 0.5))

    matches: list[tuple[float, str]] = []
    for name in all_docs:
        nw, dw, pn, pd = doc_fields[name]
        score = 0.0
        for t in exact_terms:
            w = idf(t)
            if t in nw:
                score += 4.0 * w
            if t in pn:
                score += 2.0 * w
            if t in dw:
                score += 1.2 * w
            if t in pd:
                score += 0.8 * w
        for t in syn_terms:
            w = idf(t) * 0.45
            if t in nw:
                score += 2.5 * w
            elif t in pn or t in dw:
                score += 1.0 * w
        if score > 0.0:
            matches.append((-score, name))
    return [name for _, name in sorted(matches)]


def search(catalog: dict[str, dict[str, Any]], args: dict[str, Any]) -> dict[str, Any]:
    batch = args.get("tools")
    if isinstance(batch, list) and batch:
        found = [compact_schema(catalog[t]) for t in batch[:8] if isinstance(t, str) and t in catalog]
        missing = [t for t in batch[:8] if isinstance(t, str) and t not in catalog]
        if not found:
            return content("Unknown tool(s). Search by query.", error=True)
        payload: Any = {"tools": found, "missing": missing} if missing else found
        return content(compact(payload))
    exact = args.get("tool")
    if exact:
        tool = catalog.get(exact)
        return content(compact(compact_schema(tool))) if tool is not None else content("Unknown tool. Search by query.", error=True)
    query = args.get("query", "")
    match = catalog.get(query)
    if match is not None:
        return content(compact(compact_schema(match)))
    descriptions = {name: str(tool.get("description") or "") for name, tool in catalog.items()}
    ranked = ranked_names(descriptions, query, catalog=catalog)
    limit, offset = args.get("limit", 6), args.get("offset", 0)
    if query and len(ranked) == 1 and offset == 0:
        return content(compact(compact_schema(catalog[ranked[0]])))
    rows = []
    for name in ranked[offset:offset + limit]:
        desc = " ".join(descriptions[name].split())[:120]
        rows.append(f"{name} — {desc}" if desc else name)
    if len(ranked) > offset + limit:
        rows.append(f"Continue with offset={offset + limit}.")
    return content("\n".join(rows) if rows else "No matching tools.")


def _resolve_pointer(node: Any, segments: list[str]) -> Any:
    if not segments:
        return node
    seg = segments[0]
    rest = segments[1:]
    if seg == "*" and isinstance(node, list):
        return [_resolve_pointer(el, rest) for el in node]
    key = seg.replace("~1", "/").replace("~0", "~")
    if isinstance(node, dict):
        return _resolve_pointer(node[key], rest)
    if isinstance(node, list) and re.fullmatch(r"0|[1-9][0-9]*", key):
        return _resolve_pointer(node[int(key)], rest)
    raise KeyError(key)


def select_result(result: dict[str, Any], pointer: str | list[str]) -> dict[str, Any]:
    """Project successful JSON results via one or more JSON Pointers (supporting `*` array wildcards)."""
    items = result.get("content", [])
    if result.get("isError") or not isinstance(items, list) or len(items) > 1:
        return result
    item = items[0] if items else {"type": "text", "text": ""}
    if not isinstance(item, dict) or item.get("type") != "text" or not isinstance(item.get("text"), str):
        return result
    try:
        if "structuredContent" in result:
            root = result["structuredContent"]
            if items and json.loads(item["text"]) != root:
                return result  # The text can contain independent warnings or other context.
        else:
            root = json.loads(item["text"])
        if isinstance(pointer, list):
            node: Any = {p: _resolve_pointer(root, p[1:].split("/")) for p in pointer if isinstance(p, str) and p.startswith("/")}
        else:
            node = _resolve_pointer(root, pointer[1:].split("/"))
        projected = dict(result, content=[dict(item, text=compact(node))])
        projected.pop("structuredContent", None)
        if len(compact(projected)) < len(compact(result)):
            return projected
    except (KeyError, IndexError, ValueError, RecursionError):
        pass
    return result
