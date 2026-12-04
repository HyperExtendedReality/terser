# Extra terser-index analysis actions

Registry: `runtime/index_extra_actions.py::ACTIONS` (read-only; wired by `index_mcp.py`). All results are bounded,
deterministic, labelled heuristic, and report `unknown` coverage instead of implying absence. Python-first (AST);
other languages are counted as unsupported.

| Action | Module | Key args |
|---|---|---|
| `find_antipatterns` | `index_antipatterns.py` | `presets` (swallowed_exception, eval_exec, hardcoded_secret, deep_nesting, god_function), `file_path`, thresholds, `max_findings`. Secrets are always `REDACTED`. |
| `get_coupling_metrics` | `index_coupling.py` | `sort`, `limit`, `max_nodes`. Afferent/efferent/instability (None = no edges), deterministic label-propagation clusters, unresolved import counts. |
| `preview_edit` | `index_preview.py` | `edits=[{file, content / old+new / delete}]`. In-memory overlay; reports changed/removed symbols, newly broken imports/references, affected tests; verifies disk and index unchanged. |
| `trace_dataflow` | `index_dataflow.py` | `sources`, `sinks`, `sanitizers`, `source_params`, `entry`, `depth`, `limit`. Paths carry line provenance and explicit `unresolved` hops; no path is never proof of safety. |
| `plan_refactor` | `index_refactor_plan.py` | `kind=move` (`symbol`, `dest_file`, `source_file`) or `kind=signature` (`symbol`, `new_params`). Lists import lines/call sites and collisions; never applies; run `check_edit_safe` afterwards. |

Not verified: behaviour against real indexed repositories through the MCP wiring (tests use a fake context).
