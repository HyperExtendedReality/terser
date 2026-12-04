# terser-hud

This mod ships inside the main `terser` plugin: `hooks/hooks.json` lists `../mods/terser-hud/hooks/register.tsx` under `modules` (the same way Token Optimizer bundles its desktop band), so installing `terser` is enough. It is no longer a separate marketplace plugin; uninstall any old `terser-hud` install to avoid a duplicate band. Needs the Claude desktop app with Anthropic's mods feature; when mods are off, nothing breaks and the band just does not appear.

A Claude Code mod that shows a live Terser status band above the prompt, plus a details pane.

The **status band** refreshes after each turn. It leads with tokens saved and adds context use,
estimated API cost, cache hit rate, session grade, and quick routing as space allows.
**Details** opens the full pane. **Hide** clears the band until you choose **Show band** in the pane or run `/terser-hud`.

The **details pane** keeps the main session metrics visible as you switch sections.

- **Overview** shows session and retained savings, API usage, and code-index activity.
- **Quality** shows the grade breakdown, tool errors, repeated work, and most-used tools.
- **Settings** shows subagent routing controls, optimization engines, and the pricing model.

The context meter turns amber at 70% and red at 85%.

Data comes from `terse hud --json` (`runtime/hud.py` in the Terser plugin). The mod locates Terser from the host plugin root first (bundled install, or two folders up from a checkout), then from Claude's installed-plugin registry. Set `TERSER_ROOT` to override discovery and `TERSER_PYTHON` to pick the interpreter. Five-hour and weekly plan limits are shown when the host reports them; otherwise they are unavailable. Use **Slim** to reduce the band; the choice is stored when the host store is available. The cache countdown is an estimate and updates locally between feed refreshes. The details pane offers **Dashboard** and a user-initiated **Compact** action.
Discovery checks `CLAUDE_CONFIG_DIR` first, then the `.claude` directory in `USERPROFILE` or `HOME`. If a registry entry points to a missing installation, the HUD tries the next newest entry. Unreadable or malformed registries, stale entries, and a missing interpreter produce separate repair messages. An installed registry entry does not establish that the HUD mod itself is installed or loaded; check the mod host and restart it after installation.
The host-shim checks can be run with `bun mods/terser-hud/hooks/discovery.test.js` and `bun mods/terser-hud/hooks/refresh-race.test.js`; they do not replace verification in a supported Claude host.
The feed uses schema version 1; unversioned legacy feeds remain supported. Invalid or newer incompatible feeds are rejected, and a failed refresh leaves the last successful snapshot marked stale. The details pane shows the snapshot's generation time. Missing usage values are displayed as unavailable.
Estimated API cost uses the transcript's model and token usage. The session savings estimate values
avoided tokens at the model's input rate; it is unavailable when the model rate is unknown unless a
custom input rate is configured. Retained savings use a reference rate because the ledger does not
record model usage for every event. The cache countdown is based on an assumed TTL following
observed cache activity; it is not a provider-reported expiration. Set `price_input_per_mtok` and
`price_output_per_mtok` in Terser's config for custom rates.

Switches (process env or Claude settings `env`): `TERSER_HUD=0`, `TERSER_HUD_SIZE=slim|full`, `TERSER_HUD_TIME_FORMAT=relative|clock`, `TERSER_HUD_ANIMATE=0`. Pure logic lives in `hooks/pure.ts` (`node hooks/pure.test.mjs`). See `docs/hud.md`.
