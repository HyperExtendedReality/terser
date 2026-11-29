---
name: terser-routing
description: Configure Terser's low-cost subagent model routing, Antigravity 2.0 auto-subagent spawning and Orchestrator mode compatibility, Hydrogen High defaults, all Antigravity 2.0 models, reasoning effort (low, medium, high, xhigh, max, inherit), and zero-token double-check verifier. Use when the user invokes /terser-routing or asks to route or auto-spawn subagents.
---

# Terser Subagent Auto-Spawn, Model Router & Double Check (`/terser-routing`)

Terser supports both **auto-spawning** (suggesting parallel built-in `research` subagents for broad/multi-area read-only lookups, Orchestrator-aware so planning turns parallelize lookups while execution turns stay focused) and **low-cost subagent routing** (routing routine read-only lookup subagents without an explicit caller model to the configured tier while keeping complex, write-intent, security, concurrency, or multi-part tasks on the parent model).

To keep standard quota usage without `--agent`, place instructions in rules (`AGENTS.md` / `GEMINI.md`) or skills instead, and delegate only through Antigravity's built-in subagent types (`research`, `browser`, `self`).

Every routed subagent is protected by a **zero-token double check**:
1. **Contract (`PreToolUse`)**: Appends `[Terser Verify]` requiring exact `path:line` citations, exact backticked identifiers, and `ESCALATE: <reason>` if the task exceeds simple lookups.
2. **Verifier (`PreInvocation` / `PostToolUse`)**: Deterministically checks cited files, line bounds, nearby symbols, hedging, and escalations at zero model-token cost. If anything fails, the parent model receives a concise `[Terser Verify]` alert to re-verify or re-run on its full model. Auto-backoff pauses routing for 7 days if failure rate exceeds 35% over >= 8 runs.

## Antigravity 2.0 Available Models & Efforts

- **Default**: **Hydrogen High** (`gemini-4-hydrogen` with `high` reasoning effort). When the parent conversation (including Orchestrator execution turns) is already running on the same model, `invoke_subagent` uses `inherit` so it is never downgraded.
- **Models (`subagent_cheap_model_antigravity`)**:
  - `gemini-4-hydrogen` (**default**) — Gemini 4 Hydrogen (fast, cost-efficient agentic execution)
  - `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-argon` — Gemini 4 reasoning/coding models
  - `gemini-3-8-flash`, `gemini-3-7-flash`, `gemini-3-6-flash`, `gemini-3-1-pro` — Gemini 3.x models
  - `claude-sonnet-5-5`, `claude-opus-5-5`, `claude-sonnet-4-6`, `claude-opus-4-6`, `gpt-oss-120b` — partner/open models
  - `flash_lite`, `flash`, `pro` — explicit `invoke_subagent` tier aliases
- **Efforts (`subagent_cheap_effort_antigravity`)**:
  - `low` (fast single-pass lookup), `medium` (cross-check callers/defs), `high` (**default**, thorough verification), `xhigh` / `max` (exhaustive), or `inherit`

## How to Configure

1. **In the Antigravity 2.0 MCP Sidebar UI** (recommended):
   Call `terser_hud` (from `terser_terser-index`) or open **Terser HUD** from the side pane `+` menu or left sidebar to pick the model, reasoning effort, auto-spawn, and double-check toggles live.
2. **Via CLI / `/terser-routing`**:
   Run `python runtime/cli.py routing <subcommand>` (or `terse routing <subcommand>`):
   - `terse routing status` — show active model, effort, auto-spawn, double-check state, and 7-day pass/fail stats
   - `terse routing on` / `terse routing off` — enable or disable low-cost subagent routing
   - `terse routing auto-spawn on` / `off` — toggle Orchestrator-aware built-in subagent auto-spawn hints
   - `terse routing model "Hydrogen High"` | `gemini-4-hydrogen` | `gemini-4-neon` | `flash_lite` | `flash` | `pro` `--host antigravity` — choose Antigravity 2.0 subagent model
   - `terse routing effort low` | `medium` | `high` | `xhigh` | `max` | `inherit` `--host antigravity` — choose effort level
   - `terse routing verify on` / `off` — toggle the zero-token double check
   - `terse routing check "<prompt>" research` — dry-run whether a prompt would route to the low-cost tier
