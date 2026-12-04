"""Explain observed savings: measured usage vs estimates, token reduction vs cache discount, recoverability.

Pure aggregation over supplied records. Provider-reported usage is the only measured quantity;
compression savings are estimated tokens. A cache read is a price discount, not a token reduction.
An archived result is called recoverable only when a live availability check succeeds; a failed or
missing archive is never described as recoverable. No archived content or secrets are emitted."""
from __future__ import annotations

from typing import Any, Callable, Iterable

from runtime import accounting_evidence as ev


def _availability(env: dict[str, str] | None) -> Callable[[str], bool]:
    def check(archive_id: str) -> bool:
        from runtime import context_sandbox
        return context_sandbox.archive_available(archive_id, env=env)
    return check


def explain(usage_records: Iterable[dict[str, Any]] = (), compressions: Iterable[dict[str, Any]] = (),
            recoveries: Iterable[dict[str, Any]] = (), *, provider: str = "claude",
            archive_available: Callable[[str], bool] | None = None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """``usage_records``: raw provider usage dicts. ``compressions``: {id, raw_tokens, served_tokens,
    archive_id?, archive_failed?}. ``recoveries``: {event_id, tokens}."""
    check = archive_available or _availability(env)
    totals: dict[str, int | None] = {k: None for k in ("fresh_input", "cache_read", "cache_write", "output")}
    unreported = {k: 0 for k in totals}
    n = 0
    for rec in usage_records:
        n += 1
        row = ev.normalize_usage(provider, rec)
        for k in totals:
            if row.get(k) is None:
                unreported[k] += 1
            else:
                totals[k] = (totals[k] or 0) + row[k]
    comps = list(compressions)
    status = {"recoverable": 0, "not_recoverable": 0, "not_archived": 0, "archive_failed": 0}
    for c in comps:
        aid = c.get("archive_id")
        if c.get("archive_failed"):
            status["archive_failed"] += 1
        elif not aid:
            status["not_archived"] += 1
        else:
            try:
                ok = bool(check(str(aid)))
            except Exception:
                ok = False
            status["recoverable" if ok else "not_recoverable"] += 1
    net = ev.net_context_delivered(comps, recoveries)
    return {
        "measured": {"records": n, "tokens": totals, "unreported_records": unreported, "label": ev.MEASURED if n else ev.UNAVAILABLE},
        "estimated": {"gross_saved_tokens": net["gross_saved_tokens"], "net_saved_tokens": net["net_saved_tokens"],
                      "partial": net["partial"], "label": net["label"]},
        "token_reduction_vs_cache_discount": {
            "token_reduction": "estimated compression savings only (estimated block)",
            "cache_discount": "price effect of cache_read tokens; they are still input tokens and are not counted as reduction",
            "cache_read_tokens_measured": totals["cache_read"]},
        "recovery": {**status, "note": "recoverable means a live archive check succeeded now; others are not recoverable"},
    }


def from_local_logs(host: str = "claude", days: float = 7.0, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Build :func:`explain` input from Terser's own logs and recent host transcripts (read-only)."""
    import time

    from runtime import analytics

    since = time.time() - days * 86400
    usage: list[dict[str, Any]] = []
    provider = host if host in ("claude", "codex") else "claude"
    if host in ("claude", "codex"):
        for sess in analytics.recent_sessions(host, days, env=env):
            for _model, _ts, inp, cr, cw, _cw1h, out in sess.request_usage:
                usage.append({"input_tokens": inp, "cache_read_input_tokens": cr,
                              "cache_creation_input_tokens": cw, "output_tokens": out})
    comps = []
    for i, r in enumerate(analytics._load_jsonl("savings.jsonl", since, env)):
        if r.get("host") not in (host, None) and host != "all":
            continue
        comps.append({"id": str(r.get("archive_id") or f"event-{i}"), "raw_tokens": int(r.get("raw_tok") or 0),
                      "served_tokens": int(r.get("served_tok") or 0), "archive_id": r.get("archive_id")})
    recs = [{"event_id": str(r.get("archive_id") or ""), "tokens": int(r.get("tokens") or 0)}
            for r in analytics._load_jsonl("recoveries.jsonl", since, env) if r.get("archive_id")]
    return explain(usage, comps, recs, provider=provider, env=env)


def doctor_lines(host: str = "claude", days: float = 7.0, env: dict[str, str] | None = None) -> list[str]:
    """Doctor rows: measured usage vs estimated savings vs live recoverability (never fatal)."""
    try:
        r = from_local_logs(host, days, env)
    except Exception as exc:  # a broken log must not fail doctor
        return [f"  [WARN] Savings explain : unavailable ({type(exc).__name__}: {str(exc)[:80]})"]
    m, e, rec = r["measured"], r["estimated"], r["recovery"]
    t = m["tokens"]
    if m["records"]:
        measured = (f"{m['records']} provider record(s): fresh {t['fresh_input'] or 0:,}, cache read {t['cache_read'] or 0:,}, "
                    f"cache write {t['cache_write'] or 0:,}, output {t['output'] or 0:,}")
    else:
        measured = "no provider usage records in window"
    unarchived = rec["not_recoverable"] + rec["archive_failed"]
    lines = [
        f"  [INFO] Savings explain : measured: {measured}",
        f"  [INFO] Savings explain : estimated: ~{e['net_saved_tokens']:,} net tokens kept out of context "
        f"(gross ~{e['gross_saved_tokens']:,}{', partial' if e['partial'] else ''}); cache reads are a price discount, not counted",
        f"  [{'WARN' if unarchived else 'INFO'}] Savings explain : recoverable {rec['recoverable']}, "
        f"not recoverable {rec['not_recoverable']}, archive failed {rec['archive_failed']}, not archived {rec['not_archived']}",
    ]
    return lines
