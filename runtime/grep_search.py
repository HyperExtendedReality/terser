"""Scoped live ripgrep search with exact line numbers and a global result limit."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from runtime import user_filters
from runtime.config import no_window_kwargs


def _text(value: dict) -> str:
    if "text" in value:
        return value["text"]
    return base64.b64decode(value.get("bytes") or "").decode("utf-8", "replace")


def search(root: Path, repo: str, query: str, scope: str, args: dict[str, Any], limit: int,
           env: dict[str, str] | None) -> dict:
    rg = shutil.which("rg", path=(os.environ if env is None else env).get("PATH"))
    if not rg:
        return {"error": "Live regex/glob search needs ripgrep (`rg` on PATH)."}
    argv = [rg, "--no-config", "--json", "--max-count", str(limit + 1)]
    if args.get("regex") is not True:
        argv.append("--fixed-strings")
    if args.get("case_sensitive") is not True:
        argv.append("--ignore-case")
    if args.get("glob"):
        argv.extend(["--glob", str(args["glob"])])
    argv.extend(["-e", query, "--", scope or "."])
    hits: list[dict] = []
    path_allowed: dict[str, bool] = {}
    has_ignore = user_filters.ignore_present(str(root), env)
    truncated = False
    timed_out = threading.Event()
    try:
        with tempfile.TemporaryFile() as errors, subprocess.Popen(
            argv, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, **no_window_kwargs(),
        ) as proc:
            def stop() -> None:
                timed_out.set()
                proc.kill()

            timer = threading.Timer(15, stop)
            timer.start()
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    row = json.loads(line)
                    if row.get("type") != "match":
                        continue
                    match = row["data"]
                    file = _text(match["path"]).replace("\\", "/").removeprefix("./")
                    if has_ignore:
                        if file not in path_allowed:
                            path_allowed[file] = not user_filters.ignored_by(str(root / file), str(root), env=env)
                        if not path_allowed[file]:
                            continue
                    if len(hits) == limit:
                        truncated = True
                        proc.kill()
                        break
                    source = _text(match["lines"]).rstrip("\r\n")
                    offset = next(iter(match.get("submatches", [])), {}).get("start", 0)
                    if offset >= 160:
                        offset = len(source.encode("utf-8")[:offset].decode("utf-8", "ignore"))
                    start = max(0, offset - 48) if offset >= 160 else 0
                    hits.append({"file": file, "line": match["line_number"], "text": source[start:start + 160]})
                rc = proc.wait()
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
            if timed_out.is_set():
                return {"error": "ripgrep timed out after 15s. Narrow with `path` or `glob`.", "matches": hits}
            if rc not in (0, 1) and not truncated:
                errors.seek(0)
                return {"error": errors.read(2048).decode("utf-8", "replace").strip() or f"ripgrep exited {rc}", "matches": hits}
    except (OSError, ValueError) as exc:
        return {"error": f"ripgrep failed: {exc}"}
    return {"repo": repo, "matches": hits, "truncated": truncated}
