"""Local, bounded failure telemetry. Command text and tool output stay out of the log."""
from __future__ import annotations

import json
import re
import time
from collections import deque
from typing import Any

from runtime.config import state_home

_HEREDOC = re.compile(r"here[- ]?doc(?:ument)?|terminator.{0,40}here[- ]?string|here[- ]?string.{0,40}terminator", re.I)
_SHELL_TOOLS = {"bash", "shell", "exec_command", "run_command", "powershell", "pwsh"}
_EXIT_CODE = re.compile(
    r"(?mi)(?:^\s*(?:Process exited with code|Command exited with(?: non-zero)? (?:code|status)|Exit code:?|exit status)\s+|"
    r"\b(?:returned non-zero exit status|exited with code|exit code:?)\s+)(-?\d+)\b"
)


def shell_exit_code(response: Any) -> int | None:
    if isinstance(response, dict):
        for key in ("exit_code", "returncode", "exitCode", "exitStatus", "status"):
            value = response.get(key)
            if type(value) is int:
                return value
            if isinstance(value, str) and re.fullmatch(r"-?\d{1,10}", value):
                return int(value)
        for nested in ("metadata", "result", "error"):
            sub = response.get(nested)
            if sub is not None:
                code = shell_exit_code(sub)
                if code is not None:
                    return code
        for text_key in ("stderr", "stdout", "message"):
            val = response.get(text_key)
            if isinstance(val, str):
                code = shell_exit_code(val)
                if code is not None:
                    return code
    elif isinstance(response, str):
        for chunk in (response[:512], response[-512:] if len(response) > 512 else ""):
            if chunk and (match := _EXIT_CODE.search(chunk)):
                return int(match[1])
    return None


def failure_kind(tool: str, args: dict[str, Any], error: Any) -> str:
    if tool.lower() not in _SHELL_TOOLS:
        return "tool_error"
    command = args.get("command") or args.get("cmd") or args.get("CommandLine") or ""
    detail = str(error or "")[:65536]
    if _HEREDOC.search(detail) or (
        isinstance(command, str)
        and ("<<" in command or "@'" in command or '@"' in command)
        and re.search(r"unexpected (?:end of file|eof)|syntax error|parsererror", detail, re.I)
    ):
        return "heredoc_parse"
    return "shell_error"


def record_failure(
    host: str, session_id: str, tool: str, kind: str, *,
    exit_code: int | None = None, env: dict[str, str] | None = None,
) -> None:
    try:
        log = state_home(env) / "tool-failures.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.exists() and log.stat().st_size >= 1024 * 1024:
            log.replace(log.with_suffix(".jsonl.1"))
        entry = {"ts": time.time(), "host": host, "session_id": session_id[:96],
                 "tool": re.sub(r"[^\w.:-]", "_", tool)[:100], "kind": kind}
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            entry["exit_code"] = exit_code
        with log.open("ab") as stream:
            stream.write((json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8"))
    except OSError:
        pass


def recent_failures(limit: int = 20) -> list[dict[str, Any]]:
    log = state_home() / "tool-failures.jsonl"
    rows: deque[dict[str, Any]] = deque(maxlen=max(0, limit))
    for path in (log.with_suffix(".jsonl.1"), log):
        try:
            with path.open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except OSError:
            continue
    return list(reversed(rows))
