"""Bounded repository workflows for Code Mode."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

_BATCH_LIMIT = 8
_READ_LIMIT = 4 * 1024 * 1024
_SLICE_LIMIT = 12_000
_OUTPUT_LIMIT = 4_000
_SEARCH_ACTIONS = frozenset({"code_search", "search_symbols", "search_text"})


def search_batch(args: dict[str, Any], env: dict[str, str] | None) -> dict[str, Any]:
    from runtime import index_mcp

    queries = args.get("queries")
    if not isinstance(queries, list) or not 1 <= len(queries) <= _BATCH_LIMIT:
        return {"error": f"Provide 1–{_BATCH_LIMIT} search queries."}
    results = []
    blocks = []
    for i, item in enumerate(queries, 1):
        if not isinstance(item, dict) or not isinstance(item.get("action"), str):
            action, result = "search", {"error": "Provide a search action and an args object."}
        else:
            action = item["action"]
            options = item.get("args", {})
            if action not in _SEARCH_ACTIONS or not isinstance(options, dict):
                result = {"error": "Use code_search, search_symbols, or search_text with an args object."}
            else:
                params = {**options}
                for key in ("cwd", "repo"):
                    if args.get(key):
                        params[key] = args[key]
                try:
                    if action != "code_search" and params.get("cwd") and not params.get("repo"):
                        params["repo"] = index_mcp.repo_slug_for_path(str(params["cwd"]), env=env)
                        if not params["repo"]:
                            raise ValueError("Working directory is not indexed. Call index_folder first.")
                    result = index_mcp.dispatch_action(action, params, env=env)
                except (TypeError, ValueError, OSError) as exc:
                    result = {"error": str(exc)}
        results.append({"action": action, "result": result})
        shown = index_mcp.format_mcp_response(action, result)
        blocks.append(f"## {i}. {action}\n{_compact(shown)}")
    return {"code_search_batch": "\n\n".join(blocks), "results": results}


def _read(path: str, root: Path, env: dict[str, str] | None) -> tuple[str, str]:
    from runtime.user_filters import ignored_by

    file_path = (root / path).resolve()
    if not file_path.is_relative_to(root):
        raise ValueError("Path is outside the repository.")
    relative = file_path.relative_to(root).as_posix()
    pattern = ignored_by(str(file_path), str(root), env=env)
    if pattern:
        raise ValueError(f"Matches .contextignore pattern {pattern}.")
    with file_path.open("rb") as stream:
        data = stream.read(_READ_LIMIT + 1)
    if len(data) > _READ_LIMIT or b"\0" in data:
        raise ValueError("Expected a text file of at most 4 MiB.")
    return relative, data.decode("utf-8")


def outline_and_slices(args: dict[str, Any], root: Path, env: dict[str, str] | None) -> dict[str, Any]:
    from runtime.code_outline import outline

    root = root.resolve()
    paths = args.get("paths", [])
    slices = args.get("slices", [])
    if not isinstance(paths, list) or not isinstance(slices, list) or not 1 <= len(paths) + len(slices) <= _BATCH_LIMIT:
        return {"error": f"Provide 1–{_BATCH_LIMIT} total entries in paths and slices."}

    reads: dict[str, tuple[str, str]] = {}
    outlines = []
    excerpts = []
    blocks = []
    remaining = _SLICE_LIMIT

    def read(path: Any) -> tuple[str, str]:
        if not isinstance(path, str) or not path:
            raise ValueError("Provide a file path.")
        if path not in reads:
            reads[path] = _read(path, root, env)
        return reads[path]

    for path in paths:
        try:
            label, source = read(path)
            skeleton = outline(source, label, min_rows=1)
            shown = _compact(skeleton) if skeleton else None
            outlines.append({"path": label, "outline": shown})
            blocks.append(f"## {label}\n{shown or 'No declarations found.'}")
        except (OSError, ValueError) as exc:
            outlines.append({"path": path, "error": str(exc)})
            blocks.append(f"## {path}\n{exc}")

    for item in slices:
        label = item.get("path") if isinstance(item, dict) else None
        try:
            if not isinstance(item, dict):
                raise ValueError("Provide a slice with path, start_line, and end_line.")
            start, end = item.get("start_line"), item.get("end_line")
            if type(start) is not int or type(end) is not int or not 1 <= start <= end:
                raise ValueError("Use inclusive positive integer line bounds.")
            label, source = read(label)
            # Split only on LF so CRLF and literal Unicode separators are preserved.
            lines = source.split("\n") if source else []
            line_count = len(lines) - int(bool(lines) and lines[-1] == "")
            if end > line_count:
                raise ValueError(f"File has {line_count} lines.")
            excerpt = "\n".join(lines[start - 1:end])
            if end < len(lines):
                excerpt += "\n"
            if len(excerpt) > remaining:
                raise ValueError(f"Slice exceeds the remaining {remaining}-character budget. Request fewer lines.")
            remaining -= len(excerpt)
            excerpts.append({"path": label, "start_line": start, "end_line": end, "source": excerpt})
            blocks.append(f"## {label}:{start}-{end}\n{excerpt}")
        except (OSError, ValueError) as exc:
            excerpts.append({"path": label, "error": str(exc)})
            blocks.append(f"## {label or 'Slice'}\n{exc}")

    return {"code_outline": "\n\n".join(blocks), "outlines": outlines, "slices": excerpts}


def check_profiles(profiles: Any) -> list[dict[str, Any]]:
    if not isinstance(profiles, list) or not 1 <= len(profiles) <= _BATCH_LIMIT:
        raise ValueError(f"Provide 1–{_BATCH_LIMIT} check profiles.")
    normalized = []
    names = set()
    for i, profile in enumerate(profiles, 1):
        if not isinstance(profile, dict):
            raise ValueError(f"Check {i} must be an object.")
        name, argv = profile.get("name"), profile.get("argv")
        timeout, intent = profile.get("timeout", 30), profile.get("intent", "")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError(f"Check {i} must have a unique, non-empty name.")
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and "\0" not in arg for arg in argv) or not argv[0]:
            raise ValueError(f"Check {i} must provide argv as a list of strings with a command.")
        if type(timeout) is not int or not 1 <= timeout <= 60 or not isinstance(intent, str):
            raise ValueError(f"Check {i} must use an integer timeout from 1 to 60 seconds and an optional text intent.")
        names.add(name)
        normalized.append({"name": name, "argv": argv, "timeout": timeout, "intent": intent})
    return normalized


def _compact(output: str, limit: int = _OUTPUT_LIMIT) -> str:
    if len(output) <= limit:
        return output
    head = limit // 2
    return f"{output[:head]}\n... [{len(output) - limit} characters omitted]\n{output[-(limit - head):]}"


def run_profiles(profiles: list[dict[str, Any]], root: Path, env: dict[str, str] | None) -> dict[str, Any]:
    from runtime import context_sandbox
    from runtime.index_mcp import _exec_filtered

    def run(profile: dict[str, Any]) -> dict[str, Any]:
        name = profile["name"]
        try:
            result = _exec_filtered({**profile, "cwd": str(root)}, env=env)
        except (ValueError, OSError) as exc:
            result = {"error": str(exc)}
        streams = {key: result[key] for key in ("output", "stdout", "stderr") if result.get(key)}
        if not result.get("archive_id") and any(len(value) > _OUTPUT_LIMIT for value in streams.values()):
            full_output = "\n".join(f"--- {key} ---\n{value}" for key, value in streams.items())
            archive = context_sandbox.store_output(full_output, command=f"check: {name}", env=env, require_exact=True)
            if archive:
                result["archive_id"] = archive
        for key, value in streams.items():
            result[key] = _compact(value)
        return {"name": name, "passed": result.get("returncode") == 0 and "error" not in result, **result}

    with ThreadPoolExecutor(max_workers=min(4, len(profiles))) as pool:
        checks = list(pool.map(run, profiles))
    failed = sum(not check["passed"] for check in checks)
    blocks = [f"{len(checks) - failed}/{len(checks)} checks passed."]
    for check in checks:
        status = f"exit {check['returncode']}" if "returncode" in check else "error"
        archive = f", archive {check['archive_id']}" if check.get("archive_id") else ""
        body = [str(check.get(key) or "").rstrip() for key in ("error", "output", "stdout", "stderr")]
        blocks.append("\n".join(filter(None, [f"## {check['name']} ({status}{archive})", *body])))
    return {"run_checks": "\n\n".join(blocks), "checks": checks, "failed_checks": failed}
