"""Framework route declarations with file and source evidence."""
from __future__ import annotations

import ast
import json
from pathlib import Path, PurePosixPath
from typing import Any

from runtime.index_graph import _dotted, _python_tree
from runtime.index_live import buffer_path

_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace", "connect"}
_ROUTERS = {"flask.Flask": "flask", "flask.Blueprint": "flask",
            "fastapi.FastAPI": "fastapi", "fastapi.APIRouter": "fastapi"}
_SCRIPT_SUFFIXES = {".js", ".jsx", ".ts", ".tsx"}


def _python_routes(ctx: Any, rel: str):
    tree = _python_tree(ctx, rel)
    if tree is None:
        return
    imports, routers = {}, {}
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
            framework = _ROUTERS.get(imports.get(first, "") + dot + tail)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    routers[target.id] = framework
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
                yield {"framework": framework, "path": path.value, "methods": methods,
                       "file": rel, "line": decorator.lineno, "handler": node.name,
                       "provenance": "python-ast", "path_kind": "declared"}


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
