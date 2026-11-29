"""Small, best-effort workspace orientation for session briefs."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from runtime.redaction import redact

_SCRIPT_NAMES = ("check", "lint", "typecheck", "test", "build")
_SCRIPT_NAME = re.compile(r"^[A-Za-z0-9:_-]+$")


def _repo_root(workspace: str) -> Path | None:
    location = Path(workspace).resolve()
    for directory in (location, *location.parents):
        if (directory / ".git").exists():
            return directory
    return None


def _commands(root: Path) -> list[str]:
    manifest = root / "package.json"
    try:
        with manifest.open("rb") as stream:
            raw = stream.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return []
        data = json.loads(raw)
    except (OSError, ValueError):
        return []
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return []
    manager = str(data.get("packageManager") or "").partition("@")[0]
    if manager not in {"npm", "pnpm", "yarn", "bun"}:
        manager = "npm"
    return [f"{manager} run {name}" for name in _SCRIPT_NAMES if name in scripts and _SCRIPT_NAME.fullmatch(name)]


def workspace_snapshot(workspace: str, *, max_chars: int = 420) -> list[str]:
    """Return complete bounded lines, without running any project commands."""
    try:
        root = _repo_root(workspace)
        ws_real = Path(os.path.realpath(workspace))
    except (OSError, RuntimeError, ValueError):
        return []
    if root is None:
        return []
    try:
        root_real = Path(os.path.realpath(str(root)))
        ws_rel = ws_real.relative_to(root_real)
        ws_prefix = "" if str(ws_rel) == "." else (ws_rel.as_posix().rstrip("/") + "/")
    except ValueError:
        return []

    max_chars = min(max_chars, 1500)
    lines: list[str] = []
    try:
        result = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-c", "core.fsmonitor=false",
                "-c", "gpg.program=false",
                "-c", "diff.external=",
                "status",
                "--porcelain=v1",
                "-z",
                "--no-renames",
                "--untracked-files=normal",
            ],
            cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=0.80, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result is not None and result.returncode == 0:
        records = result.stdout.decode("utf-8", errors="replace").split("\0")
        paths: list[str] = []
        for rec in records:
            if len(rec) <= 3:
                continue
            raw_p = "".join(ch if ch.isprintable() else " " for ch in rec[3:]).replace("\\", "/")
            if ws_prefix:
                if not raw_p.startswith(ws_prefix):
                    continue
                raw_p = raw_p[len(ws_prefix):]
            if raw_p:
                paths.append(raw_p)
        visible = ", ".join(path[:64] for path in paths[:4])
        if len(paths) > 4:
            visible += f" (+{len(paths) - 4} more)"
        if visible:
            lines.append("Changed files: " + redact(visible))
    commands = _commands(ws_real if (ws_real / "package.json").is_file() else root)
    if commands:
        lines.append("Project scripts: " + ", ".join(commands))
    selected: list[str] = []
    byte_budget = 1500
    for line in lines:
        line_bytes = len(line.encode("utf-8", errors="replace"))
        if len(line) + 1 <= max_chars and line_bytes + 1 <= byte_budget:
            selected.append(line)
            max_chars -= len(line) + 1
            byte_budget -= line_bytes + 1
    return selected
