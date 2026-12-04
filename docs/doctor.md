# terse doctor and installer safety

## Doctor rows
`terse doctor` distinguishes configuration from verified behavior. Added rows: HUD checklist (claude), hook honored-rate summary (`runtime/hook_verify.py`), MCP policy summary (`mcp_policy.describe`), and a savings-basis note (measured provider usage vs labelled estimates; archived output recoverable only while its archive entry exists). Rows from other modules (`mcp_catalog_select.select_mode` selected path and fallback reasons, `waste_detectors`, `accounting_report`, `network_inventory`) appear only when those modules/functions exist and are skipped silently otherwise.

## Installer safety (`runtime/install_safety.py`)
Preflight (Python version, writable target, refuses malformed or non-object JSON), exclusive install lock (stale after 10 minutes), staged validated writes with rollback of changed and newly created files, ownership records (`~/.terser/install-ownership.json`: path, sha256, version) so modified files are detectable, and an opt-in update check (`update_check` config; no network unless enabled and a fetcher is supplied). Wired into `install_cursor`; other hosts still use their existing merge logic, which already preserves unrelated entries.

## Instruction-file audit
`terse audit-config` adds `SCOPE OVERLAP` findings (root `AGENTS.md`+`CLAUDE.md`, nested `AGENTS.md` inside another scoped folder) on top of existing path, symbol (with similar-name hints), repeated-text and per-file token checks. All advisory; nothing is rewritten.

## Host capability matrix (verified offline only)
| Host | Installer | Hook delivery | Notes |
|---|---|---|---|
| Claude Code | plugin install | unverified by doctor (config + isolated probe) | HUD needs desktop mods |
| Codex | `--codex` | `codex_doctor` trust/MCP checks | PostToolUse cannot replace output |
| Antigravity | `--antigravity` | `--doctor` smoke | |
| Cursor | `--cursor` (transactional) | config match + probe | |
| OpenCode | `--opencode` | plugin file match + probe | MCP entry printed, not written |
| Kiro | `--kiro` | MCP only | |
| Copilot CLI / VS Code, Pi | none | n/a | doc-only: interfaces not verifiable offline; no stub added |
