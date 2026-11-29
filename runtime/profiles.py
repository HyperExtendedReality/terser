"""Single-source profile table unifying instructions, eager tools, skills, and hook verbosity."""
from __future__ import annotations

from typing import Any

PROFILES: dict[str, dict[str, Any]] = {
    "standard": {
        "name": "standard",
        "hook_verbosity": "standard",
        "eager_tools": (
            "menu",
            "route",
            "order",
            "index_folder",
            "search_symbols",
            "get_symbol_source",
        ),
        "skills": (
            "terser",
            "terser-index",
            "terser-routing",
            "terser-tune",
        ),
        "rules": (
            "Symbol-first: use `terser-index` (`order`/`route`: `search_symbols`, `get_symbol_source`, `assemble_task_context`) before full reads.",
            "Batch independent reads, searches, and edits in one turn to minimize round-trips ($N$).",
            "Never cut validation, auth, escaping, bounds, or error handling; never add 'think tersely' prompts.",
            "To keep standard quota usage without --agent, place instructions in rules (`AGENTS.md` / `GEMINI.md`) or skills instead.",
        ),
    },
    "lean": {
        "name": "lean",
        "hook_verbosity": "lean",
        "eager_tools": (
            "order",
            "route",
            "search_symbols",
            "get_symbol_source",
        ),
        "skills": (
            "terser-index",
        ),
        "rules": (
            "Batch searches/reads/edits in one turn; use `order(assemble_task_context)` or `search_symbols` first.",
            "Keep replies <=3 lines for routine confirmations; preserve all safety/validation invariants.",
            "To keep standard quota usage without --agent, place instructions in rules (`AGENTS.md` / `GEMINI.md`) or skills instead.",
        ),
    },
}


def get_profile(name: str | None = None) -> dict[str, Any]:
    key = (name or "standard").strip().lower()
    return dict(PROFILES.get(key, PROFILES["standard"]))
