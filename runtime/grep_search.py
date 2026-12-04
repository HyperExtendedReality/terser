"""Scoped live ripgrep search with exact line numbers and a global result limit."""
from __future__ import annotations

import base64
import json
import os
import re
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


def _search_once(root: Path, repo: str, query: str, scope: str, args: dict[str, Any], limit: int,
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


# ---------------------------------------------------------------------------
# Glob-mistake recovery (backlog 272) and repeat throttling (backlog 262)
# ---------------------------------------------------------------------------

_KNOWN_EXTS = frozenset({"py", "js", "ts", "tsx", "jsx", "rs", "go", "md", "json", "toml", "yaml", "yml", "java",
                         "kt", "rb", "php", "c", "h", "cpp", "hpp", "cs", "swift", "sh", "html", "css", "sql"})
_GLOB_CHARS = set("*?[]{}./\\")


def correct_glob(glob: str) -> str | None:
    r"""Suggest a repaired ripgrep glob for common mistakes, or ``None`` when nothing applies.

    Handles ``a|b`` alternation (-> ``{a,b}``), bare extensions/keywords (``py`` -> ``*.py``,
    ``auth`` -> ``*auth*``) and Windows separators (``src\*.py`` -> ``src/*.py``). Only ever
    used for ONE retry after the original glob matched nothing.
    """
    g = (glob or "").strip()
    if not g:
        return None
    if re.search(r"\\[\w*.?]", g) and re.search(r"[*?]", g) and not any(c in g for c in "[]{}"):
        g = g.replace("\\", "/")
    if "|" in g and "{" not in g:
        parts = [p.strip() for p in g.split("|")]
        if all(parts) and not any(".." in p for p in parts):
            g = "{" + ",".join(_fix_bare(p) for p in parts) + "}"
    else:
        g = _fix_bare(g)
    return g if g != (glob or "").strip() else None


def _fix_bare(part: str) -> str:
    if part and not (_GLOB_CHARS & set(part)):
        return f"*.{part}" if part.lower() in _KNOWN_EXTS else f"*{part}*"
    if part.startswith(".") and part[1:].lower() in _KNOWN_EXTS and not (_GLOB_CHARS & set(part[1:])):
        return f"*{part}"
    return part


_correct_glob = correct_glob  # alias used by tests/test_grep_glob_recovery.py


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _flag(args: dict[str, Any], arg_key: str, env_key: str, cfg_key: str, default: bool, env: dict[str, str] | None) -> bool:
    if arg_key in args and args[arg_key] is not None:
        return bool(args[arg_key])
    e = os.environ if env is None else env
    raw = str(e.get(env_key) or "").strip().lower()
    if raw:
        return raw in ("1", "true", "yes", "on")
    try:
        from runtime.config import load_config

        return bool(load_config(e).get(cfg_key, default))
    except Exception:
        return default


_TRACKER = None


def _tracker():
    global _TRACKER
    if _TRACKER is None:
        from runtime.filter_budget import ThrottleTracker

        _TRACKER = ThrottleTracker()
    return _TRACKER


def search(root: Path, repo: str, query: str, scope: str, args: dict[str, Any], limit: int,
           env: dict[str, str] | None) -> dict:
    result = _search_once(root, repo, query, scope, args, limit, env)
    glob = str(args.get("glob") or "")
    if (glob and not result.get("error") and not result.get("matches")
            and args.get("auto_glob_correction") is not False
            and _flag(args, "glob_recovery", "TERSER_GLOB_RECOVERY", "grep_glob_recovery", True, env)):
        fixed = correct_glob(glob)
        if fixed:
            retry = _search_once(root, repo, query, scope, {**args, "glob": fixed}, limit, env)
            if retry.get("error"):
                retry["glob_correction"] = {"original": glob, "retried": fixed}
                return retry
            if not retry.get("error") and retry.get("matches"):
                retry["glob_correction"] = {"original": glob, "retried": fixed}
                retry["glob_corrected"] = {
                    "from": glob, "to": fixed,
                    "note": f"glob `{glob}` matched nothing; retried once as `{fixed}`. Pass glob_recovery=false to disable.",
                }
                return retry
            result["glob_retry"] = {"tried": fixed, "matches": 0}
    try:
        matches = result.get("matches")
        session = str(args.get("session_id") or (os.environ if env is None else env).get("TERSER_SESSION_ID") or "")
        if (matches and session and not result.get("error")
                and _flag(args, "throttle", "TERSER_SEARCH_THROTTLE", "search_throttle", False, env)):
            from runtime import filter_budget

            key = "|".join((repo, query, scope or "", glob, str(bool(args.get("regex")))))
            repeats = _tracker().observe(session, key, filter_budget.fingerprint(matches))
            policy = filter_budget.throttle_policy(repeats, base_limit=len(matches),
                                                   bypass=bool(args.get("full_output")))
            if policy["throttled"]:
                result["throttled"] = {"shown": policy["limit"], "of": len(matches), "hint": policy["hint"]}
                result["matches"] = matches[:policy["limit"]]
    except Exception:
        pass
    return result
