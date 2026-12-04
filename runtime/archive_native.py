"""Archive preparation kernels with Rust fast path and Python reference fallback.

``prepare_archive_text`` strips private regions, redacts secrets, classifies sensitive
content and computes the content-addressed archive id (first 12 hex of SHA-256 of the
persisted UTF-8 bytes) in one call. ``content_ids`` hashes many already-safe texts.
Rust path: ``terser-fast kernel archive_prepare|archive_digests`` (via
``runtime.native_kernels._rust``); any failure falls back to the Python reference.
"""
from __future__ import annotations

import hashlib
from typing import Any

from runtime import redaction


def _py_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]


def prepare_archive_text_py(text: str, *, command: bool = False) -> dict[str, Any]:
    stripped = redaction.strip_private_regions(text or "")
    safe = redaction.redact(stripped, command=command)
    return {
        "safe_text": safe,
        "id": _py_id(safe),
        "had_private": stripped != (text or ""),
        "redacted": safe != stripped,
        "sensitive_kinds": sorted(redaction.sensitive_kinds(text or "")),
        "bytes": len(safe.encode("utf-8")),
    }


def prepare_archive_text(text: str, *, command: bool = False) -> dict[str, Any]:
    try:
        from runtime import native_kernels as nk

        res = nk._rust("archive_prepare", {"text": text, "command": bool(command)}, len(text))
        if isinstance(res, dict) and isinstance(res.get("safe_text"), str):
            res["sensitive_kinds"] = sorted(res.get("sensitive_kinds") or [])
            # Defensive: the id must match the persisted bytes, else use the reference.
            if res.get("id") == _py_id(res["safe_text"]):
                return res
    except Exception:
        pass
    return prepare_archive_text_py(text, command=command)


def content_ids(texts: list[str]) -> list[str]:
    try:
        from runtime import native_kernels as nk

        res = nk._rust("archive_digests", {"texts": list(texts)}, len(texts), items=True)
        if isinstance(res, list) and len(res) == len(texts) and all(isinstance(x, str) for x in res):
            return res
    except Exception:
        pass
    return [_py_id(t) for t in texts]
