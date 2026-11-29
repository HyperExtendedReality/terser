"""Compare two local Antigravity transcripts from the same task and model."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vendor.tokeneconomizer.trace.antigravity import _prompt_text

_USAGE_FIELDS = ("input_tokens", "cache_read_tokens", "output_tokens")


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
        **{field: totals[field] if seen[field] else None for field in _USAGE_FIELDS},
        "token_reporting_turns": seen,
        "elapsed_seconds": round((max(times) - min(times)).total_seconds(), 3) if len(times) >= 2 else None,
        "success": success,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", required=True, type=Path)
    parser.add_argument("--after", required=True, type=Path)
    for label in ("before", "after"):
        parser.add_argument(f"--{label}-result", choices=("pass", "fail"), required=True,
                            help="Outcome from the same external task acceptance check")
    args = parser.parse_args(argv)
    try:
        before_prompts, before_models, before = summarize(args.before, args.before_result == "pass")
        after_prompts, after_models, after = summarize(args.after, args.after_result == "pass")
        if before_prompts != after_prompts:
            raise ValueError("Transcripts have different explicit prompts")
        if before_models != after_models:
            raise ValueError("Transcripts have different reported model sequences")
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
    print(json.dumps({"reported_models": before_models, "before": before, "after": after,
                      "after_minus_before": deltas}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
