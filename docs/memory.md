# Workspace memory (runtime/memory*.py)

All state is one SQLite database per workspace; every feature below is workspace-scoped and
additively migrated (`ALTER TABLE ... ADD COLUMN`, `CREATE TABLE IF NOT EXISTS`). Unknown values stay
NULL/absent, never zero. Everything is offline; no model is downloaded.

## Hooks for other agents
- `runtime.memory.file_context(workspace, file_path, revision, session_id, *, env=None, mark=True) -> str | None`
  Previews-only (<=160 chars each, <=5, <=1200 chars total), redacted, `<private>` stripped, labelled
  HISTORICAL, per-record label comparing the recorded file hash with `revision`. None when nothing is
  linked, the path is outside the workspace, the store does not exist (it is never created), any error
  occurs, or the same (session, file, revision) was already injected (`mark=False` peeks). FIFO gate of 500 rows.
  `memory_files.injection_cost(text, file_bytes)` gives the bytes/4 estimate vs the Read it accompanies.
  Link with `capture(..., files=[path | {path, hash}])`, `store.link_file(id, path, hash)` or `memory add --file`.
- Prompt-ranked recall for the session brief: `store.ranked_recall(prompt, *, limit=4, reinforcement=None,
  now_ns=None, max_candidates=2000) -> list[record]` (each has `ranking`). IDF-weighted BM25-style overlap,
  CJK bigrams; zero lexical match is never admitted; no usable terms -> recency, labelled.
  Reinforcement is opt-in (`reinforcement=True` or `TERSER_MEMORY_REINFORCEMENT=1`) and recorded only by
  `store.record_use(ids)` when a record is actually opened (`memory show` does this); never on injection.
  Per-day rows are FIFO-bounded (30 days/record, 5000 rows).

## Features
- Cost visibility: `memory search|timeline --estimate-expansion` (bytes/4 heuristic on the sanitized `show` payload);
  `runtime.memory_rank.expansion_estimate`. `memory_eval.evaluate_expansion_decisions` compares open-all vs budgeted opening.
- Acquisition cost: `capture(acquisition_tokens=N)` / `memory add --acquisition-tokens N` stores a hypothetical upper-bound
  estimate with `acquisition_basis`; old rows stay unknown.
- History: edits snapshot the previous text/evidence/claims/provenance into `memory_revisions` (20 kept);
  `memory history <id>` (re-redacted on output), `memory restore <id> <rev>` (current state is snapshotted first).
  Delete/prune cascade-purge revisions. `superseded_by` hides a record from recall while its superseder exists
  (lapses automatically if the superseder is deleted); `include_superseded=True` shows it.
- Consolidation: `memory consolidate --older-than-days N [--kind episode] [--apply]` writes a deterministic
  `digest` per (source, ISO week) listing source IDs, deleting sources only after the digest row is verified in
  the same transaction. Tombstones kept; idempotent; originals are not recoverable.
- Dedupe report: `memory dedupe-candidates` (read-only; same kind, shared-token minimum, rare-token veto, CJK bigrams).
- Pagination: `memory search --cursor C --page-bytes N` / `store.recall_page`. Total order (score, updated_at, id),
  query-bound cursors, 384 bytes reserved for continuation metadata, oversized single hit truncated and flagged
  `truncated_hit`, snapshot changes reported as `status: restart_required` (never silent skips).
- Ingestion: `memory_ingest.ingest_batch/ingest_stream`. Identity is (stream, event_id); events + checkpoint commit in
  one transaction; replays dedupe, identical text from distinct events is kept; deleted events are tombstoned in
  `forgotten_events`; a checkpoint with a bad digest is "corrupt" and ingestion restarts safely. Invalid events are
  returned in `rejected`. Archive spool and index refresh replay are NOT covered here.
- Fact lifecycle: `memory_facts.observe/retract_observation/fact_status`. Evidence is keyed by an independence key
  (one vote per source), decays with a 30-day half-life, and reports contradicted / stale (source revision differs) /
  disputed / established / unverified. Score is a heuristic, not a probability.
- Conflicts: `detect_conflicts` (heuristic value-mismatch and negation, advisory), `resolve_conflict` (supersede, reversible
  via `unresolve`), `explain_record` / `memory explain <id>`.
- Hybrid retrieval: `memory_vector.VectorScorer` protocol (`identity()`, `embed()`), `build_index` (atomic swap),
  `hybrid_recall` (top-k<=50, 200 candidates, stale vectors ignored, lexical fallback with a stated reason),
  `check_drift` canary (model/version/dimensions/normalization + canary cosine; diagnostic, not proof of equivalence).
  `HashedNgramScorer` is a surface-similarity test double, not a semantic model.
- Evaluation harnesses (`runtime/memory_eval.py`): decision quality, multilingual, timeline scoping, FTS parity
  (`measure_fts_parity`; FTS is not used as an exclusive filter since sharp-s/underscore cases miss), hybrid, conflicts,
  ranked-vs-recency. Fixtures are tiny and hand-labelled; they are regression checks, not quality evidence.

## Not verified here
No real embedding model, no real Read-hook wiring (agent E2), no measurement on real sessions.
