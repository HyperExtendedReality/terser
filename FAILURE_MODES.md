# Failure-Mode Guard Table

Every token-saving or compression rule in Terser maps to a concrete failure mode and an explicit invariant that **must never be cut**:

| Rule / Mechanism | Failure Mode Prevented | Explicit Guard |
| --- | --- | --- |
| Minimal / lean diffs | Dropping input validation, auth, or error handling ("smallest diff = broken contract") | Never omit validation, auth/ownership checks, parameterized queries/escaping, path-traversal/bounds checks, or data-loss error handling. |
| Exact spec compliance | Renaming public symbols or changing return shapes for brevity | Keep exact exported symbol names, CLI flags, JSON schema keys, and error contracts unchanged. |
| Scoped CLI & output compression | Hiding the actual failing assertion or compiler error | Always preserve error/warning lines, stack traces, exit codes, and `@@` diff hunks (`compression_verifier` + `drops_error_lines` abort gate). |
| Turn-count ($N$) batching | Serial round-trip bloat (`12.5k–30.7k` input tokens/turn) | Batch independent searches, ranged reads, and edits in one turn; **never** instruct models to "think tersely" (which increases reasoning tokens). |
| Ranged / outline-first reads | Re-sending unchanged files or hallucinating uninspected code | Read exact line ranges or symbol bodies before editing; never cut factual verification steps. |
| Verify-once & ephemeral output cap | Skipping final regression checks or dropping non-obvious security invariants | Run narrowest test first then full suite once; keep 1-line invariant/security comments and exact contract behavior. |
