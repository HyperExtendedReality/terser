"""Host installation and isolated hook evidence for ``terse doctor``.

These checks do not observe a live host delivering events. They inspect local
configuration and run a hook in temporary state without executing user commands.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from runtime import host_install


def _configuration(host: str, env: dict[str, str] | None = None) -> tuple[str, str]:
    """Return a concise status and repair guidance without printing config contents."""
    if host == "opencode":
        path = host_install.opencode_plugin_path(env)
        try:
            actual = path.read_text(encoding="utf-8")
            expected = host_install.render_opencode_plugin(sys.executable)
        except FileNotFoundError:
            return "missing", "run `python scripts/install.py --opencode`"
        except (OSError, UnicodeError):
            return "unreadable", "check the OpenCode plugin file and its permissions"
        if actual != expected:
            return "different", "run `python scripts/install.py --opencode` to repair the plugin"
        return "matches", "plugin file matches this installation; host loading is unverified"
    if host == "cursor":
        home = host_install.cursor_home(env)
        try:
            hooks = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
            mcp = json.loads((home / "mcp.json").read_text(encoding="utf-8"))
            if not isinstance(hooks, dict) or not isinstance(mcp, dict):
                raise ValueError("expected objects")
            entries = hooks.get("hooks")
            servers = mcp.get("mcpServers")
            if not isinstance(entries, dict) or not isinstance(servers, dict):
                raise ValueError("missing sections")
            for event in host_install.CURSOR_EVENTS:
                event_hooks = entries.get(event)
                if not isinstance(event_hooks, list):
                    raise ValueError("missing event")
                owned = [entry for entry in event_hooks if isinstance(entry, dict)
                         and host_install._is_terser_cursor_hook(entry)]
                expected = {host_install.cursor_hook_command(sys.executable, event, use_native=native)
                            for native in (False, True)}
                if len(owned) != 1 or owned[0].get("command") not in expected:
                    raise ValueError("hook mismatch")
            expected_mcp = host_install.merge_cursor_mcp({}, sys.executable)["mcpServers"]["terser-index"]
            actual_mcp = servers.get("terser-index")
            if hooks.get("version") != 1 or not isinstance(actual_mcp, dict) or any(
                actual_mcp.get(key) != value for key, value in expected_mcp.items()
            ):
                raise ValueError("MCP mismatch")
        except FileNotFoundError:
            return "missing", "run `python scripts/install.py --cursor`"
        except (OSError, UnicodeError, ValueError, TypeError, AttributeError):
            return "invalid", "check Cursor configuration or run `python scripts/install.py --cursor`"
        return "matches", "hook and MCP entries match; host loading is unverified"
    if host == "codex":
        return "separate", "see Codex hook trust and MCP registration checks above"
    if host == "claude":
        return "unknown", "enable the plugin in Claude and confirm hook delivery in the host"
    if host == "antigravity":
        return "unknown", "run `python scripts/install.py --antigravity --doctor` for installation checks"
    return "unsupported", "select a supported host with `--host`"


_PROBES: dict[str, tuple[str, dict[str, Any]]] = {
    "claude": ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "echo ok"}}),
    "codex": ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "echo ok"}}),
    "antigravity": ("PreToolUse", {"tool_name": "run_command", "tool_input": {"CommandLine": "echo ok"}}),
    "cursor": ("preToolUse", {"hook_event_name": "preToolUse", "conversation_id": "terser-doctor", "tool_name": "Shell", "tool_input": {"command": "echo ok"}}),
    "opencode": ("tool.execute.before", {"tool": "bash", "sessionID": "terser-doctor", "args": {"command": "echo ok"}}),
}


def firecrawl_lines(env: dict[str, str] | None = None) -> list[str]:
    """Optional local Firecrawl backend for fetch_and_index; read-only, never starts it."""
    from runtime import config, firecrawl_local

    try:
        st = firecrawl_local.status(config.load_config(env), env)
    except Exception:
        return ["  [WARN] Firecrawl local : status check failed"]
    if st["backend"] == "urllib":
        return ["  [INFO] Firecrawl local : disabled (web_fetch_backend=urllib)"]
    if st["endpoint"] is None:
        return ["  [WARN] Firecrawl local : web_fetch_firecrawl_url is not loopback; ignored"]
    if st["running"]:
        extra = "" if st["chrome"] else "; no Chrome found, JS-rendered pages will fall back"
        return [f"  [PASS] Firecrawl local : running at {st['endpoint']}{extra}"]
    if st["binary"]:
        return ["  [INFO] Firecrawl local : installed, starts on first fetch_and_index (FIRECRAWL_CLOUD=off)"]
    return ["  [INFO] Firecrawl local : not installed; fetch_and_index uses built-in parser "
            "(optional: `python scripts/install.py --firecrawl`)"]


_LEVEL = {"ok": "PASS", "warn": "WARN", "unverified": "INFO"}


def hud_lines(host: str, env: dict[str, str] | None = None, plugin_root: Path | None = None) -> list[str]:
    """HUD checklist: registered / feed reachable / host rendered; never active from config alone."""
    if host != "claude":
        return []
    try:
        from runtime import hud_diag
        root = plugin_root or Path(__file__).resolve().parents[1]
        sid = ""
        try:
            from runtime.config import telemetry_session_id
            sid = telemetry_session_id(host="claude") or ""
        except Exception:
            sid = ""
        lines = [f"  [{lvl}] {label:<15}: {detail}" for lvl, label, detail in hud_diag.checklist(root, session_id=sid, env=env)]
        try:
            failed = [a for a in hud_diag.read_actions(20, env) if not a.get("ok", True)]
        except Exception:
            failed = []
        if failed:
            last = failed[-1]
            lines.append(f"  [WARN] HUD actions     : {len(failed)} recent failed action(s); last: {hud_diag.redact_detail(str(last.get('action', '?')) + ' ' + str(last.get('detail', '')), str(root))[:160]}")
        return lines
    except Exception:
        return ["  [WARN] HUD checklist   : check failed unexpectedly"]


def optional_lines(env: dict[str, str] | None = None) -> list[str]:
    """Rows fed by sibling modules; each is skipped silently when its module or function is absent."""
    lines: list[str] = []

    def call(module: str, func: str, *args: Any) -> Any:
        try:
            import importlib
            return getattr(importlib.import_module(f"runtime.{module}"), func)(*args)
        except (ImportError, AttributeError):
            return None
        except Exception:
            return "__failed__"

    try:
        rows = call("hook_verify", "doctor_checks", env)
        if rows == "__failed__":
            lines.append("  [WARN] Hook delivery   : honored-rate summary failed")
        for row in rows or []:
            lines.append(f"  [{_LEVEL.get(row.get('status'), 'INFO')}] Hook honored    : {row.get('name')}: {row.get('detail')}")
        pol = call("mcp_policy", "describe")
        if isinstance(pol, dict):
            lvl = "PASS" if pol.get("valid") else "WARN"
            lines.append(f"  [{lvl}] MCP policy      : mode={pol.get('mode')} rules={pol.get('rules')}; "
                         "local per-tool policy, not host per-tool approval")
        # Capability-aware MCP path: selected mode and fallback reasons (no host capability report is
        # available to doctor, so unknown capabilities fall back and are listed as unknown).
        diag = call("mcp_catalog_mode", "diagnostics", None)
        sel = diag.get("selection") if isinstance(diag, dict) else None
        if isinstance(sel, dict):
            reasons = [str(f.get("reason")) for f in sel.get("fallbacks") or [] if isinstance(f, dict)]
            unk = ", ".join(map(str, sel.get("unknown_capabilities") or [])) or "none"
            lines.append(f"  [INFO] MCP path        : {sel.get('mode')} ({sel.get('reason')}); "
                         f"fallback reasons: {'; '.join(reasons) or 'none'}; unknown capabilities: {unk}")
        # Provider-native paths apply only to Terser-owned clients; none is detected from here.
        prov = call("providers.capabilities", "choose_tool_mode", "any", "", )
        if isinstance(prov, dict):
            lines.append(f"  [INFO] Provider path   : {prov.get('mode')} (source={prov.get('source')}); native retrieval is "
                         "used only for Terser-owned clients with a known capability, never assumed")
        for mod, fn, label in (("waste_detectors", "doctor_summary", "Waste detectors"),
                               ("hook_budget", "doctor_summary", "Raw output"),
                               ("accounting_host_audit", "doctor_summary", "Static cost"),
                               ("accounting_report", "doctor_summary", "Accounting"),
                               ("network_inventory", "doctor_summary", "Network inventory")):
            out = call(mod, fn, env)
            if isinstance(out, str):
                lines.append(f"  [INFO] {label:<15}: {out}")
            elif isinstance(out, (list, tuple)):
                lines.extend(f"  [INFO] {label:<15}: {x}" for x in out[:5])
        # Measured provider usage vs estimates: local facts stay labelled.
        lines.append("  [INFO] Savings basis   : provider-reported usage is measured; savings USD and cache expiry are "
                     "labelled estimates; archived output is recoverable only while its archive entry exists")
    except Exception:
        lines.append("  [WARN] Optional checks : failed unexpectedly")
    return lines


def report(host: str, env: dict[str, str] | None = None) -> list[str]:
    status, guidance = _configuration(host, env)
    level = "PASS" if status == "matches" else "INFO" if status in ("unknown", "separate") else "WARN"
    lines = [f"  [{level}] Host config     : {status}; {guidance}"]
    if host not in _PROBES:
        lines.append("  [INFO] Hook probe      : unsupported host; live delivery unverified")
    else:
        event, payload = _PROBES[host]
        try:
            ok, _detail = host_install._probe_hook(sys.executable, host, event, payload)
        except Exception:
            ok = False
        if ok:
            lines.append("  [PASS] Hook probe      : isolated synthetic invocation succeeded; live delivery unverified")
        else:
            lines.append("  [WARN] Hook probe      : isolated invocation failed; check Python and run `terse logs`")
    lines.append("  [INFO] Host version    : not detected; installed/active capabilities depend on host version")
    lines.extend(firecrawl_lines(env))
    lines.extend(hud_lines(host, env))
    lines.extend(optional_lines(env))
    lines.append("  [INFO] MCP mode        : proxy defaults to individual tools; explicit deferred mode uses wrapper approvals")
    return lines
