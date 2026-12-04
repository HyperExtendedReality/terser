#!/usr/bin/env python3
"""Reproducible symbol-retrieval comparison harness (offline; arms are injected callables).

Manifest (see scripts/fixtures/symbol_retrieval_manifest.json)::

    {"tokenizer": {"name", "version"}, "response_overhead_tokens": {arm: int},
     "repos": [{"id", "url", "revision": <40-hex>, "synthetic": bool}],
     "queries": [{"id", "repo", "query", "expected_evidence": [substrings], "state": "cold"|"warm"}]}

``retrieve(arm, query) -> {"response": str, "calls": int, "recovery_calls": int}`` is supplied by the caller.
Real runs need the pinned repositories checked out at the pinned revisions and real arm adapters, none of which
exist in this repo's CI: only the synthetic fixture is runnable offline. A non-synthetic repo with a non-40-hex
revision is rejected, so a published comparison always names exact sources.

Reported per arm: tokens per lookup = response tokens (supplied counter) + that arm's declared tool response
overhead, correctness (all expected evidence substrings present), recovery calls. The headline comparison uses
only queries BOTH arms answered correctly (equivalent evidence), with paired bootstrap CIs. These are per-lookup
figures; they do not describe whole-session outcomes.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runtime.accounting_stats import paired_bootstrap, wilson_interval

_REV = re.compile(r"^[0-9a-f]{40}$")


def validate(m: dict[str, Any]) -> None:
    tk = m.get("tokenizer") or {}
    if not tk.get("name") or not tk.get("version"):
        raise ValueError("tokenizer name and version are required")
    for r in m.get("repos", []):
        if not r.get("synthetic") and not _REV.match(str(r.get("revision") or "")):
            raise ValueError(f"repo {r.get('id')}: a 40-hex pinned revision is required")
    ids = {r["id"] for r in m.get("repos", [])}
    if not m.get("queries") or any(q.get("repo") not in ids or not q.get("expected_evidence") for q in m["queries"]):
        raise ValueError("queries need a known repo and non-empty expected_evidence")
    if len(m.get("response_overhead_tokens", {})) < 2:
        raise ValueError("response_overhead_tokens must name every arm")


def run(manifest: dict[str, Any], retrieve: Callable[[str, dict[str, Any]], dict[str, Any]],
        count_tokens: Callable[[str], int], *, seed: int = 0) -> dict[str, Any]:
    validate(manifest)
    arms = list(manifest["response_overhead_tokens"])
    rows: dict[str, dict[str, dict[str, Any]]] = {a: {} for a in arms}
    for q in manifest["queries"]:
        for arm in arms:
            try:
                res = retrieve(arm, q)
                text = str(res.get("response") or "")
                ok = all(e in text for e in q["expected_evidence"])
                rows[arm][q["id"]] = {"tokens": count_tokens(text) + int(manifest["response_overhead_tokens"][arm]),
                                      "correct": ok, "calls": int(res.get("calls") or 1),
                                      "recovery_calls": int(res.get("recovery_calls") or 0), "error": None}
            except Exception as exc:
                rows[arm][q["id"]] = {"tokens": None, "correct": False, "calls": None, "recovery_calls": None,
                                      "error": f"{type(exc).__name__}"}
    base, other = arms[0], arms[1]
    both = [q["id"] for q in manifest["queries"] if rows[base][q["id"]]["correct"] and rows[other][q["id"]]["correct"]]
    per_arm = {}
    for arm in arms:
        r = list(rows[arm].values())
        per_arm[arm] = {"queries": len(r), "correct": sum(x["correct"] for x in r),
                        "correct_wilson95": wilson_interval(sum(x["correct"] for x in r), len(r)),
                        "recovery_calls": sum(x["recovery_calls"] or 0 for x in r), "errors": sum(1 for x in r if x["error"])}
    return {
        "tokenizer": manifest["tokenizer"], "repos": manifest["repos"], "arms": per_arm,
        "equivalent_evidence_queries": len(both),
        "per_lookup_token_difference": {**paired_bootstrap([(rows[base][i]["tokens"], rows[other][i]["tokens"]) for i in both],
                                                            seed=seed), "units": f"{other} minus {base}, tokens per lookup"},
        "state_breakdown": {s: sum(1 for q in manifest["queries"] if q.get("state") == s) for s in ("cold", "warm")},
        "scope": "per-lookup only; includes declared response overhead; excludes whole-session outcomes",
        "synthetic": all(r.get("synthetic") for r in manifest["repos"]),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("manifest", type=Path)
    a = ap.parse_args(argv)
    validate(json.loads(a.manifest.read_text(encoding="utf-8")))
    print("manifest valid; supply arm adapters through run() to execute (no provider adapters ship here)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
