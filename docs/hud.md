# Terser HUD

Bundled Claude desktop mod (`mods/terser-hud`, listed under `modules` in `hooks/hooks.json`). Everything below is verified offline only; rendering and button behavior inside the real Claude host are **not** verified here.

## Layout
- `hooks/pure.ts`: pure, host-free logic (formatting, `validateFeed`, freshness, switches, registry selection, accounting labels). Erasable TypeScript only, so `node` runs it directly.
- `hooks/register.tsx`: host wiring (atoms, hooks, rendering, CLI runner).
- `runtime/hud.py`: the `terse hud --json` feed. `runtime/hud_window.py`: compact-window resolution. `runtime/hud_diag.py`: self-test, action log, switches, checklist.

## Feed contract
`schema_version` 1 (legacy unversioned feeds accepted, newer versions rejected). Unknown stays `null`, never 0. Session fields added: `ctx_effective_window`, `ctx_effective_fill`, `ctx_window_source`. `tests/test_hud_contract.py` checks Python fields against `types/index.d.ts`/`pure.ts` and feeds a real snapshot through the TS validator.

## Context meter
Fill is measured against the effective compact window: `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, the same key in the settings `env` block, or `autoCompactWindow`; valid range 100K-1M, never above the model window, source shown next to the window. A one-launch `--autocompact` flag is invisible to Terser. Out-of-range values are ignored with a note; an undeterminable window shows unknown.

## Switches (process env or Claude settings `env` block)
`TERSER_HUD=0` (off: no refresh, no timers, no render work), `TERSER_HUD_SIZE=slim|full`, `TERSER_HUD_TIME_FORMAT=relative|clock`, `TERSER_HUD_ANIMATE=0` (no 1s countdown tick).

## Diagnostics
- `terse hud --selftest`: PASS/FAIL against a temporary state dir.
- Failed dashboard/compact actions are recorded in `~/.terser/hud-actions.log` (200 lines max; paths and secrets redacted; shown in `terse doctor`).
- `terse doctor` separates **registered** (hooks.json), **feed reachable** (snapshot validates) and **host rendered** (recent band heartbeat). Config alone never reports active. A separate `terser-hud` plugin install is flagged as a duplicate band.

## Accounting labels
The details pane labels savings as session estimate vs retained history, cost as an estimate, cache expiry as a TTL estimate (not provider-reported), and shows the pricing basis/verification date.

## Not done / needs the real host
Checkpoint-assisted fresh session and manual cache-warming actions (no verifiable host API; never automatic); keyboard/narrow-layout checks; confirming the host loads the `modules` entry; engine typecheck against the CLI-generated declarations (`.claude-plugin/types` is host-generated).
Run: `node mods/terser-hud/hooks/pure.test.mjs`, `bun mods/terser-hud/hooks/discovery.test.js`, `bun mods/terser-hud/hooks/refresh-race.test.js`, `python -m unittest tests.test_hud_contract`.
