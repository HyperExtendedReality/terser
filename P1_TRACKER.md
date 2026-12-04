# P1 implementation tracker

Goal: implement everything under the P1 headings in
`C:\Dev\Plugins\terser\TOKEN_SAVINGS_IMPROVEMENTS.md`.

Work order: locally implementable and testable items first; provider-SDK
items last (they need API access and adapters with fallbacks).

## A. Programmatic MCP workflows and retrieval

- [ ] A1 Programmatic broker: call multiple configured MCP tools from one
      authorized program; branch, paginate, filter, join, aggregate locally;
      bounded concurrency, output budgets, structured errors, timeouts,
      cancellation, provenance/audit. Per-operation authorization.
      Files: new `runtime/mcp_broker.py` (or extend `runtime/code_mode.py`).
- [ ] A2 Isolation backend for untrusted generated programs: capability-scoped
      execution with OS-enforced limits, or documented fail-closed trusted
      local mode. Adversarial tests.
- [x] A3 (partial) Bounded local transforms: `runtime/mcp_transforms.py`
      (filter/projection/pagination/count + recovery tests + input bounds).
      Remaining: broker-integrated validation.
- [ ] A4 Catalog search beyond top-level keywords: nested-schema and
      annotation indexing (partially present via `_param_terms`),
      phrase/identifier matching (present), task-oriented synonyms
      (`_expand_terms`), optional semantic ranking, miss->discover path.
      Verify coverage and add regression tests.
- [ ] A5 Compact structured catalog queries: readOnly/destructive/argument
      filters + structured format exist; verify annotation/nested-argument
      and server identity projection without full definitions.
- [ ] A6 Adaptive retrieval evidence: ranking cache keyed by generation
      exists; add measured benchmark (selection quality, schema tokens,
      latency, memory) before any semantic ranking.
- [ ] A7 Scoped intermediate-value handles for broker workflows: opaque
      short-lived handles bound to session/tool/destination, expiry,
      revocation, replay/exfiltration tests.

## B. Provider-specific integrations (need SDK adapter + fallbacks)

- [ ] B1 Gemini native deferred tool retrieval (Interactions API adapter,
      `tool_search`, `defer_loading`).
- [ ] B2 Gemini request-prefix and cache planning.
- [ ] B3 Gemini native file slicing (upload/reference helpers).
- [ ] B4 Gemini interaction lifecycle (`previous_interaction_id`, signed
      steps, follow-ups, retries).
- [ ] B5 Anthropic native tool search + programmatic calling.
- [ ] B6 Anthropic prompt-cache planning.
- [ ] B7 Codex SDK integration example/adapter + usage verification.
- [ ] B8 Claude Managed Agents compatibility investigation (doc + spike).

## C. Sibling-derived P1: retrieval, context and indexing

- [x] C1 (partial) Multi-archive search with provenance (workspace/session/
      source filters, invalidating cursors, CLI). Remaining: legacy
      provenance + host authorization validation.
- [ ] C2 Batch command workflow (bounded argv execution, per-command
      status + archive provenance, timeouts, selective retrieval).
- [ ] C3 Hybrid memory retrieval evaluation (optional vector/lexical).
- [ ] C4 Cross-repo contract evidence beyond literal HTTP (gRPC/GraphQL/
      OpenAPI investigation).
- [x] C5 (partial) Parser-config fingerprints + rebuild on change.
      Remaining: same-version grammar replacement, concurrency checks.
- [ ] C5b (P2-adjacent) visual context experiment: evidence-gated only.

## D. Evaluation / cost P1/P2

- [ ] D1 Held-out compaction/resume replay eval.
- [x] D2 (partial) Batching metadata + latency distributions.
      Remaining: cohort matching, agent denominators, cache-price
      sensitivity.
- [ ] D3 Evidence-quality labels in analytics/hud (measured vs estimated
      vs unavailable, pricing version, partial totals).
- [ ] D4 Longitudinal local optimization advice (samples-gated).
- [ ] D5 Cost per successful task + repeated context measurement.

## Progress log

- 2026-12-03 cycle 1: created this tracker; surveyed `runtime/mcp_deferred.py`
  ranking/search (nested-schema and annotation indexing already present in
  `_param_terms`; phrase boost in `ranked_names`). Next: A4 verification
  tests, then A1 broker.

- 2026-12-03 cycle 4: Kiro host support merged (`runtime/host_install.py`
  `merge_kiro_mcp`/`install_kiro`/`uninstall_kiro`/doctor, `scripts/install.py
  --kiro`, `tests/test_kiro_host.py` 4 OK). A1 broker started:
  `runtime/mcp_workflow.py` (spec validation, `$from` reference resolution,
  step projection/transform, catalog membership check) with
  `tests/test_mcp_workflow.py` 6 OK. Next: proxy-side sequential executor +
  `terser_workflow` tool schema, per-step authorization, timeout/cancel.

- 2026-12-03 cycle 5: A1 executor landed. `terser_workflow` tool (schema in
  `runtime/mcp_deferred.py`), `_Workflow` state + start/run/respond/finish/
  watch/cancel in `runtime/mcp_proxy.py`, `ids_from_spec`/`final_result` in
  `runtime/mcp_workflow.py`. Per-step upstream calls keep catalog membership
  and wrapper approval; catalog change mid-run aborts; timeout + client
  cancellation + structured abort with per-step audit line. Tests:
  `tests/test_workflow_executor.py` 5 OK; proxy/deferred suites green.
  Remaining A1: concurrency limits (currently sequential), docs, HELP entry.

- 2026-12-03 cycle 6: A7 handle store landed in `runtime/mcp_workflow.py`
  (create/peek/resolve/revoke/sweep; single-use, TTL 300s, dest-tool
  binding, 64-cap, `$handle` refs in step arguments resolved in-process).
  `tests/test_workflow_handles.py` 8 OK; combined 14 OK. Next: proxy wiring
  (`outputHandle` step flag, `$handle` in terser_tool_call, return carries
  the id), then A5/A6 evaluation.

- 2026-12-03 cycle 7: A7 wired end to end. Workflow steps accept
  `outputHandle` (value stored as scoped handle; only the id + expiry in
  the reply), `terser_tool_call` resolves `{"$handle": id}` argument values
  in-process bound to the called tool (single use, fails closed), `$from`
  cannot leak a handle output, schema updated. 22 workflow/handle tests OK.
  A7 remaining: docs + exfiltration/regression notes (tests cover replay,
  unknown id, secret-absence in replies).

- 2026-12-03 cycle 8-9: intent-shaped ranking landed (`_intent_multiplier`
  in `runtime/mcp_deferred.py`): read-queries drop declared-destructive and
  write-named tools, write-queries drop readOnly tools, mixed/verbless
  queries untouched. Benchmark evidence: `scripts/benchmark_tool_retrieval.py`
  avoid-selected 2 -> 0, recall@5 1.0, hydration 6/6. Tests:
  `tests/test_intent_shaping.py` 5 OK. Also ported `tests/test_repo_atlas.py`
  to unittest (pytest was never installed) and fixed real sqlite leaks in
  `runtime/repo_atlas.py` (unclosed connections; `_atlas_conn` now commits
  and closes; read-only index connections closed). Full suite: 570 tests OK.
  terser-index MCP card applied for Kiro (user confirmed).

- 2026-12-03 cycle 10: documented the new surface:
  `docs/programmatic-workflows.md` (workflow semantics, per-step
  authorization, handles, Kiro install). A1/A7 documented; next: D3
  (evidence-quality labels in analytics/hud) or C2 (batch command
  workflow).

- 2026-12-03 cycle 12: D3 evidence labels in `billed_cost_breakdown`
  (`runtime/analytics.py`): usage_source/token_counts_are
  (provider-reported vs locally-estimated), pricing_verified
  (2026-11-28) + pricing_source, priced vs unpriced components,
  `input_excludes_cache_reads` (verified for claude-style usage,
  unverified otherwise), missing-rates semantics, partial totals.
  `tests/test_cost_evidence_labels.py` 6 OK. Remaining D3: surface the
  labels in the HUD render; unpriced debits/credits aggregation.

- 2026-12-03 cycle 13: D3 HUD surface: `runtime/hud.py` session feed now
  carries `cost_evidence` (usage source, pricing verified/source, priced vs
  unpriced components, input-cache semantics), `cost_partial` when cost is
  unknown, and savings dollars carry `saved_usd_basis` +
  `saved_usd_quality` (estimated/unpriced). `tests/test_hud_cost_evidence.py`
  3 OK; test_hud 8 OK. D3 done (analytics + HUD + tests).
