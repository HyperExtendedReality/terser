"""Optional per-model, per-content-class token estimator calibrated from transcript usage.

The default estimator everywhere in Terser is chars/4 (``runtime.config.estimate_tokens``).
This module can fit chars-per-token coefficients per (model, content class) from the provider
usage recorded in Claude-style transcripts, then use them when -- and only when -- enough samples
exist and the fit beat chars/4 on held-out sessions. Otherwise it falls back to chars/4 and says so.

Fitting method (deliberately simple and auditable): for each assistant request, the tokens newly
billed at that request are ``input_tokens + cache_creation_input_tokens`` (cache *reads* are
excluded because they re-count earlier context). The text that arrived since the previous request
is classified; a sample is kept only when one class supplies >= ``dominance`` of its characters.
The coefficient per bucket is ratio-of-sums (sum chars / sum tokens). Request overhead (system
prompt, tool schemas) is not in the transcript, so the first request of a session and tiny samples
are discarded. Validation: sessions are split deterministically by hash; coefficients are fitted on
the training sessions and kept only if their held-out mean absolute percentage error is lower than
chars/4's. Nothing here runs automatically or contacts a provider.

Wiring: ``save_table`` / ``load_table`` persist ``token_estimator.json`` in the Terser state home;
``estimate_tokens_calibrated`` (appended to runtime/config.py) is the opt-in call site.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

CLASSES = ("code", "json", "log", "prose", "nonascii")
MIN_SAMPLE_TOKENS = 20
CPT_BOUNDS = (1.0, 12.0)
TABLE_VERSION = 1

_CODE_RE = re.compile(r"[{};=<>()\[\]]|^\s*(def|class|import|from|function|const|let|var|fn|pub|#include)\b", re.M)
_LOG_RE = re.compile(r"^\s*(\d{4}-\d\d-\d\d|\[\d|\d\d:\d\d:\d\d|ERROR|WARN|INFO|DEBUG|[A-Za-z]+Error:)", re.M)


def classify(text: str) -> str:
    """Cheap, deterministic content-class heuristic."""
    if not text:
        return "prose"
    sample = text[:20000]
    n = len(sample)
    if sum(1 for c in sample if ord(c) > 127) / n > 0.25:
        return "nonascii"
    stripped = sample.lstrip()
    if stripped[:1] in "{[" and sample.count('":') >= 3:
        return "json"
    lines = max(1, sample.count("\n") + 1)
    if len(_LOG_RE.findall(sample)) / lines > 0.3:
        return "log"
    if len(_CODE_RE.findall(sample)) / n > 0.03:
        return "code"
    return "prose"


def _baseline(chars: int) -> float:
    return chars / 4.0


def _block_text(block: Any) -> str:
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return ""
    t = block.get("type")
    if t == "text":
        return str(block.get("text") or "")
    if t == "tool_use":
        return json.dumps(block.get("input") or {}, ensure_ascii=False)
    if t == "tool_result":
        body = block.get("content")
        if isinstance(body, str):
            return body
        if isinstance(body, list):
            return "\n".join(_block_text(b) for b in body)
        return ""
    if t == "thinking":
        return str(block.get("thinking") or "")
    return ""


def _blocks_of(rec: dict[str, Any]) -> list[Any]:
    """Blocks iterated by ``samples_from_claude_records`` for one record (must mirror its loop)."""
    if rec.get("isSidechain"):
        return []
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return []
    content = msg.get("content")
    return content if isinstance(content, list) else [content] if isinstance(content, str) else []


def samples_from_claude_records(records: Iterable[dict[str, Any]], *, session: str = "",
                                dominance: float = 0.85) -> list[dict[str, Any]]:
    """Build (model, class, chars, tokens, session) samples from Claude-style transcript records.

    Block texts are classified in one ``estimate_batch_detailed`` call (Rust when available; the class is
    byte-identical to ``classify``)."""
    records = [r for r in records if isinstance(r, dict)]
    flat = [_block_text(b) for r in records for b in _blocks_of(r)]
    classes = iter(r.get("class") or "prose" for r in estimate_batch_detailed(flat))
    pending: dict[str, int] = defaultdict(int)
    first_seen: dict[str, tuple[str, dict[str, int]]] = {}
    usage_by_id: dict[str, int] = {}
    order: list[str] = []
    for rec in records:
        if not isinstance(rec, dict) or rec.get("isSidechain"):
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict):
            continue
        session = session or str(rec.get("sessionId") or "")
        content = msg.get("content")
        blocks = content if isinstance(content, list) else [content] if isinstance(content, str) else []
        if rec.get("type") == "assistant":
            mid = str(msg.get("id") or "")
            u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
            if mid and u is not None:
                if mid not in first_seen:
                    first_seen[mid] = (str(msg.get("model") or ""), dict(pending))
                    order.append(mid)
                    pending.clear()
                new = int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                usage_by_id[mid] = max(usage_by_id.get(mid, 0), new)
        for b in blocks:
            text = _block_text(b)
            cls_b = next(classes)
            if text:
                pending[cls_b] += len(text)
    out: list[dict[str, Any]] = []
    for idx, mid in enumerate(order):
        if idx == 0:
            continue  # first request carries untracked system/tool overhead
        model, chars = first_seen[mid]
        total = sum(chars.values())
        tokens = usage_by_id.get(mid, 0)
        if tokens < MIN_SAMPLE_TOKENS or total <= 0:
            continue
        cls, top = max(chars.items(), key=lambda kv: kv[1])
        if top / total < dominance:
            continue
        ratio = total / tokens
        if not (CPT_BOUNDS[0] <= ratio <= CPT_BOUNDS[1]):
            continue
        out.append({"model": model, "class": cls, "chars": total, "tokens": tokens, "session": session})
    return out


def _is_heldout(session: str, holdout: float) -> bool:
    h = int(hashlib.sha256(("terser-estimator:" + session).encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return h < holdout


def _fit_ratio(samples: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    agg: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    for s in samples:
        a = agg[(s["model"], s["class"])]
        a[0] += s["chars"]
        a[1] += s["tokens"]
        a[2] += 1
    return {k: {"cpt": v[0] / v[1], "chars": v[0], "tokens": v[1], "n_samples": v[2]} for k, v in agg.items() if v[1] > 0}


def _mape(samples: list[dict[str, Any]], predict) -> float | None:
    errs = [abs(predict(s) - s["tokens"]) / s["tokens"] for s in samples if s["tokens"] > 0]
    return sum(errs) / len(errs) if errs else None


def fit_table(samples: list[dict[str, Any]], *, min_samples: int = 30, holdout: float = 0.3) -> dict[str, Any]:
    """Fit coefficients, validate on held-out sessions, persistable table.

    A (model, class) bucket is ``usable`` only with >= ``min_samples`` training samples AND a held-out
    sample set where the fitted MAPE is strictly below the chars/4 MAPE. Everything else is recorded
    with ``usable: false`` and a reason, so a reader can see why the fallback is used.
    """
    train = [s for s in samples if not _is_heldout(s.get("session", ""), holdout)]
    test = [s for s in samples if _is_heldout(s.get("session", ""), holdout)]
    fitted = _fit_ratio(train)
    models: dict[str, dict[str, Any]] = {}
    for (model, cls), c in sorted(fitted.items()):
        held = [s for s in test if s["model"] == model and s["class"] == cls]
        cpt = c["cpt"]
        fit_err = _mape(held, lambda s: s["chars"] / cpt)
        base_err = _mape(held, lambda s: _baseline(s["chars"]))
        reason = ""
        if c["n_samples"] < min_samples:
            reason = f"needs >= {min_samples} training samples"
        elif not held:
            reason = "no held-out samples"
        elif fit_err is None or base_err is None or fit_err >= base_err:
            reason = "did not beat chars/4 on held-out sessions"
        models.setdefault(model, {})[cls] = {
            **c, "usable": not reason, "reason": reason, "heldout_samples": len(held),
            "heldout_mape_fitted": round(fit_err, 4) if fit_err is not None else None,
            "heldout_mape_chars4": round(base_err, 4) if base_err is not None else None,
        }
    return {"version": TABLE_VERSION, "method": "ratio-of-sums per (model, class); cache reads excluded",
            "min_samples": min_samples, "holdout_fraction": holdout, "train_samples": len(train),
            "heldout_samples": len(test), "models": models}


def estimate_detailed(text: str, model: str | None = None, table: dict[str, Any] | None = None) -> dict[str, Any]:
    """Token estimate plus its basis (``calibrated`` or ``fallback_chars4``)."""
    if not text:
        return {"tokens": 0, "basis": "empty", "class": None}
    cls = classify(text)
    entry = ((table or {}).get("models", {}).get(model or "", {}) or {}).get(cls)
    if entry and entry.get("usable") and entry.get("cpt"):
        return {"tokens": max(1, round(len(text) / entry["cpt"])), "basis": "calibrated", "class": cls,
                "n_samples": entry.get("n_samples")}
    return {"tokens": max(1, (len(text) + 3) // 4), "basis": "fallback_chars4", "class": cls}


def estimate(text: str, model: str | None = None, table: dict[str, Any] | None = None) -> int:
    return estimate_detailed(text, model, table)["tokens"]


def table_path(env: dict[str, str] | None = None) -> Path:
    from runtime.config import state_home

    return state_home(env) / "token_estimator.json"


def save_table(table: dict[str, Any], env: dict[str, str] | None = None, path: Path | None = None) -> Path:
    from runtime.config import atomic_write_json

    target = path or table_path(env)
    atomic_write_json(target, table)
    return target


def load_table(env: dict[str, str] | None = None, path: Path | None = None) -> dict[str, Any] | None:
    target = path or table_path(env)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("version") == TABLE_VERSION else None


def estimate_batch_detailed(texts: list[str], model: str | None = None,
                            table: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Batch ``estimate_detailed``; uses the Rust ``estimate_tokens`` kernel when it is available.

    The kernel answers only where it is byte-exact with the Python classifier (ASCII or mostly
    non-ASCII text) and returns ``null`` otherwise; those items, and everything when the kernel is
    unavailable, use the pure-Python path. Results are identical either way.
    """
    texts = [t if isinstance(t, str) else "" for t in texts]
    out: list[dict[str, Any] | None] = [None] * len(texts)
    try:
        from runtime import native_kernels as nk
        res = nk._rust("estimate_tokens", {"texts": texts, "model": model or "", "table": table or {}},
                       sum(len(t) for t in texts) // 4 + 1, items=False)
        if isinstance(res, list) and len(res) == len(texts):
            out = [r if isinstance(r, dict) else None for r in res]
    except Exception:
        pass
    return [o if o is not None else estimate_detailed(t, model, table) for o, t in zip(out, texts)]


def calibrate_from_logs(paths: Iterable[Path | str], *, min_samples: int = 30, holdout: float = 0.3,
                        max_files: int = 200) -> dict[str, Any]:
    """Fit and validate a table from real Claude transcript files (read-only; nothing is persisted here).

    Each file is one session. Unreadable files are counted, never fatal. The report carries the sample
    counts so a caller can see why a bucket stayed on chars/4."""
    samples: list[dict[str, Any]] = []
    files = skipped = 0
    for p in list(paths)[:max_files]:
        path = Path(p)
        recs: list[dict[str, Any]] = []
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict):
                        recs.append(rec)
        except OSError:
            skipped += 1
            continue
        files += 1
        samples.extend(samples_from_claude_records(recs, session=path.stem))
    table = fit_table(samples, min_samples=min_samples, holdout=holdout)
    table["source"] = {"files": files, "unreadable_files": skipped, "samples": len(samples)}
    table["usable_buckets"] = sum(1 for m in table["models"].values() for e in m.values() if e.get("usable"))
    return table
