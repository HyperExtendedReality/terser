"""Terser — Static Context Bloat & Secret-Leak Auditor (`terse audit-config`).

Every token in always-on context files (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`,
`MEMORY.md`, MCP configs) is re-sent on EVERY turn. Removing 1,000 static tokens
saves 20,000–50,000 tokens over a 30-turn session.

Also checks for:
  - Overlapping legacy standalone token/index plugins running alongside `terser`.
  - `.claude/settings.local.json` secret exposure / missing `.gitignore` entry.
"""
from __future__ import annotations

import difflib
import json
import os
import re
from pathlib import Path
from typing import Any

from runtime.config import estimate_tokens

_STATIC_FILES = (
    "CLAUDE.md",
    "AGENTS.md",
    "GEMINI.md",
    ".cursorrules",
    ".claude/CLAUDE.md",
    ".agents/rules/AGENTS.md",
    "MEMORY.md",
    ".mcp.json",
)
_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9\-]{20,}|ghp_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_\-]{30,}|Bearer\s+[A-Za-z0-9\-._~+/=]{20,}|"
    r"(?:postgres|mysql|mongodb|redis)://[^:\s/]+:[^@\s]+@)",
    re.I,
)


_CACHE_BREAKER_RE = re.compile(
    r"(?:\$\(\s*date\b|\{\{\s*(?:date|timestamp|now)\s*\}\}|datetime\.now\(|new\s+Date\(|time\.time\(|uuid4?\()",
    re.IGNORECASE,
)
_BACKTICK_SYM_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_]{2,60})`")
_BACKTICK_PATH_RE = re.compile(r"`([\w.\-]+(?:/[\w.\-]+)+)`")


def _stale_symbol_warnings(root: Path, rel: str, text: str) -> list[str]:
    """Cross-reference backticked symbols in static rules against the repo's symbol index."""
    if not rel.endswith(".md"):
        return []
    try:
        from runtime import index_bridge, index_mcp

        summary = index_bridge.workspace_index_summary(str(root))
        if not summary or not summary.get("repo"):
            return []
        slug = str(summary["repo"])
        dbp = index_mcp._db_path(slug)
        if not dbp.is_file():
            return []
        import sqlite3
        from contextlib import closing

        candidates = list(dict.fromkeys(_BACKTICK_SYM_RE.findall(text)))[:40]
        # Only verify code-like snake/camel/Pascal symbols that look like identifiers
        code_syms = [c for c in candidates if ("_" in c or any(ch.isupper() for ch in c[1:]))]
        if not code_syms:
            return []
        stale: list[str] = []
        suggestions: dict[str, list[str]] = {}
        with closing(sqlite3.connect(str(dbp), timeout=1.0)) as conn:
            for sym in code_syms:
                row = conn.execute("SELECT 1 FROM symbols WHERE name = ? LIMIT 1", (sym,)).fetchone()
                if row is None and not (root / sym).exists():
                    stale.append(sym)
                    # Suggestions are lexical hints only; never infer that a rename occurred.
                    rows = conn.execute(
                        "SELECT DISTINCT name FROM symbols WHERE name LIKE ? LIMIT 200",
                        (sym[:1] + "%",),
                    ).fetchall()
                    names = [str(row[0]) for row in rows if isinstance(row[0], str)]
                    matches = difflib.get_close_matches(sym, names, n=3, cutoff=0.78)
                    if matches:
                        suggestions[sym] = matches
        if stale:
            details = []
            for sym in stale[:5]:
                candidates = suggestions.get(sym, [])
                hint = f"; similar indexed names: {', '.join(candidates)}" if candidates else ""
                details.append(f"`{sym}`{hint}")
            return [
                f"SYMBOL REVIEW in `{rel}`: {', '.join(details)} not found in index `{slug}`; "
                "similar names are only suggestions, the index may be incomplete or stale, "
                "and references may be conditional."
            ]
    except Exception:
        pass
    return []


def _instruction_review(root: Path, texts: dict[str, str]) -> list[str]:
    """Advisory checks only: references can be generated, conditional, or external."""
    findings: list[str] = []
    lines: dict[str, list[str]] = {}
    for rel, text in texts.items():
        if not (rel.endswith('.md') or rel == '.cursorrules') or rel == 'MEMORY.md':
            continue
        for value in dict.fromkeys(_BACKTICK_PATH_RE.findall(text)):
            if value.startswith(('.', '/')) or '..' in value.split('/'):
                continue
            if not (root / value).exists() and not (root / rel).parent.joinpath(value).exists():
                findings.append(f"PATH REVIEW in `{rel}`: `{value}` was not found; it may be conditional, generated, or external.")
                if len(findings) >= 40:
                    break
        for line_no, line in enumerate(text.splitlines(), 1):
            normalized = ' '.join(line.strip().split())
            if len(normalized) >= 40 and not normalized.startswith(('```', '#', '|')):
                locations = lines.setdefault(normalized, [])
                location = f'{rel}:{line_no}'
                if not any(item.rsplit(':', 1)[0] == rel for item in locations):
                    locations.append(location)
    for locations in lines.values():
        if len(locations) > 1:
            findings.append(
                f"REPEATED INSTRUCTION: identical text appears at {', '.join(f'`{x}`' for x in locations[:5])}; "
                "check whether these files apply to the same work before removing text."
            )
    return findings[:50]


def _scope_overlap(always_on: list[dict[str, Any]], scoped: list[dict[str, Any]]) -> list[str]:
    """Advisory scope-overlap findings from file placement alone (no content claims)."""
    out: list[str] = []
    names = {f["path"] for f in always_on}
    if {"AGENTS.md", "CLAUDE.md"} <= names:
        both = sum(f["tokens"] for f in always_on if f["path"] in ("AGENTS.md", "CLAUDE.md"))
        out.append(
            f"SCOPE OVERLAP: `AGENTS.md` and `CLAUDE.md` are both at the repo root (~{both:,} tokens combined); "
            "different hosts read different files, so check whether a host loads both before merging."
        )
    dirs = sorted((f["path"].rsplit("/", 1)[0] for f in scoped if "/" in f["path"]), key=len)
    for i, inner in enumerate(dirs):
        outer = next((d for d in dirs[:i] if inner.startswith(d + "/")), None)
        if outer:
            out.append(
                f"SCOPE OVERLAP: `{inner}/AGENTS.md` applies inside `{outer}/`, which has its own `AGENTS.md`; "
                "work under the inner folder sees both files."
            )
    return out[:20]


def audit_workspace(cwd: str, *, home: Path | None = None) -> dict[str, Any]:
    """Return structured static-context token audit & hygiene findings."""
    root = Path(cwd).resolve()
    home_dir = home or Path.home()
    files: list[dict[str, Any]] = []
    warnings: list[str] = []
    total_static_tokens = 0
    texts: dict[str, str] = {}

    for rel in _STATIC_FILES:
        p = root / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        tok = estimate_tokens(text)
        texts[rel] = text
        total_static_tokens += tok
        files.append({"path": rel, "tokens": tok, "lines": text.count("\n") + 1})
        if tok > 1500:
            warnings.append(
                f"`{rel}` is {tok:,} tokens (~{tok * 30:,} tokens over 30 turns). "
                "Trim verbose examples or move reference detail into on-demand skills."
            )
        if _CACHE_BREAKER_RE.search(text):
            warnings.append(
                f"CACHE INSTABILITY: `{rel}` contains a dynamic timestamp/UUID expression that can bust prompt caches."
            )
        warnings.extend(_stale_symbol_warnings(root, rel, text))

    # Nested AGENTS.md applies to a subtree, not every turn. Bound traversal and
    # report its token cost separately from the always-on root files.
    scoped_files: list[dict[str, Any]] = []
    for visited, (directory, dirs, names) in enumerate(os.walk(root, followlinks=False)):
        if visited >= 5000:
            warnings.append('SCOPED INSTRUCTION REVIEW: directory limit reached; results are incomplete.')
            break
        dirs[:] = sorted(d for d in dirs if d not in {'.git', 'node_modules', 'vendor', '.venv', '__pycache__'} and not (Path(directory) / d).is_symlink())
        if len(scoped_files) >= 100:
            warnings.append('SCOPED INSTRUCTION REVIEW: stopped after 100 nested files; results are incomplete.')
            break
        path = Path(directory) / 'AGENTS.md'
        if 'AGENTS.md' not in names or path.is_symlink() or path == root / 'AGENTS.md':
            continue
        try:
            if path.stat().st_size > 256_000:
                warnings.append(f"SCOPED INSTRUCTION REVIEW: skipped oversized `{path.relative_to(root).as_posix()}`.")
                continue
            text = path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        rel = path.relative_to(root).as_posix()
        if rel in texts:
            continue
        texts[rel] = text
        scoped_files.append({'path': rel, 'tokens': estimate_tokens(text), 'lines': text.count('\n') + 1})
        warnings.extend(_stale_symbol_warnings(root, rel, text))
    warnings.extend(_instruction_review(root, texts))
    warnings.extend(_scope_overlap(files, scoped_files))

    # Check .claude/settings.local.json hygiene (secret-leak check)
    local_settings = root / ".claude" / "settings.local.json"
    if local_settings.is_file():
        try:
            raw = local_settings.read_text(encoding="utf-8", errors="replace")
            if _SECRET_RE.search(raw):
                warnings.append(
                    "SECURITY: `.claude/settings.local.json` matches a credential/token pattern! "
                    "Review and scrub secrets immediately."
                )
            gi = root / ".gitignore"
            gi_text = gi.read_text(encoding="utf-8", errors="replace") if gi.is_file() else ""
            if "settings.local.json" not in gi_text and ".claude/" not in gi_text:
                warnings.append(
                    "HYGIENE: `.claude/settings.local.json` exists but is not listed in `.gitignore`."
                )
        except OSError:
            pass

    # Check for overlapping legacy Antigravity plugins running alongside terser
    ag_plugins = home_dir / ".gemini" / "config" / "plugins"
    if ag_plugins.is_dir():
        legacy = [
            name for name in ("token-fusion", "token-optimizer", "tokeneconomizer")
            if (ag_plugins / name).is_dir()
        ]
        if (ag_plugins / "terser").is_dir() and legacy:
            warnings.append(
                f"OVERLAP: Legacy plugin folder(s) present alongside `terser`: {', '.join(legacy)}. "
                "Ensure they are disabled in Antigravity Customizations to avoid duplicate hooks/schemas."
            )

    return {
        "workspace": str(root),
        "files": files,
        "scoped_files": scoped_files,
        "total_static_tokens": total_static_tokens,
        "projected_30_turn_tokens": total_static_tokens * 30,
        "warnings": warnings,
    }


def format_audit(report: dict[str, Any]) -> str:
    lines = [
        f"Terser Static Context Audit — {report['workspace']}",
        f"  Always-on static files : {len(report['files'])}",
        f"  Per-turn static cost   : {report['total_static_tokens']:,} tokens",
        f"  30-turn projected cost : {report['projected_30_turn_tokens']:,} tokens",
    ]
    for f in report["files"]:
        lines.append(f"    - {f['path']:<28} {f['tokens']:>6,} tok ({f['lines']} lines)")
    for f in report.get('scoped_files', []):
        lines.append(f"    - {f['path']:<28} {f['tokens']:>6,} tok ({f['lines']} lines; subtree scope)")
    if report["warnings"]:
        lines.append("  Findings:")
        for w in report["warnings"]:
            lines.append(f"    ! {w}")
    else:
        lines.append("  Findings: [PASS] No static bloat, plugin overlap, or secret-hygiene issues.")
    return "\n".join(lines)
