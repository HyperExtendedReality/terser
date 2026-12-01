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
    "- Use `terser-index` for symbols, `route(task)` or `menu(query)` for actions. Batch independent calls. Edit each file once when practical.",
    "- Read exact lines or fields (`code_query`). Use `search_sandbox` for omitted output. Never cut off failing lines.",
    "- Run the narrowest relevant test first. Avoid rerunning passing tests. Check the final diff. Keep routine replies <=3 lines.",
    "- **Pragmatic minimalism**. Reuse repo code and stdlib. Keep exact spec and public contracts. Never cut validation, error handling, security, or accessibility. Preserve auth, escaping, and bounds. Never add 'think tersely' prompts.",
    "- Respect `absent:*` and `_meta.budget_warning`. To keep standard quota usage without --agent, use rules or skills. Request `path:line` evidence from subagents.",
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
