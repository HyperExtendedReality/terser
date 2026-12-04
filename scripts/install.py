#!/usr/bin/env python3
"""Terser — Cross-Platform Installer & Bundle Builder.

Installs Terser cleanly and reversibly into:
  - Antigravity 2.0 / IDE / agy  (--antigravity) -> ~/.gemini/config/plugins/terser/
  - Claude Code                  (--claude)      -> builds self-contained bundle & prints/runs install
  - Codex                        (--codex)       -> prepares a local marketplace and migrates legacy global entries
  - opencode                     (--opencode)    -> ~/.config/opencode/plugins/terser.js
  - Cursor                       (--cursor)      -> merges ~/.cursor/hooks.json and ~/.cursor/mcp.json
  - Kiro                         (--kiro)       -> merges the terser-index MCP server into ~/.kiro/settings/mcp.json
  - Host health check            (--doctor)      -> with --opencode, --cursor and/or --kiro
  - All three                    (--all)
  - Standalone dist bundles      (--build-dist)  -> dist/antigravity, dist/claude-codex, dist/codex

Never touches unrelated user hooks or settings. Idempotent and reversible (--uninstall).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
IGNORE = shutil.ignore_patterns(
    ".git", "__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".DS_Store", "dist", "tests",
)


def _resolve_python() -> str:
    exe = os.path.realpath(sys.executable)
    if sys.platform == "win32" and exe:
        folder, name = os.path.split(exe)
        candidates = ["pythonw.exe"]
        if name.lower().startswith("python") and not name.lower().startswith("pythonw"):
            candidates.insert(0, "pythonw" + name[len("python"):])
        for cand in candidates:
            path = os.path.join(folder, cand)
            if os.path.isfile(path):
                return path
    return exe


def _antigravity_home() -> Path:
    raw = os.environ.get("TOKEN_OPTIMIZER_ANTIGRAVITY_HOME") or ""
    return Path(os.path.expanduser(raw)) if raw else (Path.home() / ".gemini")


def _codex_home() -> Path:
    raw = os.environ.get("CODEX_HOME") or ""
    return Path(os.path.expanduser(raw)) if raw else (Path.home() / ".codex")


_HOT_EVENTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure", "SubagentStart", "SubagentStop", "Stop", "PreInvocation"})
_RELEASE_BASE = "https://github.com/HyperExtendedReality/terser/releases/latest/download"


def install_statusline(*, dry_run: bool = False, uninstall: bool = False) -> None:
    """Point Claude Code's statusLine at Terser, never replacing someone else's."""
    home = Path(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"))
    path = home / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except ValueError:
        print(f"[statusline] {path} is not valid JSON; left unchanged.")
        return
    script = PLUGIN_ROOT / "runtime" / "statusline.py"
    current = data.get("statusLine")
    ours = isinstance(current, dict) and "statusline.py" in str(current.get("command", ""))
    if uninstall:
        if ours and not dry_run:
            data.pop("statusLine", None)
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"[statusline] {'removed' if ours else 'not installed'} ({path})")
        return
    if current and not ours:
        print(f"[statusline] {path} already has a statusLine; left unchanged.")
        return
    cmd = f'"{sys.executable}" -E -s "{script}"'
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        data["statusLine"] = {"type": "command", "command": cmd}
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"[statusline] {'would set' if dry_run else 'set'} statusLine in {path}")


def _native_bin_name() -> str:
    return "terser-fast.exe" if os.name == "nt" else "terser-fast"


def _native_bin_path(plugin_dir: Path) -> Path:
    return plugin_dir / "bin" / _native_bin_name()


def _exec_bin_name() -> str:
    return "terser-exec.exe" if os.name == "nt" else "terser-exec"


def _exec_bin_path(plugin_dir: Path) -> Path:
    return plugin_dir / "bin" / _exec_bin_name()


def _mark_native_exec(binary: Path) -> None:
    marker = binary.with_name(binary.name + ".codex-exec-v1")
    try:
        probe = subprocess.run([str(binary), "--codex-exec-protocol"], input=b"", capture_output=True, timeout=3)
        if probe.returncode == 0 and probe.stdout.strip() == b"1":
            marker.touch()
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        marker.unlink(missing_ok=True)
    except OSError:
        pass


# (os family, normalized arch) -> release asset. Must match .github/workflows/release.yml.
_RELEASE_ASSETS = {
    ("linux", "x86_64"): "terser-fast-linux-x86_64",
    ("linux", "aarch64"): "terser-fast-linux-aarch64",
    ("darwin", "x86_64"): "terser-fast-macos-x86_64",
    ("darwin", "aarch64"): "terser-fast-macos-aarch64",
    ("win32", "x86_64"): "terser-fast-windows-x86_64.exe",
    ("win32", "aarch64"): "terser-fast-windows-aarch64.exe",
}
_ARCH_ALIASES = {"amd64": "x86_64", "x86_64": "x86_64", "x64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}


def _release_asset_name(plat: str | None = None, machine: str | None = None) -> str | None:
    import platform

    plat = plat if plat is not None else sys.platform
    arch = _ARCH_ALIASES.get((machine if machine is not None else platform.machine()).lower())
    family = "linux" if plat.startswith("linux") else plat
    if not arch:
        return None
    return _RELEASE_ASSETS.get((family, arch))


def _expected_sha256(asset: str) -> str | None:
    """Fetch the release's SHA256SUMS and return the digest listed for ``asset``."""
    import urllib.request

    req = urllib.request.Request(f"{_RELEASE_BASE}/SHA256SUMS", headers={"User-Agent": "terser-installer/1.2"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        if getattr(resp, "status", 200) != 200:
            return None
        text = resp.read(65_536).decode("utf-8", "replace")
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == asset and len(parts[0]) == 64:
            return parts[0].lower()
    return None


def _checksum_ok(asset: str, data: bytes) -> bool:
    """Fail closed: a binary without a matching published digest is never installed."""
    import hashlib

    try:
        expected = _expected_sha256(asset)
    except Exception:
        return False
    return bool(expected) and hashlib.sha256(data).hexdigest() == expected


def _download_native() -> Path | None:
    """Download prebuilt terser-fast binary from GitHub Releases (fail-open)."""
    import stat
    import urllib.request

    asset = _release_asset_name()
    if not asset:
        return None
    url = f"{_RELEASE_BASE}/{asset}"
    dest = _native_bin_path(PLUGIN_ROOT)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": "terser-installer/1.2"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            data = resp.read()
        if len(data) < 32_768:
            return None
        if not _checksum_ok(asset, data):
            print("[Native] Prebuilt binary failed SHA-256 verification; using pure Python.")
            return None
        tmp.write_bytes(data)
        if os.name != "nt":
            tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp, dest)
        print(f"[Native] Downloaded prebuilt hot-path binary from Releases ({dest.stat().st_size:,} B)")
        return dest
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def build_native() -> Path | None:
    """Compile the Rust hot-path accelerator (terser-fast) into bin/."""
    import subprocess

    cargo = shutil.which("cargo")
    manifest = PLUGIN_ROOT / "native" / "terser-fast" / "Cargo.toml"
    if not cargo or not manifest.is_file():
        return None
    print(f"[Native] Building Rust hot-path accelerator ({manifest})...")
    command = [cargo, "build", "--release", "--manifest-path", str(manifest)]
    if str(PLUGIN_ROOT) not in sys.path:
        sys.path.insert(0, str(PLUGIN_ROOT))
    from runtime.cpu_pressure import high_cpu_pressure
    # Respect explicit Cargo job settings; do not affect arbitrary user builds.
    if not os.environ.get("CARGO_BUILD_JOBS") and high_cpu_pressure():
        command.extend(["--jobs", "1"])
        print("[Native] High CPU pressure: using one build job.")
    proc = subprocess.run(command)
    if proc.returncode != 0:
        print("[Native] Cargo build failed — falling back to pure Python.")
        return None
    built = PLUGIN_ROOT / "native" / "terser-fast" / "target" / "release" / _native_bin_name()
    if not built.is_file():
        return None
    dest = _native_bin_path(PLUGIN_ROOT)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, dest)
    print(f"  Installed native binary at {dest} ({dest.stat().st_size:,} B)")
    built_exec = PLUGIN_ROOT / "native" / "terser-fast" / "target" / "release" / _exec_bin_name()
    if built_exec.is_file():
        exec_dest = _exec_bin_path(PLUGIN_ROOT)
        shutil.copy2(built_exec, exec_dest)
        print(f"  Installed native exec binary at {exec_dest} ({exec_dest.stat().st_size:,} B)")
    for aux in ("terser-pressure", "terser-confine"):
        aux_name = aux + (".exe" if os.name == "nt" else "")
        aux_bin = built.parent / aux_name
        if aux_bin.is_file():
            shutil.copy2(aux_bin, dest.parent / aux_name)
    return dest


def ensure_native(*, force_rebuild: bool = False) -> Path | None:
    """Ensure bin/terser-fast is ready: reuse existing -> build with cargo -> download release -> Python fallback."""
    existing = _native_bin_path(PLUGIN_ROOT)
    if existing.is_file() and not force_rebuild:
        _mark_native_exec(existing)
        return existing
    built = build_native()
    if built:
        _mark_native_exec(built)
        return built
    downloaded = _download_native()
    if downloaded:
        _mark_native_exec(downloaded)
        return downloaded
    print("[Native] Rust hot-path unavailable (no cargo / offline) — using pure-Python fallback.")
    return None


def install_firecrawl(*, dry_run: bool = False) -> bool:
    """Optional: build firecrawl-local from crates.io so fetch_and_index can use it locally.

    Needs a Rust toolchain and a C compiler. Never fatal: without cargo this prints the
    manual steps and returns False.
    """
    sys.path.insert(0, str(PLUGIN_ROOT))
    from runtime import firecrawl_local

    if firecrawl_local.binary():
        print("[Firecrawl] firecrawl-local already installed.")
        return True
    cargo = shutil.which("cargo")
    if not cargo:
        print("[Firecrawl] cargo not found; skipping. To enable the optional local backend, install Rust "
              "(https://rustup.rs) then run: cargo install firecrawl-local   (or rerun with --firecrawl)")
        return False
    cmd = [cargo, "install", "firecrawl-local"]
    if dry_run:
        print("[Firecrawl] would run: " + " ".join(cmd))
        return True
    print("[Firecrawl] building firecrawl-local from crates.io (this can take several minutes)...")
    try:
        done = subprocess.run(cmd, check=False, timeout=1800)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[Firecrawl] install failed ({type(exc).__name__}); fetch_and_index keeps using the built-in parser.",
              file=sys.stderr)
        return False
    if done.returncode != 0:
        print("[Firecrawl] cargo install failed; fetch_and_index keeps using the built-in parser. "
              "A C compiler is required.", file=sys.stderr)
        return False
    print("[Firecrawl] installed. It starts automatically on first fetch_and_index "
          "(loopback only, FIRECRAWL_CLOUD=off). Install Chrome/Chromium for JS-rendered pages.")
    return True


def _build_antigravity_hooks(plugin_dir: Path, python_exe: str, *, use_native: bool = True) -> dict[str, Any]:
    hook_py = str(plugin_dir / "runtime" / "unified_hook.py")
    fast_bin = _native_bin_path(plugin_dir)
    use_native = use_native and fast_bin.is_file()

    def cmd(event: str) -> str:
        if use_native and event in _HOT_EVENTS:
            return f'"{fast_bin}" --python "{python_exe}" --script "{hook_py}" --host antigravity --event {event}'
        return f'"{python_exe}" -E -s -X utf8 "{hook_py}" --host antigravity --event {event}'

    return {
        "terser": {
            "SessionStart": [{"type": "command", "command": cmd("SessionStart"), "timeout": 10}],
            "PreInvocation": [{"type": "command", "command": cmd("PreInvocation"), "timeout": 10}],
            "PreToolUse": [{
                "matcher": "run_command|read_file|view_file|grep_search|find_by_name|call_mcp_tool|mcp_.*|invoke_subagent|swarm|define_subagent",
                "hooks": [{"type": "command", "command": cmd("PreToolUse"), "timeout": 10}],
            }],
            "PostToolUse": [{
                "matcher": "run_command|read_file|view_file|edit_file|write_file|replace_file_content|multi_replace_file_content|grep_search|find_by_name|call_mcp_tool|mcp_.*|invoke_subagent|swarm|exit_plan_mode",
                "hooks": [{"type": "command", "command": cmd("PostToolUse"), "timeout": 10}],
            }],
            "Stop": [{"type": "command", "command": cmd("Stop"), "timeout": 15}],
        }
    }


def _build_mcp_config(client_id: str, plugin_dir: Path | None = None) -> dict[str, Any]:
    root = plugin_dir or PLUGIN_ROOT
    index_mcp = str(root / "runtime" / "index_mcp.py")
    return {
        "mcpServers": {
            "terser-index": {
                "command": _resolve_python(),
                "args": ["-E", "-s", "-X", "utf8", index_mcp],
                "env": {
                    "TERSER_CLIENT_ID": client_id,
                    "TERSER_TOOL_SURFACE": "counter",
                },
            }
        }
    }


def _sync_tree(src: Path, dst: Path, *, ignore) -> None:
    """Copy `src` into `dst` cleanly, updating in place so Windows open directory
    handles (e.g. from a running Antigravity/MCP process) never trigger WinError 32."""
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)


def _check_antigravity(root: Path) -> tuple[int, float]:
    from runtime.host_probe import COUNTER_TOOLS, probe_mcp

    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    hooks = json.loads((root / "hooks.json").read_text(encoding="utf-8"))["terser"]
    config = json.loads((root / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["terser-index"]
    if manifest.get("name") != "terser" or not manifest.get("version"):
        raise ValueError("Invalid Antigravity plugin manifest")
    expected = _build_antigravity_hooks(root, config["command"])["terser"]
    python_hooks = _build_antigravity_hooks(root, config["command"], use_native=False)["terser"]
    if hooks not in (expected, python_hooks):
        raise ValueError("Antigravity hooks differ from the expected event wiring for this install")
    if Path(config["args"][-1]) != root / "runtime" / "index_mcp.py":
        raise ValueError("Antigravity MCP command targets a different installation")
    with tempfile.TemporaryDirectory(prefix=".terser-smoke-") as work:
        state = Path(work) / "state"
        python = config["command"]
        script = str(root / "runtime" / "unified_hook.py")
        probe_env = {**os.environ, "TERSER_HOME": str(state), "TERSER_PYTHON_WORKER": "0"}

        def hook_probe(command: list[str], event: str, **payload: Any) -> float:
            payload.update(cwd=work, session_id="terser-doctor", hook_event_name=event)
            t0 = time.perf_counter()
            reply = subprocess.run([*command, "--host", "antigravity", "--event", event],
                                   input=json.dumps(payload), cwd=work, env=probe_env, text=True,
                                   encoding="utf-8", capture_output=True, timeout=10)
            elapsed = (time.perf_counter() - t0) * 1000
            if reply.returncode or (state / "errors.jsonl").is_file() or (state / "errors.log").is_file():
                raise ValueError(f"Antigravity {event} hook failed (exit {reply.returncode})")
            if reply.stdout.strip() and not isinstance(json.loads(reply.stdout), dict):
                raise ValueError(f"Antigravity {event} returned an invalid hook response")
            return elapsed

        elapsed = hook_probe([python, "-E", "-s", "-X", "utf8", script], "SessionStart")
        if hooks != python_hooks:
            hook_probe([str(_native_bin_path(root)), "--python", python, "--script", script], "PreToolUse",
                       tool_name="run_command", tool_input={"CommandLine": "echo ok"})
        mcp_env = config.get("env", {})
        if mcp_env.get("TERSER_CLIENT_ID") != "antigravity":
            raise ValueError("Antigravity MCP client ID is missing or incorrect")
        tool_names = COUNTER_TOOLS | {"terser_hud", "terser_hud_snapshot", "terser_hud_set_config"}
        tool_count = probe_mcp([config["command"], *config["args"]], mcp_env, work, expected_tools=tool_names)
    return tool_count, elapsed


def install_antigravity(*, dest_root: Path | None = None, dry_run: bool = False, use_native: bool = True) -> Path:
    is_live_install = dest_root is None
    target = (dest_root / "terser") if dest_root else (_antigravity_home() / "config" / "plugins" / "terser")
    target = target.absolute()
    python_exe = _resolve_python()
    print(f"[Antigravity 2.0] Target plugin dir: {target}")
    if dry_run:
        print("  (dry-run) Would stage, verify, and install the Antigravity bundle")
        return target

    ignore = shutil.ignore_patterns(
        ".git", "__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".DS_Store",
        "dist", "tests", "native", ".claude-plugin", ".codex-plugin", ".mcp.json",
        "commands", "hooks", ".terser-stage-*", *(() if use_native else ("bin",)),
    )
    if not is_live_install:
        _sync_tree(PLUGIN_ROOT, target, ignore=ignore)
        print(f"  Built portable Antigravity 2.0 bundle at {target}")
        return target

    def write_config(root: Path, paths: Path) -> None:
        hooks_doc = _build_antigravity_hooks(root, python_exe, use_native=use_native)
        if paths != root:
            for entries in hooks_doc["terser"].values():
                for entry in entries:
                    for hook in entry.get("hooks", [entry]):
                        hook["command"] = hook["command"].replace(str(root), str(paths))
        mcp_doc = _build_mcp_config("antigravity", plugin_dir=paths)
        for filename, doc in (("hooks.json", hooks_doc), ("mcp_config.json", mcp_doc)):
            (root / filename).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    source_root = PLUGIN_ROOT.resolve()
    live_root = target.resolve()
    if source_root.is_relative_to(live_root) or live_root.is_relative_to(source_root):
        raise ValueError("The source checkout and live Antigravity plugin must be separate directories")

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".terser-stage-") as tmp:
        staging = Path(tmp)
        candidate = staging / "candidate"
        previous = staging.with_name(staging.name + "-previous")
        _sync_tree(PLUGIN_ROOT, candidate, ignore=ignore)
        write_config(candidate, candidate)
        tools, elapsed = _check_antigravity(candidate)
        print(f"  Staged smoke test passed ({tools} MCP tools, SessionStart {elapsed:.0f} ms)")
        write_config(candidate, target)
        had_previous = target.exists()
        synced_in_place = False
        if had_previous:
            try:
                os.rename(target, previous)
            except PermissionError:
                # Windows holds an open directory handle when Antigravity's MCP server is running;
                # fall back to updating files in place (candidate already passed smoke test).
                _sync_tree(candidate, target, ignore=None)
                synced_in_place = True
        if not synced_in_place:
            try:
                os.rename(candidate, target)
            except OSError:
                if had_previous:
                    try:
                        os.rename(previous, target)
                    except OSError as restore_error:
                        raise ValueError(f"Could not restore the previous install at {previous}: {restore_error}") from restore_error
                raise
            if had_previous:
                try:
                    if previous.resolve().parent == target.parent.resolve() and not previous.is_symlink():
                        shutil.rmtree(previous)
                    else:
                        print(f"  Previous install retained at {previous}")
                except OSError:
                    print(f"  Previous install retained at {previous}")
    print(f"  Installed Antigravity 2.0 plugin at {target}")
    return target


def uninstall_antigravity(*, dry_run: bool = False) -> None:
    target = _antigravity_home() / "config" / "plugins" / "terser"
    if not target.exists():
        print(f"[Antigravity 2.0] Not installed at {target}")
        return
    if dry_run:
        print(f"[Antigravity 2.0] (dry-run) Would remove {target}")
        return
    shutil.rmtree(target)
    print(f"[Antigravity 2.0] Removed {target}")


_CODEX_BEGIN = "# BEGIN terser"
_CODEX_END = "# END terser"
_CODEX_EXACT_HOOK = re.compile(
    r'^"?(?P<exe>[^"]+?)"? +(?:-E -s -X utf8 |--python "[^"]+" --script )'
    r'"(?P<script>[^"]+)" --host codex --event (?P<event>[A-Za-z]+)$'
)
_CODEX_MARKETPLACE = PLUGIN_ROOT / "dist" / "codex"


def _parse_codex_toml(text: str) -> dict[str, Any]:
    try:
        import tomllib
    except ImportError as exc:
        raise ValueError("Codex config migration requires Python 3.11 or later") from exc
    return tomllib.loads(text)


def _legacy_codex_hook(hook: Any, event: str) -> bool:
    if not isinstance(hook, dict) or hook.get("type") != "command":
        return False
    match = _CODEX_EXACT_HOOK.fullmatch(str(hook.get("command") or ""))
    if not match or match["event"] != event:
        return False
    script = Path(match["script"])
    if not script.is_absolute() or script.name != "unified_hook.py" or script.parent.name != "runtime":
        return False
    root = script.parent.parent
    if "--script " in match[0] and Path(match["exe"]) != _native_bin_path(root):
        return False
    try:
        manifest = json.loads((root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        return manifest.get("name") == "terser"
    except (OSError, ValueError, AttributeError):
        return False


def _strip_legacy_codex_hooks(text: str) -> str:
    doc = json.loads(text)
    if not isinstance(doc, dict) or not isinstance(doc.get("hooks", {}), dict):
        raise ValueError("Invalid Codex hooks.json")
    changed = False
    for event, entries in doc.get("hooks", {}).items():
        if not isinstance(entries, list):
            raise ValueError(f"Invalid Codex hook list for {event}")
        kept = []
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                hooks = entry["hooks"]
                remaining = [hook for hook in hooks if not _legacy_codex_hook(hook, event)]
                if remaining != hooks:
                    changed = True
                    if remaining:
                        kept.append(dict(entry, hooks=remaining))
                    continue
            kept.append(entry)
        doc["hooks"][event] = kept
    return json.dumps(doc, indent=2) + "\n" if changed else text


def _strip_codex_toml_block(text: str) -> str:
    # The previous installer used these exact sentinel comments around one
    # Terser server table. Leave all other tables and comments intact.
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    managed: list[str] | None = None
    for line in lines:
        marker = line.strip()
        if marker == _CODEX_BEGIN:
            if managed is not None:
                raise ValueError("Nested legacy Terser config markers")
            managed = []
        elif marker == _CODEX_END:
            if managed is None:
                raise ValueError("Unmatched legacy Terser config marker")
            block = _parse_codex_toml("".join(managed))
            servers = block.get("mcp_servers", {})
            definition = servers.get("terser-index", {})
            args = definition.get("args", [])
            if (set(block) != {"mcp_servers"} or set(servers) != {"terser-index"}
                    or not isinstance(args, list) or not args
                    or Path(str(args[-1])).name != "index_mcp.py"):
                raise ValueError("Legacy Terser config markers surround an unrecognized definition")
            managed = None
        elif managed is None:
            kept.append(line)
        else:
            managed.append(line)
    if managed is not None:
        raise ValueError("Unclosed legacy Terser config block")
    cleaned = "".join(kept)
    _parse_codex_toml(cleaned)
    return cleaned


def _write_codex_config(path: Path, original: str, replacement: str) -> None:
    if original == replacement:
        return
    if path.read_bytes() != original.encode("utf-8"):
        raise ValueError(f"Codex configuration changed during migration: {path}")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        staged = Path(handle.name)
        handle.write(replacement.encode("utf-8"))
    try:
        staged.chmod(stat.S_IMODE(path.stat().st_mode))
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def _migrate_codex_config(*, dry_run: bool = False) -> None:
    home = _codex_home()
    updates = []
    for name, clean in (("hooks.json", _strip_legacy_codex_hooks), ("config.toml", _strip_codex_toml_block)):
        path = home / name
        if path.is_file():
            original = path.read_bytes().decode("utf-8")
            cleaned = clean(original)
            if original != cleaned:
                updates.append((path, original, cleaned))
    # Validate both files before modifying either, and preserve formatting for untouched files.
    if not dry_run:
        applied = []
        try:
            for path, original, cleaned in updates:
                _write_codex_config(path, original, cleaned)
                applied.append((path, original, cleaned))
        except (OSError, ValueError) as exc:
            for path, original, cleaned in reversed(applied):
                try:
                    _write_codex_config(path, cleaned, original)
                except (OSError, ValueError) as restore_error:
                    raise ValueError(f"{exc}; could not restore {path}: {restore_error}") from exc
            raise
    for path, _, _ in updates:
        print(f"  {'Would remove' if dry_run else 'Removed'} legacy Terser entries in {path}")


def _supports_codex_hooks(binary: Path) -> bool:
    if not binary.is_file():
        return False
    try:
        probe = subprocess.run([str(binary), "--codex-hook-protocol"], input=b"", capture_output=True, timeout=3)
        return probe.returncode == 0 and probe.stdout.strip() == b"1"
    except (OSError, subprocess.TimeoutExpired):
        return False


def build_codex_marketplace(target: Path, *, use_native: bool = True) -> Path:
    bundle = target / "terser"
    for directory in (".codex-plugin", "assets", "hooks", "rules", "runtime", "scripts", "skills", "vendor"):
        _sync_tree(PLUGIN_ROOT / directory, bundle / directory, ignore=IGNORE)
    shutil.copy2(PLUGIN_ROOT / "LICENSE", bundle)
    config = json.loads((PLUGIN_ROOT / "codex-mcp.json").read_text(encoding="utf-8"))
    python = os.path.realpath(sys.executable)
    config["mcpServers"]["terser-index"]["command"] = python
    (bundle / "codex-mcp.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    (bundle / "runtime" / "codex-python.txt").write_text(python + "\n", encoding="utf-8")
    for name in ("terse", "terse-hook"):
        launcher = bundle / "scripts" / name
        data = launcher.read_bytes()
        if b"\r\n" in data:
            launcher.write_bytes(data.replace(b"\r\n", b"\n"))
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    native = _native_bin_path(PLUGIN_ROOT)
    staged = bundle / "bin" / _native_bin_name().replace("terser-fast", "terser-codex")
    if use_native and _supports_codex_hooks(native):
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(native, staged)
        _mark_native_exec(staged)
    else:
        staged.unlink(missing_ok=True)
        staged.with_name(staged.name + ".codex-exec-v1").unlink(missing_ok=True)

    # The indexer and pressure gate look for their own executables, not for the
    # Codex-named hook binary. Preserve those accelerators in Codex bundles too.
    for name in (_exec_bin_name(), *(n + (".exe" if os.name == "nt" else "") for n in ("terser-pressure", "terser-confine"))):
        source, destination = PLUGIN_ROOT / "bin" / name, bundle / "bin" / name
        if use_native and source.is_file():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        else:
            destination.unlink(missing_ok=True)

    market = target / ".agents" / "plugins" / "marketplace.json"
    market.parent.mkdir(parents=True, exist_ok=True)
    market.write_text(json.dumps({
        "name": "terser",
        "plugins": [{"name": "terser", "source": {"source": "local", "path": "./terser"}}],
    }, indent=2) + "\n", encoding="utf-8")
    return target


def install_codex(*, dry_run: bool = False, use_native: bool = True) -> Path:
    target = _CODEX_MARKETPLACE
    if dry_run:
        print(f"[Codex] Would build the marketplace in {target}")
    else:
        build_codex_marketplace(target, use_native=use_native)
        print(f"[Codex] Prepared the marketplace in {target}")
    _migrate_codex_config(dry_run=dry_run)
    print(f'  codex plugin marketplace add "{target}"')
    print("  codex plugin add terser@terser")
    return target


def uninstall_codex(*, dry_run: bool = False) -> None:
    _migrate_codex_config(dry_run=dry_run)
    print("[Codex] Remove the marketplace plugin with `codex plugin remove terser@terser`.")


def build_dist(out_dir: Path | None = None) -> Path:
    dist = out_dir or (PLUGIN_ROOT / "dist")
    dist.mkdir(parents=True, exist_ok=True)

    # 1. Clean Antigravity 2.0 bundle
    ag_bundle = install_antigravity(dest_root=dist / "antigravity")
    # 2. Clean Claude Code + Codex marketplace bundle
    cc_bundle = dist / "claude-codex" / "terser"
    _sync_tree(
        PLUGIN_ROOT,
        cc_bundle,
        ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".DS_Store",
            "dist", "tests", "plugin.json", "hooks.json", "mcp_config.json",
        ),
    )
    market_src = PLUGIN_ROOT / ".claude-plugin" / "marketplace.json"
    market = json.loads(market_src.read_text(encoding="utf-8"))
    for p in market.get("plugins", []):
        if p.get("name") == "terser":
            p["source"] = "./terser"
    market_out = dist / "claude-codex" / ".claude-plugin" / "marketplace.json"
    market_out.parent.mkdir(parents=True, exist_ok=True)
    market_out.write_text(json.dumps(market, indent=2) + "\n", encoding="utf-8")
    codex_bundle = build_codex_marketplace(dist / "codex")

    print(f"\nBuilt standalone bundles:")
    print(f"  Antigravity 2.0 : {ag_bundle}")
    print(f"  Claude & Codex  : {dist / 'claude-codex'}")
    print(f"  Codex marketplace: {codex_bundle}")
    return dist


def print_claude_instructions() -> None:
    print("[Claude Code] Install via local marketplace (recommended):")
    print(f'  claude plugin marketplace add "{PLUGIN_ROOT}"')
    print("  claude plugin install terser@terser")
    print("Or load directly for one session:")
    print(f'  claude --plugin-dir "{PLUGIN_ROOT}"')


def bump_version(part: str = "patch") -> str:
    """Bump semantic version across all 4 plugin manifests and runtime/__init__.py."""
    init_py = PLUGIN_ROOT / "runtime" / "__init__.py"
    ag_json = PLUGIN_ROOT / "plugin.json"
    cur = json.loads(ag_json.read_text(encoding="utf-8")).get("version", "1.0.0")
    major, minor, patch = (int(x) for x in cur.split(".")[:3])
    if part == "minor":
        minor += 1
        patch = 0
    else:
        patch += 1
    new_ver = f"{major}.{minor}.{patch}"

    for rel in ("plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
        p = PLUGIN_ROOT / rel
        doc = json.loads(p.read_text(encoding="utf-8"))
        doc["version"] = new_ver
        p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    mkt = PLUGIN_ROOT / ".claude-plugin" / "marketplace.json"
    mkt_doc = json.loads(mkt.read_text(encoding="utf-8"))
    for entry in mkt_doc.get("plugins", []):
        if entry.get("name") == "terser":
            entry["version"] = new_ver
    mkt.write_text(json.dumps(mkt_doc, indent=2) + "\n", encoding="utf-8")

    init_text = init_py.read_text(encoding="utf-8")
    init_text = init_text.replace(f'__version__ = "{cur}"', f'__version__ = "{new_ver}"')
    init_py.write_text(init_text, encoding="utf-8")
    print(f"[Version] Bumped {cur} -> {new_ver} across all manifests")
    return new_ver


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--antigravity", action="store_true", help="Install/update Antigravity 2.0 (~/.gemini/config/plugins/terser)")
    ap.add_argument("--codex", action="store_true", help="Prepare the Codex marketplace and remove legacy global Terser entries")
    ap.add_argument("--claude", action="store_true", help="Print Claude Code plugin install/update commands")
    ap.add_argument("--opencode", action="store_true", help="Install/update the opencode plugin (~/.config/opencode/plugins/terser.js)")
    ap.add_argument("--cursor", action="store_true", help="Merge terser hooks + terser-index MCP into ~/.cursor/hooks.json and mcp.json")
    ap.add_argument("--kiro", action="store_true", help="Merge the terser-index MCP server into ~/.kiro/settings/mcp.json")
    ap.add_argument("--doctor", action="store_true", help="Check selected Antigravity, Codex, OpenCode, Cursor, or Kiro installations")
    ap.add_argument("--all", action="store_true", help="Install/configure for Antigravity 2.0, Codex, and Claude Code")
    ap.add_argument("--build-dist", action="store_true", help="Build standalone dist/ bundles for all 3 platforms")
    ap.add_argument("--build-native", action="store_true", help="Force-rebuild the Rust hot-path accelerator (bin/terser-fast)")
    ap.add_argument("--no-native", action="store_true", help="Skip Rust hot-path accelerator and use pure-Python hooks")
    ap.add_argument("--bump", choices=("patch", "minor"), default=None, help="Bump version across all manifests so Claude/Codex plugin caches refresh cleanly")
    ap.add_argument("--uninstall", action="store_true", help="Uninstall from selected targets")
    ap.add_argument("--dry-run", action="store_true", help="Preview changes without writing")
    ap.add_argument("--firecrawl", action="store_true", help="Install the optional local Firecrawl backend (cargo install firecrawl-local); also attempted by --all when cargo exists")
    ap.add_argument("--no-firecrawl", action="store_true", help="Do not attempt the optional Firecrawl install with --all")
    ap.add_argument("--statusline", action="store_true", help="Set Terser as the Claude Code status line (only if none is set)")
    args = ap.parse_args(argv)

    if not any((args.antigravity, args.codex, args.claude, args.all, args.build_dist, args.build_native, args.bump,
                args.opencode, args.cursor, args.kiro, args.statusline, args.doctor, args.firecrawl)):
        ap.print_help()
        return 0

    if (args.firecrawl or (args.all and not args.no_firecrawl)) and not args.uninstall and not args.doctor:
        install_firecrawl(dry_run=args.dry_run)  # optional and non-fatal

    if args.doctor:
        sys.path.insert(0, str(PLUGIN_ROOT))
        from runtime import codex_doctor, host_install

        python_exe = os.path.realpath(sys.executable)
        ok = True
        if args.antigravity or args.all:
            try:
                root = (_antigravity_home() / "config" / "plugins" / "terser").absolute()
                tools, elapsed = _check_antigravity(root)
                version = json.loads((root / "plugin.json").read_text(encoding="utf-8"))["version"]
                print(f"[Antigravity doctor] Terser {version}: {tools} MCP tools, SessionStart {elapsed:.0f} ms")
            except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as exc:
                print(f"[Antigravity doctor] {exc}", file=sys.stderr)
                ok = False
        if args.codex or args.all:
            staged = _CODEX_MARKETPLACE / "terser"
            root = staged if staged.is_dir() else PLUGIN_ROOT
            ok = codex_doctor.run(root, os.getcwd()) and ok
        for host, on in (("opencode", args.opencode), ("cursor", args.cursor), ("kiro", args.kiro)):
            if on:
                ok = host_install.doctor(host, python_exe) and ok
        if not (args.antigravity or args.codex or args.all or args.opencode or args.cursor or args.kiro):
            ap.error("--doctor requires a supported host")
        return 0 if ok else 1

    if args.opencode or args.cursor or args.kiro:
        sys.path.insert(0, str(PLUGIN_ROOT))
        from runtime import host_install

        python_exe = os.path.realpath(sys.executable)
        try:
            if args.opencode:
                if args.uninstall:
                    host_install.uninstall_opencode(dry_run=args.dry_run)
                else:
                    host_install.install_opencode(python_exe, dry_run=args.dry_run)
            if args.cursor:
                if args.uninstall:
                    host_install.uninstall_cursor(dry_run=args.dry_run)
                else:
                    host_install.install_cursor(python_exe, dry_run=args.dry_run, use_native=not args.no_native)
            if args.kiro:
                if args.uninstall:
                    host_install.uninstall_kiro(dry_run=args.dry_run)
                else:
                    host_install.install_kiro(python_exe, dry_run=args.dry_run)
        except (OSError, ValueError) as exc:
            print(f"[Hosts] {exc}", file=sys.stderr)
            return 1

    if args.bump:
        bump_version(args.bump)
    if args.build_native:
        ensure_native(force_rebuild=True)
    elif not args.no_native and not args.uninstall and not args.dry_run and any((args.antigravity, args.codex, args.all)):
        native = ensure_native(force_rebuild=False)
        if (args.codex or args.all) and native and not _supports_codex_hooks(native):
            # Legacy binaries remain usable by other hosts. Prefer a fresh
            # build for Codex when a local toolchain is available.
            build_native()
    if args.build_dist:
        build_dist()
    if args.antigravity or args.all:
        sys.path.insert(0, str(PLUGIN_ROOT))
        try:
            if args.uninstall:
                uninstall_antigravity(dry_run=args.dry_run)
            else:
                install_antigravity(dry_run=args.dry_run, use_native=not args.no_native)
        except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as exc:
            print(f"[Antigravity] {exc}", file=sys.stderr)
            return 1
    if args.codex or args.all:
        try:
            if args.uninstall:
                uninstall_codex(dry_run=args.dry_run)
            else:
                install_codex(dry_run=args.dry_run, use_native=not args.no_native)
        except (OSError, ValueError) as exc:
            print(f"[Codex] {exc}", file=sys.stderr)
            return 1
    if (args.claude or args.antigravity) and not (args.codex or args.all or args.build_dist) \
            and not args.uninstall and not args.dry_run:
        # Keep the local Codex marketplace in dist/codex current on every install.
        try:
            build_codex_marketplace(_CODEX_MARKETPLACE, use_native=not args.no_native)
            print(f"[Codex] Refreshed {_CODEX_MARKETPLACE}")
        except (OSError, ValueError) as exc:
            print(f"[Codex] dist refresh failed: {exc}", file=sys.stderr)
    if args.claude or args.all:
        print_claude_instructions()
    if args.statusline:
        install_statusline(dry_run=args.dry_run, uninstall=args.uninstall)
    return 0


if __name__ == "__main__":
    sys.exit(main())
