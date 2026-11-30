#!/usr/bin/env python3
"""Single-source multi-host rule generator incorporating turn-count (N) batching discipline."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.profiles import get_profile  # noqa: E402

_BODY_LINES = (
    "- **Symbol-first & fewer turns**: Use `terser-index` (`order`/`route`: `search_symbols`, `get_symbol_source`, `assemble_task_context`) and batch searches/reads/edits in one turn. One edit call per file; write new files once.",
    "- **Verify once & stop**: Run the narrowest relevant test first, then the full suite once at the end; never re-run passing tests. Do a mental diff-vs-requirements check before replying instead of an extra read call.",
    "- **Targeted reads & CLI**: Use line ranges (`StartLine`/`EndLine` or `offset`/`limit`), scope CLI (`--stat`, `--max-count`), never cut off failing lines, and query archives via `order(action=\"search_sandbox\", args={\"archive_id\": \"<id>\", \"query\": \"<terms>\"})` (or `terse query <id> \"<terms>\"`).",
    "- **Pragmatic minimalism & contracts**: Needed -> repo -> stdlib -> dep -> simpler code. Keep exact spec, exported symbol, flag, and schema names. Skip comments/docstrings/logging except 1-line invariant/security notes; keep routine replies <=3 lines. Never cut validation, auth, escaping, bounds, error handling, or accessibility; never add 'think tersely' prompts.",
    "- **Subagents & quota**: Stop on `absent:*`/`_meta.budget_warning`. Spawn parallel `research` subagents (`path:line`). To keep standard quota usage without `--agent`, place instructions in rules (`AGENTS.md` / `GEMINI.md`) or skills instead.",
)


def render_rules(profile_name: str = "standard", *, host: str = "agents") -> str:
    """Render concise canonical Terser rules for a target coding-agent host."""
    prof = get_profile(profile_name)
    lines = ["## Terser Policy", ""]
    if prof["name"] == "lean":
        lines.extend(f"- {r}" for r in prof["rules"])
    else:
        lines.extend(_BODY_LINES)
    content = "\n".join(lines) + "\n"
    if host == "cursor":
        return "---\ndescription: Terser token-saving and symbol-first rules\nalwaysApply: true\n---\n\n" + content
    return content


HOST_TARGETS: dict[str, str] = {
    "agents": "AGENTS.md",
    "gemini": "GEMINI.md",
    "cursor": ".cursor/rules/terser.mdc",
    "windsurf": ".windsurfrules",
    "cline": ".clinerules",
    "copilot": ".github/copilot-instructions.md",
    "kiro": ".kiro/steering/terser.md",
}


def write_rules(out_dir: Path, *, profile: str = "standard", hosts: list[str] | None = None) -> list[Path]:
    selected = hosts or list(HOST_TARGETS)
    written: list[Path] = []
    for host in selected:
        rel = HOST_TARGETS.get(host)
        if not rel:
            continue
        dest = out_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(render_rules(profile, host=host), encoding="utf-8")
        written.append(dest)
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate multi-host Terser rules from a single source.")
    ap.add_argument("--out", default=str(ROOT / "rules"), help="Output root directory")
    ap.add_argument("--profile", default="standard", choices=("standard", "lean"))
    ap.add_argument("--hosts", nargs="*", default=list(HOST_TARGETS))
    args = ap.parse_args(argv)
    written = write_rules(Path(args.out), profile=args.profile, hosts=args.hosts)
    for p in written:
        print(p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
