# Local compaction and resume evaluation

`python scripts/benchmark_compaction.py annotations.json` evaluates supplied
decision and outcome labels. The file is read locally and the report includes
only aggregate counts; no transcript text is required. The evaluator does not
invoke an agent or independently confirm any labels or provider usage.

Each session has a unique `id`, `split` (`calibration` or `held_out`), `source`
(`synthetic` or `observed`), and a nonempty `decisions` array. The evaluator
validates all sessions, excludes calibration sessions from results, rejects
duplicate IDs across splits, and separates synthetic from observed results.
Exact ID checks cannot detect overlapping content or ensure an unbiased split.

Each decision requires boolean `expected_compaction` and `advised_compaction`.
If compaction was advised, an optional `checkpoint` may be `fresh`, `stale`, or
`missing`; an omitted value is counted as unknown. Optional boolean fields
`cold_resume_success` and `incorrect_action` are reported only where present.
Optional nonnegative integer `context_tokens` and `context_budget` are compared
when both are present. Use independently scored references, and define what
constitutes a correct action and a successful cold resume before annotation.

```json
{"sessions":[{"id":"held-out-1","split":"held_out","source":"synthetic",
 "decisions":[{"expected_compaction":true,"advised_compaction":true,
 "checkpoint":"fresh","cold_resume_success":true,"incorrect_action":false,
 "context_tokens":4000,"context_budget":8000}]}]}
```

Precision, recall, checkpoint counts, cold-resume success, incorrect-action
rates, and context-budget exceedances are decision-weighted. Their denominators
are shown; unavailable rates are `null`. Longer sessions therefore contribute
more decisions. Keep observed inputs private, label synthetic fixtures honestly,
and do not interpret these offline annotations as provider-backed agent runs or
causal evidence of improvements.
