# Provider adapters (`runtime/providers`)

Optional, offline-testable adapters for *Terser-owned* LLM clients. They do not
change Claude Code hooks, and none of them has been run against a live API.

Rules shared by every module: SDK-optional (inject `client`/`transport`; no vendor import at import time), no API keys read from the environment, no network in tests,
unknown stays `None`, estimates are labelled, and each module has an `ASSUMPTIONS`
table of provider field names/versions that **must be revalidated** against current
provider docs before real use.

Tool authorization: every executor path calls `_common.authorize_tool`: an injected
`policy` callable, else `runtime.mcp_policy.authorize` (an allow without an explicit
rule is still denied for write-capable/unannotated tools), else deny-by-default for
anything not `readOnlyHint: true`.

| Module | Backlog | Purpose |
|---|---|---|
| `capabilities` | all | Resolve native/proxy/eager per feature from overrides, client report, or model allow-list. Unknown -> proxy (`terser_tool_search`/`terser_tool_call`) or eager. |
| `gemini_interactions` | 38, 203, 41 | Native deferred tools array (full array every turn), client-side retrieval (multiple/empty searches, all steps scanned), session lifecycle (chaining, signed steps kept verbatim, retries, expiry, `store=false`, stateless fallback, turn config resent). |
| `gemini_cache` | 39, 204 | Deterministic prefix planning, volatile-value warnings, invalidation diagnosis from reported cached tokens, explicit-cache expiry. A hit is never reported as fewer input tokens. |
| `gemini_files` | 40, 205 | PDF page / sheet range / time-range validation, overlap merging, complete-file fallback, provenance, progressive skim-then-inspect planner. |
| `anthropic_messages` | 42 | Native tool search + programmatic calling request builder and response loop (container/caller state, per-tool permission, no fixed stop-reason assumption). |
| `anthropic_cache` | 43 | Breakpoint planner (configurable minimums/TTL/limit), usage normalizer, prefix-divergence explanation. |
| `openai_responses` | 209, 210 | Tool search / `allowed_callers` / approvals adapter, compaction item preservation, cache diagnostics, mode comparison aggregator. |
| `codex_sdk` | 44, 211 | MCP proxy config (dict/TOML), thread start/resume, event handling, reported usage, sandbox/approval pass-through, low-trust wrapper, configurable version checks. |
| `managed_agents` | 45, 207 | Event/usage reconcilers and webhook verification. No client. |
| `history_rounds` | 198 | Validate tool-call rounds; transform only safe results; fall back to the original list when uncertain. |

Examples: `examples/providers/*.py` (fake clients, runnable offline).

## Managed Agents feasibility (item 45)

Only the reconciliation layer is implemented. A client is deliberately not shipped:
the documented API shapes (event streams, pagination, budgets, session lifecycle) could not be
confirmed offline. Preconditions before building one: confirm event/usage schemas, webhook
signature scheme (the HMAC scheme here is an assumption; `verify_webhook` takes a custom
`signed_payload`), and pagination. Managed-service features are provider-side, not provided by local hooks.

## Capability-aware selection in doctor

`terse doctor` prints an `MCP path` row (`mcp_catalog_mode.diagnostics`: selected mode, reason, fallback reasons,
unknown capabilities) and a `Provider path` row (`capabilities.choose_tool_mode`). Doctor has no live client report,
so unknown capabilities resolve to proxy/eager, never native. Per-tool approval is never silently replaced by wrapper
approval: deferred mode needs an active `mcp_policy` or explicit opt-in.

## Host-neutral handoff and usage record (schema)

Adapters exchange plain JSON-compatible dicts; hosts may persist them. Fields not reported stay `null`.

```
usage:   {"input": int|null, "cached_input": int|null, "output": int|null,
          "basis": "provider_reported"|"estimate", "source": "<module>"}
handoff: {"provider": str, "model": str, "mode": "native"|"proxy"|"eager",
          "thread_or_interaction_id": str|null, "stateless_fallback": bool,
          "transcript": [step, ...],   // signed steps verbatim
          "usage": [usage, ...], "events": [str, ...]}
```

Cache reads lower price, not input-token counts; keep `cached_input` separate. Resumed threads/chains are not
evidence of saved tokens. This schema is a Terser convention (not a provider format); adapters' own return shapes
(`InteractionSession.transcript/usage_log/events`, `CodexSession.records`) map onto it.

## Long-running workflows

`tests/test_providers_long_running.py`: expired chain id mid-turn with stateless fallback (tool not re-run, signed
step preserved), restart from persisted transcript, expiry never retried, Codex resume and interrupted streams,
managed-agent reconnect replay and dropped streams, out-of-order cumulative usage. Archived-output retention is
covered in the archive tests.

## Sagent runtime/harness evaluation (optional, not implemented)

Treat Sagent (or any external agent harness) as a candidate host, not a dependency. Before any adapter: verify its
current hook/tool interfaces, run a matched baseline vs Terser task set, record provider-reported usage and task
outcome, and add a row to the support matrix only after live verification. No Sagent claims are made here.

## Reference demo (item 53)

The `gemini-tool-retrieval-demo` repository was inaccessible during the review. Its behavior is not
assumed anywhere in this package; revisit if it becomes reachable.

## Unverified / for the integrator

Everything provider-specific. Hosts must also wire these into any real client; Terser itself does
not yet call these adapters from hooks or the CLI.
