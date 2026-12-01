## Terser Policy

- Use `terser-index` for symbols, `route(task)` or `menu(query)` for actions. Batch independent calls. Edit each file once when practical.
- Read exact lines or fields (`code_query`). Use `search_sandbox` for omitted output. Never cut off failing lines.
- Run the narrowest relevant test first. Avoid rerunning passing tests. Check the final diff. Keep routine replies <=3 lines.
- **Pragmatic minimalism**. Reuse repo code and stdlib. Keep exact spec and public contracts. Never cut validation, error handling, security, or accessibility. Preserve auth, escaping, and bounds. Never add 'think tersely' prompts.
- Respect `absent:*` and `_meta.budget_warning`. To keep standard quota usage without --agent, use rules or skills. Request `path:line` evidence from subagents.
