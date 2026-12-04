# MCP proxy: authorization, catalog search, transforms, mode selection

Owner: deferred MCP proxy (`runtime/mcp_deferred.py`, `mcp_proxy.py`, `mcp_policy.py`, `mcp_transforms.py`, `mcp_workflow.py`, `mcp_catalog_*.py`).

## Per-tool authorization (`runtime/mcp_policy.py`)

`authorize(server, tool, args, annotations) -> Decision(action allow|deny|ask, reason, rule, fallback)`.
The deferred wrapper tools are approved by the host as a unit, so every upstream call made through
`terser_tool_call` and each `terser_workflow` step is checked against the **current** catalog's annotations.
`ask` cannot be answered by the proxy: it refuses and points to `expose_individually` (run the server in
eager mode so the host's own per-tool approval applies). Configure with `TERSER_MCP_POLICY`
(`off|rules|annotations|strict`) and/or `TERSER_MCP_POLICY_FILE` (JSON `{mode, rules:[{server,tool,args,decision,reason}]}`,
globs; deny > ask > allow; invalid file fails closed). `TERSER_MCP_SERVER_NAME` sets the server identity.
When nothing is configured the proxy keeps the legacy behavior (wrapper-level approval only) and
`mcp_catalog_mode.diagnostics` reports that; it is never claimed to be per-tool approval.
Eager mode is not gated (the host approves each tool). Annotations are untrusted hints.

## Catalog search

Identifier-aware (camelCase, acronyms, snake/kebab), nested-schema and annotation terms, phrase and
joined-identifier bonuses, more synonyms, stable ordering with cursors (scope includes the new filters),
structured filters `readOnly`, `destructive`, `idempotent`, `openWorld`, `argument` (nested path), `server`
(`_meta.server` or name prefix). Structured rows are summaries (name, short description, argument paths,
`required`, annotations, `server`); exact schemas come only from `tool`/`tools` and are byte-for-byte the
upstream declaration. A miss returns `didYouMean` and namespaces. Rankings and the term index are cached per catalog
generation (declaration hash including annotations), bounded, and invalidated on any change; see
`mcp_deferred.cache_info()`. `runtime.native_kernels.split_identifier` is used when present.

## Transforms

`transform`: filter (`equals` or `op` eq/ne/in/gt/gte/lt/lte/contains/startswith/exists), sort, aggregate
(sum/min/max/avg/distinct/count_by), count, offset/limit, fields; at most 10000 rows, 1000 groups. Any invalid
option or type mismatch fails as a unit and the original response is returned (recoverable archive otherwise).

## Mode selection and cost

`mcp_catalog_mode.select_mode(capabilities)` -> `native | deferred-proxy | eager` with `fallbacks`,
`per_tool_approval`, `unknown_capabilities`; `diagnostics()` is for `doctor`. Unknown capabilities are never assumed.
`mcp_catalog_tokens.declaration_cost()` estimates static declaration tokens (labelled estimate).
`mcp_catalog_eval.evaluate()` computes recall@k/precision@k, hydration fidelity and deny-rule prevention
over a labeled catalog. Not verified here: real hosts, provider-native retrieval, live upstream servers.

## Automatic exposure selection (`--auto-tools`)
`terse mcp-proxy --auto-tools -- <cmd>` picks the exposure mode at startup with
`mcp_catalog_mode.select_mode`: deferred discovery only when the user explicitly accepted wrapper-level approval
(`TERSER_MCP_ACCEPT_WRAPPER_APPROVAL=1`); otherwise (and on any selection error) tools are exposed individually
so host per-tool approval is never silently replaced. The chosen mode and reason are written to stderr, and
`terse doctor` shows the same selection (`MCP path`) with fallback reasons and unknown capabilities. Native
provider retrieval is chosen only by Terser-owned clients with a known capability (`Provider path`). Without
`--auto-tools` the explicit flags (`--defer-tools`, `--eager-tools`) behave as before.
