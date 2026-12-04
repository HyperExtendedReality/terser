# Provider adapter support matrix

Status meanings: **offline-tested** = exercised only against injected fakes in `tests/`;
**unverified** = provider field names, versions, limits and behavior have not been checked
against a live API from this repository. Nothing here claims live compatibility. Each module's
`ASSUMPTIONS` table lists the field names that must be revalidated against current provider
documentation before use. No adapter reads credentials or opens a network connection.

| Capability | Module | Offline-tested | Live-verified | Fallback when unsupported |
|---|---|---|---|---|
| Gemini deferred tool retrieval (native array, client-side retrieval) | `gemini_interactions` | yes | no | Eager tools, or Terser proxy (`terser_tool_search`/`terser_tool_call`) |
| Gemini interaction lifecycle (chaining, signed steps, retries, expiry) | `gemini_interactions` | yes | no | Stateless resend of full history |
| Gemini prefix/cache planning and diagnosis | `gemini_cache` | yes | no | Plan only; a cache hit is never reported as fewer input tokens |
| Gemini file slicing, progressive multimodal | `gemini_files` | yes | no | Complete-file part |
| Anthropic tool search / programmatic calling | `anthropic_messages` | yes | no | Eager tools; proxy |
| Anthropic prompt-cache planning | `anthropic_cache` | yes | no | No breakpoints |
| OpenAI Responses tool search, compaction, cache diagnostics | `openai_responses` | yes | no | Eager tools |
| Codex SDK config, thread resume, usage capture | `codex_sdk` | yes (fake client) | no | Hooks + MCP proxy only |
| Managed Agents event/usage reconciliation | `managed_agents` | yes | no | No client is shipped |
| Tool-call round history transform | `history_rounds` | yes | no | Original history returned |

## Local (non-provider) pieces

| Capability | Module | Notes |
|---|---|---|
| Deferred MCP catalog and proxy | `mcp_deferred`, `mcp_proxy` | Lifecycle covered: cancellation, timeouts, upstream exit mid-discovery, repeated cursors, catalog change, two clients, malformed entries, progress passthrough. Not run against every real MCP server. |
| Programmatic broker | `mcp_broker` | Per-call authorization (injected authorizer or `mcp_policy`, fail-closed), bounded concurrency/calls/deadline/output, audit. A denial carries `fallback: "expose_individually"` when the policy or an unavailable policy module says host per-tool approval should be used instead. The broker does not itself switch the server to eager mode. |
| OpenAPI operation index | `index_openapi` | Local, bounded, local `$ref` only, no endpoint execution; owned by the index workstream. |

## Not provided

Live API calls, SDK installation, automatic wiring of adapters into hooks or CLI, and any
claim that a provider feature reduces billed tokens. Measure with provider-reported usage.
