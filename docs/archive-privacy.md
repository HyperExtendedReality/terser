# Archive, privacy and web-fetch behavior

Scope: `runtime/context_sandbox.py` and the `archive_*`, `web_fetch*` modules. Local and best-effort; not an OS permission boundary.

## Ownership and lifecycle
- Archives are content-addressed. `blob_references(blob_id, session_id)` records every owner; session purge removes only that session's references and deletes content only when none remain. Explicit-ID, `all` and TTL/size eviction remove content regardless of owners.
- Legacy databases get a conservative pin owner (`\x01`) so a session purge never deletes content whose owners are unknowable; ownerless blobs found on reopen are pinned the same way. `archive_integrity(repair=True)` reports and repairs ownerless blobs and dangling reference/occurrence/chunk rows.
- `archive_epoch()` is bumped on every delete/purge/eviction. Dedup/reference caches should store it and call `archive_recovery.reference_still_valid`; unknown or changed epochs are stale.

## Private regions and strict mode
- `<private>...</private>` (case-insensitive, nested, unclosed = private to EOF, dangling partial tag dropped) is removed by `redaction.redact` before any other transform, so it applies to archives, sidecar ingestion, spool replay, session events, command text and recovery reads. `PrivateRegionFilter` handles input arriving in pieces. Tests scan actual disk artifacts.
- Native `terser-fast exec` sidecars (`raw-archives/`) are private-stripped and redacted before the Rust binary writes them; with `sensitive_persistence_guard` the write itself is refused at write time (`archive_raw_sidecar_in`), as are read-cache stores and savings detail. Also covered in Python: handoff records (`handoff_store`) and `savings.jsonl` detail are stripped, redacted, then clipped; strict mode drops them. `edit_journal` backups copy the user's own file bytes and are out of scope. Disk sweeps: `tests/test_audit_wave2.py`.
- `sensitive_persistence_guard` (opt-in) refuses to persist PEM blocks, credentials, tracebacks and DDL; `redaction.sensitive_kinds` names what matched. It is pattern-based, not a complete detector. Strict mode also blocks serving matching sidecar content.
- Error-log metadata fields (component, event, host, session) are redacted like messages.

## Search, pagination, chunking
- `search_archives(query, workspace=str|list, allowed_workspaces=, session_id=, source=, limit=, max_bytes=, cursor=)`: workspace/session/source scoped, per-occurrence provenance and `expand_with` ranges. `allowed_workspaces` is a host-supplied authorization list. Legacy archives without occurrences are excluded and flagged.
- Cursors are bound to query, filters and snapshot; any change returns `restart_required` with a reason. `max_bytes` reserves continuation space, truncates an oversized hit instead of dropping it, and never advances past an unemitted row.
- Chunks are bounded to 8 KiB at UTF-8 boundaries (`archive_chunks.split_utf8`); `archive_chunks.chunk_by_bytes` uses the Rust kernel when `runtime.native_kernels` provides it (result verified, else Python fallback). The complete sanitized text stays in the blob; transformed/redacted text is never claimed byte-exact. Index size/recall defaults are not yet benchmarked.

## Archive-time excerpts, recovery, batch
- `archive_excerpt.archive_with_excerpt` stores first, then selects a source-ordered excerpt from the stored (redacted) text: all status/error/warning lines plus intent matches; any doubt returns `fallback` and no excerpt.
- `archive_recovery`: `is_recovery_command`, `is_recovery_tool_call`, `dedup_bypass_requested` (per call `no_dedup`/`--no-dedup`/`--fresh`, `TERSER_NO_DEDUP`, config `dedup_disabled`). Hooks must call these before dedup/rewrite; redaction still applies.
- `python -m runtime.archive_batch --spec spec.json [--allow-all]`: argv-only (`shell=False`), per-command permission check (denied unless a policy or `--allow-all`), timeout, cancellation, output cap, per-command status and archive provenance, optional query.

## Web fetch policy
Each hop is validated (public addresses only unless allow-listed via `web_fetch_allow_private` / `TERSER_WEB_FETCH_ALLOW_PRIVATE`: hosts, `.suffixes`, IPs, CIDRs), the validated IP is pinned, redirects are manual (limit 5), credentials are never sent, diagnostics mask userinfo/query/fragment. With a proxy, pinning is impossible (`destination_verified=false`). The optional local Firecrawl backend only receives URLs that pass the initial check but follows redirects itself (`destination_verified=false`). Not covered: live DNS/proxy behavior, real TLS (tests use fakes).
