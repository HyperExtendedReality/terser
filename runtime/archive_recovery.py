"""Recovery-request detection and dedup-reference safety (archive side).

Hooks that rewrite or deduplicate tool output must not do so to the output of an
explicit recovery request (``terse expand``, ``expand_sandbox`` ...), or the agent
could loop forever asking for material that keeps being replaced by a reference.
Recovery output is still redacted (``context_sandbox`` always redacts) and still subject
to host limits; this module only classifies requests and validates references.

Hook-side usage (not wired here): call ``is_recovery_command`` / ``is_recovery_tool_call``
before dedup/rewriting and skip both; call ``dedup_bypass_requested`` for per-call or
configured bypass; store ``archive_epoch`` with each stored reference and use
``reference_still_valid`` before emitting "same as earlier" text.
"""
from __future__ import annotations

import os
import re
import shlex
from typing import Any

_RECOVERY_SUBCOMMANDS = ("expand", "query", "search-archives")
_RECOVERY_ACTIONS = frozenset({"expand_sandbox", "search_sandbox"})
_WRAPPERS = frozenset({"rtk", "bypass", "env", "command", "exec", "time", "nohup", "sudo", "uv", "run", "python", "python3", "py", "-m"})
_SHELLS = frozenset({"bash", "sh", "zsh", "cmd", "cmd.exe", "powershell", "pwsh", "powershell.exe", "pwsh.exe"})


def _split(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return command.split()


def is_recovery_command(command: str, *, _depth: int = 0) -> bool:
    """True when ``command`` (possibly wrapped in a shell or ``rtk bypass``) is `terse expand|query`."""
    if not command or _depth > 3:
        return False
    toks = _split(command.strip())
    for i, tok in enumerate(toks):
        base = os.path.basename(tok.strip("\"'")).lower()
        if base in _SHELLS and i + 1 < len(toks):
            for j in range(i + 1, len(toks)):
                if toks[j].lower().lstrip("-/") in ("c", "command") and j + 1 < len(toks):
                    return is_recovery_command(" ".join(toks[j + 1:]).strip("\"'"), _depth=_depth + 1)
            return False
        if base in ("terse", "terse.exe", "terser", "terser.exe") or tok.endswith("runtime.cli") or base == "cli.py":
            rest = [t for t in toks[i + 1:] if not t.startswith("-")]
            return bool(rest) and rest[0] in _RECOVERY_SUBCOMMANDS
        if base not in _WRAPPERS and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tok):
            return False
    return False


def is_recovery_tool_call(tool_name: str, args: dict[str, Any] | None) -> bool:
    """True for terser-index `order(action=expand_sandbox|search_sandbox ...)` style calls."""
    name = (tool_name or "").lower()
    a = args or {}
    action = str(a.get("action") or "")
    if name.endswith("order") or name.endswith("route") or name.endswith("terser-index"):
        return action in _RECOVERY_ACTIONS
    return name.endswith("expand_sandbox") or name.endswith("search_sandbox")


def dedup_bypass_requested(args: dict[str, Any] | None = None, command: str = "",
                           env: dict[str, str] | None = None) -> bool:
    """Per-call (`no_dedup`/`--no-dedup`/`fresh`), environment, or config bypass of duplicate suppression."""
    a = args or {}
    if any(a.get(k) is True for k in ("no_dedup", "fresh", "bypass_dedup")):
        return True
    if re.search(r"(?:^|\s)--(?:no-dedup|fresh)(?:\s|$)", command or ""):
        return True
    src = env if env is not None else os.environ
    if str(src.get("TERSER_NO_DEDUP") or "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    try:
        from runtime.config import load_config

        return bool(load_config(env).get("dedup_disabled", False))
    except Exception:
        return False


def reference_still_valid(archive_id: str, stored_epoch: int | None, *, env: dict[str, str] | None = None) -> bool:
    """A dedup reference is usable only if its archive exists and no purge/expiry happened since.

    Unknown epoch (None) is stale: fail toward re-sending the full content.
    """
    from runtime import context_sandbox

    if stored_epoch is None:
        return False
    current = context_sandbox.archive_epoch(env)
    if current is None or current != stored_epoch:
        return False
    return context_sandbox.archive_available(archive_id, env)
