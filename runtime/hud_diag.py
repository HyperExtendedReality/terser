"""HUD diagnostics: bounded redacted action log, self-test, feed contract checks and the
"is the HUD active?" checklist used by ``terse doctor`` / ``terse status``.

Honesty rule: registration in ``hooks.json`` and a reachable feed are local facts. Whether
the Claude desktop host rendered the band is only evidenced by a recent heartbeat written
when the band pulled a snapshot (``hud.is_active``); config alone is never reported as active.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

from runtime.config import state_home

LOG_NAME = "hud-actions.log"
MAX_LOG_LINES = 200
MAX_DETAIL = 160
FEED_SCHEMA_VERSION = 1
_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/][^\s'\"]*|(?<![\w.])/(?:[\w.\-]+/)+[\w.\-]*|~[\\/][^\s'\"]*)")
_SECRET_RE = re.compile(r"(?i)(?:sk-[A-Za-z0-9\-]{16,}|gh[pous]_[A-Za-z0-9]{20,}|bearer\s+\S{12,}|(?:token|key|secret|password)=\S+)")
_OFF = {"0", "off", "false", "no"}


def redact_detail(text: str, install_root: str = "") -> str:
    """Strip secrets, command lines and paths (except under the install root, shown relative)."""
    text = str(text or "").replace("\r", " ").replace("\n", " ")
    text = _SECRET_RE.sub("<redacted>", text)
    root = (install_root or "").replace("\\", "/").rstrip("/")

    def sub(m: re.Match[str]) -> str:
        p = m.group(0).replace("\\", "/")
        if root and p.lower().startswith(root.lower() + "/"):
            return "<root>/" + p[len(root) + 1:]
        return "<path>"
    text = _PATH_RE.sub(sub, text)
    return text[:MAX_DETAIL]


def log_path(env: Mapping[str, str] | None = None) -> Path:
    return state_home(dict(env) if env is not None else None) / LOG_NAME


def log_action(action: str, ok: bool, detail: str = "", env: Mapping[str, str] | None = None,
               install_root: str = "") -> None:
    """Append one bounded, redacted line; never raises."""
    try:
        p = log_path(env)
        p.parent.mkdir(parents=True, exist_ok=True)
        entry = json.dumps({"ts": int(time.time()), "action": re.sub(r"[^\w.\-]", "_", str(action))[:40],
                            "ok": bool(ok), "detail": redact_detail(detail, install_root)}, separators=(",", ":"))
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            lines = []
        lines = (lines + [entry])[-MAX_LOG_LINES:]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass


def read_actions(limit: int = 20, env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    try:
        raw = log_path(env).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    out: list[dict[str, Any]] = []
    for line in raw[-limit:]:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def switches(env: Mapping[str, str] | None = None, host_env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Documented HUD switches. ``host_env`` is the Claude settings ``env`` block; process env wins."""
    e = dict(host_env or {})
    e.update({k: v for k, v in (env if env is not None else os.environ).items() if k.startswith("TERSER_HUD")})
    low = lambda k: str(e.get(k, "")).strip().lower()  # noqa: E731
    size = low("TERSER_HUD_SIZE")
    return {
        "enabled": low("TERSER_HUD") not in _OFF,
        "size": size if size in ("slim", "full") else None,
        "time_format": "clock" if low("TERSER_HUD_TIME_FORMAT") == "clock" else "relative",
        "animate": low("TERSER_HUD_ANIMATE") not in _OFF,
    }


def claude_settings_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The ``env`` block of the user's Claude settings (read-only; ignores malformed files)."""
    e = env if env is not None else os.environ
    cfg = (e.get("CLAUDE_CONFIG_DIR") or "").strip()
    base = Path(cfg).expanduser() if cfg else Path.home() / ".claude"
    try:
        data = json.loads((base / "settings.json").read_text(encoding="utf-8"))
        block = data.get("env") if isinstance(data, dict) else None
        return {str(k): str(v) for k, v in block.items()} if isinstance(block, dict) else {}
    except (OSError, ValueError, UnicodeError, AttributeError):
        return {}


# ------------------------------------------------------------------ feed contract

def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf") and v >= 0


def validate_feed(feed: Any) -> list[str]:
    """Python mirror of the mod's ``validateFeed`` (hooks/pure.ts); returns problems, [] if valid.

    Kept intentionally in step with the TS validator; the contract test feeds real snapshots to both.
    """
    if not isinstance(feed, dict):
        return ["feed is not an object"]
    problems: list[str] = []
    if feed.get("schema_version") not in (None, FEED_SCHEMA_VERSION):
        problems.append(f"unsupported schema_version {feed.get('schema_version')!r}")
    if feed.get("error") and feed.get("lifetime") is None:
        return problems + ["feed carries an error: " + redact_detail(str(feed.get("error")))]
    lt = feed.get("lifetime")
    if not isinstance(lt, dict) or not _num(lt.get("saved_tok")) or not _num(lt.get("events")):
        problems.append("lifetime missing or malformed")
    s = feed.get("session")
    if s is not None:
        if not isinstance(s, dict):
            problems.append("session malformed")
        else:
            for k, v in s.items():
                if k in ("ctx_fill", "ctx_effective_fill", "cache_hit") and v is not None and (not _num(v) or v > 1):
                    problems.append(f"session.{k} out of range")
    if feed.get("generated_at") is not None and not _num(feed.get("generated_at")):
        problems.append("generated_at malformed")
    return problems


def feed_age_label(feed: Mapping[str, Any] | None, now: float | None = None) -> str:
    ts = (feed or {}).get("generated_at")
    if not _num(ts):
        return "refresh time unavailable"
    age = max(0, int((now if now is not None else time.time()) - float(ts)))
    return f"updated {age}s ago" + (" (stale)" if age >= 180 else "")


# ------------------------------------------------------------------ self-test

def selftest(env: Mapping[str, str] | None = None) -> list[tuple[str, bool, str]]:
    """PASS/FAIL checks against a temporary state dir. Never touches real state or the network."""
    results: list[tuple[str, bool, str]] = []
    with tempfile.TemporaryDirectory(prefix="terser-hud-selftest-") as tmp:
        tmp_env = dict(os.environ)
        tmp_env["TERSER_HOME"] = tmp
        old = os.environ.get("TERSER_HOME")
        os.environ["TERSER_HOME"] = tmp
        try:
            from runtime import hud
            try:
                feed = hud.snapshot("", "selftest-session", tmp, host="claude")
                problems = validate_feed(feed)
                results.append(("feed generation", not problems, "; ".join(problems) or "snapshot built in temp state dir"))
                results.append(("schema version", feed.get("schema_version") == FEED_SCHEMA_VERSION,
                                f"schema_version={feed.get('schema_version')}"))
                results.append(("unknown stays unknown", (feed.get("session") or {}).get("ctx_fill") is None,
                                "no transcript => context fill is null, not 0"))
                json.dumps(feed)
                results.append(("feed serializable", True, "json.dumps ok"))
            except Exception as exc:
                results.append(("feed generation", False, redact_detail(f"{exc.__class__.__name__}: {exc}")))
            log_action("selftest", True, "probe C:\\secret\\dir\\file.txt token=abc123456789", tmp_env)
            acts = read_actions(5, tmp_env)
            safe = bool(acts) and "secret" not in json.dumps(acts) and "abc123" not in json.dumps(acts)
            results.append(("action log redaction", safe, "paths and secrets removed" if safe else "log leaked a path or secret"))
            from runtime import hud_window
            r = hud_window.resolve(200_000, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "5000000"}, settings={})
            results.append(("compact window bounds", r["window"] == 200_000, f"source={r['source']}"))
        finally:
            if old is None:
                os.environ.pop("TERSER_HOME", None)
            else:
                os.environ["TERSER_HOME"] = old
    return results


def run_selftest() -> int:
    ok = True
    for name, passed, detail in selftest():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name:<24}: {detail}")
        ok = ok and passed
    print("HUD selftest: " + ("PASS" if ok else "FAIL") + " (local logic only; host rendering is not exercised)")
    return 0 if ok else 1


# ------------------------------------------------------------------ active checklist

def _registered(plugin_root: Path) -> tuple[bool | None, str]:
    try:
        data = json.loads((plugin_root / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None, "hooks/hooks.json unreadable"
    mods = data.get("modules") if isinstance(data, dict) else None
    ok = isinstance(mods, list) and any(isinstance(m, str) and m.endswith("terser-hud/hooks/register.tsx") for m in mods)
    if ok:
        mod = (plugin_root / "mods" / "terser-hud" / "hooks" / "register.tsx")
        if not mod.is_file():
            return False, "listed in hooks.json but register.tsx is missing"
    return ok, "listed in hooks.json modules" if ok else "not listed in hooks.json modules"


def duplicate_hud_plugins(env: Mapping[str, str] | None = None) -> list[str]:
    """Separately installed ``terser-hud`` plugin entries (duplicate band after bundling)."""
    e = env if env is not None else os.environ
    cfg = (e.get("CLAUDE_CONFIG_DIR") or "").strip()
    base = Path(cfg).expanduser() if cfg else Path.home() / ".claude"
    try:
        reg = json.loads((base / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))
        plugins = reg.get("plugins") if isinstance(reg, dict) else None
        return sorted(k for k in plugins if str(k).startswith("terser-hud@")) if isinstance(plugins, dict) else []
    except (OSError, ValueError, UnicodeError):
        return []


def checklist(plugin_root: Path, *, session_id: str = "", env: Mapping[str, str] | None = None) -> list[tuple[str, str, str]]:
    """(level, label, detail) rows: registered / feed reachable / host rendered, then switches."""
    from runtime import hud
    rows: list[tuple[str, str, str]] = []
    reg, why = _registered(plugin_root)
    rows.append(("PASS" if reg else "WARN", "HUD registered", why + "; does not prove the host loaded it"))
    try:
        feed = hud.snapshot("", session_id, str(plugin_root), host="claude")
        problems = validate_feed(feed)
        rows.append(("PASS" if not problems else "WARN", "HUD feed reachable",
                     ("feed valid, " + feed_age_label(feed)) if not problems else "; ".join(problems)))
    except Exception as exc:
        rows.append(("WARN", "HUD feed reachable", redact_detail(f"{exc.__class__.__name__}: {exc}")))
    active = hud.is_active(dict(env) if env is not None else None, session_id=session_id) if session_id else False
    if active:
        rows.append(("PASS", "HUD host rendered", "the band pulled a snapshot in the last few minutes"))
    else:
        rows.append(("INFO", "HUD host rendered",
                     "no recent band heartbeat" + ("" if session_id else " (no session id; run from within Claude)")
                     + "; check the band above the prompt, plugin enabled, mods available, TERSER_HUD not 0, restart"))
    sw = switches(env, claude_settings_env(env))
    if not sw["enabled"]:
        rows.append(("INFO", "HUD switch", "TERSER_HUD=0: band disabled by the user"))
    dups = duplicate_hud_plugins(env)
    if dups:
        rows.append(("WARN", "HUD duplicate", f"separate plugin installed ({', '.join(dups)}); uninstall it to avoid a duplicate band"))
    for a in [x for x in read_actions(5, env) if not x.get("ok")][-3:]:
        rows.append(("WARN", "HUD action failed", f"{a.get('action')}: {a.get('detail')}"))
    return rows
