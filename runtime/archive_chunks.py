"""Byte-bounded, UTF-8-safe text chunking for archived output.

``chunk_by_bytes`` splits text into contiguous, non-overlapping pieces that never
exceed ``max_lines`` lines or ``max_bytes`` UTF-8 bytes, so one minified JSON line or
very long log line cannot become one huge indexed chunk. The pieces always
concatenate back to the input exactly (``reconstruct``). The Rust kernel in
``runtime.native_kernels`` is used when it exposes ``chunk_by_bytes``; its answer is
checked and the pure-Python reference below is used on any mismatch or error.

``split_utf8`` is the shared primitive used by the structure-aware chunker in
``runtime.context_sandbox`` to bound a heading/fence block by bytes.
"""
from __future__ import annotations

from typing import Any

DEFAULT_MAX_LINES = 30
DEFAULT_MAX_BYTES = 8192


def split_utf8(data: bytes, max_bytes: int) -> list[bytes]:
    """Split ``data`` into pieces of at most ``max_bytes`` bytes, only at character boundaries."""
    if max_bytes < 4:
        raise ValueError("max_bytes must be at least 4 to hold any UTF-8 character")
    if len(data) <= max_bytes:
        return [data] if data else []
    out: list[bytes] = []
    pos = 0
    n = len(data)
    while pos < n:
        end = min(pos + max_bytes, n)
        if end < n:
            # Back up over UTF-8 continuation bytes (10xxxxxx) to a lead byte.
            while end > pos and (data[end] & 0xC0) == 0x80:
                end -= 1
            if end == pos:  # malformed input: no boundary; hard cut
                end = min(pos + max_bytes, n)
        out.append(data[pos:end])
        pos = end
    return out


def chunk_by_bytes_py(text: str, max_lines: int = DEFAULT_MAX_LINES, max_bytes: int = DEFAULT_MAX_BYTES) -> list[dict[str, Any]]:
    """Reference implementation (also the fallback)."""
    if max_lines < 1:
        raise ValueError("max_lines must be positive")
    chunks: list[dict[str, Any]] = []
    cur: list[bytes] = []
    cur_bytes = 0
    cur_lines = 0
    first_line = 1
    last_line = 1
    start_byte = 0

    def flush() -> None:
        nonlocal cur, cur_bytes, cur_lines, start_byte
        if not cur:
            return
        data = b"".join(cur)
        chunks.append({
            "start_line": first_line, "end_line": last_line,
            "byte_start": start_byte, "byte_end": start_byte + len(data),
            "text": data.decode("utf-8", errors="replace"),
        })
        start_byte += len(data)
        cur, cur_bytes, cur_lines = [], 0, 0

    for line_no, raw_line in enumerate(text.encode("utf-8", errors="replace").splitlines(keepends=True), start=1):
        for i, piece in enumerate(split_utf8(raw_line, max_bytes)):
            new_line = i == 0
            if cur and (cur_bytes + len(piece) > max_bytes or (new_line and cur_lines >= max_lines)):
                flush()
            if not cur:
                first_line = line_no
            if new_line:
                cur_lines += 1
            cur.append(piece)
            cur_bytes += len(piece)
            last_line = line_no
    flush()
    return chunks


def reconstruct(chunks: list[dict[str, Any]]) -> str:
    """Rebuild the exact input from ``chunk_by_bytes`` output."""
    return "".join(str(c["text"]) for c in chunks)


def _valid(text: str, chunks: Any, max_bytes: int) -> bool:
    try:
        if not isinstance(chunks, list):
            return False
        for c in chunks:
            if len(str(c["text"]).encode("utf-8")) > max_bytes or int(c["start_line"]) < 1 or int(c["end_line"]) < int(c["start_line"]):
                return False
        return reconstruct(chunks) == text
    except (KeyError, TypeError, ValueError):
        return False


def chunk_by_bytes(text: str, max_lines: int = DEFAULT_MAX_LINES, max_bytes: int = DEFAULT_MAX_BYTES) -> list[dict[str, Any]]:
    """Chunk ``text`` with the Rust kernel when available, else the Python reference."""
    try:
        from runtime import native_kernels

        fn = getattr(native_kernels, "chunk_by_bytes", None)
        if fn is not None:
            result = fn(text, max_lines, max_bytes)
            if _valid(text, result, max_bytes):
                return list(result)
    except Exception:  # ImportError, AttributeError, or any native failure: fall back
        pass
    return chunk_by_bytes_py(text, max_lines, max_bytes)
