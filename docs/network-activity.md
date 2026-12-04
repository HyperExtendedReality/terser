# Network activity inventory

This inventory describes Terser-owned network entry points, not a network sandbox. Arbitrary commands, local code mode, configured MCP servers, host software, package managers, and third-party tools may make additional requests under their own permissions.

| Entry point | Trigger and destination | Behavior |
| --- | --- | --- |
| `runtime/web_fetch.py` | Explicit `fetch_and_index` action; user-supplied HTTP(S) URL | Retrieves the page and indexes its content. Redirects and the remote server determine further destinations. |
| `runtime/web_fetch_policy.py` | Used by `fetch_and_index`; destination of the user-supplied URL and each redirect | Validates every hop (public addresses only unless allow-listed via `web_fetch_allow_private`), pins the validated IP, limits redirects. See `docs/archive-privacy.md`. |
| `runtime/firecrawl_local.py` | `fetch_and_index` and `terse doctor`; loopback HTTP to `127.0.0.1:3002` only | Asks an optional local `firecrawl-local` server (never a remote Firecrawl service; non-loopback endpoints are rejected, proxies bypassed) for Markdown. May start an installed `firecrawl-local serve` with `FIRECRAWL_CLOUD=off`. That server then fetches the page itself, like `web_fetch.py`. Disable with `web_fetch_backend=urllib`. |
| `runtime/youtube.py` | Requested YouTube transcript; YouTube and endpoints contacted by `yt-dlp` | A cache miss or refresh runs the locally installed `yt-dlp`; its network and configuration behavior belongs to that program. |
| `scripts/install.py` | User runs installer; GitHub release downloads | When downloading release artifacts, fetches `SHA256SUMS` and release files. See installer verification and options for details. |
| `runtime/code_sandbox.py` | First confined run per process; loopback TCP | Opens a listener on `127.0.0.1` (ephemeral port) and checks that a confined child cannot connect; no remote destination. |
| `runtime/hook_worker.py` | Hook worker startup; loopback TCP | Listens on localhost for authenticated hook requests; this is local IPC, not a remote service. |
| `scripts/benchmark_codex.py` | User runs Codex benchmark; loopback TCP | Probes a local port for readiness. Codex and any configured tools can make their own network requests. |
| `native/terser-fast/src/worker.rs` | Hook dispatch to the worker; loopback TCP to `127.0.0.1` only | Connects to the local authenticated hook worker; failure falls back to in-process handling. No remote destination. |

The static regression test inventories direct Python network-library imports and selected network-capable commands in literal argument-list prefixes, including when later arguments are computed. It cannot detect dynamic imports, computed command names or subcommands, shell strings, arbitrary subprocess behavior, native extensions, JavaScript, new aliases not covered by its rules, or traffic from host and third-party programs. Review network behavior whenever those boundaries change. This inventory does not assert that installation or local code execution is network-free.
