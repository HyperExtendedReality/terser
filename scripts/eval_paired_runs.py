#!/usr/bin/env python3
"""Provider-agnostic controlled paired-run harness with a pre-registration manifest.

NOT EXECUTED AGAINST A REAL PROVIDER HERE. The runner takes an injected ``run_task(arm, task)``
callable; the offline tests drive it with fakes. A real provider adapter must be written and
reviewed separately (same model, workspace, tools and prompt for both arms) and is unverified.
A ``--runner pkg.mod:func`` loader imports and executes trusted code you name; never use untrusted code.

Design (see docs/measurement.md):
* Manifest = pre-registration. ``lock_manifest`` records a SHA-256 over canonical JSON; final analysis
  refuses a manifest whose hash differs from the locked one, so task selection, arms, exclusion rules,
  retry policy and seeds cannot change after the fact. Pilot (tuning) tasks are separate from held-out ones.
* Runs per task alternate arm order by a seeded shuffle. Exceptions and infrastructure failures are recorded.
* Exclusions are symmetric: if either arm of a pair has an infrastructure failure the pair is excluded for
  both arms (and recorded). Tasks whose grader fails on the gold patch are excluded from both arms too.
* Missing metrics are unknown, not zero: aggregates use only complete pairs and report how many were dropped.
* Reports: sample sizes, paired bootstrap CIs, paired success (exact McNemar), cost per verified success
  (billed cost of ALL attempts including failures), retries, cache-price sensitivity, host-version drift.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import random
import sys
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runtime.accounting_evidence import cost_sensitivity
from runtime.accounting_stats import finite, mcnemar_exact, paired_bootstrap, wilson_interval

METRICS = ("uncached_input", "cache_read", "cache_write", "output", "thinking", "cost_usd", "latency_s", "tool_calls",
           "recovery_calls")
REQUIRED_MANIFEST = ("name", "arms", "tasks", "exclusion_rules", "retry_policy", "seed", "analysis")
KNOWN_EXCLUSIONS = {"infra_failure_either_arm", "gold_control_failed"}


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def manifest_hash(manifest: dict[str, Any]) -> str:
    body = {k: v for k, v in manifest.items() if k != "locked_sha256"}
    return hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()


def validate_manifest(m: dict[str, Any]) -> None:
    missing = [k for k in REQUIRED_MANIFEST if k not in m]
    if missing:
        raise ValueError(f"manifest missing {missing}")
    if not isinstance(m["arms"], list) or len(m["arms"]) != 2 or len(set(m["arms"])) != 2:
        raise ValueError("exactly two distinct arms are required (baseline first)")
    ids = [t.get("id") for t in m["tasks"]]
    if not ids or len(set(ids)) != len(ids) or any(not i for i in ids):
        raise ValueError("tasks need unique non-empty ids")
    for t in m["tasks"]:
        if t.get("phase") not in ("pilot", "final"):
            raise ValueError(f"task {t['id']}: phase must be 'pilot' or 'final'")
        if not t.get("base_revision") or not t.get("input_sha256"):
            raise ValueError(f"task {t['id']}: base_revision and input_sha256 are required")
    unknown = set(m["exclusion_rules"]) - KNOWN_EXCLUSIONS
    if unknown:
        raise ValueError(f"unknown exclusion rules {sorted(unknown)}")
    if not isinstance(m["retry_policy"], dict) or "max_attempts" not in m["retry_policy"]:
        raise ValueError("retry_policy.max_attempts is required")


def lock_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    validate_manifest(manifest)
    locked = dict(manifest)
    locked["locked_sha256"] = manifest_hash(manifest)
    return locked


def verify_locked(manifest: dict[str, Any]) -> None:
    want = manifest.get("locked_sha256")
    if not want:
        raise ValueError("manifest is not locked")
    if manifest_hash(manifest) != want:
        raise ValueError("manifest changed after locking (hash mismatch)")


def _norm(result: Any) -> dict[str, Any]:
    r = result if isinstance(result, dict) else {}
    usage = r.get("usage") if isinstance(r.get("usage"), dict) else {}
    out: dict[str, Any] = {m: None for m in METRICS}
    for k in ("uncached_input", "cache_read", "cache_write", "output", "thinking"):
        out[k] = finite(usage.get(k))
    for k in ("cost_usd", "latency_s", "tool_calls", "recovery_calls"):
        out[k] = finite(r.get(k))
    out["success"] = r.get("success") if isinstance(r.get("success"), bool) else None
    out["infra_failure"] = bool(r.get("infra_failure"))
    out["failure"] = str(r["failure"])[:300] if r.get("failure") else None
    out["host_version"] = str(r.get("host_version") or "unknown")
    return out


def run_paired(manifest: dict[str, Any], run_task: Callable[[str, dict[str, Any]], dict[str, Any]], *,
               phase: str = "final", grade: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
               gold_control: Callable[[dict[str, Any]], bool] | None = None, repeats: int = 1) -> dict[str, Any]:
    """Execute every task of ``phase`` in both arms and return raw records (no analysis).

    ``run_task(arm, task)`` returns ``{"usage": {...}, "cost_usd", "latency_s", "tool_calls", "success",
    "recovery_calls", "infra_failure", "failure", "host_version", "result"}``. ``grade(task, result)``, if given,
    overrides ``success``. ``gold_control(task)`` must return True when the grader accepts the gold patch.
    Retries: at most ``retry_policy.max_attempts`` attempts per (task, arm, repeat), every attempt recorded;
    an attempt is retried only on infrastructure failure, per the registered policy.
    """
    if phase == "final":
        verify_locked(manifest)
    else:
        validate_manifest(manifest)
    rng = random.Random(manifest["seed"])
    attempts_max = int(manifest["retry_policy"]["max_attempts"])
    records: list[dict[str, Any]] = []
    gold_failed: list[str] = []
    for task in [t for t in manifest["tasks"] if t["phase"] == phase]:
        if gold_control is not None and not gold_control(task):
            gold_failed.append(task["id"])
            continue
        for rep in range(repeats):
            order = list(manifest["arms"])
            rng.shuffle(order)
            for arm in order:
                for attempt in range(1, attempts_max + 1):
                    try:
                        raw = run_task(arm, task)
                    except Exception as exc:  # recorded, never swallowed silently
                        raw = {"infra_failure": True, "failure": f"runner exception: {type(exc).__name__}: {exc}"}
                    rec = _norm(raw)
                    if grade is not None and not rec["infra_failure"]:
                        try:
                            rec["success"] = bool(grade(task, raw))
                        except Exception as exc:
                            rec["success"], rec["failure"] = None, f"grader exception: {type(exc).__name__}: {exc}"
                    rec.update(task=task["id"], arm=arm, repeat=rep, attempt=attempt, phase=phase)
                    records.append(rec)
                    if not rec["infra_failure"]:
                        break
    return {"manifest_sha256": manifest.get("locked_sha256"), "phase": phase, "records": records,
            "gold_control_failed_tasks": gold_failed, "gold_control_ran": gold_control is not None}


def _final_attempt(records: list[dict[str, Any]]) -> dict[tuple[str, int, str], dict[str, Any]]:
    last: dict[tuple[str, int, str], dict[str, Any]] = {}
    for r in records:
        k = (r["task"], r["repeat"], r["arm"])
        if k not in last or r["attempt"] > last[k]["attempt"]:
            last[k] = r
    return last


def analyze(manifest: dict[str, Any], run: dict[str, Any], *, price: dict[str, float] | None = None,
            seed: int = 0, resamples: int = 5000) -> dict[str, Any]:
    """Paired analysis of ``run_paired`` output. Final-phase analysis requires the locked manifest to match."""
    if run.get("phase") == "final":
        verify_locked(manifest)
        if run.get("manifest_sha256") != manifest.get("locked_sha256"):
            raise ValueError("run records were produced under a different manifest")
    base, treat = manifest["arms"]
    records = run["records"]
    last = _final_attempt(records)
    excluded: list[dict[str, Any]] = []
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    keys = sorted({(t, r) for (t, r, _a) in last})
    for task, rep in keys:
        a, b = last.get((task, rep, base)), last.get((task, rep, treat))
        if a is None or b is None:
            excluded.append({"task": task, "repeat": rep, "reason": "missing_arm_record"})
        elif "infra_failure_either_arm" in manifest["exclusion_rules"] and (a["infra_failure"] or b["infra_failure"]):
            excluded.append({"task": task, "repeat": rep, "reason": "infra_failure_either_arm",
                             "arms_failed": [x["arm"] for x in (a, b) if x["infra_failure"]]})
        else:
            pairs.append((a, b))
    for t in run.get("gold_control_failed_tasks", []):
        excluded.append({"task": t, "repeat": None, "reason": "gold_control_failed"})
    kw = {"seed": seed, "resamples": resamples}
    metrics = {m: paired_bootstrap([(a[m], b[m]) for a, b in pairs], **kw) for m in METRICS}
    ok_pairs = [(a, b) for a, b in pairs if a["success"] is not None and b["success"] is not None]
    only_base = sum(1 for a, b in ok_pairs if a["success"] and not b["success"])
    only_treat = sum(1 for a, b in ok_pairs if b["success"] and not a["success"])
    succ = {arm: sum(1 for a, b in ok_pairs if (a if arm == base else b)["success"]) for arm in (base, treat)}
    cost: dict[str, Any] = {}
    for arm in (base, treat):
        arm_recs = [r for r in records if r["arm"] == arm and not any(
            e["task"] == r["task"] and e["reason"] != "missing_arm_record" and (e["repeat"] in (None, r["repeat"])) for e in excluded)]
        costs = [r["cost_usd"] for r in arm_recs]
        known = all(c is not None for c in costs)
        verified = sum(1 for r in _final_attempt(arm_recs).values() if r["success"] is True)
        total = sum(costs) if known and costs else None
        cost[arm] = {"attempts": len(arm_recs), "retries": sum(1 for r in arm_recs if r["attempt"] > 1),
                     "verified_successes": verified, "total_billed_cost_usd": total,
                     "cost_per_verified_success_usd": (total / verified) if total is not None and verified else None,
                     "partial": not known, "note": "includes cost of failed and retried attempts"}
    sens = None
    if price:
        sens = {}
        for arm in (base, treat):
            rs = [r for p in pairs for r in p if r["arm"] == arm]
            tok = {k: (sum(r[k] for r in rs) if rs and all(r[k] is not None for r in rs) else None)
                   for k in ("uncached_input", "cache_read", "cache_write", "output")}
            sens[arm] = cost_sensitivity({"fresh_input": tok["uncached_input"], "cache_read": tok["cache_read"],
                                          "cache_write": tok["cache_write"], "output": tok["output"]}, price)
    hosts: dict[str, set[str]] = {}
    for r in records:
        hosts.setdefault(r["arm"], set()).add(r["host_version"])
    all_hosts = set().union(*hosts.values()) if hosts else set()
    return {
        "phase": run.get("phase"), "manifest_sha256": manifest.get("locked_sha256"), "arms": [base, treat],
        "pairs_analyzed": len(pairs), "excluded": excluded, "failed_runs_recorded": sum(
            1 for r in records if r["success"] is False or r["failure"]),
        "metric_differences": {m: {**v, "units": f"{treat} minus {base}"} for m, v in metrics.items()},
        "paired_success": {"pairs": len(ok_pairs), "pairs_success_unknown": len(pairs) - len(ok_pairs), "success": succ,
                           "wilson95": {arm: wilson_interval(succ[arm], len(ok_pairs)) for arm in succ},
                           f"only_{base}_succeeded": only_base, f"only_{treat}_succeeded": only_treat,
                           "mcnemar": mcnemar_exact(only_base, only_treat)},
        "cost_per_verified_success": cost, "cache_price_sensitivity": sens,
        "host_version_drift": len(all_hosts) > 1, "host_versions": {k: sorted(v) for k, v in hosts.items()},
        "token_reduction_vs_price": "compare uncached_input/output differences with cost_usd and the sensitivity grid; "
                                    "a lower token count is not automatically a lower bill",
        "causal_claim": "randomized arm order within pairs; held-out claim valid only for phase=final with a locked manifest",
        "unverified": "no real provider was called by this harness; adapters and provider usage are the caller's responsibility",
    }


def _load_callable(spec: str) -> Callable[..., Any]:
    mod, _, attr = spec.partition(":")
    return getattr(importlib.import_module(mod), attr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("lock", help="validate a manifest and write it with locked_sha256")
    p.add_argument("manifest", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("run", help="run with a trusted --runner pkg.mod:func (executes that code)")
    p.add_argument("manifest", type=Path)
    p.add_argument("--runner", required=True)
    p.add_argument("--phase", default="final", choices=["pilot", "final"])
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--repeats", type=int, default=1)
    p = sub.add_parser("analyze")
    p.add_argument("manifest", type=Path)
    p.add_argument("run", type=Path)
    a = ap.parse_args(argv)
    manifest = json.loads(a.manifest.read_text(encoding="utf-8"))
    if a.cmd == "lock":
        a.out.write_text(json.dumps(lock_manifest(manifest), indent=2), encoding="utf-8")
    elif a.cmd == "run":
        res = run_paired(manifest, _load_callable(a.runner), phase=a.phase, repeats=a.repeats)
        a.out.write_text(json.dumps(res, indent=2), encoding="utf-8")
    else:
        print(json.dumps(analyze(manifest, json.loads(a.run.read_text(encoding="utf-8"))), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
