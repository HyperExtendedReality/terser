"""Declarative output-filter pipeline for ``command-filters.toml`` (backlog item 228).

Extra keys a ``[[filter]]`` table may carry, on top of ``match`` / ``drop`` / ``keep`` /
``handler``::

    replace = [{ pattern = "\\bsha256:[0-9a-f]{64}\\b", with = "sha256:<hash>" }]
    match_output = [{ pattern = "^Everything up-to-date$", message = "up-to-date",
                      unless = "error|warning" }]
    head_lines = 40            # keep the first N lines ...
    tail_lines = 20            # ... and the last N lines
    max_lines = 120            # alternative: keep only the first N lines
    truncate_lines_at = 240    # cut long lines to N characters
    on_empty = "ok (no output)"  # shown when every line was filtered away

    [[filter.tests]]           # inline self-tests, run by `terser filters selftest`
    input = "a\\nb"
    expected = "a\\nb"

Safety rules (never relaxed by a filter):

* A ``match_output`` short-circuit never fires when the exit code is nonzero or any line
  of the output carries an error/warning signal, and a matching ``unless`` regex vetoes it.
* ``replace`` and line truncation never touch a signal line; head/tail/max-lines cuts keep
  any signal line from the cut region. Every removal is counted in a ``[terser: ...]`` note.
* Regexes are restricted to a conservative, bounded subset; rejected patterns are skipped,
  never executed by Python's backtracking engine.
  Matching runs on a bounded prefix of each line and under a total work budget. When the
  Rust kernel ``runtime.native_kernels.apply_filter_pipeline`` exists it is used first
  (linear-time regex) and its result is discarded if it dropped a signal line.

Stdlib only. ``apply_pipeline`` is pure: same input, same output.
"""
from __future__ import annotations

import re
from typing import Any

SIGNAL_RE = re.compile(
    r"(?i)(error|fail|panic|exception|traceback|warning|warn\b|fatal|denied|not found|"
    r"cannot|could not|unable|segfault|assert|conflict|refused|timed? ?out|E\d{3,})"
)
_BENIGN_ZERO_RE = re.compile(
    r"(?i)(?:\b0\s+(?:errors?|failures?|warnings?|failed)\b|\b(?:errors?|failed|warnings?):\s*0\b|\bno\s+(?:errors?|warnings?)\b)"
)

PIPELINE_KEYS = (
    "replace", "match_output", "head_lines", "tail_lines", "max_lines", "truncate_lines_at", "on_empty",
)

MAX_PATTERN_LEN = 256
MAX_MATCH_CHARS = 512        # regexes only ever see this prefix of a line
MAX_WORK = 250_000           # bounded characters * patterns evaluated per call
MAX_RULES = 24
_MAX_LINES_CAP = 100_000

def is_safe_pattern(pattern: str) -> bool:
    """Accept only a bounded subset for Python's backtracking regex engine.

    A single repetition of a single character/class prevents nested or overlapping
    repetitions and ambiguous alternations from producing exponential backtracking.
    Unsupported constructs fail closed; this is deliberately more restrictive than re.
    """
    if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_PATTERN_LEN:
        return False
    try:
        try:
            from re import _constants as c, _parser
        except ImportError:  # Python 3.9/3.10
            import sre_constants as c
            import sre_parse as _parser

        parsed = _parser.parse(pattern, 0)
        repeats = 0

        def visit(nodes: Any) -> bool:
            nonlocal repeats
            for op, arg in nodes:
                if op in (c.LITERAL, c.NOT_LITERAL, c.ANY, c.IN, c.AT, c.CATEGORY):
                    continue
                if op is c.SUBPATTERN:
                    if not visit(arg[-1]):
                        return False
                elif op is c.BRANCH:
                    if not all(visit(branch) for branch in arg[1]):
                        return False
                elif op in (c.MAX_REPEAT, c.MIN_REPEAT):
                    repeats += 1
                    lo, hi, child = arg
                    if (repeats > 1 or lo > 256 or (hi != c.MAXREPEAT and hi > 256)
                            or len(child) != 1 or child[0][0] not in
                            (c.LITERAL, c.NOT_LITERAL, c.ANY, c.IN, c.CATEGORY)):
                        return False
                else:
                    return False
            return True

        return visit(parsed)
    except (ValueError, OverflowError, RecursionError, re.error):
        return False


def _compile(pattern: Any, flags: int = 0) -> "re.Pattern[str] | None":
    if not isinstance(pattern, str) or not is_safe_pattern(pattern):
        return None
    try:
        return re.compile(pattern, flags)
    except re.error:
        return None


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _bounded_int(value: Any, low: int, high: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if low <= value <= high else None


def compile_spec(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Validate the pipeline keys of a raw filter table. ``None`` when it has none.

    Returns a spec holding compiled regexes plus a ``wire`` form (plain strings/ints) that is
    safe to hand to the native kernel. Invalid rules are dropped and listed in ``rejected``.
    """
    if not isinstance(raw, dict) or not any(k in raw for k in PIPELINE_KEYS):
        return None
    rejected: list[str] = []
    replaces: list[tuple[Any, str, str]] = []
    for item in _as_list(raw.get("replace"))[:MAX_RULES]:
        if not isinstance(item, dict):
            continue
        pat = item.get("pattern")
        repl = item.get("with", item.get("replacement", ""))
        rx = _compile(pat)
        if rx is None or not isinstance(repl, str) or len(repl) > 200 or re.search(r"\\\d|\\g<", repl):
            rejected.append(f"replace:{str(pat)[:40]}")
            continue
        replaces.append((rx, repl.replace("\\", "\\\\"), pat))
    short: list[dict[str, Any]] = []
    for item in _as_list(raw.get("match_output"))[:MAX_RULES]:
        if not isinstance(item, dict):
            continue
        pat = item.get("pattern")
        rx = _compile(pat)
        message = item.get("message")
        unless_raw = [u for u in _as_list(item.get("unless")) if isinstance(u, str)]
        unless = [_compile(u) for u in unless_raw]
        if rx is None or not isinstance(message, str) or not message or any(u is None for u in unless):
            rejected.append(f"match_output:{str(pat)[:40]}")
            continue
        short.append({"rx": rx, "pattern": pat, "message": message[:500], "unless": unless,
                      "unless_src": unless_raw})
    head = _bounded_int(raw.get("head_lines"), 0, _MAX_LINES_CAP)
    tail = _bounded_int(raw.get("tail_lines"), 0, _MAX_LINES_CAP)
    max_lines = _bounded_int(raw.get("max_lines"), 1, _MAX_LINES_CAP)
    trunc = _bounded_int(raw.get("truncate_lines_at"), 20, 10_000)
    on_empty = raw.get("on_empty") if isinstance(raw.get("on_empty"), str) else None
    on_empty = on_empty[:500] if on_empty else None
    tests = [t for t in _as_list(raw.get("tests")) if isinstance(t, dict)][:20]
    wire = {
        "replace": [{"pattern": p, "replacement": r} for _, r, p in replaces],
        "short_circuit": [{"match": s["pattern"], "message": s["message"], "unless": s["unless_src"]} for s in short],
        "head_lines": head, "tail_lines": tail, "max_lines": max_lines,
        "max_line_chars": trunc, "on_empty": on_empty,
    }
    return {"replace": replaces, "match_output": short, "head_lines": head, "tail_lines": tail,
            "max_lines": max_lines, "truncate_lines_at": trunc, "on_empty": on_empty,
            "tests": tests, "rejected": rejected, "wire": wire}


def is_signal(line: str) -> bool:
    return bool(SIGNAL_RE.search(_BENIGN_ZERO_RE.sub("", line)))


def _trunc_line(line: str, limit: int) -> str:
    if len(line) <= limit:
        return line
    return f"{line[:limit]}...[+{len(line) - limit} chars]"


def _native(text: str, spec: dict[str, Any], exit_code: int | None) -> tuple[str, dict[str, Any]] | None:
    try:
        # The kernel matches short circuits line-by-line after replacements; the
        # reference matches the original output as a whole before replacements.
        if spec["match_output"] or any(spec[key] is not None for key in ("head_lines", "tail_lines", "max_lines")):
            return None
        from runtime import native_kernels
        from collections import Counter

        fn = getattr(native_kernels, "apply_filter_pipeline", None)
        if fn is None:
            return None
        out, rep = fn(text, spec["wire"], exit_code)
        if not isinstance(out, str) or not isinstance(rep, dict):
            return None
        required = Counter(line for line in text.splitlines() if line.strip() and is_signal(line))
        retained = Counter(out.splitlines())
        if any(retained[line] < count for line, count in required.items()):
            return None  # full signal lines, including duplicates, must survive
        return out, dict(rep, engine="native", short_circuit=rep.get("short_circuited") or None,
                         dropped_lines=rep.get("omitted_lines", 0))
    except Exception:
        return None


def apply_pipeline(text: str, spec: dict[str, Any], exit_code: int | None = None) -> tuple[str, dict[str, Any]]:
    """Run a compiled spec over ``text``. Returns ``(text, report)``; never raises."""
    report: dict[str, Any] = {"engine": "python", "short_circuit": None, "replaced": 0,
                              "truncated_lines": 0, "dropped_lines": 0, "on_empty": False, "skipped": None}
    if not text or not spec:
        return text, report
    failed = exit_code != 0  # unknown (None) exit is treated like a failure
    regex_count = len(spec["replace"]) + sum(1 + len(rule["unless"]) for rule in spec["match_output"])
    # Bound total examined characters, not just line count: each line can be huge.
    if regex_count and sum(min(len(line), MAX_MATCH_CHARS) + 1 for line in text.splitlines()) * regex_count > MAX_WORK:
        report["skipped"] = "work_budget"
        return text, report
    native = None if failed else _native(text, spec, exit_code)  # failures use the guarded reference path
    if native is not None:
        return native
    try:
        lines = text.splitlines()
        if len(lines) * max(1, len(spec["replace"]) + len(spec["match_output"])) > MAX_WORK:
            report["skipped"] = "work_budget"
            return text, report
        flags = [is_signal(ln) for ln in lines]
        has_signal = any(flags)
        # 1. guarded short-circuit
        if not failed and not has_signal and all(len(ln) <= MAX_MATCH_CHARS for ln in lines):
            # Guards must see the entire output; evaluating a truncated prefix can
            # miss an `unless` veto and discard the rest of the command result.
            probe = "\n".join(lines)
            for rule in spec["match_output"]:
                if rule["rx"].search(probe) and not any(u.search(probe) for u in rule["unless"]):
                    report["short_circuit"] = rule["pattern"]
                    return rule["message"], report
        # 2. replace (signal lines untouched)
        if spec["replace"]:
            for i, ln in enumerate(lines):
                if flags[i]:
                    continue
                cur = ln
                head, rest = cur[:MAX_MATCH_CHARS], cur[MAX_MATCH_CHARS:]
                for rx, repl, _ in spec["replace"]:
                    head, n = rx.subn(repl, head)
                    report["replaced"] += n
                lines[i] = head + rest
        # 3. long-line truncation (signal lines untouched)
        limit = spec["truncate_lines_at"]
        if limit:
            for i, ln in enumerate(lines):
                if not flags[i] and len(ln) > limit:
                    lines[i] = _trunc_line(ln, limit)
                    report["truncated_lines"] += 1
        # 4. head/tail/max line selection, signal lines always survive
        n = len(lines)
        head_n, tail_n, max_n = spec["head_lines"], spec["tail_lines"], spec["max_lines"]
        keep = [True] * n
        if max_n is not None and head_n is None and tail_n is None:
            head_n, tail_n = max_n, 0
        if head_n is not None or tail_n is not None:
            h, t = head_n or 0, tail_n or 0
            if h + t < n:
                keep = [i < h or i >= n - t for i in range(n)]
                for i in range(n):
                    if flags[i]:
                        keep[i] = True
        out: list[str] = []
        gap = 0
        for i, ln in enumerate(lines):
            if keep[i]:
                if gap:
                    out.append(f"[terser: {gap} line(s) omitted by filter]")
                    report["dropped_lines"] += gap
                    gap = 0
                out.append(ln)
            else:
                gap += 1
        if gap:
            out.append(f"[terser: {gap} line(s) omitted by filter]")
            report["dropped_lines"] += gap
        result = "\n".join(out)
        if text.endswith("\n") and result:
            result += "\n"
        # 5. on_empty
        if not result.strip() and spec["on_empty"] and not failed:
            report["on_empty"] = True
            return spec["on_empty"], report
        return result, report
    except Exception:
        report["skipped"] = "error"
        return text, report


def run_self_tests(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Run inline ``[[filter.tests]]`` cases. Each result has ``ok`` and the actual output."""
    results: list[dict[str, Any]] = []
    for i, case in enumerate(spec.get("tests") or []):
        text = case.get("input")
        expected = case.get("expected")
        if not isinstance(text, str) or not isinstance(expected, str):
            results.append({"name": str(case.get("name") or i), "ok": False, "error": "input/expected must be strings"})
            continue
        code = case.get("exit_code")
        got, _ = apply_pipeline(text, spec, code if isinstance(code, int) else 0)
        results.append({"name": str(case.get("name") or i), "ok": got.strip() == expected.strip(), "actual": got})
    return results
