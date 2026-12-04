"""Terser Code Mode: local scripts and batch actions whose results, not inputs, reach context.

The agent describes the work; Terser does the reading locally and returns only what was
asked for. Four ``terser-index`` actions (reach them through ``order``):

``run_script``   Run a short Python (with the ``t`` helpers, see code_mode_helpers.py),
                 Node, Bash, or PowerShell script. Only stdout comes back, compressed;
                 large output is archived and searchable. Python file edits are staged:
                 ``apply=false`` returns a diff, ``apply=true`` writes all files or none.
``code_search``  Multi-pattern search in one call: files containing ALL of ``all``, ANY of
                 ``any``, and NONE of ``none``, returned as files, counts, or hits.
``code_edit``    A batch of exact or regex edits (or whole-symbol replacements) across
                 files, checked together and written all-or-nothing.
``code_query``   Pull selected values out of JSON/JSONL/TOML/CSV/INI files with a dotted
                 path (``dependencies.*``, ``items[0].name``) or a key outline.

Scripts run with the user's own permissions, like a shell command would. They are a
convenience for the agent, not a sandbox. Turn the actions off with
``terse config set code_mode=false`` (or ``TERSER_CODE_MODE=0``).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from typing import Any

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_MAX_CODE_CHARS = 64 * 1024
_ISOLATED_OUTPUT_BYTES = 512 * 1024
_FILTER_MIN_BYTES = 5120
_SERVE_MAX_CHARS = 12000
_FAIL_MAX_CHARS = 20000
_QUERY_MAX_CHARS = 8000
_MARK = "[terser-code-mode]"
_EDITED_RE = re.compile(r"^\[terser-code-mode\] edited: (.+)$", re.M)
_READ_RE = re.compile(r"^\[terser-code-mode\] read_bytes=(\d+)\s*$", re.M)


def _enabled(env: dict[str, str] | None) -> bool:
    from runtime.config import load_config

    return bool(load_config(env).get("code_mode", True))


def _root_for(args: dict[str, Any], env: dict[str, str] | None) -> tuple[Path, str]:
    from runtime import index_mcp

    cwd = str(args.get("cwd") or "").strip()
    repo = str(args.get("repo") or "").strip()
    if not cwd and repo:
        resolved = index_mcp._resolve_repo_slug(repo, env=env)
        if resolved:
            cwd = str(resolved[1].get("source_root") or "")
    root = Path(cwd or os.getcwd()).expanduser()
    slug = repo if repo and not cwd else index_mcp.repo_slug_for_path(str(root), env=env)
    return root, slug


def _refresh_edited(paths: list[str], env: dict[str, str] | None) -> None:
    from runtime import index_mcp

    for p in paths:
        try:
            index_mcp.reindex_file(p, env=env)
        except Exception:
            continue


def _serve(text: str, *, label: str, intent: str, limit: int, env: dict[str, str] | None) -> tuple[str, str | None, bool]:
    """Return (served text, archive id, filtered?) for successful script output."""
    from runtime import context_sandbox, output_compressor

    raw_bytes = len(text.encode("utf-8", errors="replace"))
    if intent and raw_bytes > _FILTER_MIN_BYTES:
        aid = context_sandbox.store_output(text, command=label, env=env)
        matched = context_sandbox.query_output(aid, intent, limit=limit, env=env, require_hit=True) if aid else None
        if matched and len(matched) < len(text):
            hint = context_sandbox.retrieval_hint(aid, "raw", env=env)
            return matched + f"\n[Full archived output (credentials redacted): {hint}]", aid, True
    served, stats = output_compressor.compress_output(
        text, command=label, max_chars=_SERVE_MAX_CHARS, host="code-mode", env=env,
    )
    return served, stats.get("archive_id"), False


def _interpreter(language: str, env: dict[str, str] | None = None) -> list[str] | None:
    lang = language.lower()
    if lang in ("python", "py"):
        return [sys.executable, "-I", "-X", "utf8"]
    if lang in ("node", "javascript", "js"):
        exe = shutil.which("node")
        return [exe] if exe else None
    if lang in ("bash", "sh", "shell"):
        e = os.environ if env is None else env
        configured = e.get("TERSER_BASH", "").strip()
        if configured and configured != "bash":
            exe = shutil.which(configured, path=e.get("PATH"))
            return [exe] if exe else None
        return _bash_interpreter("bash" if configured == "bash" else lang, e)
    if lang in ("powershell", "pwsh", "ps1"):
        exe = shutil.which("pwsh") or shutil.which("powershell")
        return [exe, "-NoProfile", "-NonInteractive", "-File"] if exe else None
    return None


def _bash_interpreter(lang: str, env: dict[str, str]) -> list[str] | None:
    """Resolve Bash (or the host's POSIX sh for an explicit sh script)."""
    name = "sh" if lang == "sh" else "bash"
    exe = shutil.which(name, path=env.get("PATH"))
    options = [] if lang == "sh" else ["--noprofile", "--norc"]
    if os.name == "nt" and (not exe or Path(exe).parent.name.lower() in {"system32", "windowsapps"}):
        for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            if base := env.get(key):
                git = Path(base) / ("Programs/Git" if key == "LOCALAPPDATA" else "Git") / "bin" / f"{name}.exe"
                if git.is_file():
                    return [str(git), *options]
        return None
    return [exe, *options] if exe else None


_EXT = {"python": ".py", "py": ".py", "node": ".js", "javascript": ".js", "js": ".js",
        "bash": ".sh", "sh": ".sh", "shell": ".sh", "powershell": ".ps1", "pwsh": ".ps1", "ps1": ".ps1"}

_PY_BOOTSTRAP = """\
import sys, traceback
sys.path.insert(0, {plugin!r})
from runtime import code_mode_helpers as t
t._init({root!r}, {apply!r}, {repo!r})
src = open({script!r}, encoding="utf-8").read()
ns = {{"t": t, "__name__": "__main__"}}
try:
    exec(compile(src, "<script>", "exec"), ns)
except SystemExit as exc:
    if exc.code not in (None, 0):
        t._staged.clear()
        print("[terser-code-mode] script exited with " + str(exc.code) + "; nothing written", file=sys.stderr)
        raise
except t.CodeModeError as exc:
    t._staged.clear()
    print("[terser-code-mode] error: " + str(exc) + "; nothing written", file=sys.stderr)
    sys.exit(3)
except BaseException:
    t._staged.clear()
    traceback.print_exc()
    print("[terser-code-mode] nothing written", file=sys.stderr)
    sys.exit(1)
t._finish()
"""


_PWSH_UNWRAP_RE = re.compile(
    r"^\s*(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\s+(?:-[A-Za-z]+\s+)*-(?:Command|c)\s+(.+)$",
    re.IGNORECASE,
)
_PWSH_ALLOWLIST = frozenset({
    "git", "rg", "pytest", "cargo", "node", "python", "python3", "py",
    "npm", "pnpm", "yarn", "bun", "go", "ruff", "eslint", "tsc", "uv",
})
_SHELL_META_RE = re.compile(r"[|&;<>`$\n\r]|\\n")
_WIN_CP_CACHE: str | None = None


def _windows_fallback_encoding() -> str:
    global _WIN_CP_CACHE
    if _WIN_CP_CACHE is not None:
        return _WIN_CP_CACHE
    enc = "cp1252"
    if os.name == "nt":
        try:
            from runtime.config import no_window_kwargs

            res = subprocess.run(
                ["chcp.com"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=0.5, check=False,
                **no_window_kwargs(),
            )
            m = re.search(r"(\d{3,5})", res.stdout or "")
            if m:
                cp = int(m.group(1))
                enc = "gb18030" if cp == 936 else f"cp{cp}"
        except Exception:
            pass
    _WIN_CP_CACHE = enc
    return enc


def decode_windows_output(raw_bytes: bytes) -> str:
    """Decode bytes line-by-line: strict UTF-8 first, then Windows active codepage fallback."""
    if not raw_bytes:
        return ""
    try:
        return raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        pass
    fallback = _windows_fallback_encoding()
    out: list[str] = []
    for chunk in raw_bytes.splitlines(keepends=True):
        try:
            out.append(chunk.decode("utf-8", errors="strict"))
        except UnicodeDecodeError:
            out.append(chunk.decode(fallback, errors="replace"))
    return "".join(out)


def unwrap_trivial_powershell(command: str) -> list[str] | None:
    """Unwrap `powershell -Command "..."` around allowlisted binaries with no shell meta chars."""
    m = _PWSH_UNWRAP_RE.match(command or "")
    if not m:
        return None
    inner = m.group(1).strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ('"', "'"):
        inner = inner[1:-1].strip()
    if not inner or _SHELL_META_RE.search(inner):
        return None
    import shlex

    try:
        toks = shlex.split(inner, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not toks:
        return None
    head = Path(toks[0]).stem.lower()
    if head not in _PWSH_ALLOWLIST:
        return None
    return toks


def run_script(args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    from runtime.config import no_window_kwargs, record_savings, state_home, telemetry_session_id
    from runtime.tool_diagnostics import failure_kind, record_failure

    if not _enabled(env):
        return {"error": "Code Mode is off (`terse config set code_mode=true` to enable)."}
    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        return {"error": "Provide `code` (the script source)."}
    if len(code) > _MAX_CODE_CHARS:
        return {"error": f"Script is over {_MAX_CODE_CHARS} characters."}
    language = str(args.get("language") or "python").strip().lower()
    child_env = dict(os.environ if env is None else env)
    host = child_env.get("TERSER_CLIENT_ID", "mcp")
    sid = telemetry_session_id(child_env, host=host)
    interp = _interpreter(language, child_env)
    if interp is None:
        record_failure(host, sid, "run_script", "interpreter_missing", env=env)
        return {"error": f"No interpreter found for `{language}` (python, node, bash, powershell)."}
    root, slug = _root_for(args, env)
    if not root.is_dir():
        return {"error": f"Working directory not found: {root}"}
    apply = args.get("apply") is True
    isolation = str(args.get("isolation") or "trusted-local").strip().lower()
    if isolation not in ("trusted-local", "isolated"):
        return {"error": "isolation must be `trusted-local` (default, not a sandbox) or `isolated`."}
    if isolation == "isolated" and apply:
        return {"error": "isolation=isolated runs are dry runs; apply=true needs trusted-local."}
    isolation_info: dict[str, Any] = {
        "mode": "trusted-local", "label": "trusted-local (plain subprocess; NOT sandboxed)",
    }
    timeout = max(1, min(120, int(args.get("timeout") or 30)))
    intent = str(args.get("intent") or "").strip()
    limit = max(1, min(15, int(args.get("limit") or 6)))

    work = state_home(env) / "code-mode" / os.urandom(6).hex()
    work.mkdir(parents=True, exist_ok=True)
    try:
        script = work / f"script{_EXT.get(language, '.txt')}"
        # The tool contract uses LF scripts. Windows text-mode writes corrupt Bash heredoc delimiters.
        if language in ("bash", "sh", "shell"):
            code = code.replace("\r\n", "\n")
        script.write_bytes(code.encode("utf-8"))
        if language in ("python", "py"):
            boot = _PY_BOOTSTRAP.format(plugin=str(_PLUGIN_ROOT), root=str(root), apply=apply, repo=slug, script=str(script))
            argv = [*interp, "-c", boot]
        else:
            argv = [*interp, str(script)]
        child_env.update({"PYTHONIOENCODING": "utf-8", "TERSER_CODE_MODE_ROOT": str(root)})
        try:
            if isolation == "isolated":
                from runtime import code_sandbox

                try:
                    sbx = code_sandbox.run(
                        argv, cwd=str(root), env=child_env,
                        limits=code_sandbox.SandboxLimits(wall_seconds=timeout, cpu_seconds=timeout,
                                                          output_bytes=_ISOLATED_OUTPUT_BYTES),
                        mode="isolated", allow_env=("PYTHONIOENCODING", "TERSER_CODE_MODE_ROOT"),
                        require_confinement=args.get("require_confinement") is True,
                    )
                except code_sandbox.SandboxUnavailable as exc:
                    record_failure(host, sid, "run_script", "isolation_unavailable", env=env)
                    return {"error": f"Isolated execution unavailable (failing closed): {exc}"}
                except subprocess.SubprocessError as exc:
                    record_failure(host, sid, "run_script", "spawn_error", env=env)
                    return {"error": f"Isolated execution failed to start (failing closed): {type(exc).__name__}"}
                isolation_info = {"mode": "isolated", "label": sbx.label(), "enforcement": sbx.enforcement,
                                  "fully_confined": sbx.fully_confined}
                if sbx.killed_reason == "timeout":
                    return {"error": f"Script timed out after {timeout}s.", "isolation": isolation_info,
                            "stdout": decode_windows_output(sbx.stdout)[-4000:],
                            "stderr": decode_windows_output(sbx.stderr)[-4000:]}
                proc = subprocess.CompletedProcess(argv, sbx.returncode if sbx.returncode is not None else -1,
                                                   sbx.stdout, sbx.stderr)
                if sbx.killed_reason:
                    isolation_info["killed_reason"] = sbx.killed_reason
            else:
                proc = subprocess.run(
                    argv, cwd=str(root), stdin=subprocess.DEVNULL, capture_output=True, text=False,
                    timeout=timeout, env=child_env, **no_window_kwargs(),
                )
        except subprocess.TimeoutExpired as exc:
            record_failure(host, sid, "run_script", "timeout", env=env)
            out = decode_windows_output(exc.stdout) if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err = decode_windows_output(exc.stderr) if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return {"error": f"Script timed out after {timeout}s.", "stdout": out[-4000:], "stderr": err[-4000:]}
        except OSError as exc:
            record_failure(host, sid, "run_script", "spawn_error", env=env)
            return {"error": f"Failed to start {argv[0]}: {exc}"}
    finally:
        shutil.rmtree(work, ignore_errors=True)

    stdout = decode_windows_output(proc.stdout) if isinstance(proc.stdout, bytes) else (proc.stdout or "")
    stderr = decode_windows_output(proc.stderr) if isinstance(proc.stderr, bytes) else (proc.stderr or "")
    edited = [m.strip() for m in _EDITED_RE.findall(stdout)]
    m_read = _READ_RE.search(stdout)
    read_bytes = int(m_read.group(1)) if m_read else 0
    stdout = _READ_RE.sub("", stdout).rstrip() + ("\n" if stdout.strip() else "")
    label = f"code_mode:{language}"
    result: dict[str, Any] = {"returncode": proc.returncode, "language": language, "root": str(root),
                              "isolation": isolation_info}
    if edited:
        _refresh_edited(edited, env)
        result["edited"] = edited
    if proc.returncode != 0:
        from runtime import context_sandbox

        kind = failure_kind("bash" if language in ("sh", "shell") else language, {"command": code}, stderr)
        record_failure(host, sid, "run_script", kind, exit_code=proc.returncode, env=env)
        both = stdout + ("\n--- stderr ---\n" + stderr if stderr else "")
        if len(both) > _FAIL_MAX_CHARS:
            aid = context_sandbox.store_output(both, command=label, env=env)
            if aid:
                result["archive_id"] = aid
                hint = context_sandbox.retrieval_hint(aid, "raw", env=env)
                both = both[:_FAIL_MAX_CHARS // 2] + f"\n... [middle omitted; archived output (credentials redacted): {hint}] ...\n" + both[-_FAIL_MAX_CHARS // 2:]
        result["output"] = both
        return result
    served, aid, filtered = _serve(stdout, label=label, intent=intent, limit=limit, env=env)
    result.update({"output": served, "filtered": filtered})
    if aid:
        result["archive_id"] = aid
    if stderr.strip():
        result["stderr"] = stderr[-4000:]
    if read_bytes > len(served):
        record_savings("code_mode", read_bytes, len(served), host=os.environ.get("TERSER_CLIENT_ID", "mcp"), detail=language, env=env)
    result["read_bytes"] = read_bytes
    return result


# ---------------------------------------------------------------------------
# In-process actions (no subprocess): search, edit, query
# ---------------------------------------------------------------------------

def _helpers(root: Path, apply: bool, slug: str) -> Any:
    from runtime import code_mode_helpers as t

    t._init(str(root), apply, slug)
    return t


def _as_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val]
    return [str(v) for v in val if str(v)]


def code_search(args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    if not _enabled(env):
        return {"error": "Code Mode is off."}
    root, slug = _root_for(args, env)
    t = _helpers(root, False, slug)
    flags = re.IGNORECASE if args.get("ignore_case") else 0
    try:
        all_rx = [re.compile(p, flags) for p in _as_list(args.get("all") or args.get("pattern"))]
        any_rx = [re.compile(p, flags) for p in _as_list(args.get("any"))]
        none_rx = [re.compile(p, flags) for p in _as_list(args.get("none"))]
    except re.error as exc:
        return {"error": f"Bad regex: {exc}"}
    if not (all_rx or any_rx):
        return {"error": "Provide `all` and/or `any` patterns (`none` excludes files)."}
    mode = str(args.get("mode") or "files")
    max_hits = max(1, min(500, int(args.get("max_hits") or 120)))
    globs = _as_list(args.get("glob")) or ["**/*"]
    rows: list[str] = []
    files_hit = 0
    hits = 0
    for f in t.files(globs):
        try:
            text = t._read_text(root / f)
        except Exception:
            continue
        if "\0" in text[:4096]:
            continue
        if any(not rx.search(text) for rx in all_rx):
            continue
        if any_rx and not any(rx.search(text) for rx in any_rx):
            continue
        if any(rx.search(text) for rx in none_rx):
            continue
        files_hit += 1
        show_rx = all_rx + any_rx
        if mode == "files":
            rows.append(f)
        elif mode == "count":
            n = sum(len(rx.findall(text)) for rx in show_rx)
            rows.append(f"{f}\t{n}")
        else:
            rows.append(f"{f}:")
            for no, line in enumerate(text.splitlines(), start=1):
                if any(rx.search(line) for rx in show_rx):
                    rows.append(f"  {no}: {line.strip()[:200]}")
                    hits += 1
                    if hits >= max_hits:
                        break
        if hits >= max_hits or len(rows) >= 2000:
            rows.append("... [limit reached]")
            break
    from runtime.config import record_savings

    if t._bytes_read:
        body_len = sum(len(r) + 1 for r in rows)
        if t._bytes_read > body_len:
            record_savings("code_mode", t._bytes_read, body_len, host=os.environ.get("TERSER_CLIENT_ID", "mcp"), detail="code_search", env=env)
    return {"code_search": f"{files_hit} file(s) matched ({mode}):\n" + "\n".join(rows) if rows else "0 files matched."}


def code_edit(args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    if not _enabled(env):
        return {"error": "Code Mode is off."}
    edits = args.get("edits")
    if not isinstance(edits, list) or not edits:
        return {"error": "Provide `edits`: a list of {path, old, new} | {path|glob, pattern, repl} | {symbol_id, source}."}
    root, slug = _root_for(args, env)
    apply = args.get("apply") is True
    from runtime import code_workflows

    verify = args.get("verify")
    try:
        profiles = code_workflows.check_profiles(verify) if verify is not None else []
    except ValueError as exc:
        return {"error": f"{exc} Nothing was written."}
    t = _helpers(root, apply, slug)
    notes: list[str] = []
    try:
        for i, e in enumerate(edits, start=1):
            if not isinstance(e, dict):
                raise t.CodeModeError(f"edit {i} is not an object")
            expected_revision = e.get("expected_revision")
            if expected_revision is not None and "symbol_id" not in e:
                if not isinstance(e.get("path"), str) or not e["path"]:
                    raise t.CodeModeError(f"edit {i}: expected_revision requires a single file path")
                t.require_revision(e["path"], expected_revision)
            if "symbol_id" in e:
                t.edit_symbol(
                    str(e["symbol_id"]), str(e.get("source") or ""),
                    expected_revision=expected_revision,
                )
            elif "old" in e:
                t.replace(str(e.get("path") or ""), str(e["old"]), str(e.get("new") or ""), int(e.get("count", 1)))
            elif "pattern" in e:
                targets = [str(e["path"])] if e.get("path") else t.files(_as_list(e.get("glob")) or ["**/*"])
                total = sum(t.sub(p, str(e["pattern"]), str(e.get("repl") or ""), int(e.get("count", 0))) for p in targets)
                if total == 0 and not e.get("allow_none"):
                    raise t.CodeModeError(f"edit {i}: pattern matched nothing: {e['pattern']!r}")
                notes.append(f"edit {i}: {total} replacement(s)")
            elif "content" in e:
                t.write(str(e.get("path") or ""), str(e["content"]))
            else:
                raise t.CodeModeError(f"edit {i}: needs old/new, pattern/repl, symbol_id/source, or content")
    except (t.CodeModeError, OSError, UnicodeDecodeError, re.error, ValueError, KeyError) as exc:
        return {"error": f"{exc}. Nothing was written."}
    import io

    buf = io.StringIO()
    try:
        edited = t._finish(buf)
    except (t.CodeModeError, OSError) as exc:
        return {"error": str(exc)}
    text = _READ_RE.sub("", buf.getvalue()).strip()
    if edited:
        _refresh_edited(edited, env)
    if notes:
        text = "\n".join(notes) + "\n" + text
    result = {"code_edit": text or "No changes.", "edited": edited}
    if profiles and apply:
        verification = code_workflows.run_profiles(profiles, root, env)
        result["verification"] = verification
        result["code_edit"] += "\n\n" + verification["run_checks"]
    elif profiles:
        result["code_edit"] += "\n\nVerification runs with apply=true."
    return result


def code_edit_recover(args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Resolve interrupted multi-file edit batches left by dead processes (see edit_journal)."""
    if not _enabled(env):
        return {"error": "Code Mode is off."}
    from runtime import edit_journal
    from runtime.config import state_home

    reports = edit_journal.recover(state_home(env) / "edit-journal", include_live=args.get("include_live") is True)
    lines = [f"{r['txid']}: {r['state']} rolled_back={r.get('rolled_back', [])} unresolved={r.get('unresolved', [])}"
             + (f" ({r['skipped']})" if r.get("skipped") else "") for r in reports]
    return {"code_edit_recover": "\n".join(lines) or "No interrupted edit batches.", "reports": reports}


def _walk(node: Any, parts: list[str]) -> Iterator[tuple[str, Any]]:
    if not parts:
        yield "", node
        return
    head, rest = parts[0], parts[1:]
    m = re.fullmatch(r"([^\[\]]*)((?:\[\d+\]|\[\*\])*)", head)
    key, idxs = (m.group(1), re.findall(r"\[(\d+|\*)\]", m.group(2))) if m else (head, [])

    def indexed(label: str, value: Any, depth: int) -> Iterator[tuple[str, Any]]:
        if depth == len(idxs):
            for suffix, match in _walk(value, rest):
                yield label + ("." + suffix if suffix else ""), match
        elif isinstance(value, list):
            subscript = idxs[depth]
            if subscript == "*":
                for i, child in enumerate(value):
                    yield from indexed(f"{label}[{i}]", child, depth + 1)
            elif int(subscript) < len(value):
                yield from indexed(f"{label}[{subscript}]", value[int(subscript)], depth + 1)

    if not key:
        yield from indexed("", node, 0)
    elif key == "*" and isinstance(node, dict):
        for name, value in node.items():
            yield from indexed(name, value, 0)
    elif key == "*" and isinstance(node, list):
        for i, value in enumerate(node):
            yield from indexed(str(i), value, 0)
    elif isinstance(node, dict) and key in node:
        yield from indexed(key, node[key], 0)


def _outline(node: Any, depth: int, max_depth: int, prefix: str = "") -> Iterator[str]:
    if isinstance(node, dict):
        for k, v in islice(node.items(), 60):
            kind = type(v).__name__
            extra = f" ({len(v)})" if isinstance(v, (list, dict)) else ""
            yield f"{prefix}{k}: {kind}{extra}"
            if depth < max_depth and isinstance(v, (dict, list)):
                yield from _outline(v, depth + 1, max_depth, prefix + "  ")
        if len(node) > 60:
            yield f"{prefix}... {len(node) - 60} more keys"
    elif isinstance(node, list) and node:
        yield f"{prefix}[{len(node)} x {type(node[0]).__name__}]"
        if depth < max_depth and isinstance(node[0], (dict, list)):
            yield from _outline(node[0], depth + 1, max_depth, prefix + "  ")


def code_query(args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    if not _enabled(env):
        return {"error": "Code Mode is off."}
    path = str(args.get("path") or "").strip()
    if not path:
        return {"error": "Provide `path`."}
    root, slug = _root_for(args, env)
    t = _helpers(root, False, slug)
    p = t._resolve(path)
    fmt = str(args.get("format") or p.suffix.lstrip(".")).lower()
    try:
        if fmt in ("json", "jsonc", "map", "lock") or p.name.endswith(".json"):
            data: Any = t.json(path)
        elif fmt in ("jsonl", "ndjson"):
            data = [json.loads(ln) for ln in t.lines(path) if ln.strip()]
        elif fmt == "toml":
            data = t.toml(path)
        elif fmt in ("csv", "tsv"):
            data = t.csv_rows(path, **({"delimiter": "\t"} if fmt == "tsv" else {}))
        elif fmt in ("ini", "cfg", "conf"):
            cp = t.ini(path)
            data = {s: dict(cp[s]) for s in cp.sections()}
        else:
            return {"error": f"Unsupported format `{fmt}` (json, jsonl, toml, csv, tsv, ini)."}
    except Exception as exc:
        return {"error": f"Could not parse {path}: {exc}"}
    if args.get("outline") or not args.get("select"):
        requested_depth = args.get("depth")
        depth = max(0, min(4, int(requested_depth if requested_depth is not None else 1)))
        lines = []
        remaining = _QUERY_MAX_CHARS
        for line in _outline(data, 0, depth):
            if len(line) + 1 > remaining:
                lines.append("Outline exceeds the output budget. Use a smaller depth or select a path.")
                break
            lines.append(line)
            remaining -= len(line) + 1
        return {"code_query": f"{t._rel(p)} ({fmt}) outline:\n" + "\n".join(lines or [f"{type(data).__name__}"])}
    select = str(args["select"]).strip().lstrip("$.")
    if len(select) > 512:
        return {"error": "Use a selector of at most 512 characters."}
    parts = [s for s in re.split(r"\.(?![^\[]*\])", select) if s]
    limit, offset = args.get("limit", 100), args.get("offset", 0)
    if type(limit) is not int or type(offset) is not int or not 1 <= limit <= 500 or not 0 <= offset <= sys.maxsize:
        return {"error": "Use limit=1–500 and a non-negative integer offset."}
    budget = _QUERY_MAX_CHARS
    rows = []
    more = False
    for label, val in islice(_walk(data, parts), offset, None):
        if len(rows) == limit:
            more = True
            break
        shown = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(shown) > 2000:
            shown = shown[:2000] + f"...[+{len(shown) - 2000} chars]"
        label = label or select
        visible_label = label if len(label) <= 512 else label[:509] + "..."
        row = f"{visible_label}\t{shown}"
        if len(row) + 1 > budget:
            more = True
            break
        rows.append(row)
        budget -= len(row) + 1
    if not rows:
        return {"code_query": f"No values for `{select}` in {t._rel(p)} at offset {offset}."}
    next_offset = offset + len(rows) if more else None
    text = f"{len(rows)} value(s) for `{select}` in {t._rel(p)}:\n" + "\n".join(rows)
    if next_offset is not None:
        text += f"\nMore matches. Continue with offset={next_offset}."
    return {"code_query": text, "next_offset": next_offset}


def slice_file(args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Structured file slicing for large JSONL/CSV/TSV/JSON/log/Markdown files."""
    if not _enabled(env):
        return {"error": "Code Mode is off."}
    raw_path = str(args.get("path") or "").strip()
    if not raw_path:
        return {"error": "slice_file requires a 'path' argument."}
    root, _ = _root_for(args, env)
    target = Path(raw_path).expanduser()
    if not target.is_absolute():
        target = root / target
    if not target.is_file():
        return {"error": f"File not found: {raw_path}"}
    ext = target.suffix.lower()
    cols = args.get("cols") if isinstance(args.get("cols"), list) else None
    where = str(args.get("where") or "").strip()
    group_by = str(args.get("group_by") or "").strip()
    head_n = int(args["head"]) if isinstance(args.get("head"), int) and args["head"] > 0 else None
    tail_n = int(args["tail"]) if isinstance(args.get("tail"), int) and args["tail"] > 0 else None
    rows_spec = str(args.get("rows") or "").strip()

    def _match_where(rec: Any) -> bool:
        if not where:
            return True
        if "~" in where and "=" not in where.split("~", 1)[0]:
            k, v = where.split("~", 1)
            val = rec.get(k.strip(), "") if isinstance(rec, dict) else str(rec)
            return v.strip().lower() in str(val).lower()
        if "=" in where:
            k, v = where.split("=", 1)
            val = rec.get(k.strip(), "") if isinstance(rec, dict) else str(rec)
            return str(val) == v.strip()
        return where.lower() in str(rec).lower()

    def _project(rec: Any) -> Any:
        if not cols or not isinstance(rec, dict):
            return rec
        return {c: rec.get(c) for c in cols}

    records: list[Any] = []
    if ext in (".csv", ".tsv"):
        import csv
        delim = "\t" if ext == ".tsv" else ","
        with target.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh, delimiter=delim)
            for row in reader:
                if _match_where(row):
                    records.append(row)
    elif ext == ".jsonl":
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except ValueError:
                    obj = {"line": s}
                if _match_where(obj):
                    records.append(obj)
    elif ext == ".json":
        try:
            data = json.loads(target.read_text(encoding="utf-8", errors="replace"))
        except ValueError as exc:
            return {"error": f"Invalid JSON: {exc}"}
        items = data if isinstance(data, list) else [data]
        records = [x for x in items if _match_where(x)]
    else:
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, 1):
                s = line.rstrip("\r\n")
                if not where or where.lower() in s.lower():
                    records.append(f"{idx}: {s}")

    total = len(records)
    if group_by:
        counts: dict[str, int] = {}
        samples: dict[str, Any] = {}
        for rec in records:
            key = str(rec.get(group_by, "<missing>")) if isinstance(rec, dict) else str(rec)[:80]
            counts[key] = counts.get(key, 0) + 1
            if key not in samples:
                samples[key] = _project(rec)
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:30]
        summary = [{"value": k, "count": c, "sample": samples[k]} for k, c in ranked]
        text = json.dumps({"path": str(target.name), "total_matched": total, "group_by": group_by, "groups": summary}, ensure_ascii=False, separators=(",", ":"))
        return {"slice_file": text[:_QUERY_MAX_CHARS]}

    if rows_spec and ":" in rows_spec:
        a_s, b_s = rows_spec.split(":", 1)
        start_i = max(0, int(a_s) - 1) if a_s.strip().isdigit() else 0
        end_i = int(b_s) if b_s.strip().isdigit() else total
        sliced = records[start_i:end_i]
    elif tail_n is not None:
        sliced = records[-tail_n:]
    elif head_n is not None:
        sliced = records[:head_n]
    else:
        sliced = records[:50]

    projected = [_project(r) for r in sliced]
    text = json.dumps({"path": str(target.name), "total_matched": total, "returned": len(projected), "rows": projected}, ensure_ascii=False, separators=(",", ":"))
    if len(text) > _QUERY_MAX_CHARS:
        text = text[:_QUERY_MAX_CHARS] + "\n... [truncated; narrow with head/tail/rows/cols/where/group_by]"
    return {"slice_file": text}


def dispatch(action: str, args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    from runtime import index_mcp

    try:
        return _dispatch(action, args, env=env)
    except index_mcp.AmbiguousRepositoryError as exc:
        return {"error": str(exc)}


def _dispatch(action: str, args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    if action == "run_script":
        return run_script(args, env=env)
    if action == "code_search":
        return code_search(args, env=env)
    if action == "code_edit_recover":
        return code_edit_recover(args, env=env)
    if action == "code_edit":
        return code_edit(args, env=env)
    if action == "code_query":
        return code_query(args, env=env)
    if action == "slice_file":
        return slice_file(args, env=env)
    if action in {"code_search_batch", "code_outline", "run_checks"}:
        from runtime import code_workflows

        if not _enabled(env):
            return {"error": "Code Mode is off."}
        if action == "code_search_batch":
            return code_workflows.search_batch(args, env)
        root, _ = _root_for(args, env)
        if not root.is_dir():
            return {"error": f"Working directory not found: {root}"}
        if action == "code_outline":
            return code_workflows.outline_and_slices(args, root, env)
        try:
            profiles = code_workflows.check_profiles(args.get("profiles"))
        except ValueError as exc:
            return {"error": str(exc)}
        return code_workflows.run_profiles(profiles, root, env)
    return None


def format_response(action: str, payload: dict[str, Any]) -> str | None:
    if action == "run_script" and "returncode" in payload:
        head = f"exit={payload['returncode']} {payload.get('language', '')}"
        if payload.get("filtered"):
            head += " filtered"
        if payload.get("archive_id"):
            head += f" archive_id={payload['archive_id']}"
        if payload.get("read_bytes"):
            head += f" read={payload['read_bytes']}B"
        parts = [head, str(payload.get("output") or "").rstrip()]
        if payload.get("stderr"):
            parts.append("--- stderr ---\n" + str(payload["stderr"]).rstrip())
        return "\n".join(p for p in parts if p)
    for key in ("code_search", "code_edit", "code_edit_recover", "code_query", "slice_file", "code_search_batch", "code_outline", "run_checks"):
        if action == key and key in payload:
            return str(payload[key])
    return None


def edited_paths_from_output(text: str) -> list[str]:
    """Paths a Code Mode call wrote, parsed from its marker lines (for hook-side cache refresh)."""
    return [m.strip() for m in _EDITED_RE.findall(text or "")]
