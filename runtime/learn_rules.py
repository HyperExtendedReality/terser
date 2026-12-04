"""Read-only offline rule proposals mined from local transcripts (``terse learn`` back end).

Finds shell commands that failed and were followed, in the same session, by a corrected command with
the same program. Counts repeated (failed -> corrected) pairs, redacts everything, and renders
*proposals* the user must approve one by one. Nothing here writes rules or config: ``render_toml``
returns text only, for the user to place themselves. Historical commands are never executed.

Wiring: ``main(argv)`` is a complete CLI (``python -m runtime.learn_rules --host claude --days 7``);
the ``terse learn`` subcommand in runtime/cli.py can delegate to it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from runtime.redaction import contains_private_marker, redact

_ERR_RE = re.compile(r"(command not found|unknown (option|flag|command)|unrecognized (option|arguments?)|no such file|"
                     r"not recognized as|invalid (option|argument)|usage:|error:)", re.I)


def _tokens(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd, posix=True)
    except ValueError:
        return cmd.split()


def _pair(failed: str, fixed: str) -> tuple[str, str] | None:
    a, b = _tokens(failed), _tokens(fixed)
    if not a or not b or a[0] != b[0] or a == b:
        return None
    sa, sb = set(a[1:]), set(b[1:])
    removed, added = sorted(sa - sb), sorted(sb - sa)
    if not removed and not added:
        return None
    if len(removed) > 3 or len(added) > 3:
        return None  # too different to be a flag-level correction
    return a[0], f"-{' '.join(removed)} +{' '.join(added)}"


def propose_from_commands(events: Iterable[tuple[str, bool]], *, min_count: int = 2) -> list[dict[str, Any]]:
    """``events``: ordered (command, failed) pairs for one session. Returns sorted proposals."""
    counts: Counter = Counter()
    example: dict[tuple[str, str], tuple[str, str]] = {}
    prev: tuple[str, bool] | None = None
    for cmd, failed in events:
        if prev and prev[1] and not failed:
            p = _pair(prev[0], cmd)
            if p:
                counts[p] += 1
                example.setdefault(p, (prev[0], cmd))
        prev = (cmd, failed)
    out = []
    for (prog, delta), n in counts.most_common():
        if n < min_count:
            continue
        bad, good = example[(prog, delta)]
        out.append({"id": hashlib.sha256(f"{prog}|{delta}".encode()).hexdigest()[:10], "program": prog,
                    "change": redact(delta, command=True)[:200], "occurrences": n, "example_failed": redact(bad, command=True)[:200],
                    "example_corrected": redact(good, command=True)[:200], "status": "proposed",
                    "requires_approval": True})
    return out


def propose_from_transcripts(paths: Iterable[tuple[Path, str]], *, min_count: int = 2) -> dict[str, Any]:
    """Mine (path, kind) transcripts, kind in {claude, codex}. Read-only; private-marked results are skipped."""
    from runtime import analytics

    merged: list[dict[str, Any]] = []
    skipped_private = 0
    allcounts: Counter = Counter()
    ex: dict[tuple[str, str], tuple[str, str]] = {}
    for path, kind in paths:
        events: list[tuple[str, bool]] = []
        for out in analytics.iter_tool_outputs(path, kind):
            if out.name not in analytics._SHELL_TOOLS and out.name.lower() not in ("shell", "exec_command", "local_shell"):
                continue
            if contains_private_marker(out.text):
                skipped_private += 1
                continue
            events.append((analytics._shell_cmd(out.inp), bool(out.is_error or _ERR_RE.search(out.text[:2000]))))
        # count per session, aggregate across sessions
        for p in propose_from_commands(events, min_count=1):
            key = (p["program"], p["change"])
            allcounts[key] += p["occurrences"]
            ex.setdefault(key, (p["example_failed"], p["example_corrected"]))
    for (prog, delta), n in allcounts.most_common():
        if n >= min_count:
            merged.append({"id": hashlib.sha256(f"{prog}|{delta}".encode()).hexdigest()[:10], "program": prog, "change": redact(delta, command=True)[:200],
                           "occurrences": n, "example_failed": ex[(prog, delta)][0],
                           "example_corrected": ex[(prog, delta)][1], "status": "proposed", "requires_approval": True})
    return {"read_only": True, "rules_written": 0, "skipped_private_results": skipped_private, "proposals": merged}


def render_toml(proposals: Iterable[dict[str, Any]], approved_ids: Iterable[str]) -> str:
    """TOML-ish text for the proposals the user approved. Returns text only; never writes a file."""
    ok = set(approved_ids)
    lines = ["# Proposed by `terse learn`. Review before use; Terser did not write this to any config."]
    for p in proposals:
        if p["id"] in ok:
            lines += ["", "[[proposed_correction]]", f"program = {json.dumps(p['program'])}",
                      f"change = {json.dumps(p['change'])}", f"seen = {int(p['occurrences'])}"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("transcript", nargs="*", type=Path)
    ap.add_argument("--kind", default="claude", choices=["claude", "codex"])
    ap.add_argument("--min-count", type=int, default=2)
    ap.add_argument("--approve", action="append", default=[], help="proposal id to render (per-rule approval)")
    a = ap.parse_args(argv)
    paths = list(a.transcript)
    if not paths and a.kind == "claude":  # default: newest local Claude transcripts, bounded
        import os

        home = Path(os.environ.get("USERPROFILE") or os.environ.get("HOME") or "~").expanduser()
        found = sorted(home.glob(".claude/projects/*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        paths = found[:20]
    res = propose_from_transcripts([(p, a.kind) for p in paths], min_count=a.min_count)
    if a.approve:
        sys.stdout.write(render_toml(res["proposals"], a.approve))
    else:
        print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
