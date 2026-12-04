# Measurement, accounting and evaluation

Everything here is offline and read-only. Real provider/host runs are NOT executed in this repository; the
harnesses take injected callables and are tested with fakes. Anything marked "unverified" needs a real run.

## Evidence labels (`runtime/accounting_evidence.py`)
`measured` (provider usage/bill), `estimated` (local model, chars/4, constant re-reads, price table), `unavailable`
(unknown, never zero). Totals are `partial` when an input is missing; unknown or future models are *unpriced*,
not defaulted. Usage dialects (Claude, OpenAI/Codex, Gemini) are normalized to disjoint classes so cache reads are
never double counted. Pricing carries `pricing_version` (model_catalog.VERIFIED) and provider. Dollar totals are
API-equivalent list prices, not bills; `reconcile_to_billed` compares against a supplied billed sum.

Related pure functions: `reported_thinking_tokens` (dedupe by message id, keep max, missing = unknown),
`saved_cost_observed` (observed later calls bounded by compaction/session end, constant fallback labelled),
`cost_anatomy` (prefix re-read / growth / fresh input / output, thinking as a subset), `terser_caused_misses`
(+ `analytics.attribute_cache_misses(st, mutation_events=...)`, write-premium term, `inferred_coincident` when another
cause overlaps), `net_context_delivered` (gross vs net after attributed recovery; unattributed recoveries are listed,
never netted), `cost_sensitivity` (cache-price grid).

## Token estimator (`runtime/token_estimator.py`)
Optional per-(model, content class) chars-per-token fitted from transcript usage deltas (fresh + cache-write tokens,
cache reads excluded), validated on held-out sessions, persisted with sample sizes, chars/4 fallback.
`config.estimate_tokens_calibrated` is the opt-in call.

## Paired runs and pre-registration (`scripts/eval_paired_runs.py`)
`lock` writes a manifest with a SHA-256; `run_paired` (final phase) refuses an unlocked or modified manifest and
`analyze` refuses records from another manifest. Symmetric exclusions, gold-patch control, recorded retries/failures,
pilot vs final phases, host-version drift flag, paired bootstrap CIs, exact McNemar paired success, cost per verified
success (all attempts billed), cache-price sensitivity. Procedure for a real study: write manifest, lock, run pilot
only on `phase: pilot` tasks, then run final once; publish the locked hash with the results.

## Other evaluators
* `scripts/eval_compaction_resume.py`: held-out, session-grouped advisory precision/recall, stale checkpoints, cold
  resume, incorrect-action rate; synthetic and real kept separate; split leakage rejected.
* `scripts/eval_workflow_normalize.py`: per-logical-task and main/subagent denominators, matched cohorts, latency
  distributions, cache-price sensitivity; observational output is labelled noncausal.
* `scripts/eval_symbol_retrieval.py` + `scripts/fixtures/symbol_retrieval_manifest.json`: pinned revisions
  (40-hex, synthetic fixture exempt), tokenizer name/version, declared response overhead, equivalent-evidence
  comparison with CIs. Per-lookup only, not whole-session.
* `scripts/opportunity_report.py --native claude|codex <transcript>`: replays the real compressor on recorded output
  in a fresh throwaway `TERSER_HOME` per session; never executes commands; hypothetical, may be lossy.
* `runtime/learn_rules.py`: `terse learn` back end; proposals only, per-rule approval, text output, never writes rules.
* `runtime/accounting_advice.py`: longitudinal advice (evidence window, CI, expiry), subagent cache analysis
  (advisory, subscription vs API), nudge follow-through (non-causal, censored windows).
* `runtime/accounting_host_audit.py`: per-host injected-token audit (labelled estimates, env names only) and
  advisory `respondToBashCommands` / `ENABLE_TOOL_SEARCH` rows ("may apply"; never edits settings).
