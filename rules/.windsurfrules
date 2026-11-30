## Terser Policy

- **Symbol-first & fewer turns**: Use `terser-index` (`order`/`route`: `search_symbols`, `get_symbol_source`, `assemble_task_context`) and batch searches/reads/edits in one turn. One edit call per file; write new files once.
- **Verify once & stop**: Run the narrowest relevant test first, then the full suite once at the end; never re-run passing tests. Do a mental diff-vs-requirements check before replying instead of an extra read call.
- **Targeted reads & CLI**: Use line ranges (`StartLine`/`EndLine` or `offset`/`limit`), scope CLI (`--stat`, `--max-count`), never cut off failing lines, and query archives via `order(action="search_sandbox", args={"archive_id": "<id>", "query": "<terms>"})` (or `terse query <id> "<terms>"`).
- **Pragmatic minimalism & contracts**: Needed -> repo -> stdlib -> dep -> simpler code. Keep exact spec, exported symbol, flag, and schema names. Skip comments/docstrings/logging except 1-line invariant/security notes; keep routine replies <=3 lines. Never cut validation, auth, escaping, bounds, error handling, or accessibility; never add 'think tersely' prompts.
- **Subagents & quota**: Stop on `absent:*`/`_meta.budget_warning`. Spawn parallel `research` subagents (`path:line`). To keep standard quota usage without `--agent`, place instructions in rules (`AGENTS.md` / `GEMINI.md`) or skills instead.
