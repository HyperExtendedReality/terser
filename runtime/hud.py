#!/usr/bin/env python3
"""Terser HUD feed: one JSON snapshot for the Claude desktop status band and details pane.

``terse hud --json [--transcript PATH] [--session ID]`` prints::

    {"version", "enabled", "shadow", "session": {...} | null, "lifetime": {...},
     "price": {...}, "index": {...} | null, "features": {...}, "funnel": [...]}

Cheap enough to run once per turn: it reads ``savings.jsonl``, the session flag file
and (when given) one transcript.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_THIS = Path(__file__).resolve()
if str(_THIS.parents[1]) not in sys.path:
    sys.path.insert(0, str(_THIS.parents[1]))

from runtime import __version__  # noqa: E402
from runtime.config import load_config, load_funnel_summary, state_home, telemetry_session_id  # noqa: E402


def _safe_id(session_id: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id)[:80]


def _started_at(session_id: str) -> float | None:
    p = state_home() / "session-flags" / f"{_safe_id(session_id)}.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        v = data.get("started_at") if isinstance(data, dict) else None
        return float(v) if v else None
    except (OSError, ValueError, TypeError):
        return None


def _cats(by_cat: dict[str, dict[str, int]]) -> list[dict[str, Any]]:
    out = []
    for cat, c in sorted(by_cat.items(), key=lambda kv: -kv[1]["saved_tok"]):
        pct = min(99.9, c["saved_tok"] / max(1, c["raw_tok"]) * 100.0)
        out.append({"cat": cat, "saved_tok": c["saved_tok"], "events": c["events"], "pct": round(pct, 1)})
    return out


def _is_antigravity_transcript(path: Path) -> bool:
    return path.name in ("transcript.jsonl", "transcript_full.jsonl") and path.parent.name == "logs"


def _retrieval_budget(session_id: str) -> dict | None:
    try:
        from runtime import retrieval_plan_calibration
        return retrieval_plan_calibration.status(session_id)
    except Exception:
        return None


def _retrieval(session_id: str) -> dict | None:
    """Advisory retrieval delivery counts with denominators; None when this session recorded none."""
    try:
        from runtime import analytics
        t = analytics.retrieval_telemetry(session_id)
        if not t:
            return None
        keys = ("queries", "unique_symbols_served", "served_then_fetched", "fetch_rate", "redelivered_same_revision",
                "invalidated_by_edit", "served_without_known_revision", "denominators", "note")
        return {k: t.get(k) for k in keys}
    except Exception:
        return None


def _recovery_net(session_id: str) -> dict | None:
    """Gross vs net estimated tokens after attributed archive recoveries (estimates, may be partial)."""
    try:
        from runtime import analytics
        net = analytics.recovery_net_report(session_id=session_id)
        keys = ("events", "gross_saved_tokens", "recovery_tokens_attributed", "net_saved_tokens", "partial",
                "unlinked_savings_tokens", "label")
        return {k: net[k] for k in keys} | {"unattributed_recovery_tokens": net["unattributed_recoveries"]["tokens"]}
    except Exception:
        return None


def snapshot(transcript: str = "", session_id: str = "", cwd: str = "", host: str = "") -> dict[str, Any]:
    from runtime import analytics, antigravity_proto, autopilot, hud_cache, model_catalog

    cfg = load_config()
    price = analytics.pricing(cfg)
    effective_host = (host or os.environ.get("TERSER_CLIENT_ID") or "").strip().lower()
    if not effective_host:
        if transcript:
            effective_host = ("codex" if Path(transcript).name.startswith("rollout-") else
                              "antigravity" if _is_antigravity_transcript(Path(transcript)) else "claude")
        else:
            effective_host = ("antigravity" if os.environ.get("ANTIGRAVITY_CONVERSATION_ID") else
                              "codex" if os.environ.get("CODEX_THREAD_ID") else "claude")

    if not transcript:
        session_id = session_id or telemetry_session_id(host=effective_host)

    if not transcript and effective_host == "claude" and re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", session_id):
        for _, root, _ in analytics._transcript_roots("claude", dict(os.environ)):
            found = next(root.glob(f"*/{session_id}.jsonl"), None)
            if found is not None:
                transcript = str(found)
                break

    if not transcript and effective_host == "antigravity":
        found = None
        if session_id:
            custom = os.environ.get("ANTIGRAVITY_BRAIN_DIR")
            if custom and Path(session_id).name == session_id and session_id not in {".", ".."}:
                found = analytics._preferred_ag_transcript(Path(custom).expanduser() / session_id / ".system_generated/logs")
            ag_home = (os.environ.get("TOKEN_OPTIMIZER_ANTIGRAVITY_HOME") or "").strip()
            base = Path(os.path.expanduser(ag_home)) if ag_home else (Path.home() / ".gemini")
            for surf in ("antigravity", "antigravity-cli", "antigravity-ide"):
                if found or Path(session_id).name != session_id or session_id in {".", ".."}:
                    break
                logs_dir = base / surf / "brain" / session_id / ".system_generated" / "logs"
                found = analytics._preferred_ag_transcript(logs_dir)
                if found is not None:
                    break
        if found is None and not session_id:
            found = analytics.latest_antigravity_transcript()
        if found is not None:
            transcript = str(found)

    if not transcript and effective_host == "codex":
        paths: list[Path] = []
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", session_id):
            for _, root, _ in analytics._transcript_roots("codex", dict(os.environ)):
                paths.extend(root.rglob(f"rollout-*-{session_id}.jsonl"))
        elif not session_id:
            paths = [path for _, _, path in analytics._recent_files("codex", 30, 50, None)]
        for path in paths:
            if cwd and not session_id:
                meta = next(analytics._iter_jsonl(path), {})
                if os.path.normcase(os.path.normpath(cwd)) != os.path.normcase(os.path.normpath(str((meta.get("payload") or {}).get("cwd") or ""))):
                    continue
            transcript = str(path)
            break

    lifetime, groups = hud_cache.savings()
    l_events, l_saved, l_cats = hud_cache.savings_totals(lifetime, groups)
    out: dict[str, Any] = {
        "schema_version": 1,
        "version": __version__,
        "generated_at": time.time(),
        "host": effective_host,
        "enabled": bool(cfg.get("enabled", True)),
        "shadow": bool(cfg.get("shadow", False)),
        "price": {
            "input_per_mtok": price["price_input_per_mtok"],
            "output_per_mtok": price["price_output_per_mtok"],
            "cache_write_mult": price["cache_write_mult"],
            "cache_read_mult": price["cache_read_mult"],
            "basis": "configured reference rate",
        },
        "lifetime": {
            "saved_tok": l_saved,
            "saved_usd": round(l_saved * price["price_input_per_mtok"] / 1_000_000, 6) if l_saved > 0 else 0.0,
            "events": l_events,
            "by_cat": _cats(l_cats),
        },
        "features": {
            k: cfg.get(k)
            for k in (
                "read_cache", "delta_diff", "outline_first", "form_repair", "bash_compress",
                "cmd_delta", "fts_sandbox", "loop_guard", "mcp_refetch_guard", "repo_map",
                "index_auto_reindex", "toolprune", "code_discipline",
            )
            if k in cfg
        },
        "session": None,
        "index": None,
        "funnel": [],
    }

    requested_session = session_id
    if not session_id and transcript and effective_host != "codex":
        tp = Path(transcript)
        if _is_antigravity_transcript(tp) and len(tp.parents) >= 3:
            session_id = tp.parents[2].name
        else:
            session_id = tp.stem
    sess: dict[str, Any] = {}
    started = _started_at(session_id) if session_id else None
    session_price = price if cfg.get("price_input_per_mtok") is not None else None
    if transcript and Path(transcript).is_file():
        try:
            tp = Path(transcript)
            is_ag = _is_antigravity_transcript(tp) or effective_host == "antigravity"
            parser = {"antigravity": analytics.parse_antigravity_transcript, "codex": analytics.parse_codex_rollout,
                      "claude": analytics.parse_claude_transcript}[effective_host]
            st = hud_cache.transcript(tp, effective_host, parser)
            if requested_session and st.session_id and requested_session != st.session_id:
                raise ValueError("transcript session mismatch")
            session_id = st.session_id or session_id
            started = _started_at(session_id) if session_id else None
            if not started and st.started:
                started = st.started
            served, retried = analytics.funnel_retry_ratio(st.started or 0.0, session_id=session_id)
            letter, score, reasons = analytics.quality_grade(st, served=served, retried=retried)
            window = (st.context_limit or None) if effective_host == "codex" else analytics.context_window(st)
            live = antigravity_proto.live_context(session_id, transcript) if is_ag else None
            if live:
                window = live.get("max_context_tokens") or window
            fill = live["context_fill"] if live else autopilot.context_fill(transcript, effective_host)
            raw_window = window
            try:
                from runtime import hud_window
                win = hud_window.resolve(raw_window if isinstance(raw_window, int) else None, cwd=cwd) if effective_host == "claude" else None
            except Exception:
                win = None
            # The savings ledger does not carry per-event model usage. Use the
            # latest matching request as the reference rate for avoided input.
            latest = max((r for r in st.request_usage if r[0] == st.model),
                         key=lambda r: r[1], default=None)
            on = datetime.fromtimestamp(latest[1], timezone.utc).date() if latest and latest[1] else None
            prompt_size = sum(latest[2:5]) if latest else st.peak_context
            exact = model_catalog.api_rates(st.model, on=on, context_tokens=prompt_size)
            if exact or cfg.get("price_input_per_mtok") is not None:
                session_price = analytics.pricing(cfg, model=st.model, base=exact)
                out["price"].update(input_per_mtok=session_price["price_input_per_mtok"],
                                    output_per_mtok=session_price["price_output_per_mtok"],
                                    cache_read_mult=session_price["cache_read_mult"],
                                    cache_write_mult=session_price["cache_write_mult"],
                                    basis="configured rate" if cfg.get("price_input_per_mtok") is not None else "model catalog estimate")
            cost = analytics.hud_session_cost(st, cfg, session_price)
            cost_breakdown = analytics.billed_cost_breakdown(st, session_price) if session_price is not None else None
            # A model absent from the price catalog (and no configured rate) is costed from
            # reference defaults: an estimate, not a catalog price. Say so instead of implying a bill.
            unpriced_models = sorted({r[0] for r in st.request_usage if r[0]
                                      and cfg.get("price_input_per_mtok") is None
                                      and model_catalog.api_rates(r[0]) is None}) if cost is not None else []
            sess.update(
                session_id=st.session_id or session_id,
                model=st.model,
                turns=st.turns,
                input_tok=st.input_tokens,
                output_tok=st.output_tokens,
                cache_read_tok=st.cache_read,
                cache_write_tok=st.cache_write,
                cost_usd=cost,
                cost_basis=("reference-rate estimate (no catalog price for: " + ", ".join(unpriced_models) + ")"
                            if unpriced_models else "standard API estimate" if cost is not None else None),
                # Keep the evidence block even when the total is partial so the band can say
                # which components were priced; only a missing price table is "unavailable".
                cost_evidence=(dict(cost_breakdown["evidence"], unpriced_models=unpriced_models) if unpriced_models and cost_breakdown is not None
                               else cost_breakdown["evidence"] if cost_breakdown is not None
                               else {"usage_source": "provider-reported", "pricing_source": "unverified-defaults",
                                     "unpriced_models": unpriced_models} if unpriced_models
                               else {"usage_source": "unavailable"}),
                cost_partial=True if (cost is None or unpriced_models or (cost_breakdown is not None and cost_breakdown["partial"])) else None,
                ctx_fill=round(fill, 4) if fill is not None else None,
                ctx_window=window,
                ctx_effective_window=win["window"] if win else (window if effective_host != "claude" else None),
                ctx_window_source=win["source"] if win else ("model window" if window and effective_host != "claude" else "unknown"),
                ctx_effective_fill=hud_window.effective_fill(fill, raw_window if isinstance(raw_window, int) else None, win)
                if win else (round(fill, 4) if fill is not None and effective_host != "claude" else None),
                peak_ctx=st.peak_context,
                tool_calls=st.total_calls,
                tool_errors=st.tool_errors,
                top_tools=[{"tool": t, "n": n} for t, n in st.tool_calls.most_common(8)],
                repeated_reads=st.repeated_reads,
                quick_reruns=st.quick_reruns,
                archive_expands=st.archive_expands,
                big_results=st.big_results,
                grade={"letter": letter, "score": score, "reasons": reasons},
                started=st.started,
                ended=st.ended,
            )
            # Cache hit ratio: share of prompt tokens served from cache.
            prompt = st.input_tokens + st.cache_read + st.cache_write
            sess["cache_hit"] = round(st.cache_read / prompt, 4) if prompt else None
            liveness = analytics.provider_cache_liveness(st)
            # This is a TTL-based estimate, not a provider-reported expiry.
            # Without a recent observed cache operation, expiry is unknown.
            observed = (st.cache_read > 0 or st.cache_write > 0) and 0 < liveness["last_activity_ts"] <= time.time()
            sess["cache_warm"] = bool(liveness["warm"]) if observed else None
            sess["cache_warmth_remaining_s"] = int(liveness["remaining_s"]) if observed else None
            sess["cache_ttl_s"] = int(liveness["ttl_s"]) if observed else None
            sess["cache_expiry_basis"] = "estimated TTL" if observed else None
            sess["cache_misses"] = analytics.attribute_cache_misses(st)
            effective_fill = sess["ctx_effective_fill"]
            if effective_fill is not None and effective_fill >= 0.85:
                sess["urgent_action"] = "Context >=85% full: run /compact or start a fresh thread soon."
            elif observed and liveness["warm"] and 0 < liveness["remaining_s"] <= 25 and (sess.get("cache_hit") or 0) >= 0.30:
                sess["urgent_action"] = f"Estimated prompt cache TTL may expire in {liveness['remaining_s']}s."
            elif st.tool_errors >= 3:
                sess["urgent_action"] = f"{st.tool_errors} tool errors recorded: inspect the root failure before retrying."
            elif st.quick_reruns >= 2:
                sess["urgent_action"] = "Repeated identical commands detected: reuse cached/archived output."
            else:
                sess["urgent_action"] = ""
        except Exception as exc:  # a broken transcript must not break the band
            sess["error"] = f"transcript: {exc.__class__.__name__}"
    if session_id:
        s_events, s_saved, s_cats = hud_cache.savings_totals(lifetime, groups, session_id)
        eff_price = session_price
        s_usd = s_saved * eff_price["price_input_per_mtok"] / 1_000_000 if eff_price is not None else None
        s_usd_eff = None
        if eff_price is not None:
            # Each saved event is valued by the requests that actually followed it in this session;
            # the constant only covers saved tokens with no matching event timing.
            st_obs = locals().get("st")
            rows = [r for r in analytics._load_jsonl("savings.jsonl", 0.0, None) if str(r.get("session_id") or "") == session_id]
            if st_obs is not None and not getattr(st_obs, "session_id", ""):
                st_obs.session_id = session_id
            val = analytics.saved_value(rows, [st_obs] if st_obs is not None else [], eff_price)
            s_usd_eff = val["usd"] + analytics.saved_cost(max(0, int(s_saved) - val["saved_tokens"]), eff_price,
                                                          analytics.DEFAULT_REREAD_TURNS)
        sess.update(
            session_id=session_id,
            started_at=started,
            saved_tok=s_saved,
            saved_usd=s_usd,
            saved_usd_effective=s_usd_eff,
            # Savings dollars are modeled from the input rate times saved
            # tokens; they are never a provider-reported credit, and an
            # unknown price yields "unpriced", not zero.
            recovery_net=_recovery_net(session_id),
            retrieval=_retrieval(session_id),
            retrieval_budget=_retrieval_budget(session_id),
            saved_usd_basis="modeled: saved_tokens x input_rate",
            saved_usd_quality="estimated" if s_usd is not None else "unpriced",
            events=s_events,
            by_cat=_cats(s_cats),
        )
    out["session"] = sess or None
    out["price"].update(verified_at=model_catalog.VERIFIED, sources=model_catalog.SOURCES)

    if cwd:
        try:
            from runtime import index_bridge

            idx = index_bridge.workspace_index_summary(cwd)
            if idx:
                out["index"] = {"repo": idx.get("repo"), "files": idx.get("files"), "symbols": idx.get("symbols")}
        except Exception:
            pass
    is_ag_host = (effective_host or "claude") == "antigravity"
    ag_raw_model = str(cfg.get("subagent_cheap_model_antigravity") or model_catalog.AG_DEFAULT_SUBAGENT_MODEL)
    ag_norm_id, ag_parsed_eff = model_catalog.normalize_ag_model(ag_raw_model)
    ag_model = ag_norm_id or ag_raw_model
    ag_effort = str(
        cfg["subagent_cheap_effort_antigravity"]
        if "subagent_cheap_effort_antigravity" in cfg
        else (ag_parsed_eff or model_catalog.AG_DEFAULT_SUBAGENT_EFFORT)
    )
    routing: dict[str, Any] = {
        "enabled": effective_host != "codex" and bool(cfg.get("subagent_model_routing", False)),
        "auto_spawn": effective_host != "codex" and bool(cfg.get("subagent_auto_spawn", True)),
        "supported": effective_host in ("antigravity", "claude"),
        "model": ag_model if is_ag_host else str(cfg.get("subagent_cheap_model") or "haiku"),
        "effort": ag_effort if is_ag_host else str(cfg.get("subagent_cheap_effort") or ""),
        "default_model": model_catalog.AG_DEFAULT_SUBAGENT_MODEL if is_ag_host else "haiku",
        "default_effort": model_catalog.AG_DEFAULT_SUBAGENT_EFFORT if is_ag_host else "low",
        "verify": bool(cfg.get("subagent_verify", True)),
        "model_key": "subagent_cheap_model_antigravity" if is_ag_host else "subagent_cheap_model",
        "effort_key": "subagent_cheap_effort_antigravity" if is_ag_host else "subagent_cheap_effort",
    }
    try:
        from runtime import subagent_verify as sv

        st = sv.stats()
        routing.update({k: st.get(k) for k in ("routed", "checked", "failed", "backed_off") if k in st})
        routing["catalog_source"] = model_catalog.ROUTING_SOURCES.get(effective_host)
        if is_ag_host and routing["supported"]:
            observed = [str(sess["model"])] if isinstance(sess.get("model"), str) and sess.get("model") else []
            ag_models = model_catalog.ag_subagent_models(observed=observed)
            routing["available_models"] = [m["id"] for m in ag_models]
            routing["model_labels"] = {m["id"]: m["label"] for m in ag_models}
            routing["model_retirements"] = {m["id"]: m["retiring_on"] for m in ag_models if m.get("retiring_on")}
            routing["conversation_models"] = list(model_catalog.AG_PICKER)
            routing["conversation_model_retirements"] = {m: "2026-11-30" for m in sorted(model_catalog.AG_RETIRING)}
        else:
            routing["available_models"] = list(sv.CLAUDE_SUBAGENT_MODELS) if routing["supported"] else []
        routing["available_efforts"] = list(sv.AGY_EFFORT_LEVELS if is_ag_host else sv.EFFORT_LEVELS)
    except Exception:
        pass
    out["routing"] = routing
    try:
        for tier, c in sorted(load_funnel_summary().items()):
            out["funnel"].append({"tier": tier, **{k: int(v or 0) for k, v in c.items()}})
    except Exception:
        pass
    return out


HEARTBEAT = "hud-heartbeat"
HEARTBEAT_TTL_S = 300.0


def _heartbeat_path(session_id: str, env: dict[str, str] | None = None) -> Path:
    return state_home(env) / "session-flags" / f"{_safe_id(session_id)}.{HEARTBEAT}"


def is_active(env: dict[str, str] | None = None, *, session_id: str = "") -> bool:
    """True while the desktop status band has pulled a snapshot in the last few minutes."""
    try:
        return bool(session_id) and time.time() - _heartbeat_path(session_id, env).stat().st_mtime < HEARTBEAT_TTL_S
    except OSError:
        return False


def _touch_heartbeat(session_id: str) -> None:
    if not session_id:
        return
    try:
        p = _heartbeat_path(session_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def status_text(data: dict[str, Any]) -> str:
    if data.get("error"):
        return f"Terser HUD: {data['error']}"
    session = data.get("session") or {}
    retained = data.get("lifetime") or {}
    parts = [f"Terser · {data.get('host', 'agent')}"]
    if session.get("session_id"):
        parts.append(f"{int(session.get('saved_tok') or 0):,} saved this session")
    else:
        parts.append(f"{int(retained.get('saved_tok') or 0):,} saved in retained records")
    if session.get("model"):
        parts.append(str(session["model"]))
    if session.get("ctx_fill") is not None:
        parts.append(f"ctx {session['ctx_fill']:.0%}")
    if session.get("cost_usd") is not None:
        parts.append(f"est. API cost ${session['cost_usd']:.4f}")
    return " | ".join(parts)


def main(argv: list[str]) -> int:
    if "--selftest" in argv:
        from runtime import hud_diag
        return hud_diag.run_selftest()
    if "--log-action" in argv:
        from runtime import hud_diag
        k = argv.index("--log-action")
        detail = argv[argv.index("--detail") + 1] if "--detail" in argv[:-1] else ""
        hud_diag.log_action(argv[k + 1] if k + 1 < len(argv) else "unknown", "--failed" not in argv, detail)
        return 0
    transcript = session_id = cwd = host = ""
    interval = 5
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--transcript", "--session", "--cwd", "--host", "--interval") and i + 1 < len(argv):
            val = argv[i + 1]
            if a == "--transcript":
                transcript = val
            elif a == "--session":
                session_id = val
            elif a == "--host":
                host = val
            elif a == "--interval":
                try:
                    interval = min(60, max(2, int(val)))
                except ValueError:
                    print("HUD interval must be a number of seconds.", file=sys.stderr)
                    return 2
            else:
                cwd = val
            i += 2
        else:
            i += 1
    watch = "--watch" in argv
    json_output = "--json" in argv or not watch
    try:
        while True:
            try:
                data = snapshot(transcript, session_id, cwd, host=host)
                if "--json" in argv:
                    _touch_heartbeat((data.get("session") or {}).get("session_id", ""))
            except Exception as exc:
                data = {"error": f"{exc.__class__.__name__}: {exc}"}
            if json_output:
                print(json.dumps(data, separators=(",", ":")), flush=True)
            elif sys.stdout.isatty():
                print("\r\033[2K" + status_text(data), end="", flush=True)
            else:
                print(status_text(data), flush=True)
            if not watch:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        if watch and not json_output and sys.stdout.isatty():
            print()
    except BrokenPipeError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
