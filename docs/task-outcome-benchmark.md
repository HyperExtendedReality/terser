# Paired task outcome benchmark

`python scripts/benchmark_task_outcomes.py path/to/manifest.json` runs the same independent functional and security checks on two completed workspaces per task. The agent runs are performed separately; this tool does not invoke a model or claim that the check suite covers every failure mode.

**Only use trusted manifests and checkouts.** Commands are executed without a shell, but are not sandboxed and have the privileges of the current user. Commands should be read-only checks, since they are run sequentially. Use a separate disposable checkout for each arm and keep the acceptance suite outside agent control when designing real evaluations.

Example (replace commands and paths with your own):

```json
{
  "tasks": [{
    "id": "fix-auth-01",
    "base_revision": "pinned-commit-id",
    "baseline": {"workspace": "baseline", "input_tokens": 100000, "output_tokens": 20000},
    "treatment": {"workspace": "treatment", "input_tokens": 85000, "output_tokens": 18000},
    "functional": [["python", "acceptance/test_functional.py"]],
    "security": [["python", "acceptance/test_security.py"]]
  }]
}
```

Paths are relative to the manifest. Each command is an argument array; no shell expansion is performed. Each check has a 60-second timeout by default (`--timeout` changes it). The report includes individual exit codes, aggregate task pass counts and optional caller-reported token/elapsed metrics. Missing or invalid metrics are `null`; these metrics and the stated base revision are not independently verified. A failed, missing or timed-out check is recorded as a failure; the program returns zero when it successfully generated a report, even when checks fail. Invalid manifests return exit code 2.

The `paired_reported_metrics` section compares input, uncached input, cache read, cache write, output and tool-call counts independently. Each comparison includes only tasks with valid values for both arms and reports the number excluded. A zero baseline has no percentage change. Supply `uncached_input_tokens` only when the provider or your own clearly documented accounting defines it; input and cache fields can overlap, so the tool does not add them or translate changes into price savings. These numbers are supplied by the caller, not collected from a provider.

An optional nonempty `recovery` array accepts checks in the same form. Supplied recovery checks run for both arms and must pass for the task to count as a verified success. The report separately counts tasks checked and passed; a missing recovery array means recovery was not evaluated, not that it succeeded.

For a useful comparison, use identical prompts, models, starting revisions and independently maintained checks for both arms; repeat tasks across multiple runs and report the sample size and both outcomes. Provider billing, hidden failure modes, and causal effects cannot be established from a single pair.
