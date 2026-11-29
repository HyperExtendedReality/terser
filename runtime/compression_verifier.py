"""Two-pass deterministic post-compression safety verifier."""
from __future__ import annotations

import json
import re
from typing import Any

# Multi-language error markers (EN, FR, DE, ES/PT, IT, RU, JA, ZH, KO)
_ERROR_LINE_RE = re.compile(
    r"(?i)(?:^\s*(?:FAILED|ERROR|FATAL|PANIC)\b|^E\s+\S|error\[E\d+\]:|"
    r"Traceback \(most recent call last\)|"
    r"\b(?:erreur|fehler|errore|erro|ошибка)\b|エラー|错误|錯誤|오류)"
)
_BENIGN_ZERO_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9_-]\s)\b0\s+(?:errors?|failures?|warnings?|failed)\b|\b(?:errors?|failed|warnings?):\s*0\b|\bno\s+(?:errors?|warnings?)\b)"
)
_DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.M)
_PATH_TOKEN_RE = re.compile(r"(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_.\-]+\.[A-Za-z0-9]{1,8}")
_PROTECTED_LINE_RE = re.compile(
    r"(?i)(?:-----BEGIN [A-Z ]+KEY-----|ALTER TABLE|DROP TABLE|CREATE TABLE|MIGRATION|AKIA[0-9A-Z]{16})"
)


def strip_benign_zero_counts(line: str) -> str:
    """Remove benign '0 errors'/'failed: 0' phrases while preserving 'Worker 0 failed'."""
    return _BENIGN_ZERO_RE.sub("", line or "")


def drops_error_lines(raw: str, compressed: str) -> bool:
    """Return True if critical error lines in `raw` were dropped from `compressed`."""
    if not raw or len(compressed) >= len(raw):
        return False
    critical = [
        ln.strip()
        for ln in raw.splitlines()
        if _ERROR_LINE_RE.search(strip_benign_zero_counts(ln))
    ]
    if not critical:
        return False
    sample = list(dict.fromkeys(critical[:4] + critical[-4:]))
    hits = sum(1 for ln in sample if ln[:60] in compressed)
    return hits < max(1, (len(sample) + 1) // 2)


def drops_protected_lines(raw: str, compressed: str) -> bool:
    """Return True if protected lines (diff hunks, DDL/credentials, >=50% JSON keys) vanished."""
    if not raw or len(compressed) >= len(raw):
        return False
    # 1. Protected lines (DDL / keys)
    for ln in raw.splitlines():
        if _PROTECTED_LINE_RE.search(ln) and ln.strip()[:48] not in compressed:
            return True
    # 2. Diff hunk preservation
    hunks = _DIFF_HUNK_RE.findall(raw)
    if hunks:
        kept = sum(1 for h in hunks[:8] if h in compressed)
        if kept < max(1, len(hunks[:8]) // 2):
            return True
    # 3. Top-level JSON key retention (>=50%) when both are JSON objects
    rs, cs = raw.lstrip(), compressed.lstrip()
    if rs.startswith("{") and cs.startswith("{"):
        try:
            robj = json.loads(raw)
            cobj = json.loads(compressed)
            if isinstance(robj, dict) and isinstance(cobj, dict) and robj:
                kept_keys = sum(1 for k in robj if k in cobj)
                if kept_keys * 2 < len(robj):
                    return True
        except ValueError:
            pass
    return False


def verify_compression(raw: str, compressed: str, *, returncode: int = 0) -> dict[str, Any]:
    """Verify compression preserved critical signals, paths, and structural invariants."""
    if not raw or not compressed:
        ok = bool(compressed) or not raw
        return {"ok": ok, "confidence": 1.0 if ok else 0.0, "reason": "" if ok else "empty_output"}
    if len(compressed) >= len(raw):
        return {"ok": True, "confidence": 1.0, "reason": "unshrunk"}

    score = 1.0
    reasons: list[str] = []

    if drops_error_lines(raw, compressed):
        penalty = 0.65 if returncode != 0 else 0.45
        score -= penalty
        reasons.append("dropped_error_lines")

    if drops_protected_lines(raw, compressed):
        score -= 0.50
        reasons.append("dropped_protected_lines")

    paths = list(dict.fromkeys(_PATH_TOKEN_RE.findall(raw)))[:10]
    if paths:
        kept_paths = sum(1 for p in paths if p in compressed or p.rsplit("/", 1)[-1] in compressed)
        if kept_paths == 0 and len(paths) >= 2:
            score -= 0.25
            reasons.append("dropped_file_paths")

    score = max(0.0, round(score, 3))
    ok = score >= 0.6 and "dropped_protected_lines" not in reasons and not (
        returncode != 0 and "dropped_error_lines" in reasons
    )
    return {"ok": ok, "confidence": score, "reason": ",".join(reasons)}
