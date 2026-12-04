# Host and tradeoff matrix

Statuses reflect what Terser implements and what has been verified in this repository's tests. "Unverified" means
not exercised against a live host here. Versions are the hosts' versions at review time (2026-12); re-check before relying.

| Capability | Claude Code | Codex | Antigravity / Gemini | Fallback when absent |
|---|---|---|---|---|
| Deferred MCP discovery (Terser proxy: 2 tools) | Supported via MCP; host-native tool search may overlap (`ENABLE_TOOL_SEARCH`, advisory row) - unverified interplay | Supported via MCP - unverified per version | Supported via MCP - unverified per version | Full tool list in context |
| MCP Apps | No UI hosting; proxy/projection leave result `_meta`, content metadata and unknown fields intact or return the original result (`tests/test_mcp_proxy_lifecycle.py`) | Same | Same | Original upstream result |
| Per-tool approvals | Host-owned; Terser wrapper approval applies to the wrapper, not each inner tool (see README) | Host-owned | Host-owned | Host defaults |
| Code execution isolation | `isolated` mode: OS resource limits, fails closed; filesystem not confined, network only where `unshare -rn` works, brokered programs require confinement. `trusted-local` is plain subprocess (not a sandbox) - see `docs/broker-sandbox.md` | Same | Same | Fail closed; or individually exposed tools. Do not use trusted-local on untrusted input |
| Provider-native request ownership | Host owns the request; Terser cannot edit the prompt prefix | Same | Same | Hooks and MCP only |
| Multimodal handling | Images pass through; image-context evaluation is experimental, offline only | Same | Same | Not compressed |
| Output compression | Hooks: lossless and archived-lossy with recovery reference | Hooks per version | Hooks per version | Raw output |
| Session usage telemetry | Provider usage in transcript | Rollout usage | Host log; thinking field may be absent (unknown, not zero) | Estimates, labelled |

## Versioned examples
Claude Code usage record: `input_tokens` excludes cache reads. OpenAI/Codex-style and Gemini-style records include
cached tokens inside the prompt total (`accounting_evidence.normalize_usage` subtracts them). Gemini bills thoughts in
addition to candidates; Claude and OpenAI include thinking/reasoning in output.

## Limits on comparable figures
* Estimated tokens (chars/4 or calibrated) are not provider tokens; never compare across tokenizers without saying so.
* Per-lookup savings do not describe whole-session cost; per-session observational comparisons are noncausal.
* Cost figures are API-equivalent list prices at the stated pricing version; subscription users are not billed this way.
* Synthetic fixtures demonstrate harnesses only. Figures from different hosts/versions, cohorts or cache states must not be
  pooled or ranked (see `docs/measurement.md`).
