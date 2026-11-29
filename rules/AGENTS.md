## Terser Policy

- **Symbol-first & fewer turns**: Use `terser-index` (`order`/`route`: `search_symbols`, `get_symbol_source`, `assemble_task_context`) and batch searches/reads/edits in one turn.
- **Targeted reads & CLI**: Use line ranges (`StartLine`/`EndLine` or `offset`/`limit`), scope CLI (`--stat`, `--max-count`), query archives via `order(action="search_sandbox", args={"archive_id": "<id>", "query": "<terms>"})` (or `terse query <id> "<terms>"`).
- **Pragmatic minimalism**: Needed -> repo -> stdlib -> dep -> simpler code. Never cut validation, error handling, security, or accessibility; never add 'think tersely' prompts.
- **Subagents & quota**: Stop on `absent:*`/`_meta.budget_warning`. Spawn parallel `research` subagents (`path:line`). To keep standard quota usage without `--agent`, place instructions in rules (`AGENTS.md` / `GEMINI.md`) or skills instead.
