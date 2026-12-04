"""Read-only per-host injected-token audit and host-setting diagnostics (pure functions).

* :func:`injected_token_audit` estimates the fixed context Terser and the host inject per session
  (brief, deferred-proxy declarations, rules, skill descriptions), flags duplicate rule loading and
  gives a break-even estimate. All token counts are chars/4 estimates (or a supplied estimator) and
  are labelled so; environment variables are reported by NAME only, never value.
* :func:`host_setting_rows` produces advisory diagnostic rows for settings that can cost tokens
  (``respondToBashCommands``, ``ENABLE_TOOL_SEARCH``). It names the setting, source file and the
  assumed host version ("may apply"); it never edits settings.

Wiring (owned by the doctor/config-audit agent): feed ``read_settings_files`` output to
``host_setting_rows`` and render rows in ``terse doctor``; ``collect_components`` gathers files.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable, Iterable

from runtime.accounting_evidence import ESTIMATED

COMPONENTS = ("brief", "deferred_proxy", "rules", "skill_descriptions")
_ENV_NAME_RE = re.compile(r"^(TERSER_|ENABLE_TOOL_SEARCH|CLAUDE_CODE_|ANTHROPIC_)")


def _est(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


def injected_token_audit(host: str, components: dict[str, Any], *, estimator: Callable[[str], int] | None = None,
                         saved_tokens_per_session: float | None = None, env: dict[str, str] | None = None,
                         host_version: str | None = None) -> dict[str, Any]:
    """Per-host injected-token report.

    ``components``: name -> text, or name -> list of ``{"path", "text"}`` (for rules/skills, which
    lets duplicate loading be detected by content hash). ``saved_tokens_per_session`` (optional,
    caller-measured or estimated) enables the break-even estimate; omitted => break-even unavailable.
    """
    est = estimator or _est
    rows: dict[str, Any] = {}
    total = 0
    seen: dict[str, list[str]] = {}
    for name, val in components.items():
        items = val if isinstance(val, list) else [{"path": name, "text": val}]
        tokens = 0
        for it in items:
            text = str(it.get("text") or "")
            tokens += est(text)
            if text.strip():
                seen.setdefault(hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(), []).append(str(it.get("path") or name))
        rows[name] = {"tokens": tokens, "sources": len(items), "label": ESTIMATED}
        total += tokens
    dupes = [{"paths": p, "tokens_each": est(next(str(i.get("text")) for v in components.values()
                                                  for i in (v if isinstance(v, list) else [{"text": v}])
                                                  if hashlib.sha256(str(i.get("text") or "").encode("utf-8", "replace")).hexdigest() == h)),
              "possible_double_load": True} for h, p in seen.items() if len(p) > 1]
    env_names = sorted(k for k in (env or {}) if _ENV_NAME_RE.match(k))
    out: dict[str, Any] = {
        "host": host, "host_version_assumed": host_version, "components": rows, "total_injected_tokens": total,
        "total_label": ESTIMATED, "tokenizer": "chars/4 unless a calibrated estimator was supplied",
        "duplicate_content": dupes, "env_names_seen": env_names,
        "note": "read-only; env values are never read into this report; double-load is possible, not proven",
    }
    if saved_tokens_per_session and saved_tokens_per_session > 0:
        out["break_even"] = {"sessions_needed_at_estimated_saving": None,
                             "net_tokens_per_session": round(saved_tokens_per_session - total, 1),
                             "pays_for_itself": saved_tokens_per_session > total, "label": ESTIMATED,
                             "caveat": "injected tokens recur each request (cache-read priced); saved tokens are not guaranteed"}
    else:
        out["break_even"] = {"net_tokens_per_session": None, "label": "unavailable",
                             "reason": "no measured/estimated saving supplied"}
    return out


def collect_components(paths: dict[str, Iterable[Path | str]]) -> dict[str, list[dict[str, str]]]:
    """Read component files (name -> paths). Unreadable files are skipped. Read-only."""
    out: dict[str, list[dict[str, str]]] = {}
    for name, ps in paths.items():
        for p in ps:
            try:
                text = Path(p).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            out.setdefault(name, []).append({"path": str(p), "text": text})
    return out


def read_settings_files(paths: Iterable[Path | str]) -> dict[str, dict[str, Any]]:
    """Parse JSON settings files that exist; invalid or missing files are skipped. Never writes."""
    out: dict[str, dict[str, Any]] = {}
    for p in paths:
        try:
            data = json.loads(Path(p).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out[str(p)] = data
    return out


def host_setting_rows(settings_by_file: dict[str, dict[str, Any]], *, env: dict[str, str] | None = None,
                      assumed_host_version: str = "unknown") -> list[dict[str, Any]]:
    """Advisory rows for token-costly host settings. ``may apply`` wording: effects are host-version dependent."""
    rows: list[dict[str, Any]] = []
    for path, data in settings_by_file.items():
        if "respondToBashCommands" in data:
            rows.append({"setting": "respondToBashCommands", "source_file": path, "present": True,
                         "value_is_set": data.get("respondToBashCommands") is not None,
                         "assumed_host_version": assumed_host_version, "level": "advisory",
                         "message": "May add a model response after each shell command on some host versions, "
                                    "which can increase turns/tokens. Review in your own settings if cost matters."})
        env_block = data.get("env") if isinstance(data.get("env"), dict) else {}
        if "ENABLE_TOOL_SEARCH" in env_block:
            rows.append({"setting": "ENABLE_TOOL_SEARCH", "source_file": path, "present": True, "value_is_set": True,
                         "assumed_host_version": assumed_host_version, "level": "advisory",
                         "message": "May change whether the host defers tool schemas itself, interacting with Terser's "
                                    "deferred MCP proxy (duplicate or conflicting discovery). Verify behaviour on your version."})
    if env and "ENABLE_TOOL_SEARCH" in env:
        rows.append({"setting": "ENABLE_TOOL_SEARCH", "source_file": "environment (name only)", "present": True,
                     "value_is_set": True, "assumed_host_version": assumed_host_version, "level": "advisory",
                     "message": "Environment variable is set (value not read). May change host tool-schema deferral."})
    for r in rows:
        r["read_only"] = True
    return rows
