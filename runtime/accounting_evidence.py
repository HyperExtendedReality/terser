"""Evidence-labelled cost accounting (pure functions, stdlib only, no I/O).

Vocabulary used throughout:

* ``measured``     - read from a provider usage record (or a billed statement).
* ``estimated``    - derived by a local model (chars/4, constant re-read turns, price table).
* ``unavailable``  - the input is missing. Unknown is never zero: totals that depend on an
  unavailable input are marked ``partial`` and exclude it instead of treating it as free.

Usage semantics differ by provider and are encoded in :func:`normalize_usage` so cache reads
are never counted twice: Claude reports fresh ``input_tokens`` separately from cache reads;
OpenAI-style and Gemini-style records include cached tokens *inside* the prompt total.

Covers backlog items: evidence-quality accounting, provider-reported thinking tokens,
observed-later-call savings with a labelled fallback, per-session cost anatomy and billed
reconciliation, Terser-caused cache misses with a write premium, recovery-cost attribution
(gross vs net), and cache-price sensitivity. Nothing here edits host settings or caches.

Wiring (owned by other agents): the HUD / ``terse doctor`` can render
``account_requests(...)`` and ``cost_anatomy(...)`` output verbatim; the mutation event log
for :func:`terser_caused_misses` is whatever records tool-pruning, deferral toggles and brief
changes with a timestamp.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Iterable, Sequence

from runtime.accounting_stats import finite

MEASURED = "measured"
ESTIMATED = "estimated"
UNAVAILABLE = "unavailable"

# The fallback re-read count mirrors runtime.analytics.DEFAULT_REREAD_TURNS (kept local so this
# module has no import cycle with analytics).
DEFAULT_REREAD_TURNS = 3.0

# (model, ts, fresh input, cache read, cache write, one-hour cache write, output): the same row shape
# as runtime.analytics.SessionStats.request_usage, with Claude semantics (input excludes cache reads).
RequestRow = Sequence[Any]


def _int(value: Any) -> int | None:
    v = finite(value)
    return int(v) if v is not None and v >= 0 else None


def _dig(obj: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _first(*values: Any) -> int | None:
    for v in values:
        n = _int(v)
        if n is not None:
            return n
    return None


# --------------------------------------------------------------------------- usage dialects

def normalize_usage(provider: str, usage: dict[str, Any] | None) -> dict[str, Any]:
    """Map one provider usage record to disjoint billed classes.

    Returned token fields are ``None`` when the record does not report them. ``output`` is
    the provider's output figure; ``thinking`` is reported thinking/reasoning tokens (``None``
    when absent, never 0). ``billed_output`` adds thinking only for providers that bill it
    separately from candidates (Gemini); it is ``None`` if that makes it unknowable.
    """
    u = usage if isinstance(usage, dict) else {}
    p = (provider or "").lower()
    row: dict[str, Any] = {"provider": p or "unknown", "fresh_input": None, "cache_read": None,
                           "cache_write": None, "output": None, "thinking": None,
                           "billed_output": None, "semantics": "verified"}
    if p in ("claude", "claude-code", "anthropic"):
        row["fresh_input"] = _int(u.get("input_tokens"))
        row["cache_read"] = _int(u.get("cache_read_input_tokens"))
        row["cache_write"] = _int(u.get("cache_creation_input_tokens"))
        row["output"] = _int(u.get("output_tokens"))
        row["thinking"] = _first(_dig(u, "output_tokens_details", "thinking_tokens"), u.get("thinking_tokens"))
        row["billed_output"] = row["output"]  # thinking is part of output_tokens
    elif p in ("codex", "openai", "gpt"):
        total = _first(u.get("input_tokens"), u.get("prompt_tokens"))
        cached = _first(_dig(u, "input_tokens_details", "cached_tokens"), _dig(u, "prompt_tokens_details", "cached_tokens"),
                        u.get("cached_input_tokens"))
        if total is not None:
            if cached is not None and cached > total:
                row["semantics"] = "inconsistent: cached > prompt total"
                cached = None
            row["fresh_input"] = total - (cached or 0) if cached is not None else total
            if cached is None:
                row["semantics"] = "cached tokens not reported; input may include cache reads"
        row["cache_read"] = cached
        row["cache_write"] = 0 if total is not None else None  # OpenAI-style caching has no write charge
        row["output"] = _first(u.get("output_tokens"), u.get("completion_tokens"))
        row["thinking"] = _first(_dig(u, "output_tokens_details", "reasoning_tokens"),
                                 _dig(u, "completion_tokens_details", "reasoning_tokens"), u.get("reasoning_tokens"))
        row["billed_output"] = row["output"]  # reasoning is included in output
    elif p in ("gemini", "antigravity", "google"):
        total = _int(u.get("promptTokenCount", u.get("prompt_token_count")))
        cached = _int(u.get("cachedContentTokenCount", u.get("cached_content_token_count")))
        if total is not None:
            if cached is not None and cached > total:
                row["semantics"] = "inconsistent: cached > prompt total"
                cached = None
            row["fresh_input"] = total - (cached or 0) if cached is not None else total
            if cached is None:
                row["semantics"] = "cached tokens not reported; input may include cache reads"
        row["cache_read"] = cached
        row["cache_write"] = 0 if total is not None else None
        cand = _int(u.get("candidatesTokenCount", u.get("candidates_token_count")))
        thoughts = _int(u.get("thoughtsTokenCount", u.get("thoughts_token_count")))
        row["output"] = cand
        row["thinking"] = thoughts
        # Gemini bills thoughts in addition to candidates.
        row["billed_output"] = cand + thoughts if cand is not None and thoughts is not None else None
        if cand is not None and thoughts is None:
            row["semantics"] = "thinking tokens not reported; billed output may be understated"
            row["billed_output"] = cand
            row["output_understated_possible"] = True
    else:
        row["semantics"] = "unverified provider: fields mapped from common names, cache overlap unknown"
        row["fresh_input"] = _first(u.get("input_tokens"), u.get("prompt_tokens"))
        row["cache_read"] = _int(u.get("cache_read_input_tokens"))
        row["cache_write"] = _int(u.get("cache_creation_input_tokens"))
        row["output"] = _first(u.get("output_tokens"), u.get("completion_tokens"))
        row["billed_output"] = row["output"]
    row["labels"] = {k: (MEASURED if row[k] is not None else UNAVAILABLE)
                     for k in ("fresh_input", "cache_read", "cache_write", "output", "thinking")}
    return row


# --------------------------------------------------------------------------- pricing

def _rates(model: str, ts: float, context_tokens: int, price_override: dict[str, float] | None) -> dict[str, float] | None:
    if price_override:
        out = dict(price_override)
        out.setdefault("cache_write_1h_mult", out.get("cache_write_mult", 1.0))
        return out
    from runtime import model_catalog

    on: date | None = None
    if ts:
        try:
            on = datetime.fromtimestamp(float(ts), timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            on = None
    return model_catalog.api_rates(model or "", on=on, context_tokens=context_tokens) if model else None


def pricing_meta(provider: str = "") -> dict[str, Any]:
    from runtime import model_catalog

    return {"pricing_version": model_catalog.VERIFIED, "provider": provider or "unknown",
            "source": model_catalog.SOURCES.get(provider, "runtime.model_catalog.RATES"),
            "basis": "API-equivalent list price; not a bill"}


def price_row(row: RequestRow, *, price_override: dict[str, float] | None = None) -> dict[str, Any]:
    """Price one request row. Unknown models are *unpriced* (cost ``None``), never defaulted."""
    model, ts, inp, cr, cw, cw1h, out = (list(row) + [0] * 7)[:7]
    inp, cr, cw, cw1h, out = (int(v or 0) for v in (inp, cr, cw, cw1h, out))
    rates = _rates(str(model or ""), float(ts or 0), inp + cr + cw, price_override)
    res: dict[str, Any] = {"model": str(model or ""), "tokens": {"fresh_input": inp, "cache_read": cr, "cache_write": cw,
                                                                   "cache_write_1h": cw1h, "output": out}}
    if rates is None:
        res.update(priced=False, total_usd=None, components_usd=None, reason="no price for model (unknown or future model)")
        return res
    pin = rates["price_input_per_mtok"] / 1e6
    long_mult = float(rates.get("cache_write_1h_mult", rates["cache_write_mult"]))
    comp = {"fresh_input": inp * pin,
            "cache_read": cr * pin * rates["cache_read_mult"],
            "cache_write": (max(0, cw - cw1h) * rates["cache_write_mult"] + min(cw, cw1h) * long_mult) * pin,
            "output": out * rates["price_output_per_mtok"] / 1e6}
    res.update(priced=True, components_usd=comp, total_usd=sum(comp.values()), rates=rates)
    return res


def account_requests(rows: Iterable[RequestRow], *, provider: str = "", price_override: dict[str, float] | None = None,
                     measured_usage: bool = True) -> dict[str, Any]:
    """Total a session. ``partial`` is true whenever any request with usage could not be priced.

    ``total_usd`` is the sum of the *priced* requests only; unpriced requests are listed with their
    token counts so the caller can show "$X + unpriced Y tokens" instead of a falsely complete total.
    """
    priced_usd = 0.0
    comps = {"fresh_input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0}
    unpriced: dict[str, dict[str, int]] = {}
    n_priced = 0
    tokens = {"fresh_input": 0, "cache_read": 0, "cache_write": 0, "output": 0}
    for row in rows:
        r = price_row(row, price_override=price_override)
        t = r["tokens"]
        if not any(t[k] for k in ("fresh_input", "cache_read", "cache_write", "output")):
            continue
        for k in tokens:
            tokens[k] += t[k]
        if r["priced"]:
            n_priced += 1
            priced_usd += r["total_usd"]
            for k in comps:
                comps[k] += r["components_usd"][k]
        else:
            slot = unpriced.setdefault(r["model"] or "unknown", {"requests": 0, "fresh_input": 0, "cache_read": 0,
                                                                 "cache_write": 0, "output": 0})
            slot["requests"] += 1
            for k in tokens:
                slot[k] += t[k]
    partial = bool(unpriced)
    return {
        "total_usd": round(priced_usd, 6) if n_priced else None,
        "total_label": ESTIMATED,  # price table x usage; becomes measured only via reconcile_to_billed
        "usage_label": MEASURED if measured_usage else ESTIMATED,
        "partial": partial,
        "priced_requests": n_priced,
        "unpriced": unpriced,
        "components_usd": {k: round(v, 6) for k, v in comps.items()} if n_priced else None,
        "tokens": tokens,
        # Components are disjoint classes: fresh input excludes cache reads, so nothing is counted twice.
        "cache_reads_double_counted": False,
        "pricing": pricing_meta(provider),
        "note": "partial: unpriced requests are excluded, not treated as free" if partial else "",
    }


def reconcile_to_billed(accounted_usd: float | None, billed_usd: float | None, *, tolerance: float = 0.02) -> dict[str, Any]:
    """Compare a modelled total with a billed sum. Either side missing => ``unavailable``."""
    a, b = finite(accounted_usd), finite(billed_usd)
    if a is None or b is None:
        return {"status": UNAVAILABLE, "delta_usd": None, "reason": "accounted or billed total missing"}
    delta = a - b
    rel = abs(delta) / b if b else (0.0 if a == 0 else None)
    ok = rel is not None and rel <= tolerance
    return {"status": "reconciled" if ok else "mismatch", "delta_usd": round(delta, 6),
            "relative_error": round(rel, 4) if rel is not None else None, "tolerance": tolerance}


# --------------------------------------------------------------------------- thinking tokens

def reported_thinking_tokens(records: Iterable[dict[str, Any]], provider: str = "claude") -> dict[str, Any]:
    """Sum provider-reported thinking tokens over transcript records.

    Records are deduplicated by ``message.id`` keeping the maximum (streamed partial records
    repeat the same message). A message whose usage lacks the field is *unknown*; if no message
    reports it the total is ``None`` (unavailable), not 0.
    """
    best: dict[str, int | None] = {}
    anon: list[int | None] = []
    for rec in records:
        msg = rec.get("message") if isinstance(rec, dict) else None
        if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
            continue
        t = normalize_usage(provider, msg["usage"])["thinking"]
        mid = str(msg.get("id") or "")
        if mid:
            old = best.get(mid)
            best[mid] = t if old is None else (old if t is None else max(old, t))
        else:
            anon.append(t)
    vals = [*best.values(), *anon]
    known = [v for v in vals if v is not None]
    return {"tokens": sum(known) if known else None, "label": MEASURED if known else UNAVAILABLE,
            "messages": len(vals), "messages_reporting": len(known),
            "partial": 0 < len(known) < len(vals),
            "note": "missing field = unknown, not zero; thinking is a subset of output tokens (do not add to output)"}


# --------------------------------------------------------------------------- savings valued by later calls

def calls_after(rows: Sequence[RequestRow], ts: float, *, compaction_drop: float = 0.60) -> dict[str, Any]:
    """Count requests after ``ts`` until a compaction-like cache reset or session end."""
    later = [r for r in rows if float(r[1] or 0) > ts]
    later.sort(key=lambda r: float(r[1] or 0))
    prev_cr = None
    for r in rows:
        if float(r[1] or 0) <= ts:
            prev_cr = int(r[3] or 0)
    n = 0
    bound = "session_end"
    for r in later:
        cr = int(r[3] or 0)
        if prev_cr and cr < int(prev_cr * compaction_drop):
            bound = "compaction"
            break
        n += 1
        prev_cr = cr
    return {"calls": n, "bounded_by": bound}


def saved_cost_observed(saved_tokens: int, price: dict[str, float], *, observed_later_calls: int | None = None,
                        bounded_by: str = "session_end") -> dict[str, Any]:
    """Value kept-out tokens using observed later calls; constant fallback is labelled ``estimated``.

    Same formula as ``analytics.saved_cost`` (one cache write, then one cache read per later call).
    """
    pin = price["price_input_per_mtok"] / 1e6
    initial = price["cache_write_mult"] or 1.0
    if observed_later_calls is None:
        turns, basis, label = DEFAULT_REREAD_TURNS, "constant_fallback", ESTIMATED
    else:
        turns, basis, label = float(max(0, observed_later_calls)), "observed_later_calls", MEASURED
    value = saved_tokens * pin * (initial + turns * price["cache_read_mult"])
    return {"usd": round(value, 6), "reread_turns": turns, "basis": basis, "label": label, "bounded_by": bounded_by,
            "tokens_label": ESTIMATED,
            "note": "token count is an estimate; a kept-out byte is not a guaranteed saved uncached token"}


def terser_write_premium(tokens: int, price: dict[str, float], *, ttl: str = "5m") -> float:
    """Extra USD paid when ``tokens`` of prefix are re-written instead of read from cache."""
    pin = price["price_input_per_mtok"] / 1e6
    write = float(price.get("cache_write_1h_mult", price["cache_write_mult"])) if ttl == "1h" else float(price["cache_write_mult"])
    return max(0.0, tokens * pin * (write - price["cache_read_mult"]))


def saved_cost_net_of_premium(gross_usd: float, premium_usd: float) -> dict[str, Any]:
    return {"gross_usd": round(gross_usd, 6), "cache_premium_usd": round(premium_usd, 6),
            "net_usd": round(gross_usd - premium_usd, 6), "label": ESTIMATED}


# --------------------------------------------------------------------------- cost anatomy

def cost_anatomy(rows: Sequence[RequestRow], *, thinking_tokens: int | None = None, billed_usd: float | None = None,
                 price_override: dict[str, float] | None = None, provider: str = "") -> dict[str, Any]:
    """Per-session anatomy: prefix re-read, growth (cache writes), fresh input, output (incl. thinking).

    Thinking is a *subset* of output, shown separately as ``thinking_within_output`` so the parts sum
    to the accounted total. Pass the billed sum to get a reconciliation block.
    """
    acct = account_requests(rows, provider=provider, price_override=price_override)
    comps = acct["components_usd"] or {}
    parts = {"prefix_reread": comps.get("cache_read"), "growth_cache_write": comps.get("cache_write"),
             "fresh_input": comps.get("fresh_input"), "output": comps.get("output")}
    thinking_usd = None
    if thinking_tokens is not None and acct["tokens"]["output"] and acct["total_usd"] is not None and not acct["partial"]:
        out_usd = comps["output"]
        thinking_usd = round(out_usd * min(1.0, thinking_tokens / max(1, acct["tokens"]["output"])), 6)
    return {"parts_usd": parts, "thinking_within_output_usd": thinking_usd,
            "thinking_label": MEASURED if thinking_tokens is not None else UNAVAILABLE,
            "accounted_total_usd": acct["total_usd"], "partial": acct["partial"], "unpriced": acct["unpriced"],
            "reconciliation": reconcile_to_billed(acct["total_usd"] if not acct["partial"] else None, billed_usd),
            "labels": {"parts": ESTIMATED, "thinking": MEASURED if thinking_tokens is not None else UNAVAILABLE}}


# --------------------------------------------------------------------------- Terser-caused cache misses

def terser_caused_misses(rows: Sequence[RequestRow], mutation_events: Iterable[dict[str, Any]], *,
                         price_override: dict[str, float] | None = None, idle_ttl_s: float = 300.0) -> dict[str, Any]:
    """Attribute cache drops to Terser prefix-mutating actions.

    ``mutation_events`` are ``{"ts": float, "kind": "tool_pruning"|"deferral_toggle"|"brief_change"}``.
    A drop (cache read falls below 60% of the previous request's) with an event in (prev_ts, ts] is
    a ``terserCausedMiss``. When another cause coincides (model switch, or the gap exceeds the cache
    TTL) the label is ``inferred_coincident``: the miss would likely have happened anyway, so its
    premium is reported separately and not counted as Terser cost by default.
    """
    events = sorted(({"ts": float(e.get("ts") or 0), "kind": str(e.get("kind") or "unknown")} for e in mutation_events
                     if isinstance(e, dict) and finite(e.get("ts")) is not None), key=lambda e: e["ts"])
    out = {"terserCausedMiss": 0, "inferred_coincident": 0, "by_kind": {}, "premium_usd": 0.0,
           "coincident_premium_usd": 0.0, "unpriced_misses": 0, "label": ESTIMATED}
    prev: RequestRow | None = None
    for row in rows:
        if prev is not None:
            p_ts, ts = float(prev[1] or 0), float(row[1] or 0)
            p_cr, cr, cw = int(prev[3] or 0), int(row[3] or 0), int(row[4] or 0)
            if p_cr > 0 and cr < int(p_cr * 0.60) and ts and p_ts:
                hit = [e for e in events if p_ts < e["ts"] <= ts]
                if hit:
                    coincident = (prev[0] and row[0] and prev[0] != row[0]) or (ts - p_ts) > idle_ttl_s
                    rates = _rates(str(row[0] or ""), ts, int(row[2] or 0) + cr + cw, price_override)
                    lost = max(0, p_cr - cr)
                    if rates is None:
                        out["unpriced_misses"] += 1
                    else:
                        long_ttl = int(row[5] or 0) > 0 and int(row[5] or 0) >= cw // 2
                        prem = terser_write_premium(min(lost, cw) if cw else lost, rates, ttl="1h" if long_ttl else "5m")
                        out["coincident_premium_usd" if coincident else "premium_usd"] += prem
                    out["inferred_coincident" if coincident else "terserCausedMiss"] += 1
                    for e in hit:
                        out["by_kind"][e["kind"]] = out["by_kind"].get(e["kind"], 0) + 1
        prev = row
    out["premium_usd"] = round(out["premium_usd"], 6)
    out["coincident_premium_usd"] = round(out["coincident_premium_usd"], 6)
    return out


# --------------------------------------------------------------------------- recovery vs compression

def net_context_delivered(compressions: Iterable[dict[str, Any]], recoveries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Gross vs net estimated context delivered after recovery.

    ``compressions``: ``{"id", "raw_tokens", "served_tokens", "tokenizer"?}``.
    ``recoveries``: ``{"event_id", "tokens"}`` (an archive expansion or repeated retrieval).
    Only recoveries whose ``event_id`` matches a compression event are subtracted; others are listed
    as ``unattributed`` (never netted against unrelated or overlapping savings). Events with unknown
    sizes make the totals partial. Mixed or missing tokenizers mark the figures estimated.
    """
    events: dict[str, dict[str, Any]] = {}
    unknown_events = 0
    tokenizers: set[str] = set()
    for c in compressions:
        raw, served = _int(c.get("raw_tokens")), _int(c.get("served_tokens"))
        cid = str(c.get("id") or "")
        tokenizers.add(str(c.get("tokenizer") or "unknown"))
        if not cid or raw is None or served is None:
            unknown_events += 1
            continue
        events[cid] = {"raw": raw, "served": served, "recovered": 0, "expansions": 0}
    unattributed = {"count": 0, "tokens": 0}
    unknown_recoveries = 0
    for r in recoveries:
        t = _int(r.get("tokens"))
        if t is None:
            unknown_recoveries += 1
            continue
        ev = events.get(str(r.get("event_id") or ""))
        if ev is None:
            unattributed["count"] += 1
            unattributed["tokens"] += t
        else:
            ev["recovered"] += t
            ev["expansions"] += 1
    gross = sum(max(0, e["raw"] - e["served"]) for e in events.values())
    attributed = sum(e["recovered"] for e in events.values())
    return {
        "events": len(events),
        "gross_saved_tokens": gross,
        "recovery_tokens_attributed": attributed,
        # Net can be negative: recovery cost more than the compression kept out.
        "net_saved_tokens": gross - attributed,
        "repeated_recovery_events": sum(1 for e in events.values() if e["expansions"] > 1),
        "over_recovered_events": sum(1 for e in events.values() if e["recovered"] > e["raw"]),
        "unattributed_recoveries": unattributed,
        "partial": bool(unknown_events or unknown_recoveries),
        "events_with_unknown_size": unknown_events,
        "recoveries_with_unknown_size": unknown_recoveries,
        "label": ESTIMATED if (len(tokenizers) != 1 or "unknown" in tokenizers) else "estimated_single_tokenizer",
        "tokenizers": sorted(tokenizers),
        "note": "estimated context tokens; provider usage is the only measured quantity",
    }


# --------------------------------------------------------------------------- cache-price sensitivity

def cost_sensitivity(tokens: dict[str, int | None], price: dict[str, float], *,
                     cache_read_mults: Sequence[float] = (0.0, 0.1, 0.25, 0.5, 1.0),
                     cache_write_mults: Sequence[float] = (1.0, 1.25, 2.0)) -> dict[str, Any]:
    """Recompute cost for a token mix under alternative cache prices.

    ``tokens``: ``fresh_input``, ``cache_read``, ``cache_write``, ``output`` (``None`` = unknown =>
    the scenario grid is ``None``). Lets a reader separate token reduction from cache pricing.
    """
    keys = ("fresh_input", "cache_read", "cache_write", "output")
    if any(tokens.get(k) is None for k in keys):
        return {"grid": None, "reason": "a token class is unavailable", "label": UNAVAILABLE}
    pin = price["price_input_per_mtok"] / 1e6
    pout = price["price_output_per_mtok"] / 1e6
    grid = []
    for rm in cache_read_mults:
        for wm in cache_write_mults:
            usd = (tokens["fresh_input"] * pin + tokens["cache_read"] * pin * rm
                   + tokens["cache_write"] * pin * wm + tokens["output"] * pout)
            grid.append({"cache_read_mult": rm, "cache_write_mult": wm, "usd": round(usd, 6)})
    return {"grid": grid, "label": ESTIMATED}
