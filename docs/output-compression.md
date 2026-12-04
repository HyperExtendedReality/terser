# Output compression extensions

Modules: `runtime/filter_pipeline.py`, `runtime/filter_handlers.py`, `runtime/filter_transforms.py`,
`runtime/filter_budget.py`, plus additions to `user_filters.py`, `compression_verifier.py`,
`grep_search.py` and `output_compressor.py`. Everything below is off or fail-open unless stated.

## Project filter trust gate
`<workspace>/.terser/command-filters.toml` is ignored until its SHA-256 is approved:
`terser filters trust` (interactive: shows a diff against the last approved copy; refuses without a TTY
unless the human passes `--yes`), `terser filters untrust|status|diff|selftest|explain <command>`.
Any change re-quarantines the file; symlinked files (or a linked `.terser` directory) are never loaded
or trusted. User-level `~/.terser/command-filters.toml` is not gated. Approvals live in
`~/.terser/trusted-filters.json`.

## Declarative pipeline keys
`replace = [{pattern, with}]`, `match_output = [{pattern, message, unless}]`, `head_lines`, `tail_lines`,
`max_lines`, `truncate_lines_at`, `on_empty`, inline `[[filter.tests]]` (`input`, `expected`).
Never short-circuits on a nonzero exit or any error/warning line; replace/truncate skip signal lines;
cuts keep signal lines. Regexes: length cap, nested-quantifier/backreference screen, bounded line prefix,
work budget; Rust kernel used first when present. Pipeline keys need `tomllib` (Python 3.11+).
`terser filters explain <cmd>` reports which filter matched and rejected rules.

## New handlers
kubectl describe/apply, helm install/upgrade/status/repo update, gh pr|issue|run list, pr checks, pr/issue
view, make, golangci-lint, `curl -i`, psql tables, aws `--output table` / `s3 ls`. Fixtures in
`tests/fixtures/handlers/` (authored in the shape of real tool output, not captured from live clusters);
`tests/test_handlers_extra.py` asserts a minimum measured saving per handler (14%-93% on the fixtures).
Failures, warnings and exit codes are untouched.

## Opt-in lossy passes (archive-first, labelled)
- `log_dedupe` / `TERSER_LOG_DEDUPE=1`: normalized non-adjacent dedupe, 200-line gate.
- `json_view` = `structure` | `project` / `TERSER_JSON_VIEW`: keys-only view, or exact-name bookkeeping
  projection (pagination/id/token keys protected).

## Verification
`compression_verifier.verify_critical_tokens`: hashes/UUIDs/key=value on signal lines and labelled counts on
signal/summary lines must survive or an archive reference must be present; otherwise `compress_output`
returns the less lossy variant (`stats["token_verify"] = "fallback"`). `token_passthrough_stats()` reports
the fallback rate. The Python reference is the gate (the native `verify_tokens_survive` is stricter).

## Budgets, throttling, ordering (default off)
- `inline_budget_bytes` (int or `{host: bytes}`) / `TERSER_INLINE_BUDGET_BYTES`, `inline_budget_overhead_bytes`:
  `fit_inline_budget` keeps signal lines, the final status line and the recovery reference, UTF-8 safe.
  Real per-host thresholds are unmeasured here.
- `grep_search`: one zero-match glob retry (`a|b`, bare words, backslashes) flagged as `glob_corrected`;
  opt out with `glob_recovery=false` / `TERSER_GLOB_RECOVERY=0`. Repeat throttling (`search_throttle` /
  `TERSER_SEARCH_THROTTLE=1`, needs `session_id`) shrinks identical repeated results, points to
  `code_search_batch`, and `full_output=true` bypasses it.
- `filter_budget.reorder_litm`: lost-in-the-middle ordering of independent sections with provenance labels
  and `assign_arm` for A/B; unproven benefit, no caller enables it.
