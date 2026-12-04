"""Extra per-command handlers (backlog item 229): kubectl, helm, gh, make, golangci-lint,
``curl -i``, ``psql`` tables and ``aws`` list output.

Same contract as :mod:`runtime.command_handlers` (which registers these through ``pick``):

* each handler takes stdout text and returns a shorter rendering or the text unchanged;
* a failed command is never touched (``command_handlers.compress`` enforces it for every
  non-test handler) and stderr/exit codes are never inspected here;
* warning/error/failure lines survive verbatim, and every removal is counted in a
  ``[terser: ...]`` note, so nothing is silent;
* a handler is only shipped with a captured-style fixture under
  ``tests/fixtures/handlers/`` and a measured minimum saving asserted in
  ``tests/test_handlers_extra.py``.

Pure functions, stdlib only, linear-time scans.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from typing import Callable

from runtime.filter_pipeline import SIGNAL_RE as _SIGNAL_RE


def _note(n: int, what: str) -> str:
    return f"[terser: {n} {what} omitted]" if n else ""


def _join(lines: list[str], notes: list[str]) -> str:
    return "\n".join(lines + [n for n in notes if n]).rstrip() + "\n"


# ---------------------------------------------------------------------------
# kubectl / oc
# ---------------------------------------------------------------------------

_K_TOP_RE = re.compile(r"^([A-Za-z][\w\-/ ]*):(?:\s|$)")
_K_DROP_CONT = frozenset({"Annotations", "Labels", "Tolerations", "Node-Selectors"})


def _kubectl_describe(text: str) -> str:
    """Drop label/annotation/toleration continuation lines and Normal events; keep Warning events."""
    out: list[str] = []
    section = ""
    cont = normal = 0
    for line in text.splitlines():
        m = _K_TOP_RE.match(line)
        if m and not line.startswith((" ", "\t")):
            section = m.group(1)
            if section == "Annotations" and len(line) > 200:
                line = line[:200] + f"...[+{len(line) - 200} chars]"
            out.append(line)
            continue
        if section in _K_DROP_CONT and line[:1] in (" ", "\t") and not _SIGNAL_RE.search(line):
            cont += 1
            continue
        if section == "Events" and line[:1] in (" ", "\t"):
            first = line.split(None, 1)[0] if line.strip() else ""
            if first == "Normal":
                normal += 1
                continue
        out.append(line)
    return _join(out, [_note(cont, "label/annotation/toleration continuation line(s)"),
                       _note(normal, "Normal event(s)")])


_K_APPLY_RE = re.compile(
    r"^(?P<res>[A-Za-z0-9_.\-]+(?:\.[A-Za-z0-9_.\-]+)*/[^\s]+) "
    r"(?P<verb>unchanged|configured|created|deleted|pruned|serverside-applied|patched)(?P<rest>.*)$"
)


def _kubectl_apply(text: str) -> str:
    """Collapse ``x/y unchanged`` lines to per-kind counts; list changed resources by name."""
    out: list[str] = []
    unchanged: "OrderedDict[str, int]" = OrderedDict()
    counts: "OrderedDict[str, int]" = OrderedDict()
    for line in text.splitlines():
        m = _K_APPLY_RE.match(line)
        if not m or m.group("rest").strip() and _SIGNAL_RE.search(m.group("rest")):
            out.append(line)
            continue
        verb = m.group("verb")
        counts[verb] = counts.get(verb, 0) + 1
        if verb == "unchanged":
            kind = m.group("res").split("/", 1)[0]
            unchanged[kind] = unchanged.get(kind, 0) + 1
        else:
            out.append(line)
    if unchanged:
        detail = ", ".join(f"{n} {k}" for k, n in unchanged.items())
        out.append(f"unchanged ({sum(unchanged.values())}): {detail}")
    total = sum(counts.values())
    if total:
        out.append("applied " + str(total) + " resource(s): " + ", ".join(f"{n} {v}" for v, n in counts.items()))
    return _join(out, [])


# ---------------------------------------------------------------------------
# helm
# ---------------------------------------------------------------------------

_HELM_REPO_OK_RE = re.compile(r'^\.*Successfully got an update from the "[^"]+" chart repository$')
_HELM_DEP_NOISE_RE = re.compile(r"^(?:Hang tight while we grab|Saving \d+ charts?|Downloading \S+ from repo |Deleting outdated charts)")
_HELM_NOTES_KEEP = 4


def _helm(text: str) -> str:
    out: list[str] = []
    in_notes = False
    kept_notes = notes_dropped = noise = 0
    for line in text.splitlines():
        if _HELM_REPO_OK_RE.match(line) or _HELM_DEP_NOISE_RE.match(line):
            noise += 1
            continue
        if line.startswith("NOTES:"):
            in_notes = True
            out.append(line)
            continue
        if in_notes:
            if _SIGNAL_RE.search(line) or kept_notes < _HELM_NOTES_KEEP:
                kept_notes += 1
                out.append(line)
            elif line.strip():
                notes_dropped += 1
            continue
        out.append(line)
    return _join(out, [_note(noise, "helm repo/dependency progress line(s)"), _note(notes_dropped, "NOTES line(s)")])


# ---------------------------------------------------------------------------
# gh (non-tty, tab-separated output)
# ---------------------------------------------------------------------------

_GH_RUN_STATUS = frozenset({"completed", "in_progress", "queued", "waiting", "requested", "pending"})
_GH_STATE = frozenset({"OPEN", "CLOSED", "MERGED", "DRAFT"})
_GH_PASS = frozenset({"pass", "skipping"})


def _gh_list(text: str) -> str:
    """``gh pr|issue|run list`` rows reduced to id + state + title; trailing timestamps omitted."""
    out: list[str] = []
    dropped_dates = 0
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) >= 4 and cols[0].isdigit() and cols[3].strip().upper() in _GH_STATE:      # pr list
            labels = f" [{cols[2]}]" if cols[2] else ""
            out.append(f"#{cols[0]} {cols[3].strip()} {cols[1]}{labels}")
            dropped_dates += len(cols) > 4
        elif len(cols) >= 4 and cols[0].isdigit() and cols[1].strip().upper() in _GH_STATE:    # issue list
            labels = f" [{cols[3]}]" if cols[3] else ""
            out.append(f"#{cols[0]} {cols[1].strip()} {cols[2]}{labels}")
            dropped_dates += len(cols) > 4
        elif len(cols) >= 7 and cols[0] in _GH_RUN_STATUS:                                     # run list
            verdict = cols[1] or cols[0]
            row = f"{cols[6]} {verdict} {cols[3]} [{cols[4]}] {cols[2]}"
            out.append(line if verdict in ("failure", "cancelled", "timed_out", "startup_failure") else row)
            dropped_dates += len(cols) > 7 and verdict not in ("failure", "cancelled", "timed_out", "startup_failure")
        else:
            out.append(line)
    return _join(out, [_note(dropped_dates, "elapsed/created column(s)")])


def _gh_checks(text: str) -> str:
    """``gh pr checks`` -> passing checks collapsed to a count; failing/pending rows kept in full."""
    out: list[str] = []
    passed: list[str] = []
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) >= 2 and cols[1].strip() in _GH_PASS and not _SIGNAL_RE.search(cols[0]):
            passed.append(cols[0])
        else:
            out.append(line)
    if passed:
        shown = ", ".join(passed[:6]) + (f", +{len(passed) - 6} more" if len(passed) > 6 else "")
        out.append(f"pass ({len(passed)}): {shown}")
    return _join(out, [])


_GH_BODY_MAX = 40


def _gh_view(text: str) -> str:
    """``gh pr|issue|run view``: keep header fields and the first part of the body."""
    lines = text.splitlines()
    sep = next((i for i, ln in enumerate(lines) if ln.strip() == "--"), -1)
    if sep == -1:
        return text
    head, body = lines[:sep + 1], lines[sep + 1:]
    kept: list[str] = []
    dropped = 0
    for ln in body:
        if len(kept) < _GH_BODY_MAX or _SIGNAL_RE.search(ln):
            kept.append(ln)
        elif ln.strip():
            dropped += 1
    return _join(head + kept, [_note(dropped, "body line(s)")])


# ---------------------------------------------------------------------------
# make
# ---------------------------------------------------------------------------

_MAKE_DIR_RE = re.compile(r"^(?:g?make)(?:\[\d+\])?: (?:Entering|Leaving) directory ")
_MAKE_ECHO_RE = re.compile(
    r"^\s*(?:(?:[\w./+-]*/)?(?:gcc|g\+\+|cc|c\+\+|clang|clang\+\+|ar|ranlib|ld|strip|rustc|javac|nasm|as)\b|"
    r"rm -f\b|mkdir -p\b|cp -[a-zA-Z]+\b|ln -s|install -[a-zA-Z]|touch )"
)
_WFLAG_RE = re.compile(r"\s-W[\w=,+-]*")


def _make(text: str) -> str:
    out: list[str] = []
    dirs = echoes = 0
    for line in text.splitlines():
        if _MAKE_DIR_RE.match(line):
            dirs += 1
            continue
        if _MAKE_ECHO_RE.match(line) and not _SIGNAL_RE.search(_WFLAG_RE.sub("", line)):
            echoes += 1
            continue
        out.append(line)
    return _join(out, [_note(dirs, "make directory-change line(s)"), _note(echoes, "build command echo line(s)")])


# ---------------------------------------------------------------------------
# golangci-lint
# ---------------------------------------------------------------------------

_GOLINT_DIAG_RE = re.compile(r"^\S+\.go:\d+(?::\d+)?: .+?(?: \((?P<linter>[\w\-]+)\))?$")


def _golangci(text: str) -> str:
    out: list[str] = []
    per_linter: "OrderedDict[str, int]" = OrderedDict()
    excerpt = 0
    prev_diag = False
    for line in text.splitlines():
        m = _GOLINT_DIAG_RE.match(line)
        if m:
            prev_diag = True
            out.append(line)
            lint = m.group("linter")
            if lint:
                per_linter[lint] = per_linter.get(lint, 0) + 1
            continue
        if prev_diag and line[:1] in (" ", "\t"):
            excerpt += 1  # source excerpt / caret line belonging to the diagnostic above
            continue
        prev_diag = False
        out.append(line)
    notes = [_note(excerpt, "source excerpt line(s)")]
    if per_linter:
        notes.append("[terser: " + str(sum(per_linter.values())) + " issue(s): "
                     + ", ".join(f"{k}={v}" for k, v in sorted(per_linter.items(), key=lambda kv: -kv[1])) + "]")
    return _join(out, notes)


# ---------------------------------------------------------------------------
# curl -i
# ---------------------------------------------------------------------------

_HTTP_STATUS_RE = re.compile(r"^HTTP/\d(?:\.\d)?\s+(\d{3})\b")
_CURL_PROGRESS_RE = re.compile(r"^\s*(?:%\s+Total|Dload\s+Upload|\d+\s+\d+\s+\d+\s+\d+\s+\d+\s+\d+\s|--:--:--)")
_CURL_KEEP_HEADERS = frozenset({
    "content-type", "content-length", "content-encoding", "location", "retry-after", "www-authenticate",
    "link", "etag", "last-modified", "allow", "x-ratelimit-remaining", "x-ratelimit-limit", "ratelimit-remaining",
    "content-disposition", "transfer-encoding",
})


def _curl_headers(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    dropped: list[str] = []
    i, n = 0, len(lines)
    progress = 0
    while i < n:
        m = _HTTP_STATUS_RE.match(lines[i])
        if not m:
            if _CURL_PROGRESS_RE.match(lines[i]):
                progress += 1
            else:
                out.append(lines[i])
            i += 1
            continue
        j = i
        while j < n and lines[j].strip():
            j += 1
        block = lines[i:j]
        if int(m.group(1)) >= 400:
            out.extend(block)
        else:
            out.append(block[0])
            for h in block[1:]:
                name = h.split(":", 1)[0].strip().lower()
                if name in _CURL_KEEP_HEADERS or _SIGNAL_RE.search(h) or ":" not in h:
                    out.append(h)
                elif name == "set-cookie":
                    out.append("set-cookie: " + h.split(":", 1)[1].strip().split("=", 1)[0] + "=<omitted>")
                else:
                    dropped.append(name)
        i = j
    notes = [_note(progress, "curl progress line(s)")]
    if dropped:
        shown = ", ".join(dict.fromkeys(dropped))
        notes.append(f"[terser: {len(dropped)} response header(s) omitted: {shown[:160]}]")
    return _join(out, notes)


# ---------------------------------------------------------------------------
# psql / aws tables
# ---------------------------------------------------------------------------

_PSQL_SEP_RE = re.compile(r"^-+(?:\+-+)+$")
_PSQL_FOOT_RE = re.compile(r"^\(\d+ rows?\)$")
_PSQL_MAX_ROWS = 300


def _psql(text: str) -> str:
    """Aligned ``psql`` tables -> ``a | b`` rows without padding or the dashed rule; large tables capped."""
    lines = text.splitlines()
    out: list[str] = []
    i, n = 0, len(lines)
    omitted = 0
    while i < n:
        if i + 1 < n and _PSQL_SEP_RE.match(lines[i + 1].strip()) and "|" in lines[i]:
            rows = [lines[i]]
            j = i + 2
            while j < n and lines[j].strip() and not _PSQL_FOOT_RE.match(lines[j].strip()):
                rows.append(lines[j])
                j += 1
            compact = [" | ".join(c.strip() for c in r.split("|")) for r in rows]
            if len(compact) - 1 > _PSQL_MAX_ROWS:
                extra = len(compact) - 1 - _PSQL_MAX_ROWS
                keep = [r for k, r in enumerate(compact) if k == 0 or k <= _PSQL_MAX_ROWS - 20 or k > len(compact) - 21]
                kept_sig = [r for r in compact[_PSQL_MAX_ROWS - 19:-20] if _SIGNAL_RE.search(r)]
                keep[_PSQL_MAX_ROWS - 19:_PSQL_MAX_ROWS - 19] = kept_sig
                omitted += extra - len(kept_sig)
                compact = keep
            out.extend(compact)
            i = j
            continue
        out.append(lines[i])
        i += 1
    return _join(out, [_note(omitted, "table row(s)")])


_AWS_BORDER_RE = re.compile(r"^[+\-|]{3,}$|^-+$")
_S3_LS_RE = re.compile(r"^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d)\s+(\d+) (.+)$")
_S3_KEEP_HEAD, _S3_KEEP_TAIL = 25, 10


def _aws(text: str) -> str:
    lines = text.splitlines()
    # --output table: drop the +----+ rules and the cell padding
    if lines and any(_AWS_BORDER_RE.match(ln.strip()) and ln.strip().startswith(("+", "-")) for ln in lines[:3]) \
            and sum(1 for ln in lines if ln.startswith("|")) >= 4:
        out = []
        for ln in lines:
            s = ln.strip()
            if not s or (s.startswith("+") and set(s) <= set("+-")) or set(s) <= set("-"):
                continue
            if s.startswith("|"):
                s = re.sub(r"\s*\|\s*", " | ", s).strip(" |")
            out.append(s)
        return _join(out, [])
    # aws s3 ls: object listings over 60 lines -> head, tail, count and total size
    rows = [(i, _S3_LS_RE.match(ln)) for i, ln in enumerate(lines)]
    objs = [(i, m) for i, m in rows if m]
    if len(objs) > 60 and len(objs) == len([ln for ln in lines if ln.strip()]):
        total = sum(int(m.group(3)) for _, m in objs)
        keep = [ln for k, ln in enumerate(lines) if k < _S3_KEEP_HEAD or k >= len(lines) - _S3_KEEP_TAIL]
        omitted = len(lines) - len(keep)
        keep.insert(_S3_KEEP_HEAD, f"[terser: {omitted} object line(s) omitted; {len(objs)} objects, {total} bytes in total]")
        return "\n".join(keep) + "\n"
    return text


# ---------------------------------------------------------------------------
# dispatch (called from command_handlers._pick)
# ---------------------------------------------------------------------------

HANDLERS: dict[str, Callable[[str], str]] = {
    "kubectl-describe": _kubectl_describe, "kubectl-apply": _kubectl_apply, "helm": _helm,
    "gh-list": _gh_list, "gh-checks": _gh_checks, "gh-view": _gh_view, "make": _make,
    "golangci-lint": _golangci, "curl-headers": _curl_headers, "psql": _psql, "aws": _aws,
}


def _positional(rest: list[str]) -> list[str]:
    return [a for a in rest if not a.startswith("-")]


def pick(argv: list[str]) -> tuple[str, Callable[[str], str]] | None:
    """Return ``(handler_name, fn)`` for the extra commands, or ``None``."""
    if not argv:
        return None
    exe, rest = argv[0], argv[1:]
    pos = _positional(rest)
    sub = pos[0] if pos else ""
    if exe in ("kubectl", "oc", "k"):
        if sub == "describe":
            return "kubectl-describe", _kubectl_describe
        if sub == "apply" and not any(a in ("-o", "--output", "--dry-run") or a.startswith(("-o=", "--output=", "--dry-run=")) for a in rest):
            return "kubectl-apply", _kubectl_apply
        return None
    if exe == "helm":
        if sub in ("install", "upgrade", "status", "rollback", "uninstall") or pos[:2] in (["repo", "update"], ["dependency", "update"], ["dep", "update"], ["dep", "build"], ["dependency", "build"]):
            return "helm", _helm
        return None
    if exe == "gh":
        verb = pos[1] if len(pos) > 1 else ""
        if "--json" in rest or any(a.startswith("--json=") for a in rest) or "--template" in rest or "-t" in rest or "--jq" in rest or "-q" in rest:
            return None
        if sub in ("pr", "issue", "run") and verb == "list":
            return "gh-list", _gh_list
        if sub == "pr" and verb == "checks":
            return "gh-checks", _gh_checks
        if sub in ("pr", "issue") and verb == "view":
            return "gh-view", _gh_view
        return None
    if exe in ("make", "gmake"):
        return "make", _make
    if exe == "golangci-lint" and sub in ("run", ""):
        return "golangci-lint", _golangci
    if exe == "curl":
        flags = [a for a in rest if a.startswith("-") and not a.startswith("--")]
        if "--include" in rest or "--head" in rest or any("i" in f[1:] or "I" in f[1:] for f in flags if len(f) <= 8):
            if "-o" not in rest and "--output" not in rest:
                return "curl-headers", _curl_headers
        return None
    if exe == "psql":
        if any(a in ("-A", "--no-align", "-t", "--tuples-only", "--csv", "-H", "--html", "-x", "--expanded") for a in rest):
            return None
        return "psql", _psql
    if exe == "aws":
        if (sub == "s3" and len(pos) > 1 and pos[1] == "ls") or "table" in rest:
            return "aws", _aws
        return None
    return None
