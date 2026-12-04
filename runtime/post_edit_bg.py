"""Detached tail of a natively handled Edit/Write PostToolUse.

The Rust hook accelerator seeds the read cache and bumps the lost-bet counter itself; the parts that
need the Python runtime (SQLite session events with redaction/spooling, AST reindex queue) run here,
detached, so they never add hook latency. Argument: one JSON object {sid, ws, paths, host}.
Behaviour mirrors runtime.unified_hook.handle_post_tool_use for a successful Edit/Write/MultiEdit.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def run(job: dict, env: dict[str, str] | None = None) -> None:
    from runtime.config import load_config

    cfg = load_config(env)
    sid = str(job.get("sid") or "")
    ws = str(job.get("ws") or "")
    paths = [str(p) for p in job.get("paths") or [] if isinstance(p, str) and p]
    if ws and not cfg.get("shadow"):
        from runtime import context_sandbox

        for fp in paths:
            context_sandbox.record_session_event(sid, ws, "edit", Path(fp).name, env=env)
    if paths and cfg.get("index_auto_reindex", True):
        from runtime import index_bridge

        index_bridge.spawn_reindex_files(paths, env=env)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        return 0
    try:
        job = json.loads(argv[1])
        if isinstance(job, dict):
            run(job, dict(os.environ))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    raise SystemExit(main(sys.argv))
