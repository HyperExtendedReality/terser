# terser-hud

A Claude Code mod that shows a live Terser status band above the prompt, plus a details pane.

The **status band** refreshes after each turn. It leads with tokens saved and adds context use,
estimated API cost, cache hit rate, session grade, and quick routing as space allows.
**Details** opens the full pane. **Hide** clears the band until you choose **Show band** in the pane or run `/terser-hud`.

The **details pane** keeps the main session metrics visible as you switch sections.

- **Overview** shows session and retained savings, API usage, and code-index activity.
- **Quality** shows the grade breakdown, tool errors, repeated work, and most-used tools.
- **Settings** shows subagent routing controls, optimization engines, and the pricing model.

The context meter turns amber at 70% and red at 85%.

Data comes from `terse hud --json` (`runtime/hud.py` in the Terser plugin). The mod finds Terser at
`C:/Dev/Plugins/terser`; set `TERSER_ROOT` to point elsewhere and `TERSER_PYTHON` to pick the interpreter.
Estimated API cost uses the transcript's model and token usage. The savings estimate values the
session's avoided tokens at its model's input rate. Set `price_input_per_mtok` and
`price_output_per_mtok` in Terser's config for custom rates.
