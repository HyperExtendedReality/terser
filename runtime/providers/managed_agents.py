"""Claude Managed Agents: event/usage reconciliation (NO API client).

No client is provided because the documented API cannot be confirmed offline.
This module only reconciles event/usage records that an owned client (or a
webhook receiver) hands it. Event shapes are assumptions (ASSUMPTIONS);
see docs/providers.md for the feasibility notes. Managed-service features are
not implemented by local Claude Code hooks.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

ASSUMPTIONS = {
    "delta_event": "Event {'id','thread_id','type':'message.delta','message_id','seq','text'} is an ephemeral preview. REVALIDATE.",
    "final_event": "Event {'id','thread_id','type':'message','message_id','text'|'content'} is the authoritative buffered message. REVALIDATE.",
    "usage_event": "Event {'id','type':'usage','session_id','thread_id'?,'seq'?,'usage':{...cumulative},'cost'?}; a missing thread_id means a session-level snapshot. REVALIDATE.",
    "usage_fields": "input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens kept as SEPARATE categories. REVALIDATE.",
    "webhook_signature": "Header 't=<unix>,v1=<hex hmac-sha256 of \"<t>.<body>\">'. Scheme is an ASSUMPTION; supply signed_payload/parse functions to match the documented one.",
    "webhook_tolerance": "Default replay tolerance 300 s (configurable).",
}
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


@dataclass
class EventReconciler:
    seen: Set[str] = field(default_factory=set)
    previews: Dict[Tuple[str, str], Dict[int, str]] = field(default_factory=dict)
    finals: Dict[Tuple[str, str], str] = field(default_factory=dict)
    anomalies: List[str] = field(default_factory=list)

    def feed(self, ev: Dict[str, Any]) -> bool:
        """Returns False if the event was a duplicate (ignored)."""
        eid = ev.get("id")
        if eid is not None:
            if eid in self.seen:
                return False
            self.seen.add(eid)
        key = (str(ev.get("thread_id")), str(ev.get("message_id")))
        t = ev.get("type")
        if t == "message.delta":
            if key in self.finals:
                return True  # late delta after final: drop silently, final is authoritative
            seq = ev.get("seq")
            seq = seq if isinstance(seq, int) else len(self.previews.get(key, {}))
            self.previews.setdefault(key, {}).setdefault(seq, str(ev.get("text", "")))
        elif t == "message":
            text = ev.get("text")
            if text is None:
                text = "".join(b.get("text", "") for b in ev.get("content") or [] if isinstance(b, dict))
            prev = self.preview_text(key)
            if prev and prev != text:
                self.anomalies.append("preview differed from final for %s/%s (final used)" % key)
            self.finals[key] = text
            self.previews.pop(key, None)
        return True

    def preview_text(self, key: Tuple[str, str]) -> str:
        d = self.previews.get(key) or {}
        return "".join(d[k] for k in sorted(d))

    def preview_gaps(self, key: Tuple[str, str]) -> List[int]:
        d = self.previews.get(key) or {}
        return [i for i in range(max(d) + 1) if i not in d] if d else []

    def close_stream(self) -> Dict[str, Any]:
        """Stream ended/dropped: previews without a final are orphaned and discarded, not counted as messages."""
        orphans = sorted(self.previews)
        self.previews.clear()
        return {"orphaned_previews": [list(k) for k in orphans], "messages": {"%s/%s" % k: v for k, v in self.finals.items()}}


@dataclass
class UsageReconciler:
    """Snapshots are cumulative: the latest one replaces earlier ones; they are never summed."""
    snaps: Dict[Tuple[str, Optional[str]], Dict[str, Any]] = field(default_factory=dict)
    costs: Dict[str, Any] = field(default_factory=dict)
    anomalies: List[str] = field(default_factory=list)

    def feed(self, ev: Dict[str, Any]) -> None:
        if ev.get("type") != "usage":
            return
        sid, tid = str(ev.get("session_id")), ev.get("thread_id")
        key = (sid, str(tid) if tid is not None else None)
        seq = ev.get("seq") if isinstance(ev.get("seq"), int) else None
        cur = self.snaps.get(key)
        usage = {k: v for k, v in (ev.get("usage") or {}).items() if k in USAGE_KEYS and isinstance(v, int)}
        if cur is not None:
            if seq is not None and cur["seq"] is not None and seq <= cur["seq"]:
                return  # stale or repeated snapshot
            for k in usage:
                if k in cur["usage"] and usage[k] < cur["usage"][k]:
                    self.anomalies.append("cumulative %s decreased for %s" % (k, key))
        self.snaps[key] = {"seq": seq, "usage": usage}
        if tid is None and ev.get("cost") is not None:
            self.costs[sid] = ev["cost"]

    def session_report(self, session_id: str) -> Dict[str, Any]:
        sid = str(session_id)
        session_snap = self.snaps.get((sid, None))
        threads = {t: s["usage"] for (s_, t), s in self.snaps.items() if s_ == sid and t is not None}
        return {
            # Session-level numbers are authoritative; child threads may overlap with them, so are
            # reported separately and NOT added. Without a session snapshot the total is unknown.
            "session_usage": session_snap["usage"] if session_snap else None,
            "session_cost": self.costs.get(sid),
            "thread_usage": threads,
            "children_added_to_total": False,
            "total_known": session_snap is not None,
        }


def parse_signature_header(header: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in (header or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def verify_webhook(body: bytes, header: str, secret: str, *, tolerance: int = 300, now: Optional[float] = None,
                   signed_payload: Optional[Callable[[str, bytes], bytes]] = None) -> Dict[str, Any]:
    """Verify an HMAC-SHA256 webhook signature with an INJECTED secret (never read from env here)."""
    parts = parse_signature_header(header)
    ts, sig = parts.get("t"), parts.get("v1")
    if not ts or not sig or not secret:
        return {"valid": False, "reason": "missing timestamp, signature or secret"}
    try:
        age = abs((now if now is not None else time.time()) - float(ts))
    except ValueError:
        return {"valid": False, "reason": "bad timestamp"}
    if age > tolerance:
        return {"valid": False, "reason": "timestamp outside tolerance"}
    msg = signed_payload(ts, body) if signed_payload else ts.encode() + b"." + body
    expected = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    ok = hmac.compare_digest(expected, sig)
    return {"valid": ok, "reason": "ok" if ok else "signature mismatch"}


@dataclass
class WebhookProcessor:
    secret: str
    fetch_events: Optional[Callable[[Optional[str]], Iterable[Dict[str, Any]]]] = None
    tolerance: int = 300
    seen: Set[str] = field(default_factory=set)
    accepted: List[Dict[str, Any]] = field(default_factory=list)
    last_seq: Optional[int] = None
    gap_detected: bool = False

    def receive(self, body: bytes, header: str, event: Dict[str, Any], now: Optional[float] = None) -> str:
        """Returns 'rejected' | 'duplicate' | 'accepted'. ``event`` is the caller-parsed body."""
        if not verify_webhook(body, header, self.secret, tolerance=self.tolerance, now=now)["valid"]:
            return "rejected"
        eid = event.get("id")
        if eid in self.seen:
            return "duplicate"
        if eid is not None:
            self.seen.add(eid)
        seq = event.get("seq")
        if isinstance(seq, int):
            if self.last_seq is not None and seq > self.last_seq + 1:
                self.gap_detected = True
            self.last_seq = seq if self.last_seq is None else max(self.last_seq, seq)
        self.accepted.append(event)
        return "accepted"

    def reconcile(self, after_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch authoritative events via the API (injected) to fill gaps/out-of-order delivery; dedupes by id."""
        if self.fetch_events is None:
            return []
        added = []
        for ev in self.fetch_events(after_id):
            eid = ev.get("id")
            if eid in self.seen:
                continue
            if eid is not None:
                self.seen.add(eid)
            self.accepted.append(ev)
            added.append(ev)
        if added:
            self.gap_detected = False
        self.accepted.sort(key=lambda e: e.get("seq") if isinstance(e.get("seq"), int) else 1 << 60)
        return added
