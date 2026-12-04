"""Framework route declarations with file and source evidence."""
from __future__ import annotations

import ast
import json
import re
import time
from urllib.parse import urlsplit
from pathlib import Path, PurePosixPath
from typing import Any

from runtime.index_graph import _dotted, _python_tree
from runtime.index_live import buffer_path

_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace", "connect"}
_ROUTERS = {"flask.Flask": "flask", "flask.Blueprint": "flask",
            "fastapi.FastAPI": "fastapi", "fastapi.APIRouter": "fastapi"}
_SCRIPT_SUFFIXES = {".js", ".jsx", ".ts", ".tsx"}
_CONTRACT_BYTE_BUDGET = 16 * 1024 * 1024
_CONTRACT_FILE_BYTES = 512 * 1024
_CONTRACT_COMPARISON_BUDGET = 100_000
_CONTRACT_TIME_BUDGET = 3.0


def _python_routes(ctx: Any, rel: str):
    tree = _python_tree(ctx, rel)
    if tree is None:
        return
    imports, routers, prefixes = {}, {}, {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("fastapi", "flask"):
                    imports[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module in ("fastapi", "flask") and not node.level:
            for alias in node.names:
                imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Assign):
            constructor = _dotted(node.value.func) if isinstance(node.value, ast.Call) else ""
            first, dot, tail = constructor.partition(".")
            resolved = imports.get(first, "") + dot + tail
            framework = _ROUTERS.get(resolved)
            prefix_name = {"fastapi.APIRouter": "prefix", "flask.Blueprint": "url_prefix"}.get(resolved)
            prefix = next((kw.value for kw in node.value.keywords if kw.arg == prefix_name), None) if prefix_name else None
            unknown_keywords = bool(prefix_name and any(kw.arg is None for kw in node.value.keywords))
            for target in node.targets:
                if isinstance(target, ast.Name):
                    routers[target.id] = framework
                    prefixes.pop(target.id, None)
                    if unknown_keywords:
                        prefixes[target.id] = (None, node.lineno)
                    elif prefix is not None:
                        prefixes[target.id] = (prefix.value if isinstance(prefix, ast.Constant)
                                               and isinstance(prefix.value, str) else None, node.lineno)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call) or not decorator.args:
                    continue
                router, _, method = _dotted(decorator.func).rpartition(".")
                framework = routers.get(router)
                path = decorator.args[0]
                if not framework or not isinstance(path, ast.Constant) or not isinstance(path.value, str):
                    continue
                methods = [method.upper()] if method in _METHODS else []
                if method == "websocket":
                    methods = ["WEBSOCKET"]
                elif (framework, method) in {("flask", "route"), ("fastapi", "api_route")}:
                    explicit = next((kw.value for kw in decorator.keywords if kw.arg == "methods"), None)
                    if explicit is None:
                        methods = ["GET"]
                    elif isinstance(explicit, (ast.List, ast.Tuple)) and all(
                        isinstance(item, ast.Constant) and isinstance(item.value, str) for item in explicit.elts
                    ):
                        methods = [item.value.upper() for item in explicit.elts]
                else:
                    if not methods:
                        continue
                route = {"framework": framework, "path": path.value, "methods": methods,
                         "file": rel, "line": decorator.lineno, "handler": node.name,
                         "provenance": "python-ast", "path_kind": "declared"}
                if router in prefixes:
                    prefix, line = prefixes[router]
                    route["router_prefix"] = prefix
                    route["prefix_line"] = line
                yield route


def _package(ctx: Any, folder: PurePosixPath) -> set[str] | None:
    from runtime.index_mcp import _read_indexable_file

    rel = (folder / "package.json").as_posix()
    if buffer_path(ctx.root, rel) != rel:
        return None
    try:
        data = json.loads(_read_indexable_file(ctx.root / rel))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    return {name for key in ("dependencies", "devDependencies", "peerDependencies")
            if isinstance(data.get(key), dict) for name in data[key]}


def _file_route(ctx: Any, rel: str, packages: dict):
    file = PurePosixPath(rel)
    if file.suffix not in _SCRIPT_SUFFIXES | {".svelte"}:
        return
    for folder in file.parents:
        if folder not in packages:
            packages[folder] = _package(ctx, folder)
        dependencies = packages[folder]
        if dependencies is not None:
            break
    else:
        return
    *parts, filename = file.relative_to(folder).parts
    framework = kind = None
    stem = Path(filename).stem
    if "next" in dependencies and file.suffix in _SCRIPT_SUFFIXES:
        if parts[:1] == ["src"]:
            parts.pop(0)
        if parts[:1] == ["app"] and stem in ("page", "route"):
            framework, kind, parts = "next", stem, parts[1:]
        elif parts[:1] == ["pages"] and not (len(parts) == 1 and stem in {
            "_app", "_document", "_error", "404", "500",
        }):
            framework, kind, parts = "next", "page", parts[1:]
            if parts[:1] == ["api"]:
                kind = "route"
            if stem != "index":
                parts.append(stem)
    elif "@sveltejs/kit" in dependencies and parts[:2] == ["src", "routes"]:
        if filename == "+page.svelte" or stem == "+server":
            framework, kind, parts = "sveltekit", "page" if filename == "+page.svelte" else "route", parts[2:]
    if framework is None:
        return
    if framework == "next" and any(part.startswith(("_", "@", "(.)", "(..)", "(...)")) for part in parts):
        return
    parts = [part for part in parts if not (part.startswith("(") and part.endswith(")"))]
    yield {"framework": framework, "path": "/" + "/".join(parts), "methods": ["GET"] if kind == "page" else [],
           "file": rel, "line": 1, "kind": kind, "provenance": "file-convention",
           "path_kind": "pattern", "manifest": (folder / "package.json").as_posix()}


def get_framework_routes(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    limit = max(1, min(500, int(args.get("limit") or 50)))
    frameworks = {"fastapi", "flask", "next", "sveltekit"}
    framework = str(args.get("framework") or "").lower()
    if framework and framework not in frameworks:
        return {"error": f"Choose a framework from {', '.join(sorted(frameworks))}."}
    routes, packages = [], {}
    for rel in sorted(ctx.files):
        candidates = _python_routes(ctx, rel) if rel.endswith(".py") else _file_route(ctx, rel, packages)
        for route in candidates:
            if framework and route["framework"] != framework:
                continue
            if len(routes) == limit:
                return {"repo": ctx.slug, "routes": routes, "truncated": True}
            routes.append(route)
    return {"repo": ctx.slug, "routes": routes, "truncated": False}


def _requests_calls(ctx: Any, rel: str):
    """Find literal requests/httpx module calls, excluding comments and dynamic URLs."""
    tree = _python_tree(ctx, rel)
    if tree is None:
        return
    aliases = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"requests", "httpx"}:
                    aliases[alias.asname or alias.name] = alias.name
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name):
            continue
        if func.value.id not in aliases or func.attr not in _METHODS:
            continue
        url = node.args[0]
        if not isinstance(url, ast.Constant) or not isinstance(url.value, str):
            continue
        try:
            parsed = urlsplit(url.value)
        except ValueError:
            # Malformed literals are not usable contract evidence and must not
            # prevent analysis of other calls in the repository.
            continue
        if not parsed.path.startswith("/") or (parsed.scheme and parsed.scheme not in {"http", "https"}):
            continue
        yield {"file": rel, "line": node.lineno, "method": func.attr.upper(),
               "path": parsed.path, "url": url.value, "provenance": "python-ast"}


_JS_TOKEN = re.compile(
    r'(?P<space>\s+)|(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)|'
    r'(?P<string>"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')|'
    r'(?P<template>`(?:\\.|[^`\\])*`)|(?P<word>[A-Za-z_$][\w$]*)|(?P<other>.)',
    re.MULTILINE,
)


def _javascript_fetch_calls(ctx: Any, rel: str):
    """Conservatively identify literal fetch calls; report lexical evidence only.

    Dynamic options and escaped URLs are skipped. This is deliberately not a JS
    parser: shadowed fetch bindings and regex literals can still create candidates.
    """
    safe_rel = buffer_path(ctx.root, rel)
    if safe_rel is None:
        return
    text = ctx.text(safe_rel)
    if text is None:
        return
    tokens = [(m.lastgroup, m.group(), m.start()) for m in _JS_TOKEN.finditer(text)
              if m.lastgroup not in ('space', 'comment')]
    for i in range(len(tokens) - 3):
        if (tokens[i][1] != 'fetch' or (i and tokens[i - 1][1] in ('.', '?.'))
                or tokens[i + 1][1] != '(' or tokens[i + 2][0] != 'string'):
            continue
        literal = tokens[i + 2][1]
        if '\\' in literal:
            continue
        url = literal[1:-1]
        method = 'GET'
        j = i + 3
        if tokens[j][1] == ',':
            # Only accept a simple object literal whose method is a literal.
            j += 1
            if j >= len(tokens) or tokens[j][1] != '{':
                continue
            j += 1
            if j + 3 >= len(tokens) or tokens[j][1] != 'method' or tokens[j + 1][1] != ':' or tokens[j + 2][0] != 'string' or tokens[j + 3][1] != '}':
                continue
            method = tokens[j + 2][1][1:-1].upper()
            j += 4
        if j >= len(tokens) or tokens[j][1] != ')' or method.lower() not in _METHODS:
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if not parsed.path.startswith('/') or (parsed.scheme and parsed.scheme not in {'http', 'https'}):
            continue
        yield {'file': rel, 'line': text.count('\n', 0, tokens[i][2]) + 1, 'method': method,
               'path': parsed.path, 'url': url, 'provenance': 'javascript-lexical'}


def _path_matches(pattern: str, path: str) -> bool:
    """Match a concrete path against common named path parameters, segment by segment."""
    a, b = pattern.strip("/").split("/"), path.strip("/").split("/")
    if len(a) != len(b):
        return False
    return all(x == y or bool(re.fullmatch(r"\{[A-Za-z_]\w*(?::[^{}]+)?\}|<[A-Za-z_]\w*(?::[A-Za-z_]\w*)?>|\[[A-Za-z_]\w*\]", x))
               for x, y in zip(a, b))


def find_cross_repo_contracts(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Find candidate HTTP consumers for indexed framework route declarations.

    Matching never proves deployment identity or router prefix configuration.
    """
    from runtime import index_mcp

    repos = args.get("repos")
    if not isinstance(repos, list) or not all(isinstance(r, str) and r for r in repos):
        return {"error": "repos must be a list of indexed consumer repository names."}
    if len(repos) > 50:
        return {"error": "At most 50 consumer repositories may be requested."}
    limit = max(1, min(500, int(args.get("limit") or 50)))
    # One shared file budget prevents no-match scans across many large repos
    # from turning an interactive query into an unbounded workspace walk.
    file_budget, scanned, bytes_scanned, comparisons = 2000, 0, 0, 0
    started = time.monotonic()
    reasons: set[str] = set()
    admitted_sizes: dict[tuple[int, str], int] = {}

    class BoundedContext:
        def __init__(self, context):
            self.context = context

        def __getattr__(self, name):
            return getattr(self.context, name)

        def text(self, rel):
            size = admitted_sizes.get((id(self.context), rel))
            safe = buffer_path(self.context.root, rel)
            if size is None or safe is None:
                return None
            try:
                # Read at most the admitted size plus one byte, even if the
                # source grows or is replaced after the preliminary stat.
                with (self.context.root / safe).open('rb') as stream:
                    raw = stream.read(size + 1)
            except OSError:
                reasons.add('source_changed')
                return None
            if len(raw) != size:
                reasons.add('source_changed')
                return None
            return raw.decode('utf-8', errors='replace')

    def allow_file(context, rel):
        nonlocal bytes_scanned
        if time.monotonic() - started >= _CONTRACT_TIME_BUDGET:
            reasons.add('time_budget')
            return False
        # Stat only a confined resolved path, then reject oversized inputs before
        # AST parsing or lexical tokenization. Missing files are simply skipped.
        safe = buffer_path(context.root, rel)
        if safe is None:
            return False
        try:
            size = (context.root / safe).stat().st_size
        except OSError:
            return False
        if size > _CONTRACT_FILE_BYTES:
            reasons.add('file_byte_limit')
            return False
        if bytes_scanned + size > _CONTRACT_BYTE_BUDGET:
            reasons.add('byte_budget')
            return False
        bytes_scanned += size
        admitted_sizes[(id(context), rel)] = size
        return True
    routes, packages = [], {}
    truncated = False
    for rel in sorted(ctx.files):
        if scanned >= file_budget:
            truncated = True
            reasons.add('file_budget')
            break
        scanned += 1
        if not allow_file(ctx, rel):
            if 'time_budget' in reasons or 'byte_budget' in reasons:
                break
            continue
        bounded_ctx = BoundedContext(ctx)
        candidates = _python_routes(bounded_ctx, rel) if rel.endswith('.py') else _file_route(bounded_ctx, rel, packages)
        for route in candidates:
            if route.get('methods'):
                if len(routes) >= 500:
                    truncated = True
                    break
                routes.append(route)
        if len(routes) >= 500:
            truncated = True
            break
    matches, checked, unavailable = [], [], []
    seen = set()
    for repo in repos:
        other = index_mcp._graph_ctx({"repo": repo}, ctx.env)
        if isinstance(other, dict):
            unavailable.append(repo)
            continue
        if other.slug in seen or other.slug == ctx.slug:
            continue
        seen.add(other.slug)
        checked.append(other.slug)
        for rel in sorted(other.files):
            if scanned >= file_budget:
                truncated = True
                reasons.add('file_budget')
                break
            scanned += 1
            if not allow_file(other, rel):
                if 'time_budget' in reasons or 'byte_budget' in reasons:
                    break
                continue
            suffix = PurePosixPath(rel).suffix.lower()
            if suffix == '.py':
                calls = _requests_calls(BoundedContext(other), rel)
            elif suffix in _SCRIPT_SUFFIXES:
                calls = _javascript_fetch_calls(BoundedContext(other), rel)
            else:
                continue
            for call in calls:
                for route in routes:
                    if time.monotonic() - started >= _CONTRACT_TIME_BUDGET:
                        reasons.add('time_budget')
                        break
                    if comparisons >= _CONTRACT_COMPARISON_BUDGET:
                        reasons.add('comparison_budget')
                        break
                    comparisons += 1
                    prefix = route.get("router_prefix", "")
                    # A dynamic prefix cannot be safely compared; additional mount
                    # prefixes or deployments remain unresolved even when literal.
                    if prefix is None:
                        continue
                    effective_path = prefix.rstrip("/") + "/" + route["path"].lstrip("/")
                    if call["method"] not in route["methods"] or not _path_matches(effective_path, call["path"]):
                        continue
                    if len(matches) >= limit:
                        truncated = True
                        break
                    matches.append({"provider": {"repo": ctx.slug, **route, "candidate_path": effective_path},
                                    "consumer": {"repo": other.slug, **call},
                                    "confidence": "candidate"})
                if len(matches) >= limit:
                    truncated = True
                    break
                if reasons & {'time_budget', 'byte_budget', 'comparison_budget'}:
                    break
            if len(matches) >= limit:
                break
            if reasons & {'time_budget', 'byte_budget', 'comparison_budget'}:
                break
        if len(matches) >= limit or scanned >= file_budget or reasons & {'time_budget', 'byte_budget', 'comparison_budget'}:
            break
    truncated = truncated or bool(reasons)
    extra = _protocol_contracts(ctx, args, repos)
    result = {"repo": ctx.slug, "checked_repos": checked, "unavailable_repos": unavailable,
            "matches": matches, "truncated": truncated, "files_scanned": scanned, "file_budget": file_budget,
            "bytes_scanned": bytes_scanned, "byte_budget": _CONTRACT_BYTE_BUDGET,
            "comparisons": comparisons, "comparison_budget": _CONTRACT_COMPARISON_BUDGET,
            "truncation_reasons": sorted(reasons),
            "unresolved_prefixes": [{"file": route["file"], "line": route["prefix_line"], "handler": route["handler"]}
                                     for route in routes if "router_prefix" in route and route["router_prefix"] is None],
            "limitations": "Python requests/httpx and lexical JavaScript/TypeScript fetch literal calls only; mount prefixes, deployment identity, dynamic URLs, fetch shadowing and other clients are not resolved. Literal constructor prefixes are candidate evidence, not proof of deployment. Source byte accounting uses file sizes before reading and excludes package manifests; time checks are cooperative between files and comparisons."}
    if extra is not None:
        result["protocol_contracts"] = extra
    return result


def _protocol_contracts(ctx: Any, args: dict[str, Any], repos: list[str]) -> dict[str, Any] | None:
    """gRPC/GraphQL/messaging/OpenAPI/dynamic-HTTP candidates (see `index_contracts`).

    Runs by default for every non-literal protocol; pass `protocols: []` to skip, or a subset.
    Optional `base_prefixes` (["/api"]) are tried as assumed mount prefixes and labelled so;
    `with_impact: true` attaches bounded blast-radius file counts for provider symbols.
    """
    from runtime import index_contracts, index_mcp

    requested = args.get("protocols")
    if requested == []:
        return None
    if requested is not None and not (isinstance(requested, list) and all(isinstance(x, str) for x in requested)):
        return {"error": "protocols must be a list of strings"}
    consumers = []
    for repo in repos:
        other = index_mcp._graph_ctx({"repo": repo}, ctx.env)
        if not isinstance(other, dict):
            consumers.append(other)
    try:
        res = index_contracts.find_contracts(ctx, consumers, requested, limit=int(args.get("limit") or 50),
                                             base_prefixes=args.get("base_prefixes"))
    except Exception as exc:  # contract scanning must never break the HTTP result
        return {"error": f"protocol scan failed: {type(exc).__name__}"}
    if args.get("with_impact") is True:
        done = 0
        for rows in res["matches"].values():
            for m in rows:
                sym = m["declaration"].get("service") or m["declaration"].get("handler") or m["declaration"].get("field")
                if not sym or done >= 10:
                    continue
                done += 1
                blast = index_mcp.dispatch_action("get_blast_radius", {"repo": ctx.slug, "symbol": str(sym)}, env=ctx.env)
                m["impact"] = {"action": "get_blast_radius", "symbol": sym, "impacted_files": len(blast.get("impacted_files", [])),
                               "note": "Name-based provider impact; independent of the candidate contract."}
    return res
