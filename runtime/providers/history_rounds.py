"""Tool-call round preservation for transformed provider history.

Conditional helper for a future Terser-owned client that compacts provider
messages. It transforms only the *content of complete, successful, unsigned*
tool results and otherwise leaves everything byte-identical. When uncertain
(duplicate ids, malformed records, interrupted stream) it returns the original
list object unchanged. Dialect shapes are assumptions (ASSUMPTIONS).
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

ASSUMPTIONS = {
    "anthropic": "assistant content blocks type 'tool_use' (id); user content blocks type 'tool_result' (tool_use_id, is_error) in the NEXT message. Signed: 'thinking'/'redacted_thinking' blocks or any 'signature'. REVALIDATE.",
    "openai": "items type 'function_call' (call_id) and 'function_call_output' (call_id, output); encrypted_content / 'compaction' items are opaque. REVALIDATE.",
    "gemini": "steps type 'function_call' (id) and 'function_result' (call_id, result, is_error); 'signature' marks signed steps. REVALIDATE.",
    "interrupted": "A message/item with status in {'incomplete','interrupted','partial'} or stop_reason in {'max_tokens'} with a tool call marks an interrupted stream.",
}
DIALECTS = ("anthropic", "openai", "gemini")
_INTERRUPTED = ("incomplete", "interrupted", "partial")


@dataclass
class Report:
    issues: List[str] = field(default_factory=list)
    fatal: bool = False  # uncertain -> use original
    transformed: int = 0
    skipped: List[str] = field(default_factory=list)

    def add(self, msg: str, fatal: bool = False) -> None:
        self.issues.append(msg)
        self.fatal = self.fatal or fatal


def _is_signed(obj: Any) -> bool:
    if isinstance(obj, dict):
        if obj.get("type") in ("thinking", "redacted_thinking", "compaction") or "signature" in obj or "encrypted_content" in obj:
            return True
        return any(_is_signed(v) for v in obj.values() if isinstance(v, (dict, list)))
    if isinstance(obj, list):
        return any(_is_signed(v) for v in obj)
    return False


def _calls(msg: Dict[str, Any], dialect: str) -> Optional[List[Tuple[Any, Dict[str, Any]]]]:
    """List of (id, item) calls in this message; None if malformed."""
    if dialect == "anthropic":
        if msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            return []
        return [(b.get("id"), b) for b in msg["content"] if isinstance(b, dict) and b.get("type") == "tool_use"]
    t = "function_call"
    return [(msg.get("call_id") if dialect == "openai" else msg.get("id"), msg)] if msg.get("type") == t else []


def _results(msg: Dict[str, Any], dialect: str) -> List[Tuple[Any, Dict[str, Any]]]:
    if dialect == "anthropic":
        if msg.get("role") != "user" or not isinstance(msg.get("content"), list):
            return []
        return [(b.get("tool_use_id"), b) for b in msg["content"] if isinstance(b, dict) and b.get("type") == "tool_result"]
    t = "function_call_output" if dialect == "openai" else "function_result"
    return [(msg.get("call_id"), msg)] if msg.get("type") == t else []


def _result_field(item: Dict[str, Any], dialect: str) -> str:
    return "content" if dialect == "anthropic" else ("output" if dialect == "openai" else "result")


def _is_error(item: Dict[str, Any]) -> bool:
    return bool(item.get("is_error")) or item.get("status") in ("error", "failed")


def validate(history: List[Dict[str, Any]], dialect: str) -> Report:
    rep = Report()
    if dialect not in DIALECTS:
        rep.add("unknown dialect %r" % dialect, fatal=True)
        return rep
    call_pos: Dict[Any, int] = {}
    res_pos: Dict[Any, List[int]] = {}
    for i, m in enumerate(history):
        if not isinstance(m, dict):
            rep.add("message %d malformed" % i, fatal=True); continue
        if m.get("status") in _INTERRUPTED:
            rep.add("message %d interrupted (%s)" % (i, m.get("status")), fatal=True)
        for cid, _ in _calls(m, dialect) or []:
            if cid is None:
                rep.add("call without id at %d" % i, fatal=True)
            elif cid in call_pos:
                rep.add("duplicate call id %r" % (cid,), fatal=True)
            else:
                call_pos[cid] = i
        for rid, _ in _results(m, dialect):
            if rid is None:
                rep.add("result without id at %d" % i, fatal=True)
            else:
                res_pos.setdefault(rid, []).append(i)
    for rid, ps in res_pos.items():
        if len(ps) > 1:
            rep.add("duplicate result for %r" % (rid,), fatal=True)
        if rid not in call_pos:
            rep.add("orphan result %r (left intact)" % (rid,))
        elif ps[0] < call_pos[rid]:
            rep.add("result %r precedes its call" % (rid,), fatal=True)
    for cid, i in call_pos.items():
        if cid not in res_pos:
            rep.add("unresolved call %r (left intact)" % (cid,))
    return rep


def transform_history(history: List[Dict[str, Any]], dialect: str,
                      transform: Callable[[Any, Dict[str, Any]], Any]) -> Tuple[List[Dict[str, Any]], Report]:
    """Apply ``transform(result_content, result_item) -> new_content`` to safe rounds only.

    Returns ``(history, report)``; when ``report.fatal`` the SAME input list is returned.
    A round is safe when: its call and result both exist, the result is not an error, neither
    side contains signed/opaque content, the result follows its call (anthropic: in the next
    message), and every call in the same assistant message is resolved (parallel group).
    Result order and ids are never changed.
    """
    rep = validate(history, dialect)
    if rep.fatal:
        return history, rep
    out = copy.deepcopy(history)
    call_pos: Dict[Any, int] = {}
    for i, m in enumerate(out):
        for cid, _ in _calls(m, dialect) or []:
            call_pos[cid] = i
    resolved = {rid for m in out for rid, _ in _results(m, dialect)}
    try:
        for i, m in enumerate(out):
            for rid, item in _results(m, dialect):
                if rid not in call_pos:
                    rep.skipped.append("orphan:%s" % (rid,)); continue
                ci = call_pos[rid]
                call_msg = out[ci]
                if dialect == "anthropic" and i != ci + 1:
                    rep.skipped.append("not-adjacent:%s" % (rid,)); continue
                group = [c for c, _ in _calls(call_msg, dialect) or []]
                if any(c not in resolved for c in group):
                    rep.skipped.append("unresolved-parallel:%s" % (rid,)); continue
                if _is_error(item):
                    rep.skipped.append("error:%s" % (rid,)); continue
                if _is_signed(call_msg) or _is_signed(item):
                    rep.skipped.append("signed:%s" % (rid,)); continue
                f = _result_field(item, dialect)
                if f not in item:
                    rep.skipped.append("no-content:%s" % (rid,)); continue
                new = transform(item[f], item)
                if new is not item[f]:
                    item[f] = new
                    rep.transformed += 1
    except Exception as exc:  # uncertain -> original
        rep.add("transform failed: %s" % type(exc).__name__, fatal=True)
        return history, rep
    if rep.transformed == 0:
        return history, rep
    return out, rep
