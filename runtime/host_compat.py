"""Host compatibility matrix, Antigravity arg circuit-breaker, and modelhint bridge."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from runtime.config import atomic_write_json, normalize_workspace, state_home, workspace_hash

_MODELHINT_TTL_S = 12 * 3600.0
_SEMVER_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
_MINIMAL_DROP_KEYS = frozenset({
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "pattern",
    "additionalProperties",
    "$schema",
    "title",
})


def parse_semver(version: str) -> tuple[int, int, int] | None:
    m = _SEMVER_RE.search(str(version or ""))
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def detect_client_compat(
    client_info: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Identify host surface and semver from MCP clientInfo or environment."""
    e = os.environ if env is None else env
    name = str((client_info or {}).get("name") or e.get("TERSER_CLIENT_ID") or "").strip().lower()
    version_str = str((client_info or {}).get("version") or e.get("TERSER_CLIENT_VERSION") or "").strip()
    if "antigravity" in name or "agy" in name or e.get("ANTIGRAVITY_AGENT") == "1":
        surface = "antigravity"
    elif "claude" in name:
        surface = "claude"
    elif "codex" in name:
        surface = "codex"
    elif "cursor" in name:
        surface = "cursor"
    elif "opencode" in name:
        surface = "opencode"
    else:
        surface = name or "unknown"
    semver = parse_semver(version_str)
    minimal_schema = str(e.get("TERSER_SCHEMA_COMPAT") or "").strip().lower() == "minimal"
    return {
        "surface": surface,
        "version": version_str,
        "semver": semver,
        "minimal_schema": minimal_schema,
    }


def strip_schema_for_minimal_compat(schema: Any) -> Any:
    """Recursively remove strict JSON Schema keywords for minimal-subset MCP hosts."""
    if isinstance(schema, list):
        return [strip_schema_for_minimal_compat(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k in _MINIMAL_DROP_KEYS:
            continue
        if k == "properties" and isinstance(v, dict):
            out[k] = {pk: strip_schema_for_minimal_compat(pv) for pk, pv in v.items()}
        else:
            out[k] = strip_schema_for_minimal_compat(v)
    return out


_NESTED_ARRAY_FIELDS = ("edits", "queries", "checks", "symbol_ids", "argv", "files", "items")
_NESTED_OBJECT_FIELDS = ("args", "updates")


def detect_corrupted_mcp_args(tool_name: str, arguments: Any) -> str | None:
    """Detect untyped call_mcp_tool serialization corruption (bool/null/empty list collapse).

    Returns a non-retryable fallback instruction if corruption is detected, else None.
    """
    if not isinstance(arguments, dict):
        return None
    for key in _NESTED_OBJECT_FIELDS:
        if key in arguments:
            val = arguments[key]
            if val is None or isinstance(val, bool):
                return (
                    f"[Terser] Argument serialization corrupted by host (`{tool_name}.{key}` arrived as "
                    f"{type(val).__name__}). Do NOT retry the exact same MCP payload; pass `{key}` as a JSON "
                    "string or fall back to parallel built-in tools / `terse index` CLI."
                )
    inner = arguments.get("args") if tool_name == "order" and isinstance(arguments.get("args"), dict) else arguments
    if isinstance(inner, dict):
        act = str(arguments.get("action") or tool_name or "")
        for key in _NESTED_ARRAY_FIELDS:
            if key in inner:
                val = inner[key]
                if val is None or isinstance(val, bool):
                    return (
                        f"[Terser] Nested array `{act}.{key}` collapsed to {type(val).__name__} by host bridge. "
                        "Do NOT retry the same payload; use built-in tools or `terse index` CLI."
                    )
                if act in ("code_edit", "code_search_batch", "run_checks") and val == []:
                    return (
                        f"[Terser] Nested array `{act}.{key}` collapsed to empty `[]`. "
                        "Do NOT retry the same MCP call; use parallel built-in tools or `terse index` CLI."
                    )
    return None


def _modelhint_dir(env: dict[str, str] | None = None) -> Path:
    return state_home(env) / "modelhint"


def write_model_hint(
    workspace: str,
    model: str,
    *,
    host: str = "",
    session_id: str = "",
    env: dict[str, str] | None = None,
) -> Path | None:
    """Persist the active model name from short-lived hooks for the MCP server and HUD."""
    clean_model = str(model or "").strip()
    if not clean_model:
        return None
    try:
        d = _modelhint_dir(env)
        d.mkdir(parents=True, exist_ok=True)
        norm_ws = normalize_workspace(workspace) if workspace else ""
        rec = {
            "model": clean_model,
            "host": str(host or ""),
            "session_id": str(session_id or ""),
            "workspace": norm_ws,
            "updated_at": time.time(),
        }
        atomic_write_json(d / "_last.json", rec)
        if norm_ws:
            target = d / f"{workspace_hash(norm_ws)}.json"
            atomic_write_json(target, rec)
            return target
        return d / "_last.json"
    except OSError:
        return None


def read_model_hint(
    workspace: str = "",
    *,
    env: dict[str, str] | None = None,
    ttl_s: float = _MODELHINT_TTL_S,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Read the latest fresh modelhint record for `workspace` (falling back to `_last.json`)."""
    d = _modelhint_dir(env)
    candidates: list[Path] = []
    if workspace:
        candidates.append(d / f"{workspace_hash(normalize_workspace(workspace))}.json")
    candidates.append(d / "_last.json")
    cur_ts = time.time() if now is None else float(now)
    for p in candidates:
        try:
            if not p.is_file():
                continue
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not data.get("model"):
                continue
            updated = float(data.get("updated_at") or 0.0)
            if updated > 0 and (cur_ts - updated) > ttl_s:
                continue
            return data
        except (OSError, ValueError, TypeError):
            continue
    return None
