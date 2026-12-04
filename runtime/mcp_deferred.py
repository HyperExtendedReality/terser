"""Progressive tool discovery, BM25 retrieval, schema compaction, and result projection for the stdio MCP proxy."""
from __future__ import annotations

import json
import hashlib
import math
import re
import threading
from collections import OrderedDict
from typing import Any

_FILTER_SCHEMA = {"type": "object", "properties": {"field": {"type": "string", "maxLength": 128}, "equals": {}, "op": {"type": "string", "enum": ["eq", "ne", "in", "gt", "gte", "lt", "lte", "contains", "startswith", "exists"]}, "value": {}}, "required": ["field"], "additionalProperties": False}
TRANSFORM_SCHEMA = {"type": "object", "additionalProperties": False, "properties": {
    "filter": _FILTER_SCHEMA,
    "sort": {"type": "object", "properties": {"field": {"type": "string", "maxLength": 128}, "descending": {"type": "boolean"}}, "required": ["field"], "additionalProperties": False},
    "aggregate": {"type": "object", "properties": {"op": {"type": "string", "enum": ["sum", "min", "max", "avg", "distinct", "count_by"]}, "field": {"type": "string", "maxLength": 128}}, "required": ["op", "field"], "additionalProperties": False},
    "fields": {"type": "array", "items": {"type": "string", "maxLength": 128}, "maxItems": 32},
    "offset": {"type": "integer", "minimum": 0, "maximum": 10000},
    "limit": {"type": "integer", "minimum": 0, "maximum": 10000},
    "count": {"type": "boolean"}}}

SEARCH = "terser_tool_search"
CALL = "terser_tool_call"
WORKFLOW = "terser_workflow"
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
                "format": {"type": "string", "enum": ["text", "structured"], "description": "Structured returns compact metadata, not full schemas."},
                "fields": {"type": "array", "items": {"type": "string", "enum": ["description", "server", "required", "arguments", "annotations"]}, "uniqueItems": True, "maxItems": 5, "description": "Optional structured metadata projection; name is always included."},
                "generation": {"type": "string", "description": "Generation from a previous structured page; reject if catalog changed."},
                "cursor": {"type": "string", "description": "Continuation from nextCursor. Repeat the same query, filters and limit; do not supply offset or generation."},
                "readOnly": {"type": "boolean", "description": "Filter by explicitly declared readOnlyHint; unknown hints do not match."},
                "destructive": {"type": "boolean", "description": "Filter by explicitly declared destructiveHint; unknown hints do not match."},
                "argument": {"type": "string", "description": "Filter by nested argument path or name."},
                "server": {"type": "string", "description": "Filter by server namespace (name prefix or _meta.server)."},
                "idempotent": {"type": "boolean", "description": "Filter by explicitly declared idempotentHint."},
                "openWorld": {"type": "boolean", "description": "Filter by explicitly declared openWorldHint."},
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": CALL,
        "description": "Call a tool from terser_tool_search. Optionally project its JSON result via JSON Pointer(s) (supports * array wildcard). An argument value may be {\"$handle\": id} to inject a scoped single-use handle created by terser_workflow.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool": {"type": "string"},
                "arguments": {"type": "object"},
                "transform": dict(TRANSFORM_SCHEMA, description="Bounded local transform of a JSON array of objects (filter, sort, aggregate, page, project). Unsafe or unrecoverable responses are returned unchanged."),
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
    {
        "name": WORKFLOW,
        "description": "Run a bounded programmatic workflow over catalog tools: several upstream calls whose intermediate results stay local. Each step's tool must already be in the catalog; a $from reference pulls a prior step's projected result into later arguments. Only the final projection returns.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["steps"],
                    "properties": {
                        "steps": {
                            "type": "array", "minItems": 1, "maxItems": 8,
                            "items": {
                                "type": "object", "additionalProperties": False,
                                "required": ["tool"],
                                "properties": {
                                    "id": {"type": "string", "maxLength": 64},
                                    "tool": {"type": "string", "maxLength": 512},
                                    "arguments": {"type": "object"},
                                    "outputHandle": {"type": "boolean", "description": "Store this step's projected result as a scoped single-use handle; only the handle id can reach the model."},
                                    "select": {"oneOf": [{"type": "string", "maxLength": 512}, {"type": "array", "items": {"type": "string", "maxLength": 512}, "maxItems": 12}]},
                                    "transform": TRANSFORM_SCHEMA,
                                },
                            },
                        },
                        "return": {
                            "type": "object", "additionalProperties": False,
                            "required": ["step"],
                            "properties": {
                                "step": {"oneOf": [{"type": "integer", "minimum": 0}, {"type": "string", "maxLength": 64}]},
                                "select": {"oneOf": [{"type": "string", "maxLength": 512}, {"type": "array", "items": {"type": "string", "maxLength": 512}, "maxItems": 12}]},
                            },
                        },
                    },
                },
            },
            "required": ["workflow"],
        },
        "annotations": {"readOnlyHint": False},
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
    "issue": ("ticket", "bug"),
    "ticket": ("issue", "bug"),
    "repository": ("repo",),
    "repo": ("repository",),
    "permission": ("authorization", "access"),
    "send": ("post", "publish", "notify", "message", "deliver"),
    "post": ("send", "publish", "create"),
    "run": ("execute", "exec", "invoke", "start"),
    "execute": ("run", "exec", "invoke"),
    "download": ("fetch", "get", "retrieve"),
    "upload": ("put", "push", "attach"),
    "email": ("mail", "message"),
    "mail": ("email", "message"),
    "file": ("document", "path", "blob"),
    "pr": ("pull", "request"),
    "comment": ("note", "reply", "annotate"),
    "rename": ("move", "update"),
    "move": ("rename", "relocate"),
    "close": ("resolve", "finish"),
    "status": ("state", "health"),
    "summarize": ("summary", "digest"),
}

# Cache only ranked names, never tool arguments or results. The full catalog
# fingerprint prevents a refreshed catalog from reusing stale rankings. Bound
# both entry count and query length to limit retained data and memory use.
_RANK_CACHE: OrderedDict[tuple[str, str], tuple[str, ...]] = OrderedDict()
_RANK_CACHE_LOCK = threading.Lock()
_RANK_CACHE_LIMIT = 64
_FILTER_KEYS = ("generation", "cursor", "readOnly", "destructive", "argument", "server", "idempotent", "openWorld")


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def content(text: str, *, error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        result["isError"] = True
    return result


try:  # Optional Rust kernel; the in-module fallback below is the reference.
    from runtime.native_kernels import split_identifier as _native_split
except Exception:  # ImportError/AttributeError or an unusable binary
    _native_split = None

_CAMEL_ACRONYM = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_LOWER_UPPER = re.compile(r"([a-z0-9])([A-Z])")
_RUN = re.compile(r"[^\W_]+")


def _split_identifier(run: str) -> list[str]:
    """Split one alphanumeric run (camelCase, acronyms) into lowercase parts."""
    if _native_split is not None:
        try:
            parts = _native_split(run)
            if isinstance(parts, list) and all(isinstance(p, str) for p in parts):
                return [p.casefold() for p in parts if p]
        except Exception:
            pass
    spaced = _CAMEL_LOWER_UPPER.sub(r"\1 \2", _CAMEL_ACRONYM.sub(r"\1 \2", run))
    return _RUN.findall(spaced.casefold())


def _sequence(text: str) -> list[str]:
    """Ordered identifier parts of ``text`` (snake, kebab, camel and acronyms)."""
    out: list[str] = []
    for run in _RUN.findall(text):
        out.extend([run.casefold()] if run.islower() or run.isdigit() else _split_identifier(run))
    return out


def _words(text: str) -> set[str]:
    """Term set: split parts plus each whole run, so ``s3`` and ``createIssue`` stay findable."""
    out: set[str] = set()
    for run in _RUN.findall(text):
        out.add(run.casefold())
        if not (run.islower() or run.isdigit()):
            out.update(_split_identifier(run))
    return out


def _expand_terms(terms: set[str]) -> tuple[set[str], set[str]]:
    expanded: set[str] = set()
    for t in terms:
        expanded.update(_SYNONYMS.get(t, ()))
    expanded -= terms
    return terms, expanded


def compact_schema(tool: dict[str, Any]) -> dict[str, Any]:
    """Return the complete tool definition for compact JSON serialization.

    Search results are abbreviated, but hydration must retain instructions and
    the schema dialect: descriptions can contain required calling conventions and
    removing $schema can change how validation keywords are interpreted.
    """
    return dict(tool)


def _generation(catalog: dict[str, dict[str, Any]]) -> str:
    """Fingerprint full declarations, including annotations, for pagination checks."""
    raw = json.dumps(catalog, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _argument_paths(tool: dict[str, Any]) -> tuple[list[str], bool]:
    """Return bounded declared property paths, not an expanded or validated schema."""
    root = tool.get("inputSchema")
    stack: list[tuple[Any, str, int]] = [(root, "", 0)]
    paths: set[str] = set()
    seen: set[tuple[int, str]] = set()
    visited = 0
    truncated = False
    while stack:
        node, prefix, depth = stack.pop()
        if not isinstance(node, dict):
            continue
        if (id(node), prefix) in seen:
            # A recursive schema cannot be exhaustively enumerated as paths.
            truncated = True
            continue
        if depth > 12 or visited >= 512 or len(paths) >= 128:
            truncated = True
            continue
        seen.add((id(node), prefix))
        visited += 1
        reference = node.get("$ref")
        if reference is not None:
            # Only follow local JSON pointers. Never perform I/O during search.
            target = root
            if isinstance(reference, str) and reference.startswith("#/"):
                try:
                    for part in reference[2:].split("/"):
                        if re.search(r"~(?![01])", part):
                            raise KeyError(part)
                        part = part.replace("~1", "/").replace("~0", "~")
                        target = target[part]
                    if not isinstance(target, dict):
                        raise KeyError(reference)
                    stack.append((target, prefix, depth + 1))
                except (KeyError, TypeError):
                    truncated = True
            else:
                truncated = True
        properties = node.get("properties")
        if isinstance(properties, dict):
            if len(properties) > 128:
                truncated = True
            for key, value in list(properties.items())[:128]:
                if not isinstance(key, str):
                    continue
                name = key[:256]
                if name != key:
                    truncated = True
                path = f"{prefix}.{name}" if prefix else name
                paths.add(path)
                stack.append((value, path, depth + 1))
        for key in ("items", "additionalProperties", "if", "then", "else", "not", "contains", "propertyNames"):
            if isinstance(node.get(key), dict):
                stack.append((node[key], prefix, depth + 1))
        for key in ("oneOf", "anyOf", "allOf", "prefixItems"):
            values = node.get(key)
            if isinstance(values, list):
                if len(values) > 128:
                    truncated = True
                stack.extend((value, prefix, depth + 1) for value in values[:128])
        # Pattern keys and dependent schemas do not map to fixed argument
        # names. Report incomplete coverage rather than claiming absence.
        if any(key in node for key in ("patternProperties", "dependentSchemas", "dependencies")):
            truncated = True
    return sorted(paths)[:128], truncated or len(paths) > 128


def _param_terms(tool: dict[str, Any]) -> tuple[set[str], set[str]]:
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict):
        return set(), set()
    p_names: set[str] = set()
    p_descs: set[str] = set()
    # Iterative, bounded traversal avoids pathological or recursive schemas.
    stack: list[tuple[Any, int]] = [(schema, 0)]
    seen: set[int] = set()
    visited = 0
    while stack and visited < 512:
        node, depth = stack.pop()
        if depth > 12 or not isinstance(node, (dict, list)) or id(node) in seen:
            continue
        seen.add(id(node))
        visited += 1
        if isinstance(node, list):
            stack.extend((v, depth + 1) for v in node[:128])
            continue
        for key in ("description", "title"):
            if isinstance(node.get(key), str):
                p_descs.update(_words(node[key][:4096]))
        properties = node.get("properties")
        if isinstance(properties, dict):
            for key in list(properties)[:128]:
                p_names.update(_words(str(key)[:256]))
        for key in ("properties", "items", "anyOf", "oneOf", "allOf", "$defs", "definitions", "additionalProperties"):
            value = node.get(key)
            if key in ("properties", "$defs", "definitions") and isinstance(value, dict):
                stack.extend((v, depth + 1) for v in list(value.values())[:128])
            elif isinstance(value, (dict, list)):
                stack.append((value, depth + 1))
    annotations = tool.get("annotations")
    if isinstance(annotations, dict):
        for key, value in list(annotations.items())[:64]:
            p_descs.update(_words(str(key)))
            if isinstance(value, str):
                p_descs.update(_words(value[:1024]))
    return p_names, p_descs


_READ_VERBS = frozenset({"get", "read", "fetch", "show", "load", "retrieve", "open", "view",
                         "list", "find", "search", "query", "browse", "ls", "lookup", "inspect", "describe"})
_WRITE_VERBS = frozenset({"delete", "remove", "rm", "destroy", "drop", "purge", "create", "add",
                          "new", "make", "insert", "post", "edit", "update", "patch", "modify",
                          "write", "set", "deploy", "publish", "upload"})


def _annotation_penalty(tool: dict[str, Any], terms: set[str]) -> float:
    """Deprecated flat penalty kept for shape; use _intent_multiplier."""
    return 0.0


def _intent_multiplier(tool: dict[str, Any], terms: set[str]) -> float:
    """Task-intent shaping: a confident read/write mismatch drops the tool.

    Read-oriented queries (no write verb) drop tools that declare a
    destructive hint or carry a write verb in their own name (unless they
    also declare readOnlyHint). Write-oriented queries drop declared
    read-only tools. Tools without declared hints and name verbs are
    untouched; a query that mixes read and write verbs disables shaping.
    """
    read = bool(terms & _READ_VERBS)
    write = bool(terms & _WRITE_VERBS)
    if read and write or not (read or write):
        return 1.0
    annotations = tool.get("annotations")
    annotations = annotations if isinstance(annotations, dict) else {}
    if write:
        return 0.0 if annotations.get("readOnlyHint") is True else 1.0
    # read-oriented
    if annotations.get("readOnlyHint") is True:
        return 1.0
    if annotations.get("destructiveHint") is True:
        return 0.0
    if _name_words(tool) & _WRITE_VERBS:
        return 0.0
    return 1.0


def _name_words(tool: dict[str, Any]) -> set[str]:
    name = tool.get("name")
    return _words(name) if isinstance(name, str) else set()


# Per-generation search index: term sets and document frequencies are built
# once per catalog fingerprint and invalidated whenever any declaration (or
# its annotations) changes. Only derived term sets are retained, never
# arguments or results; entry count is bounded.
_INDEX_CACHE: OrderedDict[str, tuple] = OrderedDict()
_INDEX_CACHE_LIMIT = 4
_CACHE_STATS = {"index_hits": 0, "index_builds": 0, "rank_hits": 0, "rank_builds": 0}


def cache_info() -> dict[str, Any]:
    """Counters and sizes for diagnostics and tests (no catalog content)."""
    with _RANK_CACHE_LOCK:
        return dict(_CACHE_STATS, rank_entries=len(_RANK_CACHE), index_entries=len(_INDEX_CACHE))


def clear_caches() -> None:
    with _RANK_CACHE_LOCK:
        _RANK_CACHE.clear()
        _INDEX_CACHE.clear()
        for key in _CACHE_STATS:
            _CACHE_STATS[key] = 0


def _build_index(descriptions: dict[str, str], catalog: dict[str, dict[str, Any]] | None) -> tuple:
    all_docs = list(descriptions.keys())
    df: dict[str, int] = {}
    doc_fields: dict[str, tuple] = {}
    for name in all_docs:
        nw = _words(name[:1024])
        dw = _words(descriptions[name][:8192])
        pn, pd = _param_terms(catalog[name]) if (catalog and name in catalog) else (set(), set())
        doc_fields[name] = (nw, dw, pn, pd, _sequence(name[:1024]))
        for tok in nw | dw | pn | pd:
            df[tok] = df.get(tok, 0) + 1
    return all_docs, doc_fields, df


def _index_for(descriptions: dict[str, str], catalog: dict[str, dict[str, Any]] | None, generation: str | None) -> tuple:
    if generation is not None:
        with _RANK_CACHE_LOCK:
            cached = _INDEX_CACHE.get(generation)
            if cached is not None:
                _INDEX_CACHE.move_to_end(generation)
                _CACHE_STATS["index_hits"] += 1
                return cached
    built = _build_index(descriptions, catalog)
    if generation is not None:
        with _RANK_CACHE_LOCK:
            _CACHE_STATS["index_builds"] += 1
            _INDEX_CACHE[generation] = built
            while len(_INDEX_CACHE) > _INDEX_CACHE_LIMIT:
                _INDEX_CACHE.popitem(last=False)
    return built


def _contiguous(needle: list[str], haystack: list[str]) -> bool:
    n = len(needle)
    return n > 0 and any(haystack[i:i + n] == needle for i in range(len(haystack) - n + 1))


def ranked_names(
    descriptions: dict[str, str],
    query: str,
    *,
    catalog: dict[str, dict[str, Any]] | None = None,
    generation: str | None = None,
) -> list[str]:
    terms = _words(query[:4096])
    if not terms:
        return sorted(descriptions) if not query else []
    exact_terms, syn_terms = _expand_terms(terms)
    all_docs, doc_fields, df = _index_for(descriptions, catalog, generation)
    n_docs = max(1, len(all_docs))
    query_seq = _sequence(query[:4096])
    query_joined = "".join(query_seq)

    def idf(tok: str) -> float:
        return math.log(1.0 + (n_docs - df.get(tok, 0) + 0.5) / (df.get(tok, 0) + 0.5))

    matches: list[tuple[float, str]] = []
    for name in all_docs:
        nw, dw, pn, pd, name_seq = doc_fields[name]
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
        # Preserve contiguous identifiers/phrases as stronger evidence than
        # separately matching the same words across unrelated fields. The
        # identifier forms compare snake/camel/kebab spellings of one name.
        phrase = query.strip().casefold()
        if len(phrase) >= 3:
            if phrase in name.casefold():
                score += 3.0
            elif phrase in descriptions[name][:8192].casefold():
                score += 1.0
        if len(query_seq) >= 2:
            if query_joined == "".join(name_seq):
                score += 6.0
            elif _contiguous(query_seq, name_seq):
                score += 3.0
            elif query_joined in "".join(name_seq):
                score += 1.5
        if score > 0.0 and catalog and name in catalog:
            score *= _intent_multiplier(catalog[name], exact_terms)
        if score > 0.0:
            matches.append((-score, name))
    return [name for _, name in sorted(matches)]


def _server_of(name: str, tool: dict[str, Any]) -> str:
    """Server namespace: ``_meta.server`` when declared, else the name prefix, else empty."""
    meta = tool.get("_meta")
    if isinstance(meta, dict) and isinstance(meta.get("server"), str):
        return meta["server"][:64]
    m = re.match(r"([A-Za-z0-9-]+)(?:__|:|\.|/)", name)
    return m.group(1)[:64] if m else ""


def _miss_hints(catalog: dict[str, dict[str, Any]], query: str) -> dict[str, Any]:
    """Bounded discovery aid for a query with no hits: near names and namespaces."""
    import difflib

    names = list(catalog)[:4096]
    folded = {n.casefold(): n for n in names}
    near: list[str] = []
    for word in [query.casefold().strip(), *sorted(_words(query[:256]))][:6]:
        if not word:
            continue
        for hit in difflib.get_close_matches(word, list(folded), n=3, cutoff=0.6):
            if folded[hit] not in near:
                near.append(folded[hit])
        for fold, original in folded.items():
            if len(word) >= 3 and word in fold and original not in near and len(near) < 5:
                near.append(original)
    spaces: dict[str, int] = {}
    for n in names:
        seq = _sequence(n)
        key = _server_of(n, catalog[n]) or (seq[0] if seq else "")
        if key:
            spaces[key] = spaces.get(key, 0) + 1
    top = sorted(spaces.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
    return {"didYouMean": near[:5], "namespaces": [{"name": k, "tools": v} for k, v in top]}


def search(catalog: dict[str, dict[str, Any]], args: dict[str, Any]) -> dict[str, Any]:
    batch = args.get("tools")
    if batch is not None and (not isinstance(batch, list) or len(batch) > 8 or any(not isinstance(t, str) or not t for t in batch)):
        return content("Tools must be an array of up to eight nonempty names.", error=True)
    if isinstance(batch, list) and batch:
        found = [compact_schema(catalog[t]) for t in batch[:8] if isinstance(t, str) and t in catalog]
        missing = [t for t in batch[:8] if isinstance(t, str) and t not in catalog]
        if not found:
            return content("Unknown tool(s). Search by query.", error=True)
        payload: Any = {"tools": found, "missing": missing} if missing else found
        return content(compact(payload))
    exact = args.get("tool")
    if exact:
        if not isinstance(exact, str):
            return content("Tool must be a string.", error=True)
        tool = catalog.get(exact)
        return content(compact(compact_schema(tool))) if tool is not None else content("Unknown tool. Search by query.", error=True)
    query = args.get("query", "")
    if not isinstance(query, str):
        return content("Query must be a string.", error=True)
    fields = args.get("fields")
    allowed_fields = {"description", "server", "required", "arguments", "annotations"}
    if fields is not None and (args.get("format") != "structured" or not isinstance(fields, list)
            or len(fields) > len(allowed_fields) or any(not isinstance(f, str) or f not in allowed_fields for f in fields)
            or len(set(fields)) != len(fields)):
        return content("Fields must be a unique list of supported metadata fields in structured format.", error=True)
    match = catalog.get(query)
    if match is not None and args.get("format") != "structured" and not any(k in args for k in _FILTER_KEYS):
        return content(compact(compact_schema(match)))
    generation = args.get("generation")
    if generation is not None and not isinstance(generation, str):
        return content("Generation must be a string.", error=True)
    current_generation = _generation(catalog)
    if generation is not None and generation != current_generation:
        return content("Catalog changed. Restart discovery from offset 0.", error=True)
    for field in ("readOnly", "destructive", "idempotent", "openWorld"):
        if field in args and not isinstance(args[field], bool):
            return content(f"{field} must be a boolean.", error=True)
    server = args.get("server")
    if server is not None and (not isinstance(server, str) or not server or len(server) > 64):
        return content("Server must be a nonempty string of at most 64 characters.", error=True)
    argument = args.get("argument")
    if argument is not None and (not isinstance(argument, str) or len(argument) > 256):
        return content("Argument must be a string of at most 256 characters.", error=True)
    limit, offset = args.get("limit", 6), args.get("offset", 0)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 12 or not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return content("Invalid limit or offset.", error=True)
    cursor = args.get("cursor")
    scope_parts: list[Any] = [current_generation, query, args.get("readOnly"), args.get("destructive"), argument, limit]
    if fields is not None:
        scope_parts.append(["fields", sorted(fields)])
    if any(k in args for k in ("server", "idempotent", "openWorld")):
        # Appended only when used so cursors for earlier filters are unchanged.
        scope_parts.append([args.get("server"), args.get("idempotent"), args.get("openWorld")])
    cursor_scope = hashlib.sha256(compact(scope_parts).encode("utf-8")).hexdigest()
    if cursor is not None:
        if args.get("format") != "structured" or "offset" in args or "generation" in args or not isinstance(cursor, str) or len(cursor) > 90:
            return content("Invalid cursor. Restart structured discovery from offset 0.", error=True)
        parts = cursor.split(":")
        if len(parts) != 2 or not parts[0].isascii() or not parts[0].isdigit() or parts[1] != cursor_scope:
            return content("Cursor does not match this query or the catalog changed. Restart discovery from offset 0.", error=True)
        offset = int(parts[0])
    descriptions = {name: str(tool.get("description") or "") for name, tool in catalog.items()}
    cache_key = (current_generation, hashlib.sha256(query.encode("utf-8")).hexdigest())
    cached = None
    if len(query) <= 256:
        with _RANK_CACHE_LOCK:
            cached = _RANK_CACHE.get(cache_key)
            if cached is not None:
                _RANK_CACHE.move_to_end(cache_key)
                _CACHE_STATS["rank_hits"] += 1
    if cached is None:
        ranked = ranked_names(descriptions, query, catalog=catalog, generation=current_generation)
        if len(query) <= 256 and len(ranked) <= 4096:
            with _RANK_CACHE_LOCK:
                _CACHE_STATS["rank_builds"] += 1
                _RANK_CACHE[cache_key] = tuple(ranked)
                _RANK_CACHE.move_to_end(cache_key)
                while len(_RANK_CACHE) > _RANK_CACHE_LIMIT:
                    _RANK_CACHE.popitem(last=False)
    else:
        ranked = list(cached)
    argument_scan_truncated = False
    def matches(name: str) -> bool:
        nonlocal argument_scan_truncated
        tool = catalog[name]
        annotations = tool.get("annotations")
        annotations = annotations if isinstance(annotations, dict) else {}
        for field, hint in (("readOnly", "readOnlyHint"), ("destructive", "destructiveHint"),
                            ("idempotent", "idempotentHint"), ("openWorld", "openWorldHint")):
            if field in args and (not isinstance(annotations.get(hint), bool) or annotations[hint] != args[field]):
                return False
        if server is not None and _server_of(name, tool).casefold() != server.casefold():
            return False
        if not argument:
            return True
        paths, truncated = _argument_paths(tool)
        argument_scan_truncated |= truncated
        return any(argument.casefold() in path.casefold() for path in paths)
    ranked = [name for name in ranked if matches(name)]
    structured = args.get("format") == "structured"
    if query and len(ranked) == 1 and offset == 0 and not structured:
        return content(compact(compact_schema(catalog[ranked[0]])))
    if structured:
        results = []
        for name in ranked[offset:offset + limit]:
            tool = catalog[name]
            selected = allowed_fields if fields is None else set(fields)
            row: dict[str, Any] = {"name": name}
            if "description" in selected:
                row["description"] = " ".join(descriptions[name].split())[:120]
            owner = _server_of(name, tool)
            if owner and "server" in selected:
                row["server"] = owner
            schema = tool.get("inputSchema")
            required = schema.get("required") if isinstance(schema, dict) else None
            if "required" in selected and isinstance(required, list) and required:
                row["required"] = [r[:64] for r in required[:16] if isinstance(r, str)]
            if "arguments" in selected:
                paths, truncated = _argument_paths(tool)
                row["arguments"] = [path[:128] for path in paths[:32]]
                if truncated or len(paths) > 32 or any(len(path) > 128 for path in paths[:32]):
                    row["argumentsTruncated"] = True
            if "annotations" in selected and isinstance(tool.get("annotations"), dict):
                annotations = tool["annotations"]
                row["annotations"] = {key: annotations[key] for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint") if isinstance(annotations.get(key), bool)}
                if isinstance(annotations.get("title"), str):
                    row["annotations"]["title"] = annotations["title"][:120]
            results.append(row)
        next_offset = offset + limit if len(ranked) > offset + limit else None
        miss = _miss_hints(catalog, query) if (not ranked and query and offset == 0) else None
        return content(compact({**({"discover": miss} if miss else {}), "tools": results, "nextOffset": next_offset, "nextCursor": f"{next_offset}:{cursor_scope}" if next_offset is not None else None, "generation": current_generation, "argumentScanTruncated": argument_scan_truncated, "hint": "Use tool for the full schema; use an empty query to browse all tools. Repeat the query and filters with nextCursor for subsequent pages."}))
    rows = []
    for name in ranked[offset:offset + limit]:
        desc = " ".join(descriptions[name].split())[:120]
        rows.append(f"{name} — {desc}" if desc else name)
    if len(ranked) > offset + limit:
        rows.append(f"Continue with offset={offset + limit}.")
    if argument_scan_truncated:
        rows.append("Argument scan truncated; browse full schemas for complete results.")
    if rows:
        return content("\n".join(rows))
    message = "No matching tools. Use an empty query to browse all tools."
    if query and offset == 0:
        miss = _miss_hints(catalog, query)
        if miss["didYouMean"]:
            message += " Did you mean: " + ", ".join(miss["didYouMean"]) + "."
        if miss["namespaces"]:
            message += " Namespaces: " + ", ".join(f"{n['name']}({n['tools']})" for n in miss["namespaces"]) + "."
    return content(message)


def _resolve_pointer(node: Any, segments: list[str]) -> Any:
    if not segments:
        return node
    seg = segments[0]
    rest = segments[1:]
    if seg == "*" and isinstance(node, list):
        return [_resolve_pointer(el, rest) for el in node]
    # RFC 6901 permits only ~0 and ~1 escapes. Treat malformed pointers as
    # unresolved rather than selecting an unrelated literal key.
    if re.search(r"~(?![01])", seg):
        raise ValueError("invalid JSON Pointer escape")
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
            if items and json.dumps(json.loads(item["text"]), sort_keys=True, separators=(",", ":")) != json.dumps(root, sort_keys=True, separators=(",", ":")):
                return result  # The text can contain independent warnings or other context.
        else:
            root = json.loads(item["text"])
        if isinstance(pointer, list):
            if not pointer or any(not isinstance(p, str) or not p.startswith("/") for p in pointer):
                return result
            node: Any = {p: _resolve_pointer(root, p[1:].split("/")) for p in pointer}
        else:
            if not isinstance(pointer, str) or not pointer.startswith("/"):
                return result
            node = _resolve_pointer(root, pointer[1:].split("/"))
        projected = dict(result, content=[dict(item, text=compact(node))])
        projected.pop("structuredContent", None)
        if len(compact(projected)) < len(compact(result)):
            return projected
    except (KeyError, IndexError, ValueError, RecursionError):
        pass
    return result
