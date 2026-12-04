# Hook lifecycle (Terser)

All state lives under `~/.terser` (or `TERSER_HOME`); everything fails open. Modules: `runtime/hook_*.py`, `runtime/waste_detectors.py`.

| Area | Module | Notes |
|---|---|---|
| Per-event budget, skipped-work report, raw-output reason counters | `hook_budget.py` | Cooperative only: never interrupts a running step or durable write. Defaults 6s tool events / 9s others (`hook_budget_s` cfg, `TERSER_HOOK_BUDGET_S`, `0` disables). Reports: `hook-budget.json` (skipped steps) and `hook-raw-reasons.json` (opportunity, not savings). `deadline_skip` is counted in raw reasons for outputs and in the budget file for steps; do not add them. |
| Context-pressure gating | `hook_pressure.py` | Classes essential / token_saving / informational. Informational shed at fill >= 0.75 (`pressure_shed_fill`), token-saving at >= 0.95; unknown fill sheds nothing; loop-guard redirects, recovery pointers and safety text are essential. |
| Lost bets | `hook_lostbet.py` | Quick re-run (300s, `lost_bet_window_s`) of a command whose output was replaced is served raw; an edit in between counts as progress; cleared on PreCompact/clear/startup. `lost_bet_backoff: false` disables. Fingerprints only, no command text. |
| Replacement verification | `hook_verify.py` | Pending record on each `updatedToolOutput`, bounded transcript-tail read at the next prompt, per host/version honored rate (`None` = unknown), doctor rows via `doctor_checks()`. Only the Claude JSONL `tool_result` shape is implemented; other hosts report `unverified`. |
| Recovery bypass | `unified_hook._is_archive_recovery`, `_is_archive_file` | `terse expand|query`, `expand_sandbox`/`search_sandbox`, and Reads of archive files skip dedup, rewriting, lost-bet and elision. |
| Dedup safety | `read_funnel.py` | `read_dedup: false` / `TERSER_READ_DEDUP=0`, per-call `request_bypass()`, reference lifetime `read_dedup_ttl_s` (7200), startup/compact/clear invalidation, unreadable MCP archives are never referenced, outline back-off per extension, repeat throttle (`read_throttle_after`, points to `code_search_batch`). |
| Nudge follow-through | `hook_nudges.py` | Non-causal: whether the same tool signature repeats in the next 3 tool events. `nudge_autotune: true` lets callers mute persistently repeated kinds. |
| Media advisory | `hook_media.py` | Once per file, never a block (`media_advisory`, `media_advisory_bytes`). Delivered as PreToolUse `additionalContext`; host cost/support unverified. |
| Subagent briefs | `hook_subagent.py` | Skip for tool-less/browser types or payload tool lists without Read/Bash/MCP; read-only variant for guide-style agents; unknown types get the full brief. |
| File-scoped memory | `hook_filectx.py` | Uses `runtime.memory.file_context`; skipped unless the preview is small and < 25% of the file size; per session/file/revision dedupe. |
| Memory ranking | `hook_memrank.py`, `session_brief._load_memory` | `memory_rank: true`; use-only reinforcement (`record_use`), FIFO-bounded; `evaluate()` for held-out replay. The "memory used" signal is not wired. |
| Pins | `hook_pins.py` | `pin_redelivery: true`; typed `@terser pin` session pins; re-sent after compaction / every `pin_redeliver_every` prompts. Adherence benefit unmeasured. |
| Compaction lines | `session_brief.truncate_with_marker` | Cut lines end `...[orig N chars ref:<id>]`; full redacted text recoverable via `recover_line`. |
| Waste detectors | `waste_detectors.py` | Advisory; minimum samples; labelled estimates. `analytics.coach` must call `run_all`. |
| Lifecycle diagnostics | `hook_lifecycle_diag.py` | Configured events and vendored entry points; "configured" is not "invoked". |
