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
    if not raw or compressed == raw:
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


# ---------------------------------------------------------------------------
# Critical-token survival (backlog 232): numbers with labels, hashes and key=value pairs
# ---------------------------------------------------------------------------

_TOKEN_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_TOKEN_HASH_RE = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,64}\b")
_TOKEN_KV_RE = re.compile(r"\b[A-Za-z_][\w.\-]{1,40}=[^\s,;\"']{1,80}")
_TOKEN_COUNT_RE = re.compile(
    r"\b\d[\d,.]*\s?(?:passed|failed|errors?|warnings?|skipped|files?|tests?|ms|MB|KB|GB|%|rows?|packages?)\b"
)
_TOKEN_STATE = {"checked": 0, "ok": 0, "fell_back": 0, "archived_pointer": 0}


def critical_tokens(raw: str, *, limit: int = 24) -> list[str]:
    """Top-priority tokens: hashes/UUIDs/key=value on signal lines, labelled counts on signal/summary lines."""
    lines = raw.splitlines()
    tail = lines[-8:]
    found: list[str] = []
    for ln in lines:
        ln = ln[:2000]
        is_sig = bool(_ERROR_LINE_RE.search(strip_benign_zero_counts(ln)))
        if is_sig:
            for rx in (_TOKEN_UUID_RE, _TOKEN_HASH_RE, _TOKEN_KV_RE):
                found.extend(rx.findall(ln))
        if is_sig or ln in tail:
            found.extend(m.strip() for m in _TOKEN_COUNT_RE.findall(ln))
    return list(dict.fromkeys(found))[:limit]


def verify_critical_tokens(raw: str, compressed: str, *, archive_ref: str | None = None) -> dict[str, Any]:
    """Every critical token must survive verbatim, or the output must carry ``archive_ref``.

    Returns ``{"ok", "checked", "missing", "via"}``; ``via`` is ``verbatim`` / ``archive`` /
    ``none``. Deterministic, linear-time (bounded line prefix, bounded token count).
    """
    # Reference implementation is the gate. runtime.native_kernels.verify_tokens_survive checks every
    # number in the text (stricter, and it flags lossless re-encodings such as columnar JSON), so it is
    # deliberately not used to decide fallbacks here.
    if not raw or compressed == raw:
        return {"ok": True, "checked": 0, "missing": [], "via": "unshrunk"}
    toks = critical_tokens(raw)
    missing = [t for t in toks if t not in compressed]
    _TOKEN_STATE["checked"] += 1
    if not missing:
        _TOKEN_STATE["ok"] += 1
        return {"ok": True, "checked": len(toks), "missing": [], "via": "verbatim"}
    if archive_ref and archive_ref in compressed:
        _TOKEN_STATE["archived_pointer"] += 1
        return {"ok": True, "checked": len(toks), "missing": missing, "via": "archive"}
    _TOKEN_STATE["fell_back"] += 1
    return {"ok": False, "checked": len(toks), "missing": missing, "via": "none"}


def token_passthrough_stats() -> dict[str, Any]:
    """Process-local counters; ``passthrough_rate`` = share of checks that forced the less lossy variant."""
    checked = _TOKEN_STATE["checked"]
    return dict(_TOKEN_STATE, passthrough_rate=(round(_TOKEN_STATE["fell_back"] / checked, 3) if checked else None))
