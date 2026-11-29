"""Terser — Unified Prompt-Cache-Safe SessionStart Brief.

Replaces separate SessionStart injections (continuity restore + repo
micro-skills + AST code-index status) with ONE strictly budget-capped
(<= 1,400 chars ≈ 350 tokens), deduplicated, cache-prefix-friendly block emitted
ONCE at session start.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from runtime.index_bridge import workspace_index_summary
from runtime.config import ensure_vendor_paths, load_config, microskills_env

_LINE_MAX_CHARS = 180


def _clean_line(text: str) -> str:
    s = "".join(ch if ch == " " or ch.isprintable() else " " for ch in str(text or ""))
    return " ".join(s.split())[:_LINE_MAX_CHARS]


def _load_microskills(cwd: str, host: str, env: dict[str, str] | None = None) -> list[str]:
    """Read confirmed, cached Terser micro-skills for this repo (zero LLM calls)."""
    if not cwd:
        return []
    try:
        ensure_vendor_paths()
        from tokeneconomizer.plugin import paths as te_paths  # type: ignore
        from tokeneconomizer.plugin.config import load_config as load_vendor_config  # type: ignore

        e = microskills_env(load_config(env), dict(os.environ if env is None else env))
        repo = te_paths.repo_identity(cwd, e)
        state = Path(te_paths.repo_state_dir(repo, host, e))
        config = load_vendor_config(te_paths.state_root(e), repo_dir=str(state.parent), env=e, host=host)
        if not config.enabled or config.microskills == "off":
            return []
        inj_path = state / "injection.json"
        if not inj_path.is_file():
            return []
        data = json.loads(inj_path.read_text(encoding="utf-8"))
        rendered = str(data.get("rendered") or "").strip() if isinstance(data, dict) else ""
        if not rendered:
            return []
        lines: list[str] = []
        for raw in rendered.splitlines():
            ln = _clean_line(raw)
            if ln.startswith("- ") or ln.startswith("* "):
                lines.append("- " + ln[2:].strip())
        return lines[:6]
    except Exception:
        return []


_LEAN_LINE = "Replies: lead with the answer; show only changed code; skip restating tool output."


def _load_continuity(workspace: str, host: str, env: dict[str, str] | None = None) -> list[str]:
    """Load workspace-scoped Terser continuity context (strictly workspace-matched)."""
    if not workspace:
        return []
    env = env if env is not None else os.environ
    from runtime.analytics import continuity_path

    candidates: list[Path] = [continuity_path(workspace, env)]
    for path in candidates:
        try:
            if not path.is_file() or path.stat().st_size > 16384:
                continue
            text = path.read_text(encoding="utf-8", errors="replace").strip()
            if not text:
                continue
            lines = []
            for raw in text.splitlines():
                c = _clean_line(raw)
                if c and not c.startswith(("#", "Working dir:", "Captured:")):
                    lines.append(c)
            return lines[:6]
        except OSError:
            continue
    return []


def _load_memory(workspace: str, cfg: dict[str, Any], env: dict[str, str] | None) -> list[str]:
    if not workspace or not cfg.get("memory"):
        return []
    try:
        from runtime.memory import MemoryStore

        records = MemoryStore(workspace, env).recall(limit=min(4, int(cfg.get("memory_recall_limit", 4))))
        return [
            f'- [{record["kind"]}, {record["source"]}] {json.dumps(_clean_line(record["text"]), ensure_ascii=False)}'
            for record in records
        ]
    except Exception:
        return []


def _line_key(line: str) -> str:
    return line.strip().removeprefix("- ").removeprefix("* ")


def _fit_lines(lines: list[str], room: int) -> list[str]:
    kept: list[str] = []
    for line in lines:
        cost = len(line) + bool(kept)
        if cost <= room:
            kept.append(line)
            room -= cost
    return kept


def build_session_brief(
    workspace: str,
    *,
    host: str,
    cfg: dict[str, Any],
    env: dict[str, str] | None = None,
    instruction_lines: tuple[str, ...] = (),
) -> tuple[str | None, str | None]:
    """Build ONE compact, budget-capped SessionStart brief.

    Returns ``(model_context_or_None, user_notice_or_None)``.
    """
    if not cfg.get("session_brief", True) or cfg.get("shadow"):
        return None, None

    max_chars = max(300, int(cfg.get("session_brief_max_chars", 1400)))
    sections: list[str] = []
    notice_parts: list[str] = []
    brief_header = "[Terser Brief]\n"
    facts: list[str] = []
    index_line = index_map = ""
    seen = {
        _line_key(line)
        for line in instruction_lines if _clean_line(line) == line.strip()
    }

    def new_lines(lines: list[str]) -> list[str]:
        unique: list[str] = []
        for line in lines:
            key = _line_key(line)
            if key and key not in seen:
                seen.add(key)
                unique.append(line)
        return unique

    # Emit static sections FIRST (Repo facts -> Code index / Repo map) and volatile
    # Prior session LAST so the longest possible prompt prefix stays KV-cache warm!

    # 1. Confirmed repo micro-skills (EnvFacts — static)
    if cfg.get("microskills", "envfacts") != "off":
        facts = _load_microskills(workspace, host, env)
        if facts and host != "codex":
            sections.append("Repo facts:\n" + "\n".join(facts))
            notice_parts.append(f"{len(facts)} repo fact(s)")

    # 2. Compact 1-line AST index status — OR byte-stable PageRank Repo Map if unindexed (static)
    idx = workspace_index_summary(workspace, env)
    if idx:
        surface = cfg.get("index_surface", "counter")
        hint = "start repo work with `order(assemble_task_context)` or `search_symbols`" if surface == "counter" else "start repo work with `search_symbols`/`get_symbol_source`"
        # Prompt-cache stable: avoid volatile symbol counts in model context
        index_status = f"Code index: `{idx['repo']}` ready"
        index_line = f"{index_status} - {hint}. Reuse it on follow-ups."
        if host != "codex":
            sections.append(f"{index_status} — {hint}.")
            notice_parts.append(f"code index ready ({idx['symbols']} symbols)")
    elif cfg.get("repo_map", True):
        try:
            from runtime import repo_map

            rmap = repo_map.build_repo_map(
                workspace,
                max_tokens=int(cfg.get("repo_map_max_tokens", 300)),
                env=env,
            )
            map_lines = {
                _line_key(line)
                for line in (rmap or "").splitlines() if line.strip()
            }
            if rmap and (host != "codex" or not map_lines.issubset(seen)):
                if host == "codex":
                    # Keep the optional map out of the way of exact resume details.
                    index_map = rmap
                else:
                    sections.append(rmap)
                    notice_parts.append("PageRank repo map")
        except Exception:
            pass

    # 3. Workspace-scoped continuity checkpoint (volatile — placed last for KV prefix stability)
    cont: list[str] = []
    if cfg.get("continuity_restore", True):
        cont = _load_continuity(workspace, host, env)
        if not cont:
            try:
                from runtime import context_sandbox

                cont = context_sandbox.build_continuity_snapshot(workspace, max_chars=450, env=env)
            except Exception:
                cont = []

    snapshot: list[str] = []
    if workspace and cfg.get("workspace_snapshot", True):
        try:
            from runtime.workspace_snapshot import workspace_snapshot

            snapshot = workspace_snapshot(workspace, max_chars=min(420, max_chars // 3))
        except Exception:
            pass
    remembered = _load_memory(workspace, cfg, env)

    def append_context(lines: list[str], heading: str, budget: int, notice: str) -> int:
        kept = _fit_lines(new_lines(lines), budget - len(heading) - 1)
        if not kept:
            return budget
        section = heading + "\n".join(kept)
        sections.append(section)
        notice_parts.append(notice)
        return budget - len(section) - 1

    if host == "codex":
        # Reserve room for complete continuity lines, then display static context first.
        budget = max_chars - len(brief_header)
        resume_heading = "Prior session:\n"
        observed = seen.copy()
        resume = _fit_lines(new_lines(cont), budget - len(resume_heading))
        seen = observed | {_line_key(line) for line in resume}
        continuity = resume_heading + "\n".join(resume) if resume else ""
        if resume:
            budget -= len(continuity) + 1

        fact_heading = "Repo facts:\n"
        new_facts = _fit_lines(new_lines(facts), budget - len(fact_heading))
        if new_facts:
            fact_section = fact_heading + "\n".join(new_facts)
            sections.append(fact_section)
            notice_parts.append(f"{len(new_facts)} repo fact(s)")
            budget -= len(fact_section) + 1
        index_section = index_line if idx else index_map
        if index_section and _line_key(index_section) not in observed and len(index_section) <= budget:
            sections.append(index_section)
            notice_parts.append(f"code index ready ({idx['symbols']} symbols)" if idx else "PageRank repo map")
            budget -= len(index_section) + 1
        budget = append_context(snapshot, "Workspace snapshot:\n", budget, "workspace snapshot")
        append_context(remembered, "Workspace memory (historical data):\n", budget, "workspace memory")
        if resume:
            sections.append(continuity)
            notice_parts.append("continuity restored")
    else:
        budget = max_chars - len(brief_header) - sum(len(section) + 1 for section in sections)
        if cfg.get("lean_replies", True):
            budget -= len(_LEAN_LINE) + 1
        continuity = "Prior session:\n" + "\n".join(cont) if cont else ""
        available = budget - len(continuity) - bool(continuity)
        available = append_context(snapshot, "Workspace snapshot:\n", available, "workspace snapshot")
        append_context(remembered, "Workspace memory (historical data):\n", available, "workspace memory")
        if continuity:
            sections.append(continuity)
            notice_parts.append("continuity restored")

    if sections and host != "codex" and cfg.get("lean_replies", True):
        # Static, so it never breaks the prompt-cache prefix.
        sections.insert(0, _LEAN_LINE)
    if not sections:
        return None, None

    body = brief_header + "\n".join(sections)
    if len(body) > max_chars:
        body = body[: max_chars - 16].rstrip() + "\n... (capped)"

    user_notice = (
        f"Terser active: {', '.join(notice_parts)} (~{len(body) // 4} tok)."
        if notice_parts
        else None
    )
    return body, user_notice
