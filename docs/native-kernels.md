# Native kernels

`runtime/native_kernels.py` exposes pure, deterministic kernels with a Rust fast path
(`terser-fast kernel <name>`, JSON on stdin, `{"ok":true,"result":...}` on stdout) and a
pure-Python reference used when the binary is missing, too old (no `kernel ping`), disabled
(`TERSER_NATIVE_KERNELS=0`), or the input is below a spawn-worthy size (64 KiB / 8 paths;
`TERSER_NATIVE_KERNELS=force` skips the gate). Any Rust failure falls back silently.

Kernels: split_identifier (Python only in the public API; Rust parity-tested),
rank_bm25, dedupe_log_lines, chunk_by_bytes, apply_filter_pipeline, json_structure_view,
critical_tokens, verify_tokens_survive, sha256_files.

Regex dialect (filters / protect patterns): literals, `. [] \d \w \s \b ^ $`, groups,
`|`, `* + ? {n,m}` (+ lazy `?`), optional leading `(?i)` (ASCII). No backrefs/lookaround.
Both backends run the same Pike VM (linear time); lines over 4096 chars are skipped.
Filters never short-circuit on a nonzero or unknown exit code or on error-signal lines.
Lossy kernels (dedupe) report `lossy` in their stats.

Tests: `python -m unittest tests.test_native_kernels`, `cargo test` in native/terser-fast.
Build: `cargo build --release` in native/terser-fast (installed `bin/terser-fast` must be rebuilt to enable the Rust path).
