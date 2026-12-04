"""Terser - one-time advisory before reading large images/PDFs/Office files (backlog 249).

Never blocks. Returns advisory text once per (session, file); the caller delivers it as PreToolUse
additionalContext. Thresholds are configurable (``media_advisory_bytes``: {image,pdf,office}).
The cited latency cliff was measured on Antigravity only; per-host cost is UNVERIFIED here, so the
advisory is only wired for Claude Code and can be turned off with ``media_advisory: false``.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from runtime.config import atomic_write_json, state_home

KINDS = {
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image", ".webp": "image", ".bmp": "image",
    ".tiff": "image", ".pdf": "pdf",
    ".docx": "office", ".xlsx": "office", ".pptx": "office", ".doc": "office", ".xls": "office", ".ppt": "office",
}
DEFAULT_BYTES = {"image": 1_000_000, "pdf": 500_000, "office": 250_000}
_TIPS = {
    "image": "downscale or crop it first, or delegate the image to a subagent so it stays out of this context",
    "pdf": "read a page range (`pages`), extract the text, or delegate to a text-only subagent",
    "office": "extract the text or the needed sheet/slides first instead of loading the whole file",
}
_MAX_SEEN = 200


def advisory(sid: str, file_path: str, cfg: dict[str, Any], env: Any = None) -> str | None:
    try:
        if not sid or not file_path or cfg.get("media_advisory", True) is False:
            return None
        kind = KINDS.get(Path(file_path).suffix.lower())
        if not kind:
            return None
        limits = dict(DEFAULT_BYTES)
        if isinstance(cfg.get("media_advisory_bytes"), dict):
            limits.update({k: int(v) for k, v in cfg["media_advisory_bytes"].items() if k in limits})
        size = Path(file_path).stat().st_size
        if size < limits[kind]:
            return None
        key = hashlib.sha256(str(Path(file_path).resolve()).encode("utf-8", "replace")).hexdigest()[:16]
        path = state_home(env) / "media-advisory" / f"{re.sub(r'[^0-9a-zA-Z_.-]', '_', sid)[:80]}.json"
        try:
            seen = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            seen = []
        if not isinstance(seen, list) or key in seen:
            return None
        atomic_write_json(path, (seen + [key])[-_MAX_SEEN:])
        return (f"[Terser] `{Path(file_path).name}` is a large {kind} ({size / 1_000_000:.1f} MB). Consider: "
                f"{_TIPS[kind]}. Advisory only, shown once for this file.")
    except Exception:
        return None
