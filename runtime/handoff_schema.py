"""Versioned, host-neutral agent handoff and usage record (advisory data only).

Preserves unknown fields, marks incomplete parent/worker links, and distinguishes
provider-reported usage from estimates. It describes documented fields only; it does not
imply cross-host messaging, permission grants, or budget enforcement."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

SCHEMA_VERSION = 1
_KNOWN = {"schema_version", "task_id", "scope", "constraints", "evidence_refs", "workspace", "parent_id",
          "worker_id", "result", "usage", "host", "unknown_fields", "warnings"}
_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
_SECRET = re.compile(r"(?i)\b(sk-[a-z0-9_-]{8,}|bearer\s+[a-z0-9._-]{8,}|(?:api[_-]?key|token|password|secret)\s*[:=]\s*\S+)")
_MAX_STR, _MAX_LIST = 2_000, 50

def _clean(value: Any) -> str:
    text = _SECRET.sub("[redacted]", str(value))
    return text[:_MAX_STR]

def _strs(value: Any) -> list[str]:
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    return [_clean(i) for i in items[:_MAX_LIST]]

def normalize_usage(usage: Any) -> dict[str, Any]:
    """Each token count is {value, source}; source is provider|estimate|unknown. Never invented."""
    out: dict[str, Any] = {}
    raw = usage if isinstance(usage, dict) else {}
    declared = raw.get("source") if raw.get("source") in ("provider", "estimate") else "unknown"
    for key in _USAGE_KEYS:
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            out[key] = {"value": None, "source": "unknown"}
        else:
            out[key] = {"value": value, "source": declared}
    return out

def build(record: dict[str, Any], *, known_ids: set[str] | None = None) -> dict[str, Any]:
    """Normalize a raw handoff dict. Unknown fields are kept under unknown_fields (redacted)."""
    if not isinstance(record, dict):
        raise ValueError("handoff record must be an object")
    warnings: list[str] = []
    version = record.get("schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        warnings.append(f"schema_version {version!r} differs from {SCHEMA_VERSION}; fields kept best-effort")
    parent = record.get("parent_id")
    link = "root" if not parent else ("linked" if known_ids is not None and parent in known_ids else "incomplete")
    if link == "incomplete":
        warnings.append("parent link could not be verified")
    usage = normalize_usage(record.get("usage"))
    if all(v["value"] is None for v in usage.values()):
        warnings.append("usage unavailable")
    result = record.get("result")
    try:
        raw_bytes = json.dumps(record, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8", "replace")
    except (TypeError, ValueError):
        raw_bytes = repr(record).encode("utf-8", "replace")
    out = {
        "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),  # identifies the unmodified source record; content is not retained
        "schema_version": SCHEMA_VERSION,
        "task_id": _clean(record.get("task_id", "")),
        "scope": _clean(record.get("scope", "")),
        "constraints": _strs(record.get("constraints")),
        "evidence_refs": _strs(record.get("evidence_refs")),
        "workspace": _clean(record.get("workspace", "")),
        "parent_id": _clean(parent) if parent else None,
        "parent_link": link,
        "worker_id": _clean(record.get("worker_id", "")),
        "host": _clean(record.get("host", "")),
        "result": None if result is None else _clean(result),
        "usage": usage,
        "unknown_fields": {k: _clean(v) for k, v in record.items() if k not in _KNOWN},
        "warnings": warnings,
        "advisory": True,
    }
    return out

def sum_usage(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate normalized records; provider and estimated totals stay separate, unknown is counted."""
    total = {key: {"provider": 0, "estimate": 0, "unknown_count": 0} for key in _USAGE_KEYS}
    for rec in records:
        for key in _USAGE_KEYS:
            cell = rec.get("usage", {}).get(key, {"value": None, "source": "unknown"})
            if cell["value"] is None:
                total[key]["unknown_count"] += 1
            else:
                total[key][cell["source"] if cell["source"] in ("provider", "estimate") else "estimate"] += cell["value"]
    return total
