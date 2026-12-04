# Programmatic MCP workflows, handles, and Kiro installation

P1 items A1 (compose MCP calls without intermediate results in context),
A7 (scoped intermediate-value handles), and Kiro host support.

## terser_workflow (the A1 broker)

The deferred stdio proxy now exposes a third tool, `terser_workflow`, next to
`terser_tool_search` and `terser_tool_call`. A workflow is a declarative
list of up to 8 steps; the proxy executes them one upstream `tools/call`
at a time and returns only the requested projection. Intermediate results
never reach the client.

```json
{
  "steps": [
    {"id": "page", "tool": "list_items", "arguments": {"page": 1},
     "select": "/items/*/id"},
    {"tool": "get_item",
     "arguments": {"id": {"$from": {"step": "page", "select": "/0"}}}}
  ],
  "return": {"step": 1, "select": "/name"}
}
```

Rules and guarantees:

- **Authorization per step.** Every step's tool must be present in the
  current catalog when the step runs; a catalog change between steps aborts
  the whole workflow with a structured error. Each step leaves the proxy as
  a normal upstream call, so any wrapper approval applies per call. A
  catalog-wide gate is not a substitute for host-level per-tool approval
  where the host provides one.
- **References.** `$from` pulls a *prior* step's projected result (index or
  string id). Dictionaries are inlined into the argument slot; every other
  shape arrives wrapped as `{"value": ...}`. Same-step and forward
  references are rejected at validation.
- **Per-step projection.** `select` (JSON Pointer(s), `*` wildcard) and
  `transform` (bounded array filter/fields/offset/limit/count, see
  `runtime/mcp_transforms.py`) apply before the output is stored. A step
  that returns non-JSON and cannot be projected aborts the workflow.
- **Output budget.** Only the `return` projection (default: the last
  step's output) is sent back, compressed through the normal output
  pipeline. An audit line `[workflow steps] {json}` records which tools
  ran and whether each succeeded.
- **Timeout and cancellation.** The whole workflow has a 60-second budget;
  `notifications/cancelled` from the client stops it. Late upstream replies
  are discarded by their internal id prefix.
- **No assumed atomicity.** Steps have side effects individually; a failed
  step does not roll back earlier ones. The abort report names the failed
  step and the completed ones.

Sequential execution is deliberate: bounded concurrency across
independent steps is future work, and side-effect ordering must stay
predictable.

## Scoped handles (A7)

A step may set `"outputHandle": true`. Its projected result is then stored
in an in-process handle store and only an opaque id (32 hex chars) plus
expiry reaches the model. To use the value, pass it as an argument value in
a later `terser_tool_call`:

```json
{"tool": "use_token", "arguments": {"auth": {"$handle": "<id>"}}}
```

Guarantees:

- **Single use.** The handle is consumed by the first resolution; replays
  fail closed with an error before any upstream call.
- **Bound destination.** The consuming tool is recorded; a second, different
  tool can never resolve the same id (moot for single use, but the binding
  is enforced on the path).
- **TTL.** 300 seconds default; expiry drops the value. The store holds at
  most 64 handles; the oldest expires first.
- **No value in text.** The handle value is never serialized into any
  reply, log, or argument the model sees; resolution happens inside the
  proxy process. The id alone is random and reveals nothing.
- `$from` cannot unwrap a handle output; only `$handle` can.

## Installing for Kiro

`python scripts/install.py --kiro` merges the `terser-index` MCP entry into
`~/.kiro/settings/mcp.json` (only the Terser-owned entry is touched; other
servers are preserved). `--doctor --kiro` probes the entry with a live MCP
handshake, and `--uninstall --kiro` removes just the Terser entry.
`KIRO_USER_DIR` overrides the target root for tests and portable installs.
