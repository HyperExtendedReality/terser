#!/usr/bin/env python3
"""Score `get_class_hierarchy` / `find_implementations` against the labeled set.

    python scripts/eval_hierarchy.py [--json] [--cases tests/fixtures/hierarchy_labeled/cases.json]

Every case declares source files and labels for each child class:
  * ``edges``      correct base resolutions: [child_file, Child, base_file, Base]
  * ``ambiguous``  bases that must NOT be linked because the evidence cannot decide: [child_file, Child, Base]
  * ``unresolved`` bases with no indexed definition (external, dynamic): [child_file, Child, Base]
A label may carry ``"known_gap": true``: still scored (recall counts it) but listed separately so a gap is
never hidden. Metrics, per category and overall:
  * link precision   resolved edges that are labeled correct / resolved edges (a wrong link is the worst outcome)
  * link recall      labeled edges that were resolved
  * abstention       ambiguous/unresolved labels reported as such instead of linked
  * wrong_links      resolved edges that contradict a label (must stay 0)
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DEFAULT_CASES = ROOT / "tests" / "fixtures" / "hierarchy_labeled" / "cases.json"


def _observed(index_mcp, repo: str, env: dict, child_file: str, child: str) -> dict:
    """Edges the tool reports for one child: resolved bases, ambiguous bases, unresolved bases."""
    res = index_mcp.dispatch_action("get_class_hierarchy", {"repo": repo, "symbol": child, "file": child_file, "depth": 1}, env=env)
    out = {"resolved": set(), "ambiguous": set(), "unresolved": set(), "error": res.get("error")}
    for a in res.get("ancestors", []):
        out["resolved"].add((a["file"], a["name"]))
    for e in res.get("ambiguous_edges", []):
        if e.get("child", "").split("::")[0] == child_file or e.get("file") == child_file:
            out["ambiguous"].add(e["base"])
    for e in res.get("unresolved_bases", []):
        if e.get("file") == child_file:
            out["unresolved"].add(e["base"])
    return out


def evaluate(cases: list[dict]) -> dict:
    from runtime import index_mcp

    cats: dict[str, dict] = defaultdict(lambda: {"tp": 0, "fp": 0, "labeled_edges": 0, "abstain_ok": 0, "abstain_total": 0})
    gaps: list[dict] = []
    wrong: list[dict] = []
    for case in cases:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            env = {"TERSER_HOME": str(tmp / "state"), "TERSER_INDEX_PATH": str(tmp / "index")}
            proj = tmp / "proj"
            for rel, body in case["files"].items():
                p = proj / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body, encoding="utf-8")
            repo = index_mcp.index_folder(str(proj), env=env)["repo"]
            c = cats[case["category"]]
            children = {(e[0], e[1]) for e in case.get("edges", [])} | {(e[0], e[1]) for e in case.get("ambiguous", [])} \
                | {(e[0], e[1]) for e in case.get("unresolved", [])}
            for child_file, child in sorted(children):
                obs = _observed(index_mcp, repo, env, child_file, child)
                want = {(e[2], e[3]): e for e in case.get("edges", []) if (e[0], e[1]) == (child_file, child)}
                gap_flag = {tuple(e[:4]): bool(e[4]) if len(e) > 4 else False for e in case.get("edges", [])}
                for key in obs["resolved"]:
                    if key in want:
                        c["tp"] += 1
                    else:
                        c["fp"] += 1
                        wrong.append({"case": case["id"], "child": f"{child_file}::{child}", "linked_to": list(key)})
                for key, e in want.items():
                    c["labeled_edges"] += 1
                    if key not in obs["resolved"]:
                        gaps.append({"case": case["id"], "kind": "missed_edge", "label": e[:4],
                                     "known_gap": bool(case.get("known_gap")) or gap_flag.get(tuple(e[:4]), False)})
                for kind in ("ambiguous", "unresolved"):
                    for e in case.get(kind, []):
                        if (e[0], e[1]) != (child_file, child):
                            continue
                        c["abstain_total"] += 1
                        if e[2] in obs[kind] and not any(r[1] == e[2] for r in obs["resolved"]):
                            c["abstain_ok"] += 1
                        else:
                            gaps.append({"case": case["id"], "kind": f"not_reported_{kind}", "label": e,
                                         "known_gap": bool(case.get("known_gap"))})
    tot = {k: sum(v[k] for v in cats.values()) for k in ("tp", "fp", "labeled_edges", "abstain_ok", "abstain_total")}

    def rates(v: dict) -> dict:
        return {**v, "link_precision": (v["tp"] / (v["tp"] + v["fp"])) if v["tp"] + v["fp"] else None,
                "link_recall": (v["tp"] / v["labeled_edges"]) if v["labeled_edges"] else None,
                "abstention": (v["abstain_ok"] / v["abstain_total"]) if v["abstain_total"] else None}

    return {"cases": len(cases), "overall": rates(tot), "by_category": {k: rates(v) for k, v in sorted(cats.items())},
            "wrong_links": wrong, "gaps": gaps}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cases", default=str(DEFAULT_CASES))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    cases = json.loads(Path(a.cases).read_text(encoding="utf-8"))["cases"]
    res = evaluate(cases)
    if a.json:
        print(json.dumps(res, indent=2, default=list))
        return 1 if res["wrong_links"] else 0

    def pct(x):
        return "n/a" if x is None else f"{x:.0%}"

    print(f"{res['cases']} labeled cases")
    for name, v in [("overall", res["overall"]), *res["by_category"].items()]:
        print(f"  {name:<18} precision {pct(v['link_precision']):>4}  recall {pct(v['link_recall']):>4}  "
              f"abstention {pct(v['abstention']):>4}  (links {v['tp']}/{v['labeled_edges']}, wrong {v['fp']})")
    for w in res["wrong_links"]:
        print(f"  WRONG LINK {w['case']}: {w['child']} -> {w['linked_to']}")
    for g in res["gaps"]:
        print(f"  {'known gap' if g['known_gap'] else 'GAP'} {g['case']}: {g['kind']} {g['label']}")
    return 1 if res["wrong_links"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
