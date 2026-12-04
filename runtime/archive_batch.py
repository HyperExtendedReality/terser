"""Run a batch of commands and archive each output for later search/expansion.

Each command is an argv list executed with ``shell=False`` (no shell interpolation; a
plain string is split with ``shlex`` and is still never given to a shell). Every command
is checked individually by ``permission_check(argv) -> (allowed, reason)``; commands are
never assumed read-only. With no ``permission_check`` the batch refuses to run anything
unless ``allow_all=True`` is passed explicitly (the CLI exposes ``--allow-all``).

Per command the result reports status (``ok``, ``nonzero_exit``, ``timeout``,
``cancelled``, ``denied``, ``not_found``, ``error``), exit code, duration, output size
(output beyond ``max_output_bytes`` is discarded and flagged), and the archive id with
provenance (redacted argv as the source, workspace, session). Outputs are redacted /
``<private>``-stripped by ``context_sandbox.store_output``; if that refuses (strict
mode) ``archive_id`` is None and ``archived`` is False. An optional ``query`` searches
the batch's archives; ``select`` limits which commands return an excerpt.

Optional memory-authority gate (TERSER_MEMORY_AUTHORITY_GATE=1, see ``authority_gate``): after the
permission policy allows a command, a trusted deny/conflict record refuses it with an explanation.
It never grants permission; absent records leave behavior unchanged.

Cancellation: set ``cancel_event`` (``threading.Event``); the running child is killed and
remaining commands are reported ``cancelled``. Timeouts apply per command and to the batch.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Sequence

MAX_COMMANDS = 20
DEFAULT_TIMEOUT_S = 60.0
DEFAULT_MAX_OUTPUT = 1024 * 1024
_EXCERPT_CHARS = 600


def _argv(item: Any) -> list[str] | None:
    if isinstance(item, (list, tuple)) and item and all(isinstance(x, str) and "\x00" not in x for x in item):
        return list(item)
    if isinstance(item, str) and item.strip():
        try:
            toks = shlex.split(item, posix=(os.name != "nt"))
        except ValueError:
            return None
        return toks or None
    return None


def _kill(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=5,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_one(argv: list[str], *, cwd: str | None, timeout: float, max_output: int,
             cancel: threading.Event | None, env: dict[str, str] | None) -> dict[str, Any]:
    exe = shutil.which(argv[0], path=(env or os.environ).get("PATH"))
    if exe is None:
        return {"status": "not_found", "exit_code": None, "output": "", "truncated": False}
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen([exe, *argv[1:]], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, shell=False, **kwargs)
    except OSError as exc:
        return {"status": "error", "exit_code": None, "output": f"[spawn failed: {type(exc).__name__}]", "truncated": False}
    buf = bytearray()
    state = {"truncated": False}

    def reader() -> None:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(8192)
            if not chunk:
                return
            room = max_output - len(buf)
            if room > 0:
                buf.extend(chunk[:room])
            if len(chunk) > max(room, 0):
                state["truncated"] = True

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    deadline = time.monotonic() + timeout
    status = None
    while proc.poll() is None:
        if cancel is not None and cancel.is_set():
            status = "cancelled"
            break
        if time.monotonic() >= deadline:
            status = "timeout"
            break
        time.sleep(0.02)
    if status:
        _kill(proc)
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    t.join(timeout=2)
    try:
        proc.stdout.close()  # type: ignore[union-attr]
    except Exception:
        pass
    code = proc.returncode
    return {"status": status or ("ok" if code == 0 else "nonzero_exit"), "exit_code": code,
            "output": bytes(buf).decode("utf-8", errors="replace"), "truncated": state["truncated"]}


def run_batch(
    commands: Sequence[Any], *, workspace: str, session_id: str | None = None, query: str | None = None,
    select: Sequence[int] | None = None, timeout: float = DEFAULT_TIMEOUT_S, batch_timeout: float | None = None,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT, permission_check: Callable[[list[str]], tuple[bool, str]] | None = None,
    allow_all: bool = False, cancel_event: threading.Event | None = None,
    env: dict[str, str] | None = None, child_env: dict[str, str] | None = None,
    expand: dict[int, tuple[int, int]] | None = None,
) -> dict[str, Any]:
    from runtime import context_sandbox
    from runtime.redaction import redact

    if not isinstance(commands, (list, tuple)) or not commands or len(commands) > MAX_COMMANDS:
        return {"error": f"Provide 1-{MAX_COMMANDS} commands."}
    if not (0 < timeout <= 3600) or not (1024 <= max_output_bytes <= 64 * 1024 * 1024):
        return {"error": "Invalid timeout or max_output_bytes."}
    started = time.monotonic()
    results: list[dict[str, Any]] = []
    for index, item in enumerate(commands):
        argv = _argv(item)
        entry: dict[str, Any] = {"index": index, "command": redact(" ".join(argv), command=True)[:200] if argv else "[invalid]"}
        results.append(entry)
        if argv is None:
            entry.update(status="error", reason="command must be a non-empty argv list", archived=False, archive_id=None)
            continue
        if cancel_event is not None and cancel_event.is_set():
            entry.update(status="cancelled", archived=False, archive_id=None)
            continue
        if batch_timeout is not None and time.monotonic() - started >= batch_timeout:
            entry.update(status="timeout", reason="batch timeout reached before start", archived=False, archive_id=None)
            continue
        if permission_check is not None:
            try:
                allowed, reason = permission_check(list(argv))
            except Exception:
                allowed, reason = False, "permission check failed"
        else:
            allowed, reason = allow_all, "no permission policy supplied; pass allow_all explicitly"
        if allowed:
            from runtime import authority_gate
            gate_env = {**os.environ, **(env or {})}
            if authority_gate.mode(gate_env) != "off":
                verdict = authority_gate.evaluate(
                    workspace, [(entry["command"], "run_command"), (os.path.basename(argv[0]).casefold(), "run_command")],
                    env=gate_env)
                if not verdict["allowed"]:
                    allowed, reason = False, verdict["reason"]
        if not allowed:
            entry.update(status="denied", reason=reason, archived=False, archive_id=None)
            continue
        per = timeout if batch_timeout is None else max(0.1, min(timeout, batch_timeout - (time.monotonic() - started)))
        t0 = time.monotonic()
        run = _run_one(argv, cwd=workspace, timeout=per, max_output=max_output_bytes, cancel=cancel_event, env=child_env)
        text = run["output"]
        aid = context_sandbox.store_output(text, command=entry["command"], env=env, session_id=session_id,
                                           workspace=workspace) if text else None
        entry.update(status=run["status"], exit_code=run["exit_code"], duration_s=round(time.monotonic() - t0, 3),
                     output_bytes=len(text.encode("utf-8")), output_truncated=run["truncated"],
                     archive_id=aid, archived=bool(aid), lines=len(text.splitlines()))
        if text and not aid:
            entry["reason"] = "output not archived (strict persistence or storage failure)"
        if aid:
            entry["recovery"] = context_sandbox.retrieval_hint(aid, env=env)
            if run["truncated"]:
                entry["recovery_note"] = "output exceeded max_output_bytes; the archive holds only the captured prefix"
            entry["provenance"] = {"workspace": workspace, "session_id": session_id or "", "source": entry["command"]}
    chosen = set(range(len(results))) if select is None else {i for i in select if isinstance(i, int)}
    matches: list[dict[str, Any]] = []
    for entry in results:
        aid = entry.get("archive_id")
        if not aid or entry["index"] not in chosen:
            continue
        if query:
            found = context_sandbox.query_output(aid, query, limit=2, env=env, require_hit=True)
            if found:
                matches.append({"index": entry["index"], "archive_id": aid, "excerpt": found[:_EXCERPT_CHARS * 3]})
        else:
            head = context_sandbox.expand_output(aid, start_line=1, end_line=5, env=env)
            if head:
                entry["head"] = head[:_EXCERPT_CHARS]
    for idx, span in (expand or {}).items():
        if not (isinstance(idx, int) and 0 <= idx < len(results) and isinstance(span, (list, tuple)) and len(span) == 2):
            continue
        aid = results[idx].get("archive_id")
        lo, hi = span
        if aid and isinstance(lo, int) and isinstance(hi, int) and 1 <= lo <= hi and hi - lo < 400:
            body = context_sandbox.expand_output(aid, start_line=lo, end_line=hi, env=env)
            if body:
                results[idx]["expanded"] = {"start_line": lo, "end_line": hi, "text": body}
    return {"commands": results, "matches": matches, "query": query,
            "note": "Archives are sanitized (redacted) copies, not byte-exact output."}


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m runtime.archive_batch",
                                 description="Run argv commands (no shell) and archive each output.")
    ap.add_argument("--spec", required=True, help='JSON file or "-": {"commands": [["git","status"], ...], "query": "..."}')
    ap.add_argument("--workspace", default=os.getcwd())
    ap.add_argument("--session")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    ap.add_argument("--allow-all", action="store_true", help="run every command (no per-command policy available)")
    opts = ap.parse_args(argv)
    try:
        raw = sys.stdin.read() if opts.spec == "-" else open(opts.spec, encoding="utf-8").read()
        spec = json.loads(raw)
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": f"bad spec: {type(exc).__name__}"}))
        return 2
    res = run_batch(spec.get("commands") or [], workspace=opts.workspace, session_id=opts.session,
                    query=spec.get("query"), select=spec.get("select"), timeout=opts.timeout,
                    allow_all=opts.allow_all,
                    expand={int(k): tuple(v) for k, v in (spec.get("expand") or {}).items()
                            if str(k).isdigit() and isinstance(v, list) and len(v) == 2})
    print(json.dumps(res, ensure_ascii=False))
    return 1 if "error" in res else 0


if __name__ == "__main__":
    raise SystemExit(main())
