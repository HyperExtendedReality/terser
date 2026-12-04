#!/usr/bin/env python3
"""Compaction/resume decision evaluation on held-out sessions (offline, local data only).

Input JSON: ``{"sessions": [...]}``; each session::

    {"session_id", "split": "tune"|"heldout", "synthetic": bool,
     "advisories": [{"turn", "kind": "compact"|"checkpoint"}],
     "needed_windows": [{"start", "end"}],          # turn ranges where compaction was actually warranted
     "checkpoints": [{"turn", "stale": bool}],      # checkpoints used at resume ("stale": workspace moved on)
     "resume": {"facts_required", "facts_recovered", "context_tokens_after"} | null,
     "actions": {"total", "incorrect"} | null}

Metrics (held-out only; synthetic and real are reported separately and never blended): advisory precision
(advisory turn falls in a needed window) and recall (needed window contains an advisory), missed windows, stale
checkpoints, cold-resume fact recovery, mean post-resume context, incorrect-action rate. Sessions are grouped:
a session id in both splits is rejected as leakage. Transcripts stay local; no text content is read here.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runtime.accounting_stats import bootstrap_ci, wilson_interval


def _rate(num: int, den: int) -> dict[str, Any]:
    return {"value": (num / den) if den else None, "n": den, "wilson95": wilson_interval(num, den)}


def _evaluate_group(sessions: list[dict[str, Any]]) -> dict[str, Any]:
    tp = adv = covered = windows = stale = ckpts = 0
    req = rec = 0
    ctx: list[Any] = []
    bad = acts = 0
    unknown_resume = unknown_actions = 0
    for s in sessions:
        wins = [(int(w["start"]), int(w["end"])) for w in s.get("needed_windows") or []]
        turns = [int(a["turn"]) for a in s.get("advisories") or [] if a.get("kind") == "compact"]
        adv += len(turns)
        tp += sum(1 for t in turns if any(a <= t <= b for a, b in wins))
        windows += len(wins)
        covered += sum(1 for a, b in wins if any(a <= t <= b for t in turns))
        for c in s.get("checkpoints") or []:
            ckpts += 1
            stale += 1 if c.get("stale") else 0
        r = s.get("resume")
        if isinstance(r, dict) and isinstance(r.get("facts_required"), int):
            req += r["facts_required"]
            rec += min(int(r.get("facts_recovered") or 0), r["facts_required"])
            ctx.append(r.get("context_tokens_after"))
        else:
            unknown_resume += 1
        a = s.get("actions")
        if isinstance(a, dict) and isinstance(a.get("total"), int):
            acts += a["total"]
            bad += int(a.get("incorrect") or 0)
        else:
            unknown_actions += 1
    return {
        "sessions": len(sessions),
        "advisory_precision": _rate(tp, adv), "advisory_recall": _rate(covered, windows),
        "missed_windows": windows - covered, "false_advisories": adv - tp,
        "stale_checkpoint_rate": _rate(stale, ckpts),
        "cold_resume_fact_recovery": _rate(rec, req), "resumes_unknown": unknown_resume,
        "context_after_resume_tokens": bootstrap_ci(ctx),
        "incorrect_action_rate": _rate(bad, acts), "sessions_actions_unknown": unknown_actions,
    }


def evaluate(data: dict[str, Any]) -> dict[str, Any]:
    sessions = data.get("sessions")
    if not isinstance(sessions, list):
        raise ValueError("'sessions' list required")
    by_split: dict[str, set[str]] = {"tune": set(), "heldout": set()}
    for s in sessions:
        if s.get("split") not in by_split or not s.get("session_id"):
            raise ValueError("every session needs session_id and split in {tune, heldout}")
        by_split[s["split"]].add(str(s["session_id"]))
    leaked = sorted(by_split["tune"] & by_split["heldout"])
    if leaked:
        raise ValueError(f"session ids appear in both tune and heldout splits: {leaked}")
    held = [s for s in sessions if s["split"] == "heldout"]
    out: dict[str, Any] = {"heldout_only": True, "tune_sessions_ignored": len(sessions) - len(held)}
    for label, flag in (("real_measured", False), ("synthetic", True)):
        grp = [s for s in held if bool(s.get("synthetic")) is flag]
        out[label] = _evaluate_group(grp) if grp else None
    out["notes"] = ["synthetic results demonstrate the harness only and say nothing about real behaviour",
                    "rates are descriptive with Wilson intervals; unknown resume/action data is excluded, not zero"]
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("sessions", type=Path)
    a = ap.parse_args(argv)
    print(json.dumps(evaluate(json.loads(a.sessions.read_text(encoding="utf-8"))), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
