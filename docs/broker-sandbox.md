# MCP broker, isolation backend, handles and edit journal

Modules: `runtime/mcp_broker.py`, `code_sandbox.py`, `value_handles.py`, `edit_journal.py`
(integrated into `code_mode.py` / `code_mode_helpers.py`). Tests: `tests/test_broker_*.py`,
`test_code_sandbox_*.py`, `test_edit_journal_*.py`, `test_code_isolation_modes.py`.

## Broker
`Broker(call_tool, authorize=..., annotations=..., limits=BrokerLimits())`; `run(program)` where
`program(ctx)` uses `ctx.call / try_call / call_many / paginate / transform / join / aggregate / handle / emit`.
- `call_tool(server, tool, args)` is injected (fake in tests; wire the real stdio proxy transport in the host).
- Every call is authorized individually via `runtime.mcp_policy.authorize` (ASK counts as deny: a program cannot
  prompt); if the policy module is absent the fallback denies everything (hints are not authorization).
- Bounds: call count, concurrency, per-call timeout, overall deadline, result size, output budget. Stable error codes.
- Audit/provenance stores argument SHA-256 digests, never arguments or results. Transport exception text is withheld.
- Not atomic: result carries `atomic: false` and `side_effect_calls`. Timed-out/cancelled transport threads cannot be
  interrupted; their late results are discarded and counted in `abandoned_calls`.
- Resume: `call(..., cache=True)` on read-only tools uses an injected `checkpoint` store so a re-run does not repeat calls.
- Transforms: `call(..., transform=spec)` applies `mcp_transforms.apply`; non-JSON/multimodal or rejected specs return the
  original with a warning; an injected `archive` callable keeps the original recoverable.

## Isolation (`code_sandbox`)
Windows: Job Object (memory, job CPU time, active-process limit, kill-on-close, UI restrictions). POSIX: rlimits +
process group (+ `unshare -rn` network only if it works). Filesystem confinement is NOT enforced anywhere; network only
with unshare. `run(mode="isolated")` fails closed; `require_confinement=True` (default for `run_brokered`) fails closed
when filesystem/network cannot be confined. `trusted-local` is plain subprocess and labelled so. Results say
`sandboxed`/`fully_confined` truthfully (False without confinement). Env is allowlist-scrubbed.
`run_script(isolation="isolated")` is a resource-limited dry-run mode, labelled "NOT confined". POSIX paths are untested here (Windows host).

## Handles
`HandleStore.issue(value, session, source_tool, destination)`; single-use, TTL, revocation, in-memory only.

## Edit journal
Multi-file `apply=true` journals originals/new bytes before writing; per-file hash checks; cancellation
(`TERSER_CODE_MODE_CANCEL_FILE`); `code_edit_recover` / `edit_journal.recover` roll back batches from dead processes.
Incomplete rollbacks are reported with paths and keep backups. Journals hold raw (unredacted) file copies in
`<state>/edit-journal` until committed/rolled back.

## Background jobs (`job_manager`)
Assessment of existing workers: `hook_worker` is a warm per-event hook process (one request at a time, no job
identity, progress, cancellation or persistence) and resumable archive ingestion is a single-purpose checkpoint loop,
so neither can serve index/search/benchmark work with scoped ids. `job_manager` adds only Terser-owned registered
kinds (never arbitrary user commands, never host-permission bypass) with workspace-scoped ids, progress, cooperative
cancellation, per-workspace/total limits, restart recovery (`interrupted`, never silently re-run), retention and a
size-capped result. Tests: `test_job_manager.py` (process death, duplicate requests, cancel races, workspace
isolation, cleanup) and `test_job_manager_measurements.py` (submit-to-result latency ceiling and estimated token
cost of status polling versus a raw result; local estimates, not provider-measured).
