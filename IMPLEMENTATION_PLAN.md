# Terser Improvement Implementation Plan

Master roadmap consolidating improvements from sibling repositories (`agy-fast`, `context-mode`, `gortex`, `jcodemunch-mcp`, `MemOS`, `nonhuman`, `pxpipe`, `sqz`, `token-optimizer`, and `TokenEconomizer`) into `terser`.

---

## Step 0: Baseline Verification

- [x] Run `python -m unittest discover -s tests` (319 tests OK, 1 skipped)
- [x] Run `cargo test --manifest-path native/terser-fast/Cargo.toml` (29 passed)
- [x] Run `python scripts/benchmark.py --check` (94.5% pooled savings, no regressions)

---

## Phase 1: Wire Already-Vendored `TokenEconomizer` Modules & Upgrade Loop/Cost Core

### 1.1 Per-Turn LoopGuard + Thrash Guard
- [x] Add `loop_guard_mode` (`"terser" | "economizer" | "hybrid"`, default `"hybrid"`) and `TERSER_LOOP_GUARD_MODE` in `runtime/config.py`.
- [x] Add **burn nudge** (`>=3` consecutive failures of normalized command with distinct outputs) and **heredoc repeat nudge** (`>=8` runs of inline heredoc `>=300` chars) to `runtime/loop_guard.py`.
- [x] Add `record_economizer_turn_event(...)` adapter in `runtime/loop_guard.py` integrating `vendor/tokeneconomizer/loopguard/` + `hookqueue.py` (fail-open).
- [x] Wire `record_economizer_turn_event` into `UserPromptSubmit`, `PostToolUse`, and `PostToolUseFailure` in `runtime/unified_hook.py`.

### 1.2 Cache-Aware Exact Model Pricing
- [x] Integrate `vendor/tokeneconomizer/pricing.py` into `api_rates()` in `runtime/model_catalog.py` (5-min `1.25x` vs 1-hr `2.0x` cache writes, model-specific cache-read discounts `0.10x`/`0.05x`/`0.025x`, and `"unpriced": True` for unknown models).
- [x] Use exact cache-write / cache-read multipliers in `runtime/analytics.py`.

### 1.3 `SessionStart` Controller Notices & CLI/Trace Forwarding
- [x] Add `_load_te_notices(workspace)` in `runtime/session_brief.py` surfacing pending `toolprune` proposals, newly pruned tools, and promoted micro-skills in the dynamic tail.
- [x] Forward `probe` to `te_cli.main` in `runtime/cli.py` and add fallback trace discovery via `vendor/tokeneconomizer/trace/` in `runtime/analytics.py`.
- [x] Phase 1 verification (`unittest`, `cargo test`, `benchmark.py --check`).

---

## Phase 2: Hook Latency, SQLite Spooling, Windows & Antigravity Hardening

### 2.1 Non-Blocking SQLite Hook Spooling
- [x] Add `configure_hook_writer()` (`PRAGMA busy_timeout = 250`), `spool_write()`, and `drain_spool()` (`.tmp` -> `.json`, `.claim` 30s stale takeover) in `runtime/sqlite_store.py`.
- [x] Spool locked hook archive writes to `<TERSER_HOME>/pending/sandbox/` and drain on next lock acquisition in `runtime/context_sandbox.py`.

### 2.2 Antigravity Hardening
- [x] Create `runtime/host_compat.py` with host/semver parsing, `strip_schema_for_minimal_compat()`, `detect_corrupted_mcp_args()` circuit breaker, and `modelhint` read/write (`12h` TTL).
- [x] Wire `detect_corrupted_mcp_args`, `--schema-compat=minimal`, lazy `roots/list` skip, and `modelhint` into `runtime/index_mcp.py`.
- [x] Make `_read_stdin_json()` in `runtime/unified_hook.py` return on first complete JSON object; write `modelhint` on `SessionStart`.
- [x] Harden `runtime/workspace_snapshot.py` (`--no-optional-locks`, `core.fsmonitor=false`, `gpg.program=false`, `diff.external=`, 800 ms timeout, nested/monorepo-relative paths, 1,500 B cap).
- [x] Add `terse index <action> [--json | --stdin]` swarm CLI bridge in `runtime/cli.py`.

### 2.3 Windows PowerShell Unwrapping, Encoding, Shell Scanner & Re-Fetch Guard
- [x] Add `unwrap_trivial_powershell()` and `decode_windows_output()` (UTF-8 -> `chcp.com` per-line fallback) in `runtime/code_mode.py`.
- [x] Upgrade `runtime/shell_safety.py` to split pipelines (`|`, `&&`, `||`, `;`) and validate every stage while rejecting subshells/glued operators.
- [x] Upgrade `_wrap_command_for_compression()` in `runtime/unified_hook.py` to hoist `cd DIR &&`, refuse stateful builtins/REPLs, and preserve exit codes via `__TERSER_EXIT_%d__`.
- [x] Add PreToolUse MCP Re-Fetch Guard (`mcp_refetch_guard`) in `runtime/unified_hook.py`.
- [x] Phase 2 verification (`unittest`, `cargo test`, `benchmark.py --check`).

---

## Phase 3: Output Budgeting, Spill Prevention, Noise Filtering & Safety Verifier

### 3.1 Host-Aware Inline Spill Ceilings & Water-Filling Allocator
- [x] Add host-aware inline UTF-8 byte caps (`antigravity`: `8_800`, `claude`: `40_000`) + `compute_water_fill_budgets()` + `truncate_head_tail_utf8(..., head_ratio=0.38)` in `runtime/output_compressor.py`.
- [x] Mirror UTF-8 byte cap and 38/62 head-tail folding in `native/terser-fast/src/compress.rs`.

### 3.2 Terminal & Log Noise Filters
- [x] Upgrade `strip_ansi_and_progress()` (`\r` overwrite resolution, `\x1b[2K`/`\x1b[0K` line-erase, OSC 8 hyperlink label preservation).
- [x] Add `strip_benign_zero_counts()`, Pino/Bunyan info-log filter, Maven/Node `ExperimentalWarning` filter, 8-language error markers, and `<persisted-output>` length ceiling invariant in `runtime/output_compressor.py`.

### 3.3 Zero-LLM Statistical `shapeDigest` (JSON Outliers + Drain Log Miner)
- [x] Add `shape_digest_json()` (JSON arrays `>=20` objects) and `drain_log_digest()` (Drain-style `<*>` template clustering) in `runtime/smart_crusher.py` / `runtime/output_compressor.py`.

### 3.4 Post-Compression Verifier & Verbatim Factsheet
- [x] Create `runtime/compression_verifier.py` (`verify_compression`, `drops_error_lines`, `drops_protected_lines` fallback gate).
- [x] Create `runtime/factsheet.py` (ReDoS-safe `extract_factsheet` capturing UUIDs, hex SHAs, paths, flags, `KEY=val`, URLs, counts).
- [x] Phase 3 verification (`unittest`, `cargo test`, `benchmark.py --check`).

---

## Phase 4: Compact Wire Format (`#MUNCH/1` / `GCX1` / `TOON`) & Schema Stripping

### 4.1 Wire Format Encoder
- [x] Create `runtime/wire_format.py` implementing `#MUNCH/1` (`encode_munch`/`decode_munch`, `@N`/`$N` interning, 15% savings gate) and `GCX1` (`encode_gcx1`/`decode_gcx1`).
- [x] Wire `format="auto" | "munch" | "gcx1" | "json"` into `runtime/index_mcp.py`.

### 4.2 `TOON:` Lossless Tabular JSON Encoder
- [x] Implement `encode_toon()` in `runtime/smart_crusher.py`.

### 4.3 Structure-Aware JSON Schema Stripping
- [x] Upgrade `_slim_schema()` and `_strip_param_descriptions()` in `runtime/mcp_proxy.py` to preserve user property keys named `description`, `$schema`, and `prefixItems`.
- [x] Phase 4 verification (`unittest`, `cargo test`, `benchmark.py --check`).

---

## Phase 5: Code Index, Retrieval Calibration, Session Dedup & Symbol Pruning

### 5.1 Keystone-Protected Entropy Pruning & AST Salience Truncation
- [x] Create `runtime/entropy_prune.py` implementing `entropy_prune()` and `salience_truncate()`.
- [x] Wire budget-triggered pruning (`raw=true` opt-out) into `runtime/index_mcp.py` (`get_symbol_source`, `assemble_task_context`).

### 5.2 Session Symbol Dedup + `SliceHit` + SimHash Delta
- [x] Add `_SESSION_SYMBOL_DEDUP` in `runtime/index_mcp.py` (1-line unchanged stubs, invalidated on edit).
- [x] Add `SliceHit` (`§ref:<hash>:L<start>-<end>§`) and 64-bit SimHash near-duplicate delta in `runtime/read_funnel.py` + `SliceHit` parity in `native/terser-fast/src/read_funnel.rs`.

### 5.3 Retrieval Calibration, Query-Shape Pinning, Honesty Verdict & Bounded Freshness
- [x] Add `detect_query_shape()`, Weighted Reciprocal Rank (`WRR`), `fused_score_ceiling()`, and calibrated `_meta.confidence` in `runtime/index_mcp.py`.
- [x] Add unified `verdict` (`ok | low_confidence | absent | degraded`) refusing `absent` when truncated/size-withheld, plus `refresh_on_read()` (30 s cooldown, 2 s budget, `<=50` dirty files) and dual-clock `parse_budget`.

### 5.4 Precomputed Depth-3 Reachability, `winnow_symbols` & Archive Upgrades
- [x] Precompute depth-3 reachability (`reach_d1`/`d2`/`d3` with `reach_epoch`/`reach_complete`) in `runtime/index_graph.py`.
- [x] Add `winnow_symbols` in `runtime/index_analysis.py` / `runtime/index_mcp.py`.
- [x] Add `fts5vocab` typo fallback, indent-stack `line_units`, and 2-char/CJK `LIKE` fallback in `runtime/context_sandbox.py`.
- [x] Phase 5 verification (`unittest`, `cargo test`, `benchmark.py --check`).

---

## Phase 6: Prompt-Cache Telemetry, HUD Upgrades, Compaction & Memory/Skill Hygiene

### 6.1 Prompt-Cache Miss Attribution, Provider Liveness & Holdout A/B
- [x] Add cache-miss attribution classifier, provider-observed cache liveness, and opt-in `terse holdout` A/B in `runtime/analytics.py` / `runtime/cli.py`.

### 6.2 HUD Cache-Warmth Clock & Urgent Action Ladder
- [x] Add `cache_warmth_remaining_s` and `urgent_action` in `runtime/hud.py`, `assets/hud_app.html`, and `mods/terser-hud/hooks/register.tsx`.

### 6.3 Proactive Turn-Boundary Recall, Compaction Re-Injection Advisory & `@pin` Rules
- [x] Add integer-scored compaction state selection (`STATE_BUDGET = 2048 B`), sent-once turn-boundary push recall, `compactionReinjectionAdvisory` on `SessionStart(source="compact")`, and tail-relocated `@terser pin` / `@terser unpin` rules.

### 6.4 Memory & Micro-Skill Hygiene
- [x] Add intent-gated injection skipping (`CHITCHAT`/`META`), zero-LLM `verify_skill_draft()` (tool coverage + `>=50%` evidence resonance), and capture/re-injection sanitization in `runtime/memory.py`, `runtime/session_brief.py`, and `vendor/tokeneconomizer/microskills/distiller.py`.
- [x] Phase 6 verification (`unittest`, `cargo test`, `benchmark.py --check`).

---

## Phase 7: Single-Source Profiles, Multi-Host Rules & Evidence-Based Routing/Auditing

### 7.1 Single-Source Profile Table & Multi-Host Rule Generator
- [x] Create `runtime/profiles.py`, `FAILURE_MODES.md`, and `scripts/build_rules.py` generating multi-host rule files (`AGENTS.md`, `GEMINI.md`, etc.) with turn-count ($N$) batching rules.

### 7.2 Evidence-Based `offloadable` Routing, Stale-Symbol Config Auditor & Deterministic-Script Detector
- [x] Add fail-closed `classify_offloadable(evidence)` in `runtime/task_router.py` and attach to `assemble_task_context` in `runtime/index_mcp.py`.
- [x] Upgrade `runtime/config_auditor.py` to check backticked symbols against the symbol index and detect cache-prefix breakers.
- [x] Add `find_deterministic_candidates()` in `runtime/analytics.py` + `terse audit --deterministic-candidates` in `runtime/cli.py`.
- [x] Final Phase 7 verification (`unittest`, `cargo test`, `benchmark.py --check`).
