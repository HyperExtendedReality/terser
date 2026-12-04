"""Terser native secret/credential redaction for anything persisted to disk.

``redact(text, command=False)`` replaces credentials with ``[REDACTED]`` while keeping
the surrounding key name so archived output stays readable. With ``command=True`` it
also masks password-style command-line arguments.
"""
from __future__ import annotations

import json
import re

_R = "[REDACTED]"

# Private markers are handled before every other transformation, especially
# clipping. Nested and unterminated regions are treated as private to EOF.
# An incomplete opening marker at the end is also dropped conservatively.
_PRIVATE_TAG_RE = re.compile(r"<\s*(/?)\s*private\b[^>]*>", re.IGNORECASE)
_PRIVATE_OPEN_PREFIX_RE = re.compile(
    r"<\s*(?:p|pr|pri|priv|priva|privat|private(?:\b[^>]*)?)\Z", re.IGNORECASE
)


def strip_private_regions(text: str) -> str:
    """Remove private blocks, preserving surrounding visible text.

    This operates on a complete logical record. A caller processing a stream
    must assemble its chunks before calling it; independently persisted chunks
    cannot safely establish whether a preceding chunk opened a private region.
    """
    if not text:
        return ""
    result: list[str] = []
    depth = 0
    position = 0
    for match in _PRIVATE_TAG_RE.finditer(text):
        if depth == 0:
            result.append(text[position:match.start()])
        if match.group(1):
            if depth:
                depth -= 1
        else:
            depth += 1
        position = match.end()
    if depth == 0:
        tail = text[position:]
        partial = _PRIVATE_OPEN_PREFIX_RE.search(tail)
        result.append(tail[:partial.start()] if partial else tail)
    return "".join(result)


def contains_private_marker(value: object) -> bool:
    """Identify private delimiters across adjacent structured string fields.

    This guard is intentionally conservative and skips persistence of the
    entire structured record. It cannot track markers across separate calls.
    """
    pieces: list[str] = []
    ordered: list[str] = []

    def collect(item: object) -> None:
        if isinstance(item, str):
            pieces.append(item)
            ordered.append(item)
        elif isinstance(item, dict):
            for key, child in item.items():
                if isinstance(key, str):
                    ordered.append(key)
                collect(child)
        elif isinstance(item, (list, tuple)):
            for child in item:
                collect(child)

    collect(value)
    marker = re.compile(r"<\s*/?\s*private\b", re.IGNORECASE)
    streams = ["".join(pieces), "".join(ordered), *pieces, *ordered]
    return any(marker.search(s) or _PRIVATE_OPEN_PREFIX_RE.search(s) for s in streams)

# Whole-token secrets with recognizable prefixes.
_TOKEN_RE = re.compile(
    r"(?:"
    r"sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{20,}"
    r"|(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|ya29\.[0-9A-Za-z_-]{20,}"
    r"|xox[abposr]-[A-Za-z0-9-]{10,}"
    r"|hf_[A-Za-z0-9]{30,}"
    r"|npm_[A-Za-z0-9]{36}"
    r"|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r")"
)
_PEM_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_AUTH_HEADER_RE = re.compile(r"(?i)\b(authorization|proxy-authorization)(\s*[:=]\s*)(?:(bearer|basic|token)\s+)?[^\s'\"]+")
_URL_CRED_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@]+:)[^@\s/]+(@)")
_KV_RE = re.compile(
    r"(?i)\b((?:[a-z0-9_.-]*?)(?:api[_-]?key|secret(?:[_-]?key)?|access[_-]?key|auth[_-]?token|"
    r"access[_-]?token|refresh[_-]?token|client[_-]?secret|private[_-]?key|password|passwd|pwd)"
    r"[a-z0-9_]*)(\s*[:=]\s*|\"\s*:\s*\")(['\"]?)([^\s'\",;]{4,})"
)
_CMD_PASS_RE = re.compile(
    r"(?i)(--(?:password|passwd|token|api-key|secret|auth)(?:=|\s+))(['\"]?)[^\s'\"]+|(\s-p)([^\s-][^\s]*)"
)
_SECRET_FIELD_RE = re.compile(
    r"(?i)(?:^|[_-])(?:password|passwd|pwd|api[_-]?key|access[_-]?key|"
    r"(?:access|refresh|auth)[_-]?token|client[_-]?secret|private[_-]?key|"
    r"authorization|proxy[_-]?authorization|secret|token)$"
)
_DIAGNOSTIC_RE = re.compile(
    r"(?im)(?:^\s*Traceback \(most recent call last\):|^\s*File \".+\", line \d+|"
    r"^\s*(?:CREATE|ALTER|DROP|TRUNCATE)\s+(?:TABLE|INDEX|DATABASE|SCHEMA|VIEW|TRIGGER)\b)"
)


def blocks_sensitive_persistence(value: object, *, env: dict[str, str] | None = None) -> bool:
    """Apply the opt-in guard at supported Python persistence boundaries.

    This is pattern-based, not a complete secret detector or global no-store mode.
    """
    from runtime.config import load_config
    if not load_config(env).get("sensitive_persistence_guard", False):
        return False
    try:
        if contains_sensitive_data(value):
            return True
        def diagnostics(item: object) -> bool:
            if isinstance(item, str):
                return bool(_DIAGNOSTIC_RE.search(item))
            if isinstance(item, dict):
                return any(diagnostics(key) or diagnostics(child) for key, child in item.items())
            if isinstance(item, (list, tuple)):
                return any(diagnostics(child) for child in item)
            return False
        return diagnostics(value)
    except (TypeError, ValueError, RecursionError):
        return True


def redact(text: str, *, command: bool = False) -> str:
    if not text:
        return ""
    out = _PEM_RE.sub(_R, strip_private_regions(text))
    out = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{(m.group(3) + ' ') if m.group(3) else ''}{_R}", out)
    out = _URL_CRED_RE.sub(lambda m: f"{m.group(1)}{_R}{m.group(2)}", out)
    out = _KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{_R}", out)
    out = _TOKEN_RE.sub(_R, out)
    if command:
        out = _CMD_PASS_RE.sub(
            lambda m: f"{m.group(1)}{m.group(2) or ''}{_R}" if m.group(1) else f"{m.group(3)}{_R}", out
        )
    return out


def contains_sensitive_data(value: object) -> bool:
    """Conservatively reject structured jobs containing recognized secrets.

    The encoded record catches key/value credentials; a concatenation of
    adjacent strings also catches common credentials split across fields.
    This is not a general secret detector and cannot inspect separate calls.
    """
    try:
        if contains_private_marker(value):
            return True
        encoded = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        return True
    if redact(encoded, command=True) != encoded:
        return True
    pieces: list[str] = []

    def collect(item: object) -> bool:
        if isinstance(item, str):
            pieces.append(item)
        elif isinstance(item, dict):
            for key, child in item.items():
                if isinstance(key, str) and _SECRET_FIELD_RE.search(key) and child not in (None, ""):
                    return True
                if collect(child):
                    return True
        elif isinstance(item, (list, tuple)):
            for child in item:
                if collect(child):
                    return True
        return False

    try:
        if collect(value):
            return True
    except RecursionError:
        return True
    text = "".join(pieces)
    return redact(text, command=True) != text


class PrivateRegionFilter:
    """Incremental ``<private>`` stripping for input that arrives in pieces.

    ``feed`` returns the visible text that is already safe to persist; text that
    might still turn out to be part of a private region or a split tag is held
    back until a later ``feed`` or ``finish``. ``finish`` applies the same
    conservative end-of-input rule as ``strip_private_regions`` (an unclosed
    region is private to EOF, a dangling partial opening tag is dropped).
    Feeding every piece and joining the outputs equals ``strip_private_regions``
    on the concatenated input.
    """

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, piece: str) -> str:
        self._pending += piece or ""
        text = self._pending
        # Only hold back from the first "<" that has no closing ">" yet (a split tag)
        # or from the start of an open private region.
        depth = 0
        safe_end = 0
        out: list[str] = []
        position = 0
        for match in _PRIVATE_TAG_RE.finditer(text):
            if depth == 0:
                out.append(text[position:match.start()])
            if match.group(1):
                depth = max(0, depth - 1)
            else:
                depth += 1
            position = match.end()
            if depth == 0:
                safe_end = position
        if depth:
            # Inside a region: nothing after `position` can be released yet; keep the
            # whole region (from its first unmatched opening) pending.
            released = "".join(out)
            self._pending = text[self._first_open(text):]
            return released
        tail = text[position:]
        lt = tail.find("<", tail.rfind(">") + 1)
        hold_from = len(tail)
        # A private tag may contain an arbitrarily long attribute before its
        # closing '>'. Releasing a long incomplete tag would lose its opening
        # delimiter and leak subsequent private text on the next feed.
        if lt != -1 and ">" not in tail[lt:]:
            hold_from = lt
        out.append(tail[:hold_from])
        self._pending = tail[hold_from:]
        return "".join(out)

    @staticmethod
    def _first_open(text: str) -> int:
        depth = 0
        start = 0
        for match in _PRIVATE_TAG_RE.finditer(text):
            if match.group(1):
                depth = max(0, depth - 1)
            else:
                if depth == 0:
                    start = match.start()
                depth += 1
        return start

    def finish(self) -> str:
        rest, self._pending = self._pending, ""
        return strip_private_regions(rest)


_PEM_MARKER_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_MIGRATION_RE = re.compile(
    r"(?im)^\s*(?:CREATE|ALTER|DROP|TRUNCATE)\s+(?:TABLE|INDEX|DATABASE|SCHEMA|VIEW|TRIGGER)\b"
)
_TRACEBACK_RE = re.compile(r"(?im)^\s*Traceback \(most recent call last\):|^\s*File \".+\", line \d+")


def sensitive_kinds(text: str) -> list[str]:
    """Name the strict-persistence categories present in ``text``.

    Categories: ``private`` (explicit ``<private>`` markers), ``pem`` (private key
    blocks), ``secret`` (credentials ``redact`` would mask), ``traceback`` and
    ``migration`` (SQL DDL). Pattern-based and conservative, not a complete detector;
    used by the opt-in ``sensitive_persistence_guard`` and by tests.
    """
    if not text:
        return []
    kinds: list[str] = []
    if contains_private_marker(text):
        kinds.append("private")
    if _PEM_MARKER_RE.search(text):
        kinds.append("pem")
    stripped = strip_private_regions(text)
    scrubbed = _PEM_RE.sub(_R, stripped)
    if redact(scrubbed, command=True) != scrubbed:
        kinds.append("secret")
    if _TRACEBACK_RE.search(text):
        kinds.append("traceback")
    if _MIGRATION_RE.search(text):
        kinds.append("migration")
    return kinds
