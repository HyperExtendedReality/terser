"""User-defined command filters and ``.contextignore`` for Terser.

Command filters
---------------
Add or exclude compression rules without changing code. Terser reads, in order:

* ``~/.terser/command-filters.toml`` (user level)
* ``<workspace>/.terser/command-filters.toml`` (project level; ignored until approved with
  ``terser filters trust``, re-quarantined on any change, never loaded through a symlink)

    [[filter]]
    name = "mytool"                    # label used in the omitted-lines note
    match = "^mytool\\s+(build|sync)"  # regex matched against the command
    drop = ["^\\s*\\[info\\]", "^Downloading "]   # line regexes to drop
    keep = ["^SUMMARY"]                # optional: lines always kept
    handler = "pytest"                 # optional: also run a built-in handler

    [exclude]
    commands = ["kubectl logs *", "cat *.json"]   # globs: never compress these

Safety gate, the same one built-in handlers follow: a line matching Terser's error or
warning signal pattern is never dropped, a failed non-test command is left whole, and
every drop is counted in a ``[terser: ...]`` note. Bad regexes are skipped.

``.contextignore``
------------------
Gitignore-style patterns for files that must never be read into context. Read
from ``<workspace>/.contextignore`` and ``~/.terser/.contextignore``. A matching Read
is denied with the matching pattern named. ``!pattern`` re-includes a path.

Both files are optional. When neither exists every function here returns quickly and
changes nothing. Stdlib only. Parsed files are cached on ``(path, mtime, size)``.
"""
from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path
from typing import Any, Callable

FILTERS_NAME = "command-filters.toml"
IGNORE_NAME = ".contextignore"

_SIGNAL_RE = re.compile(
    r"(?i)(error|fail|panic|exception|traceback|warning|warn\b|fatal|denied|not found|"
    r"cannot|could not|unable|segfault|assert|conflict|refused|timed? ?out|E\d{3,})"
)

_cache: dict[str, tuple[tuple[int, int], Any]] = {}


def _home(env: dict[str, str] | None) -> Path:
    from runtime.config import state_home

    return state_home(env)


def _stat_key(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _cached(path: Path, loader: Callable[[str], Any]) -> Any:
    key = _stat_key(path)
    if key is None:
        return None
    hit = _cache.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    try:
        value = loader(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        value = None
    _cache[str(path)] = (key, value)
    return value


# ---------------------------------------------------------------------------
# Minimal TOML subset (tables, arrays of tables, strings, string arrays, bools,
# ints). ``tomllib`` is used when available (3.11+).
# ---------------------------------------------------------------------------

def _parse_scalar(raw: str) -> Any:
    raw = raw.strip()
    if raw.startswith('"""') or raw.startswith("'''"):
        raise ValueError("multi-line strings are not supported")
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        body = raw[1:-1]
        return re.sub(r'\\(["\\/bfnrt])', lambda m: {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}.get(m.group(1), m.group(1)), body)
    if raw.startswith("'") and raw.endswith("'") and len(raw) >= 2:
        return raw[1:-1]
    if raw in ("true", "false"):
        return raw == "true"
    if re.fullmatch(r"[+-]?\d+", raw):
        return int(raw)
    raise ValueError(f"unsupported value: {raw[:40]}")


def _split_array(body: str) -> list[str]:
    items, cur, quote, i = [], "", "", 0
    while i < len(body):
        ch = body[i]
        if quote:
            cur += ch
            if ch == "\\" and quote == '"' and i + 1 < len(body):
                cur += body[i + 1]
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
            cur += ch
        elif ch == ",":
            if cur.strip():
                items.append(cur)
            cur = ""
        elif ch == "#":
            while i < len(body) and body[i] != "\n":
                i += 1
            continue
        else:
            cur += ch
        i += 1
    if cur.strip():
        items.append(cur)
    return items


def _strip_comment(line: str) -> str:
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            if ch == quote and line[i - 1] != "\\":
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            return line[:i]
    return line


def parse_toml(text: str) -> dict[str, Any]:
    try:
        import tomllib  # type: ignore[import-not-found]

        return tomllib.loads(text)
    except ImportError:
        pass
    root: dict[str, Any] = {}
    cur: dict[str, Any] = root
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = _strip_comment(lines[i]).strip()
        i += 1
        if not line:
            continue
        m = re.fullmatch(r"\[\[\s*([A-Za-z0-9_.-]+)\s*\]\]", line)
        if m:
            *parents, last = m.group(1).split(".")
            node = root
            for part in parents:
                node = node.setdefault(part, {})
            cur = {}
            node.setdefault(last, []).append(cur)
            continue
        m = re.fullmatch(r"\[\s*([A-Za-z0-9_.-]+)\s*\]", line)
        if m:
            node = root
            for part in m.group(1).split("."):
                nxt = node.setdefault(part, {})
                node = nxt[-1] if isinstance(nxt, list) else nxt
            cur = node
            continue
        key, sep, val = line.partition("=")
        if not sep:
            raise ValueError(f"bad line: {line[:40]}")
        key = key.strip().strip('"')
        val = val.strip()
        if val.startswith("["):
            while val.count("[") > val.count("]") and i < len(lines):
                val += "\n" + lines[i]
                i += 1
            body = val.strip()[1:-1]
            cur[key] = [_parse_scalar(x) for x in _split_array(body)]
        else:
            cur[key] = _parse_scalar(val)
    return root


# ---------------------------------------------------------------------------
# Command filters
# ---------------------------------------------------------------------------

def _compile_filters(text: str, scope: str) -> dict[str, Any]:
    from runtime import filter_pipeline

    data = parse_toml(text)
    filters: list[dict[str, Any]] = []
    for raw in data.get("filter") or []:
        if not isinstance(raw, dict) or not isinstance(raw.get("match"), str):
            continue
        match_re = filter_pipeline._compile(raw["match"])
        if match_re is None:
            continue
        drop, keep = [], []
        for src, dst in ((raw.get("drop"), drop), (raw.get("keep"), keep)):
            for pat in src if isinstance(src, list) else []:
                compiled = filter_pipeline._compile(pat)
                if compiled is not None:
                    dst.append(compiled)
        try:
            from runtime import filter_pipeline

            pipeline = filter_pipeline.compile_spec(raw)
        except Exception:
            pipeline = None
        filters.append({
            "name": str(raw.get("name") or raw["match"])[:40],
            "match": match_re,
            "drop": drop,
            "keep": keep,
            "handler": str(raw.get("handler") or ""),
            "scope": scope,
            "pipeline": pipeline,
        })
    excl = data.get("exclude") if isinstance(data.get("exclude"), dict) else {}
    globs = [str(g) for g in (excl.get("commands") or []) if str(g).strip()]
    return {"filters": filters, "exclude": globs}


def filter_files(workspace: str | None, env: dict[str, str] | None = None) -> list[tuple[Path, str]]:
    out = [(_home(env) / FILTERS_NAME, "user")]
    if workspace:
        out.append((Path(workspace) / ".terser" / FILTERS_NAME, "project"))
    return out


# ---------------------------------------------------------------------------
# Trust gate for project-local filters (backlog 224)
#
# A cloned repository can ship ``.terser/command-filters.toml``. Such a file is ignored until
# its SHA-256 is approved with ``terser filters trust`` (interactive, shows a diff). Any
# change re-quarantines it; symlinked files are never loaded. User-level filters are the
# user's own file and are not gated.
# ---------------------------------------------------------------------------

TRUST_STORE_NAME = "trusted-filters.json"
_MAX_FILTER_BYTES = 256 * 1024
_project_cache: dict[str, tuple[tuple[int, int], str, str]] = {}
_project_compiled_cache: dict[str, tuple[str, Any]] = {}


def _norm_key(path: Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _store_path(env: dict[str, str] | None) -> Path:
    return _home(env) / TRUST_STORE_NAME


def _load_store(env: dict[str, str] | None) -> dict[str, Any]:
    import json

    got = _cached(_store_path(env), lambda t: json.loads(t))
    return got if isinstance(got, dict) else {}


def _save_store(store: dict[str, Any], env: dict[str, str] | None) -> None:
    import json

    path = _store_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(store, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    _cache.pop(str(path), None)


def _snapshot_path(path: Path, env: dict[str, str] | None) -> Path:
    import hashlib

    return _home(env) / "trusted-filters" / (hashlib.sha256(_norm_key(path).encode("utf-8")).hexdigest()[:16] + ".toml")


def _is_unsafe_link(path: Path, workspace: str | None) -> bool:
    """True when the file or any directory above it (inside the workspace) is a link, or it resolves elsewhere."""
    try:
        if path.is_symlink():
            return True
        if workspace:
            ws = Path(workspace)
            cur = path.parent
            for _ in range(8):
                if cur.is_symlink() or _is_junction(cur):
                    return True
                if os.path.normcase(str(cur)) == os.path.normcase(str(ws)) or cur.parent == cur:
                    break
                cur = cur.parent
            expected = os.path.join(os.path.realpath(str(ws)), ".terser", path.name)
            return os.path.normcase(os.path.realpath(str(path))) != os.path.normcase(expected)
    except OSError:
        return True
    return False


def _is_junction(path: Path) -> bool:
    check = getattr(os.path, "isjunction", None)
    try:
        return bool(check(path)) if check else False
    except OSError:
        return False


def _project_text(path: Path, workspace: str | None, env: dict[str, str] | None) -> tuple[str, str | None]:
    """Return ``(state, text)``; ``text`` is only set when state is ``trusted``."""
    import hashlib

    if _is_unsafe_link(path, workspace):
        return "symlink", None
    key = _stat_key(path)
    if key is None:
        return "missing", None
    hit = _project_cache.get(str(path))
    if hit and hit[0] == key:
        digest, text = hit[1], hit[2]
    else:
        try:
            with open(path, "rb") as fh:
                data = fh.read(_MAX_FILTER_BYTES + 1)
        except OSError:
            return "unreadable", None
        if len(data) > _MAX_FILTER_BYTES:
            return "toolarge", None
        digest = hashlib.sha256(data).hexdigest()
        text = data.decode("utf-8", errors="replace")
        _project_cache[str(path)] = (key, digest, text)
    approved = (_load_store(env).get(_norm_key(path)) or {}).get("sha256")
    if approved == digest:
        return "trusted", text
    return ("changed" if approved else "untrusted"), None


def _project_compiled(path: Path, text: str) -> Any:
    import hashlib

    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
    hit = _project_compiled_cache.get(str(path))
    if hit and hit[0] == digest:
        return hit[1]
    try:
        value = _compile_filters(text, "project")
    except Exception:
        value = None
    _project_compiled_cache[str(path)] = (digest, value)
    return value


def _project_file(workspace: str | None) -> Path | None:
    return Path(workspace) / ".terser" / FILTERS_NAME if workspace else None


def trust_status(workspace: str | None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """State of the project filter file: absent|trusted|untrusted|changed|symlink|toolarge|unreadable."""
    path = _project_file(workspace)
    if path is None or not (path.is_file() or path.is_symlink()):
        return {"path": str(path) if path else None, "state": "absent"}
    state, _ = _project_text(path, workspace, env)
    return {"path": str(path), "state": state}


def filter_diff(workspace: str | None, env: dict[str, str] | None = None, *, max_lines: int = 200) -> str:
    """Unified diff of the project filter file against the last approved snapshot (or all-new)."""
    import difflib

    path = _project_file(workspace)
    if path is None or not path.is_file() or _is_unsafe_link(path, workspace):
        return ""
    try:
        current = path.read_bytes()[:_MAX_FILTER_BYTES].decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    snap = _snapshot_path(path, env)
    try:
        old = snap.read_text(encoding="utf-8").splitlines() if snap.is_file() else []
    except OSError:
        old = []
    label = "approved" if old else "(none)"
    lines = list(difflib.unified_diff(old, current, fromfile=label, tofile=str(path), lineterm=""))
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"... [{len(lines) - max_lines} more diff line(s)]"]
    return "\n".join(lines)


def trust_project_filters(
    workspace: str | None,
    env: dict[str, str] | None = None,
    *,
    assume_yes: bool = False,
    interactive: bool | None = None,
    ask: Callable[[str], str] | None = None,
    show: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Approve the project filter file's current hash. Refuses non-interactively unless ``assume_yes``.

    ``assume_yes`` exists for a human typing ``--yes`` on the CLI; no hook or tool path passes it.
    """
    import hashlib
    import sys
    import time

    path = _project_file(workspace)
    if path is None or not path.is_file():
        return {"ok": False, "reason": "absent", "message": "No project command-filters.toml to trust."}
    if _is_unsafe_link(path, workspace):
        return {"ok": False, "reason": "symlink", "message": "Refusing to trust a symlinked command-filters.toml."}
    state, _ = _project_text(path, workspace, env)
    if state == "trusted":
        return {"ok": True, "reason": "already_trusted", "message": "Already trusted."}
    if state not in ("untrusted", "changed"):
        return {"ok": False, "reason": state, "message": f"Cannot trust the file ({state})."}
    diff = filter_diff(workspace, env)
    if interactive is None:
        interactive = bool(sys.stdin and sys.stdin.isatty())
    if not assume_yes:
        if not interactive:
            return {"ok": False, "reason": "non_interactive", "diff": diff,
                    "message": "Not trusting in non-interactive mode; run `terser filters trust` in a terminal "
                               "(or pass --yes after reviewing the file)."}
        (show or print)(diff or "(empty file)")
        answer = (ask or input)(f"Trust {path}? [y/N] ")
        if str(answer).strip().lower() not in ("y", "yes"):
            return {"ok": False, "reason": "declined", "message": "Not trusted."}
    try:
        data = path.read_bytes()[:_MAX_FILTER_BYTES]
        digest = hashlib.sha256(data).hexdigest()
        store = dict(_load_store(env))
        store[_norm_key(path)] = {"sha256": digest, "approved_at": int(time.time())}
        snap = _snapshot_path(path, env)
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_bytes(data)
        _save_store(store, env)
    except OSError as exc:
        return {"ok": False, "reason": "write_failed", "message": f"Could not record approval: {exc}"}
    return {"ok": True, "reason": "trusted", "sha256": digest, "message": "Trusted."}


def untrust_project_filters(workspace: str | None, env: dict[str, str] | None = None) -> dict[str, Any]:
    path = _project_file(workspace)
    if path is None:
        return {"ok": False, "reason": "no_workspace"}
    store = dict(_load_store(env))
    removed = store.pop(_norm_key(path), None) is not None
    if removed:
        _save_store(store, env)
        try:
            _snapshot_path(path, env).unlink(missing_ok=True)
        except OSError:
            pass
    return {"ok": True, "reason": "removed" if removed else "not_trusted"}


def main(argv: list[str], workspace: str | None, env: dict[str, str] | None = None) -> int:
    """CLI for ``terser filters trust|untrust|status|diff|selftest|explain <command>``."""
    import sys

    sub = argv[0] if argv else "status"
    if sub == "trust":
        res = trust_project_filters(workspace, env, assume_yes="--yes" in argv)
        print(res["message"] if "message" in res else res["reason"], file=sys.stderr if not res["ok"] else sys.stdout)
        return 0 if res["ok"] else 2
    if sub == "untrust":
        res = untrust_project_filters(workspace, env)
        print(res["reason"])
        return 0 if res["ok"] else 2
    if sub == "diff":
        print(filter_diff(workspace, env) or "(no project filter file)")
        return 0
    if sub == "status":
        st = trust_status(workspace, env)
        print(f"project filters: {st['state']}" + (f" ({st['path']})" if st["path"] else ""))
        return 0
    if sub == "selftest":
        from runtime import filter_pipeline

        bad = 0
        for flt in load_filters(workspace, env)["filters"]:
            spec = flt.get("pipeline")
            for r in (filter_pipeline.run_self_tests(spec) if spec else []):
                print(f"{'ok  ' if r['ok'] else 'FAIL'} {flt['name']}: {r['name']}")
                bad += 0 if r["ok"] else 1
        return 1 if bad else 0
    if sub == "explain" and len(argv) >= 2:
        cmd = " ".join(argv[1:])
        import json

        print(json.dumps(explain_filters(cmd, workspace, env), indent=2, default=str))
        return 0
    print("usage: filters trust [--yes] | untrust | status | diff | selftest | explain <command>", file=sys.stderr)
    return 2


def load_filters(workspace: str | None, env: dict[str, str] | None = None) -> dict[str, Any]:
    merged: dict[str, Any] = {"filters": [], "exclude": [], "untrusted": []}
    for path, scope in filter_files(workspace, env):
        if scope == "project" and path.is_file():
            state, text = _project_text(path, workspace, env)
            if state != "trusted" or text is None:
                # An unapproved project file could hide errors: ignore it entirely.
                merged["untrusted"].append((str(path), state))
                continue
            # Compile exactly the bytes that were hashed (no re-read between check and use).
            got = _project_compiled(path, text)
            if got:
                merged["filters"].extend(got["filters"])
                merged["exclude"].extend(got["exclude"])
            continue
        got = _cached(path, lambda t, s=scope: _compile_filters(t, s))
        if got:
            merged["filters"].extend(got["filters"])
            merged["exclude"].extend(got["exclude"])
    return merged


def _norm_command(command: str) -> str:
    return " ".join(str(command or "").split())


def is_excluded(command: str, workspace: str | None = None, env: dict[str, str] | None = None) -> bool:
    cmd = _norm_command(command)
    if not cmd:
        return False
    return any(fnmatch.fnmatchcase(cmd, g) for g in load_filters(workspace, env)["exclude"])


def matching_filter(command: str, workspace: str | None = None, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    cmd = _norm_command(command)
    # Do not evaluate a bounded regex on a partial command: anchors and lookups
    # could otherwise select a filter for an unrelated longer command.
    from runtime.filter_pipeline import MAX_MATCH_CHARS
    if not cmd or len(cmd) > MAX_MATCH_CHARS:
        return None
    for f in load_filters(workspace, env)["filters"]:
        if f["match"].search(cmd):
            return f
    return None


def user_filter_allows_wrap(command: str, env: dict[str, str] | None = None) -> bool:
    """True when a user-level (not project-level) filter names this command.

    The user wrote that rule, so the command may be wrapped for compression even when it
    is not on the built-in whitelist. Project files never widen the whitelist.
    """
    f = matching_filter(command, None, env)
    return bool(f and f["scope"] == "user")


def apply_filters(
    command: str,
    text: str,
    *,
    returncode: int = 0,
    workspace: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Apply the first matching user filter. Returns ``text`` unchanged when none applies."""
    return apply_filters_ex(command, text, returncode=returncode, workspace=workspace, env=env)[0]


def explain_filters(command: str, workspace: str | None = None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Debug report: which filter matched ``command`` (if any), its scope, keys and the trust state."""
    report: dict[str, Any] = {"command": _norm_command(command), "matched": None,
                              "excluded": is_excluded(command, workspace, env)}
    loaded = load_filters(workspace, env)
    report["untrusted_project_files"] = [{"path": p, "state": s} for p, s in loaded.get("untrusted", [])]
    f = matching_filter(command, workspace, env)
    if f:
        pipe = f.get("pipeline") or {}
        report["matched"] = {
            "name": f["name"], "scope": f["scope"], "handler": f["handler"] or None,
            "drop": len(f["drop"]), "keep": len(f["keep"]),
            "pipeline": [k for k in ("replace", "match_output", "head_lines", "tail_lines", "max_lines",
                                     "truncate_lines_at", "on_empty") if pipe.get(k)],
            "rejected_rules": list(pipe.get("rejected") or []),
        }
    return report


def apply_filters_ex(
    command: str,
    text: str,
    *,
    returncode: int = 0,
    workspace: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Like :func:`apply_filters` but also returns a report naming the filter that matched."""
    report: dict[str, Any] = {"matched": None, "scope": None, "steps": []}
    if not text or not command:
        return text, report
    try:
        f = matching_filter(command, workspace, env)
        if not f:
            return text, report
        report["matched"], report["scope"] = f["name"], f["scope"]
        from runtime import command_handlers

        handler = command_handlers.HANDLERS.get(f["handler"]) if f["handler"] else None
        is_test = f["handler"] in command_handlers.TEST_HANDLER_NAMES
        if returncode != 0 and not is_test:
            report["steps"].append("skipped:nonzero_exit")
            return text, report
        cur = text
        if f["drop"]:
            from runtime.filter_pipeline import MAX_MATCH_CHARS, MAX_WORK

            lines = cur.splitlines()
            if sum(min(len(line), MAX_MATCH_CHARS) + 1 for line in lines) * (len(f["drop"]) + len(f["keep"])) > MAX_WORK:
                report["steps"].append("skipped:work_budget")
                return text, report
            kept, dropped = [], 0
            for line in lines:
                if (
                    len(line) <= MAX_MATCH_CHARS
                    and any(p.search(line) for p in f["drop"])
                    and not _SIGNAL_RE.search(line)
                    and not any(p.search(line) for p in f["keep"])
                ):
                    dropped += 1
                    continue
                kept.append(line)
            if dropped:
                kept.append(f"[terser: {dropped} {f['name']} line(s) omitted by command-filters.toml]")
                cur = "\n".join(kept) + "\n"
                report["steps"].append(f"drop:{dropped}")
        if f.get("pipeline"):
            from runtime import filter_pipeline

            cur, prep = filter_pipeline.apply_pipeline(cur, f["pipeline"], returncode)
            report["steps"].append("pipeline")
            report["pipeline"] = prep
        if handler is not None:
            try:
                out = handler(cur)
                if out and len(out) < len(cur):
                    cur = out
                    report["steps"].append(f"handler:{f['handler']}")
            except Exception:
                pass
        return (cur, report) if len(cur) < len(text) else (text, report)
    except Exception:
        return text, report


def filters_present(workspace: str | None, env: dict[str, str] | None = None) -> bool:
    return any(p.is_file() for p, _ in filter_files(workspace, env))


# ---------------------------------------------------------------------------
# .contextignore
# ---------------------------------------------------------------------------

def _glob_to_regex(pat: str) -> str:
    out, i = "", 0
    while i < len(pat):
        ch = pat[i]
        if ch == "*":
            if pat[i:i + 3] == "**/":
                out += "(?:.*/)?"
                i += 3
                continue
            if pat[i:i + 2] == "**":
                out += ".*"
                i += 2
                continue
            out += "[^/]*"
        elif ch == "?":
            out += "[^/]"
        elif ch == "[":
            j = pat.find("]", i + 1)
            if j == -1:
                out += re.escape(ch)
            else:
                out += pat[i:j + 1].replace("!", "^", 1) if pat[i + 1:i + 2] == "!" else pat[i:j + 1]
                i = j
        else:
            out += re.escape(ch)
        i += 1
    return out


def _compile_ignore(text: str) -> list[tuple[re.Pattern[str], bool, str]]:
    rules = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        pat = line[1:] if negate else line
        dir_only = pat.endswith("/")
        pat = pat.rstrip("/")
        anchored = pat.startswith("/") or "/" in pat
        pat = pat.lstrip("/")
        if not pat:
            continue
        body = _glob_to_regex(pat)
        prefix = "^" if anchored else r"^(?:.*/)?"
        suffix = "/.*$" if dir_only else "(?:/.*)?$"
        try:
            flags = re.IGNORECASE if os.name == "nt" else 0
            rules.append((re.compile(prefix + body + suffix, flags), negate, line))
        except re.error:
            continue
    return rules


def ignore_files(workspace: str | None, env: dict[str, str] | None = None) -> list[Path]:
    out = []
    if workspace:
        out.append(Path(workspace) / IGNORE_NAME)
    out.append(_home(env) / IGNORE_NAME)
    return out


def _rel_for(path: str, workspace: str | None) -> str:
    p = str(path or "").replace("\\", "/")
    if workspace:
        ws = str(workspace).replace("\\", "/").rstrip("/")
        if os.name == "nt":
            if p.lower().startswith(ws.lower() + "/"):
                return p[len(ws) + 1:]
        elif p.startswith(ws + "/"):
            return p[len(ws) + 1:]
    return p.lstrip("/")


def ignored_by(path: str, workspace: str | None = None, env: dict[str, str] | None = None) -> str | None:
    """Return the ``.contextignore`` pattern that blocks ``path``, or ``None``."""
    if not path:
        return None
    rel = _rel_for(path, workspace)
    verdict: str | None = None
    # Global rules first, then project rules, so a project `!pattern` can re-include.
    for f in reversed(ignore_files(workspace, env)):
        rules = _cached(f, _compile_ignore)
        for rx, negate, line in rules or []:
            if rx.match(rel):
                verdict = None if negate else f"{line} ({f})"
    return verdict


def ignore_present(workspace: str | None, env: dict[str, str] | None = None) -> bool:
    return any(p.is_file() for p in ignore_files(workspace, env))


def deny_reason(path: str, pattern: str) -> str:
    return (
        f"[Terser] `{path}` matches .contextignore pattern `{pattern}`, so it is not read into context. "
        "If the user needs it, ask them to remove the pattern."
    )
