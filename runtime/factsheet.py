"""Deterministic, ReDoS-safe verbatim factsheet extractor for lossy compaction/summaries."""
from __future__ import annotations

import re
from typing import Any

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_KV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]{1,40}=[^\s]{1,80}$")
_PATH_RE = re.compile(r"^(?:[A-Za-z]:\\|/|\./)?(?:[A-Za-z0-9_.\-]+[/\\])+[A-Za-z0-9_.\-]+$")
_FLAG_RE = re.compile(r"^--?[A-Za-z0-9][A-Za-z0-9\-]{1,40}(?:=[^\s]{1,40})?$")
_URL_RE = re.compile(r"^https?://[^\s]{4,120}$")
_NUM_VER_RE = re.compile(r"^(?:v?\d+\.\d+(?:\.\d+)*(?:-[A-Za-z0-9.]+)?|\$?\d+(?:[.,]\d+)?%?)$")
_STRIP_PUNCT = ".,;:()[]{}<>\"'`"


def _classify_token(tok: str) -> int | None:
    """Return priority tier (1=highest) or None if ordinary prose."""
    if len(tok) > 160 or len(tok) < 2:
        return None
    if _UUID_RE.match(tok) or _HEX_SHA_RE.match(tok):
        return 1
    if _KV_RE.match(tok):
        return 1
    if _PATH_RE.match(tok) or _FLAG_RE.match(tok):
        return 2
    if _URL_RE.match(tok):
        return 4
    if _NUM_VER_RE.match(tok):
        return 3
    return None


def extract_factsheet(
    text: str,
    *,
    max_tokens: int = 96,
    max_urls: int = 8,
) -> dict[str, Any]:
    """Extract verbatim precision-critical tokens with occurrence counts (ReDoS-safe linear scan)."""
    if not text:
        return {"entries": [], "urls": 0}
    counts: dict[str, int] = {}
    tiers: dict[str, int] = {}
    url_count = 0

    for raw_tok in text.split():
        if len(raw_tok) > 200:
            continue  # Skip base64/minified blobs cleanly in O(1)
        tok = raw_tok.strip(_STRIP_PUNCT)
        tier = _classify_token(tok)
        if tier is None:
            continue
        if tier == 4:
            if tok not in counts:
                if url_count >= max_urls:
                    continue
                url_count += 1
        counts[tok] = counts.get(tok, 0) + 1
        tiers[tok] = min(tiers.get(tok, tier), tier)

    # Sort deterministically: tier ascending, count descending, token lexicographically
    ranked = sorted(counts.keys(), key=lambda t: (tiers[t], -counts[t], t))
    char_budget = max(64, int(max_tokens) * 4)
    entries: list[dict[str, Any]] = []
    used = 0
    for tok in ranked:
        rendered = f"{tok}(x{counts[tok]})" if counts[tok] > 1 else tok
        cost = len(rendered) + 2
        if used + cost > char_budget:
            break
        entries.append({"token": tok, "count": counts[tok], "tier": tiers[tok]})
        used += cost
    return {"entries": entries, "urls": url_count}


def format_factsheet(sheet: dict[str, Any]) -> str:
    entries = sheet.get("entries") if isinstance(sheet, dict) else None
    if not entries:
        return ""
    parts = [
        f"{e['token']}(x{e['count']})" if int(e.get("count", 1)) > 1 else str(e["token"])
        for e in entries
    ]
    return "[Factsheet] " + ", ".join(parts)
