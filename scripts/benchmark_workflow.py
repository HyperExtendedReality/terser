"""Compare two local Antigravity transcripts from the same task and model."""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vendor.tokeneconomizer.trace.antigravity import _prompt_text

_USAGE_FIELDS = ("input_tokens", "cache_read_tokens", "output_tokens")


def latency_distribution(samples: list[float] | None) -> dict | None:
    """Summarize evaluator-measured, same-kind latency samples in seconds."""
    if not samples:
        return None
    if any(not math.isfinite(value) or value < 0 for value in samples):
        raise ValueError("latency samples must be finite, nonnegative seconds")
    ordered = sorted(samples)
    def percentile(p: float) -> float:
        # Nearest-rank quantiles never invent a value between observed samples.
        return ordered[max(0, math.ceil(p * len(ordered)) - 1)]
    return {"count": len(ordered), "min": ordered[0], "median": percentile(0.5),
            "p95": percentile(0.95), "max": ordered[-1],
            "mean": sum(ordered) / len(ordered), "units": "seconds",
            "method": "nearest-rank", "source": "evaluator supplied"}


DEFAULT_CACHE_RATIOS = (0.0, 0.1, 0.25, 0.5, 1.0)


def cache_price_sensitivity(before: dict, after: dict, ratios=DEFAULT_CACHE_RATIOS, output_ratio: float = 5.0) -> dict:
    """Cost in uncached-input-token equivalents under several cache-read prices.

    cost = input_tokens + ratio * cache_read_tokens + output_ratio * output_tokens, where ratio is the
    cache-read price as a fraction of the uncached input price. Assumes input_tokens excludes cache reads.
    Evaluator-chosen ratios, not provider prices; unknown when any usage total is incomplete."""
    fields = ("input_tokens", "cache_read_tokens", "output_tokens")
    if any(r < 0 or not math.isfinite(r) for r in (*ratios, output_ratio)):
        raise ValueError("price ratios must be finite and nonnegative")
    if any(arm[f] is None for arm in (before, after) for f in fields):
        return {"status": "unknown", "reason": "per-turn usage incomplete in at least one arm"}

    def cost(arm, ratio):
        return arm["input_tokens"] + ratio * arm["cache_read_tokens"] + output_ratio * arm["output_tokens"]

    rows = []
    for ratio in ratios:
        b, a = cost(before, ratio), cost(after, ratio)
        rows.append({"cache_read_price_ratio": ratio, "before": round(b, 3), "after": round(a, 3),
                     "delta": round(a - b, 3), "delta_pct": round((a - b) / b * 100, 2) if b else None})
    signs = {(row["delta"] > 0) - (row["delta"] < 0) for row in rows}
    return {"status": "ok", "output_price_ratio": output_ratio, "unit": "uncached-input-token equivalents",
            "rows": rows, "direction_stable": len(signs) == 1,
            "note": "If direction_stable is false, the conclusion depends on the cache-read price."}


def summarize(path: Path, success: bool) -> tuple[list[str], tuple[str, ...], dict]:
    prompts: list[str] = []
    models: list[str] = []
    times: list[datetime] = []
    totals = dict.fromkeys(_USAGE_FIELDS, 0)
    seen = dict.fromkeys(_USAGE_FIELDS, 0)
    model_turns = tool_calls = 0
    with path.open(encoding="utf-8-sig") as handle:
        for index, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"{path}:{index}: invalid JSON") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{index}: expected an object")
            kind, source = row.get("type"), row.get("source")
            if kind == "USER_INPUT" and source == "USER_EXPLICIT":
                prompts.append(_prompt_text(row))
            if not prompts:
                continue
            if kind in ("USER_INPUT", "PLANNER_RESPONSE", "FINISH") or source == "MODEL":
                stamp = row.get("created_at")
                if isinstance(stamp, str):
                    try:
                        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    except ValueError:
                        pass
                    else:
                        if parsed.tzinfo is not None:
                            times.append(parsed)
            if kind != "PLANNER_RESPONSE":
                continue
            model_turns += 1
            model = row.get("model")
            if isinstance(model, str) and model and (not models or model != models[-1]):
                models.append(model)
            calls = row.get("tool_calls")
            if isinstance(calls, list):
                tool_calls += sum(isinstance(call, dict) and call.get("name") not in ("finish", None) for call in calls)
            for field in _USAGE_FIELDS:
                value = row.get(field)
                if type(value) is int and value >= 0:
                    totals[field] += value
                    seen[field] += 1
    if not prompts or not model_turns:
        raise ValueError(f"{path}: expected explicit user prompts and planner responses")
    return prompts, tuple(models), {
        "user_turns": len(prompts), "model_turns": model_turns, "tool_calls": tool_calls,
        **{field: totals[field] if seen[field] == model_turns else None for field in _USAGE_FIELDS},
        "token_reporting_turns": seen,
        "token_partial_totals": {field: totals[field] if 0 < seen[field] < model_turns else None
                                 for field in _USAGE_FIELDS},
        "elapsed_seconds": round((max(times) - min(times)).total_seconds(), 3) if len(times) >= 2 else None,
        "success": success,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", required=True, type=Path)
    parser.add_argument("--after", required=True, type=Path)
    parser.add_argument("--logical-tasks", type=int, help="Number of equivalent logical tasks represented in each transcript, supplied by the evaluator")
    parser.add_argument("--workload-class", help="Evaluator-supplied workload category")
    parser.add_argument("--agent-cohort", help="Evaluator-supplied description of included main and subagents")
    parser.add_argument("--main-agents", type=int, help="Evaluator-supplied number of main agents represented in each arm")
    parser.add_argument("--subagents", type=int, help="Evaluator-supplied number of subagents represented in each arm")
    parser.add_argument("--batching", help="Evaluator-supplied definition of batching and logical operations")
    parser.add_argument("--cache-read-price-ratio", type=float, action="append", metavar="RATIO",
                        help="Cache-read price as a fraction of uncached input price; repeat for a sensitivity sweep")
    parser.add_argument("--output-price-ratio", type=float, default=5.0,
                        help="Output token price as a multiple of uncached input price (default 5)")
    parser.add_argument("--latency-definition", help="Common definition of the evaluator-measured latency samples")
    for label in ("before", "after"):
        parser.add_argument(f"--{label}-latency-seconds", type=float, action="append", metavar="SECONDS",
                            help="Repeat for each measured latency sample; requires matching samples and a common definition")
    for label in ("before", "after"):
        parser.add_argument(f"--{label}-result", choices=("pass", "fail"), required=True,
                            help="Outcome from the same external task acceptance check")
    args = parser.parse_args(argv)
    if args.logical_tasks is not None and args.logical_tasks < 1:
        parser.error("--logical-tasks must be positive")
    if args.main_agents is not None and args.main_agents < 1:
        parser.error("--main-agents must be positive")
    if args.subagents is not None and args.subagents < 0:
        parser.error("--subagents must be nonnegative")
    latency_args = (args.before_latency_seconds, args.after_latency_seconds)
    if any(latency_args) and (not all(latency_args) or not args.latency_definition):
        parser.error("latency samples require both arms and --latency-definition")
    try:
        latency = {"before": latency_distribution(args.before_latency_seconds),
                   "after": latency_distribution(args.after_latency_seconds)}
        sensitivity = None  # filled after both arms are summarized
        before_prompts, before_models, before = summarize(args.before, args.before_result == "pass")
        after_prompts, after_models, after = summarize(args.after, args.after_result == "pass")
        if before_prompts != after_prompts:
            raise ValueError("Transcripts have different explicit prompts")
        if before_models != after_models:
            raise ValueError("Transcripts have different reported model sequences")
        sensitivity = cache_price_sensitivity(before, after, tuple(args.cache_read_price_ratio or DEFAULT_CACHE_RATIOS),
                                              args.output_price_ratio)
    except (OSError, ValueError) as exc:
        print(f"Workflow benchmark: {exc}", file=sys.stderr)
        return 1
    deltas = {
        field: round(after[field] - before[field], 3)
        for field in ("model_turns", "tool_calls", "elapsed_seconds", *_USAGE_FIELDS)
        if before[field] is not None and after[field] is not None
        and (field not in _USAGE_FIELDS or (
            before["token_reporting_turns"][field] == before["model_turns"]
            and after["token_reporting_turns"][field] == after["model_turns"]
        ))
    }
    normalized = None
    if args.logical_tasks is not None:
        normalized = {}
        for name, result in (("before", before), ("after", after)):
            normalized[name] = {
                field: result[field] / args.logical_tasks
                for field in ("model_turns", "tool_calls", "elapsed_seconds", *_USAGE_FIELDS)
                if result[field] is not None and (field not in _USAGE_FIELDS or
                    result["token_reporting_turns"][field] == result["model_turns"])
            }
    print(json.dumps({"reported_models": before_models, "before": before, "after": after,
                      "after_minus_before": deltas,
                      "normalization": {"logical_tasks_per_run": args.logical_tasks,
                                        "workload_class": args.workload_class,
                                        "agent_cohort": args.agent_cohort,
                                        "main_agents_per_run": args.main_agents,
                                        "subagents_per_run": args.subagents,
                                        "batching_definition": args.batching,
                                        "per_logical_task": normalized},
                      "cache_price_sensitivity": sensitivity,
                      "latency_samples": {"definition": args.latency_definition, **latency},
                      "limitations": ["Observational comparison; differences are not necessarily caused by Terser.",
                                      "Task counts, outcomes, workload and agent coverage are evaluator supplied.",
                                      "Incomplete per-turn token totals are marked unknown; reported partial sums are not full usage.",
                                      "Metrics cover only the supplied transcripts; agent counts are evaluator supplied and omitted activity is not inferred.",
                                      "Latency samples are evaluator supplied and must use the same measurement definition; they are not inferred from transcript timestamps."]}, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
