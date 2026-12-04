"""Terser - file-scoped memory injection on Read (backlog 245).

Calls ``runtime.memory.file_context`` (guarded) and returns a short historical-memory preview for the
file about to be read, or None. Per (session, file, revision) dedupe is also enforced here so a missing
memory-side gate cannot cause repeats. The preview is skipped unless it is both small (``memory_file_context_max_chars``,
default 600) and under 25% of the file's size (it must cost less than the Read it accompanies);
skip reasons are counted categorically. Redaction/`<private>` stripping is re-applied defensively.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from runtime.config import atomic_write_json, state_home

_MAX_SEEN = 300


def revision_of(path: Path) -> str:
    st = path.stat()
    return f"{st.st_mtime_ns}-{st.st_size}"


def preview(sid: str, workspace: str, file_path: str, cfg: dict[str, Any], env: Any = None) -> str | None:
    try:
        if not sid or not file_path or not cfg.get("memory", False) or cfg.get("memory_file_context", True) is False:
            return None
        p = Path(file_path)
        rev = revision_of(p)
        key = hashlib.sha256(f"{p.resolve()}\0{rev}".encode("utf-8", "replace")).hexdigest()[:20]
        seen_path = state_home(env) / "file-context" / f"{re.sub(r'[^0-9a-zA-Z_.-]', '_', sid)[:80]}.json"
        try:
            seen = json.loads(seen_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            seen = []
        if not isinstance(seen, list) or key in seen:
            return None
        from runtime import memory

        fn = getattr(memory, "file_context", None)
        if fn is None:
            return None
        text = fn(workspace, str(p), rev, sid)
        if not isinstance(text, str) or not text.strip():
            return None
        from runtime.redaction import redact, strip_private_regions

        text = redact(strip_private_regions(text)).strip()
        limit = int(cfg.get("memory_file_context_max_chars", 600))
        if len(text) > limit or len(text) * 4 > p.stat().st_size:
            from runtime.hook_budget import record_raw_reason

            record_raw_reason("other", "read", env=env)
            return None
        atomic_write_json(seen_path, (seen + [key])[-_MAX_SEEN:])
        if "historical" not in text.lower():
            text = "[Terser memory, historical, may be stale]\n" + text
        return text
    except Exception:
        return None
