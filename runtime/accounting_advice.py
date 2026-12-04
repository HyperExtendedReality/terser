"""Local, advisory, non-causal analyses: longitudinal advice, subagent cache settings, nudge follow-through.

Pure functions over data the caller supplies (``SessionStats``-like objects, request rows, log
records). Nothing here edits host settings, writes rules, or contacts a provider. Every output
carries ``advisory: True`` and ``causal: False``; recommendations are reversible and user-initiated.

Wiring (owned by other agents): ``terse coach`` / the HUD can call :func:`longitudinal_advice`;
``terse doctor`` can render :func:`subagent_cache_analysis`; :func:`nudge_followthrough` consumes
the nudge log that the waste-detector module writes (see :func:`load_nudge_log` for the tolerated
JSONL shape).
"""
from __future__ import annotations

import json
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from runtime.accounting_evidence import ESTIMATED, MEASURED, UNAVAILABLE, _rates, terser_write_premium
from runtime.accounting_stats import bootstrap_ci, finite, wilson_interval

DAY = 86400.0


# --------------------------------------------------------------------------- 93 longitudinal advice

def _session_signals(st: Any) -> dict[str, float | None]:
    from runtime import analytics

    misses = analytics.attribute_cache_misses(st)
    turns = max(1, int(getattr(st, "turns", 0) or 0))
    expands = int(getattr(st, "archive_expands", 0) or 0)
    return {
        "idle_miss_rate": (misses.get("idleOrWaitGap", 0) + misses.get("activeSlowGap", 0)) / turns,
        "compaction_reset_rate": misses.get("compactionResets", 0) / turns,
        "serial_turn_rate": int(getattr(st, "serial_single_tool_turns", 0) or 0) / turns,
        "archive_expand_rate": expands / turns,
    }


_RULES: tuple[dict[str, Any], ...] = (
    {"id": "idle-cache-misses", "signal": "idle_miss_rate", "threshold": 0.08,
     "text": "Prompt-cache misses after idle gaps are frequent in this window. If you often pause mid-task, consider "
             "finishing or checkpointing before long breaks. You can ignore this; nothing was changed."},
    {"id": "compaction-resets", "signal": "compaction_reset_rate", "threshold": 0.05,
     "text": "Cache resets consistent with compaction recur. Consider checkpointing earlier. Optional and user-initiated."},
    {"id": "serial-single-tool-turns", "signal": "serial_turn_rate", "threshold": 0.25,
     "text": "Many consecutive single-tool turns; independent reads/searches could often be batched."},
    {"id": "archive-expansion", "signal": "archive_expand_rate", "threshold": 0.15,
     "text": "Archived output is often expanded again; compressed output may be too aggressive for this workload."},
)


def longitudinal_advice(sessions: Sequence[Any], *, now: float | None = None, window_days: float = 14.0,
                        min_sessions: int = 8, expiry_days: float = 7.0, seed: int = 0) -> dict[str, Any]:
    """Offer advice only after enough sessions in the evidence window; every item carries uncertainty and expiry.

    An item is emitted when the *lower* bootstrap bound of the mean per-session rate exceeds the rule
    threshold (so noisy small effects stay silent). ``expires_at`` is the evidence window's newest session
    plus ``expiry_days``; callers should drop expired items. Observations are descriptive: no causal claim.
    """
    cur = time.time() if now is None else float(now)
    lo = cur - window_days * DAY
    inwin = [s for s in sessions if lo <= float(getattr(s, "ended", 0) or getattr(s, "started", 0) or 0) <= cur]
    out: dict[str, Any] = {
        "advisory": True, "causal": False, "auto_apply": False,
        "evidence_window": {"from": lo, "to": cur, "days": window_days, "sessions": len(inwin),
                            "sessions_outside_window": len(sessions) - len(inwin)},
        "min_sessions": min_sessions, "items": [],
    }
    if len(inwin) < min_sessions:
        out["status"] = "insufficient_samples"
        return out
    newest = max(float(getattr(s, "ended", 0) or getattr(s, "started", 0) or 0) for s in inwin)
    signals = [_session_signals(s) for s in inwin]
    for rule in _RULES:
        vals = [sig[rule["signal"]] for sig in signals]
        ci = bootstrap_ci(vals, seed=seed)
        if ci["ci_low"] is not None and ci["ci_low"] > rule["threshold"]:
            out["items"].append({
                "id": rule["id"], "text": rule["text"], "mean_rate": ci["estimate"],
                "ci95": [ci["ci_low"], ci["ci_high"]], "n_sessions": ci["n"], "threshold": rule["threshold"],
                "expires_at": newest + expiry_days * DAY, "label": ESTIMATED,
                "later_observation": "re-evaluated on each run; a later drop is reported without asserting the advice caused it",
            })
    out["status"] = "ok"
    return out


def drop_expired(advice: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    cur = time.time() if now is None else float(now)
    kept = [i for i in advice.get("items", []) if float(i.get("expires_at") or 0) > cur]
    return {**advice, "items": kept, "expired_dropped": len(advice.get("items", [])) - len(kept)}


# --------------------------------------------------------------------------- 143 subagent cache settings

def subagent_cache_analysis(sessions: Sequence[Sequence[Sequence[Any]]], *, billing: str = "api", window_days: float | None = None,
                            min_sessions: int = 10, price_override: dict[str, float] | None = None, seed: int = 0) -> dict[str, Any]:
    """Estimate subagent cache write premium vs observed reuse.

    ``sessions``: one list of request rows per subagent run (rows as ``SessionStats.request_usage``).
    For each run: premium paid = write tokens x (write mult - 1) x input price; benefit realised = read tokens x
    (1 - read mult) x input price. Net > 0 means reuse paid for the premium. ``billing='subscription'`` reports tokens
    and the reuse ratio only (dollar figures do not map to a flat-rate plan). The recommendation is text for the user to
    act on themselves, and is withheld unless the CI excludes zero over >= ``min_sessions`` runs. This function never
    reads or edits settings and makes no claim about provider cache behaviour beyond the supplied usage.
    """
    per_run_net: list[float | None] = []
    writes = reads = 0
    unpriced = 0
    for rows in sessions:
        w = sum(int(r[4] or 0) for r in rows)
        r_ = sum(int(r[3] or 0) for r in rows)
        writes += w
        reads += r_
        usd: float | None = 0.0
        for r in rows:
            rates = _rates(str(r[0] or ""), float(r[1] or 0), int(r[2] or 0) + int(r[3] or 0) + int(r[4] or 0), price_override)
            if rates is None:
                usd = None
                break
            pin = rates["price_input_per_mtok"] / 1e6
            usd += int(r[3] or 0) * pin * (1 - rates["cache_read_mult"]) - int(r[4] or 0) * pin * (rates["cache_write_mult"] - 1)
        if usd is None:
            unpriced += 1
        per_run_net.append(usd)
    n = len(sessions)
    ci = bootstrap_ci(per_run_net, seed=seed)
    res: dict[str, Any] = {
        "advisory": True, "causal": False, "settings_modified": False, "billing": billing,
        "runs": n, "window_days": window_days, "write_tokens": writes, "read_tokens": reads,
        "reuse_ratio": (reads / writes) if writes else None, "reuse_ratio_label": MEASURED if n else UNAVAILABLE,
        "unpriced_runs": unpriced, "partial": bool(unpriced),
    }
    if billing == "subscription":
        res.update(net_usd=None, note="subscription billing: dollar attribution not meaningful; tokens and reuse ratio only",
                   recommendation=None)
        return res
    res.update(net_usd=ci, net_label=ESTIMATED)
    rec = None
    if n < min_sessions or ci["n"] < min_sessions:
        res["status"] = "insufficient_samples"
    elif ci["ci_high"] is not None and ci["ci_high"] < 0:
        res["status"] = "ok"
        rec = ("In this window subagent cache writes cost more than their observed reuse returned (95% CI below zero). "
               "If you choose, you could try a shorter-lived or disabled subagent cache in your own host settings and "
               "compare again later. This is reversible, is not applied by Terser, and cache behaviour on your host version "
               "is unverified here.")
    else:
        res["status"] = "ok"
        res["note"] = "no recommendation: interval includes zero or reuse paid for the premium"
    res["recommendation"] = rec
    return res


# --------------------------------------------------------------------------- 255 nudge follow-through

def load_nudge_log(path: Path | str) -> list[dict[str, Any]]:
    """Read a nudge log if present. Tolerated JSONL line: ``{"session_id","nudge","turn"}`` (+ optional ``ts``).

    A missing file returns ``[]`` (the log is optional); malformed lines are skipped.
    """
    p = Path(path)
    if not p.is_file():
        return []
    rows: list[dict[str, Any]] = []
    with p.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("nudge") and obj.get("session_id") is not None and finite(obj.get("turn")) is not None:
                rows.append(obj)
    return rows


def _followed_batch(window: list[dict[str, Any]]) -> bool:
    return any(int(t.get("tool_calls") or 0) >= 2 for t in window)


def _followed_no_rerun(window: list[dict[str, Any]]) -> bool:
    cmds = [c for t in window for c in t.get("commands", [])]
    return bool(cmds) and len(cmds) == len(set(cmds))


DEFAULT_BEHAVIORS: dict[str, Callable[[list[dict[str, Any]]], bool]] = {
    "batch_calls": _followed_batch,
    "avoid_rerun": _followed_no_rerun,
}


def nudge_followthrough(nudges: Iterable[dict[str, Any]], turns_by_session: dict[str, Sequence[dict[str, Any]]], *,
                        n_turns: int = 3, behaviors: dict[str, Callable[[list[dict[str, Any]]], bool]] | None = None,
                        min_shown: int = 5) -> dict[str, Any]:
    """Per-nudge, per-session follow-through over the next ``n_turns`` turns. Descriptive only.

    ``turns_by_session[sid]`` is an ordered list of ``{"tool_calls": int, "commands": [str]}`` summaries.
    A nudge whose window runs past the end of the session is *censored* and excluded from the rate (unknown,
    not "ignored"). Nudge kinds without a registered behaviour predicate are reported as unmeasured. A nudge
    with >= ``min_shown`` measured showings and zero follow-through is flagged ``persistently_ignored`` and
    the advisory is to tune or disable it; nothing is changed automatically.
    """
    beh = {**DEFAULT_BEHAVIORS, **(behaviors or {})}
    tally: dict[str, dict[str, Any]] = defaultdict(lambda: {"shown": 0, "followed": 0, "censored": 0, "sessions": set()})
    for n in nudges:
        kind = str(n.get("nudge"))
        sid = str(n.get("session_id"))
        t = tally[kind]
        t["shown"] += 1
        t["sessions"].add(sid)
        pred = beh.get(kind)
        turns = turns_by_session.get(sid)
        turn = int(n["turn"])
        if pred is None or turns is None:
            t["censored"] += 1
            continue
        window = list(turns[turn + 1: turn + 1 + n_turns])
        if len(window) < n_turns:
            t["censored"] += 1
            continue
        if pred(window):
            t["followed"] += 1
    rows = []
    for kind, t in sorted(tally.items()):
        measured = t["shown"] - t["censored"]
        row = {"nudge": kind, "shown": t["shown"], "measured": measured, "censored_or_unmeasured": t["censored"],
               "followed": t["followed"], "rate": (t["followed"] / measured) if measured else None,
               "ci95": wilson_interval(t["followed"], measured), "sessions": len(t["sessions"]),
               "persistently_ignored": measured >= min_shown and t["followed"] == 0}
        if row["persistently_ignored"]:
            row["advisory"] = "consider tuning or disabling this nudge (not applied automatically)"
        rows.append(row)
    return {"advisory": True, "causal": False, "window_turns": n_turns, "scope": "per-session, bounded window",
            "note": "co-occurrence of the observable behaviour after a nudge; not evidence the nudge caused it", "nudges": rows}
