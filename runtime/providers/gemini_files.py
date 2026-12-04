"""Gemini file-slicing helpers (PDF pages, spreadsheet ranges, audio/video time ranges).

Builds *request fragments* only; uploading is the caller's job (injected client).
Complete-file fallback is the default whenever a slice is invalid or unsupported:
the original file is never altered, skipped content is surfaced, provenance is kept.
Part/field names are assumptions and configurable via ``PartFields``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

ASSUMPTIONS = {
    "pdf_pages": "PDF page selection is a part-level list of 1-based inclusive ranges under PartFields.pdf_pages. REVALIDATE.",
    "sheet_ranges": "Spreadsheet selection is sheet name + A1 range under PartFields.sheet_ranges. REVALIDATE.",
    "media_offsets": "Audio/video offsets are start/end seconds under PartFields.media_offsets (string 's' suffix style is NOT assumed). REVALIDATE.",
    "limits": "max_ranges / max_pages / max_duration are unknown provider limits: default None (not enforced) -- set from docs.",
    "media_resolution_fps": "Resolution / fps hints for the progressive planner are opaque pass-through values under PartFields.media_hints. REVALIDATE.",
}


@dataclass
class PartFields:
    file_key: str = "file_data"
    pdf_pages: str = "page_ranges"
    sheet_ranges: str = "sheet_ranges"
    media_offsets: str = "time_ranges"
    media_hints: str = "media_hints"


@dataclass
class SliceResult:
    ranges: List[Any]
    merged: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    ok: bool = True


def _merge_int_ranges(ranges: List[Tuple[float, float]], adjacent: float) -> Tuple[List[Tuple[float, float]], List[str]]:
    notes: List[str] = []
    out: List[Tuple[float, float]] = []
    for lo, hi in sorted(ranges):
        if out and lo <= out[-1][1] + adjacent:
            prev = out[-1]
            notes.append("merged %s-%s into %s-%s" % (lo, hi, prev[0], prev[1]))
            out[-1] = (prev[0], max(prev[1], hi))
        else:
            out.append((lo, hi))
    return out, notes


def normalize_page_ranges(ranges: List[Any], page_count: Optional[int] = None,
                          max_ranges: Optional[int] = None) -> SliceResult:
    """Ranges are (start, end) 1-based inclusive or ints. Invalid input -> ok=False (caller falls back)."""
    errs: List[str] = []
    pairs: List[Tuple[float, float]] = []
    for r in ranges or []:
        try:
            lo, hi = (r, r) if isinstance(r, int) else (int(r[0]), int(r[1]))
        except (TypeError, ValueError, IndexError):
            errs.append("malformed range %r" % (r,)); continue
        if lo < 1 or hi < lo:
            errs.append("invalid range %s-%s" % (lo, hi)); continue
        if page_count is not None and hi > page_count:
            errs.append("range %s-%s exceeds page count %d" % (lo, hi, page_count)); continue
        pairs.append((lo, hi))
    if not pairs and not errs:
        errs.append("no ranges given")
    merged, notes = _merge_int_ranges(pairs, 1)
    if max_ranges is not None and len(merged) > max_ranges:
        errs.append("%d ranges exceed limit %d" % (len(merged), max_ranges))
    return SliceResult([(int(a), int(b)) for a, b in merged], notes, errs, not errs)


def normalize_time_ranges(ranges: List[Any], duration: Optional[float] = None,
                          max_ranges: Optional[int] = None) -> SliceResult:
    errs: List[str] = []
    pairs: List[Tuple[float, float]] = []
    for r in ranges or []:
        try:
            lo, hi = float(r[0]), float(r[1])
        except (TypeError, ValueError, IndexError):
            errs.append("malformed range %r" % (r,)); continue
        if lo < 0 or hi <= lo:
            errs.append("invalid time range %s-%s" % (lo, hi)); continue
        if duration is not None and lo >= duration:
            errs.append("range %s-%s starts after duration %s" % (lo, hi, duration)); continue
        if duration is not None and hi > duration:
            hi = float(duration)  # clamp: documented, reported
        pairs.append((lo, hi))
    if not pairs and not errs:
        errs.append("no ranges given")
    merged, notes = _merge_int_ranges(pairs, 0.0)
    if max_ranges is not None and len(merged) > max_ranges:
        errs.append("%d ranges exceed limit %d" % (len(merged), max_ranges))
    return SliceResult(merged, notes, errs, not errs)


_A1 = re.compile(r"^([A-Za-z]{1,3})(\d+)(?::([A-Za-z]{1,3})(\d+))?$")


def _col(s: str) -> int:
    n = 0
    for ch in s.upper():
        n = n * 26 + ord(ch) - 64
    return n


def parse_a1_range(text: str) -> Optional[Tuple[int, int, int, int]]:
    m = _A1.match((text or "").strip())
    if not m:
        return None
    c1, r1 = _col(m.group(1)), int(m.group(2))
    c2, r2 = (_col(m.group(3)), int(m.group(4))) if m.group(3) else (c1, r1)
    if r1 < 1 or r2 < 1 or c2 < c1 or r2 < r1:
        return None
    return (c1, r1, c2, r2)


def normalize_sheet_ranges(selections: List[Dict[str, str]], sheets: Optional[List[str]] = None) -> SliceResult:
    """selections: [{'sheet': 'Q1', 'range': 'A1:D20'}]; range optional (= whole sheet)."""
    errs: List[str] = []
    out: List[Dict[str, str]] = []
    seen = set()
    for s in selections or []:
        sheet, rng = (s or {}).get("sheet"), (s or {}).get("range")
        if not sheet:
            errs.append("selection missing sheet"); continue
        if sheets is not None and sheet not in sheets:
            errs.append("unknown sheet %r" % sheet); continue
        if rng and parse_a1_range(rng) is None:
            errs.append("invalid A1 range %r on %r" % (rng, sheet)); continue
        key = (sheet, (rng or "").upper())
        if key in seen:
            continue
        seen.add(key)
        out.append({"sheet": sheet, **({"range": rng.upper()} if rng else {})})
    if not out and not errs:
        errs.append("no selections given")
    return SliceResult(out, [], errs, not errs)


def build_file_part(file_ref: Any, kind: str, selection: Any, *, fields: Optional[PartFields] = None,
                    source_meta: Optional[Dict[str, Any]] = None, page_count: Optional[int] = None,
                    duration: Optional[float] = None, sheets: Optional[List[str]] = None,
                    limits: Optional[Dict[str, int]] = None, fallback_complete: bool = True) -> Dict[str, Any]:
    """Return ``{"part", "provenance", "fallback", "warnings"}``.

    ``kind``: pdf | sheet | media. On any validation failure the COMPLETE file part is
    returned (fallback_complete=True) with warnings, or ``part=None`` if disabled.
    """
    f = fields or PartFields()
    lim = limits or {}
    if kind == "pdf":
        res, key = normalize_page_ranges(selection, page_count, lim.get("max_ranges")), f.pdf_pages
        value = [list(r) for r in res.ranges]
    elif kind == "sheet":
        res, key = normalize_sheet_ranges(selection, sheets), f.sheet_ranges
        value = res.ranges
    elif kind == "media":
        res, key = normalize_time_ranges(selection, duration, lim.get("max_ranges")), f.media_offsets
        value = [list(r) for r in res.ranges]
    else:
        raise ValueError("unknown kind %r" % kind)
    prov = {"file": file_ref, "kind": kind, "requested": selection, "original_preserved": True,
            "source": dict(source_meta or {})}
    if res.ok:
        part = {f.file_key: file_ref, key: value}
        prov.update(applied=value, complete_file=False)
        return {"part": part, "provenance": prov, "fallback": False, "warnings": res.merged}
    warnings = list(res.errors)
    prov.update(applied=None, complete_file=fallback_complete, errors=list(res.errors))
    return {"part": ({f.file_key: file_ref} if fallback_complete else None), "provenance": prov,
            "fallback": True, "warnings": warnings}


@dataclass
class Segment:
    id: str
    start: float
    end: float
    text: str = ""


def plan_progressive_inspection(segments: List[Segment], *, query: str = "",
                                selector: Optional[Callable[[str, List[Segment]], List[str]]] = None,
                                max_segments: int = 5, max_total_seconds: Optional[float] = None,
                                media_hints: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Stage 1: cheap text/transcript skim of every segment. Stage 2: selected segments only.

    Skipped segments are listed (never silently dropped). Default selector = keyword
    overlap on the skim text; supply ``selector`` for model- or tool-driven choice.
    Stage 2 media hints (resolution/fps) are passed through opaque and only where the
    caller says the provider supports them.
    """
    if selector is None:
        words = {w for w in re.findall(r"\w+", query.lower()) if len(w) > 2}
        def selector(q: str, segs: List[Segment]) -> List[str]:  # noqa: E306
            scored = [(sum(1 for w in words if w in s.text.lower()), -i, s.id) for i, s in enumerate(segs)]
            return [sid for sc, _, sid in sorted(scored, reverse=True) if sc > 0]
    by_id = {s.id: s for s in segments}
    chosen: List[Segment] = []
    total = 0.0
    for sid in selector(query, segments):
        s = by_id.get(sid)
        if s is None or s in chosen:
            continue
        dur = max(0.0, s.end - s.start)
        if len(chosen) >= max_segments or (max_total_seconds is not None and total + dur > max_total_seconds):
            continue
        chosen.append(s); total += dur
    chosen.sort(key=lambda s: s.start)
    skipped = [s.id for s in segments if s not in chosen]
    return {
        "stage1_skim": [{"id": s.id, "start": s.start, "end": s.end, "text": s.text} for s in segments],
        "stage2_inspect": [{"id": s.id, "range": [s.start, s.end], **({"hints": dict(media_hints)} if media_hints else {})} for s in chosen],
        "skipped": skipped,
        "fallback": "if skim finds nothing relevant or the answer is uncertain, inspect the complete file",
        "no_match_fallback_complete": not chosen,
    }


def compare_progressive_to_full(progressive_usage: Optional[int], full_usage: Optional[int],
                                progressive_correct: Optional[bool] = None,
                                full_correct: Optional[bool] = None) -> Dict[str, Any]:
    """Compare provider-REPORTED token usage and task accuracy; unknown inputs stay unknown."""
    delta = None if progressive_usage is None or full_usage is None else full_usage - progressive_usage
    return {"reported_token_delta": delta, "progressive_correct": progressive_correct,
            "full_correct": full_correct, "basis": "provider-reported; not an estimate" if delta is not None else "unknown"}
