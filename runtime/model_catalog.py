"""Published standard API rates per million text tokens, verified 2026-11-28."""
from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date
from typing import Any

VERIFIED = "2026-11-28"
SOURCES = {
    "claude": "https://platform.claude.com/docs/en/about-claude/pricing",
    "antigravity": "https://aistudio.google.com/docs/pricing",
    "codex": "https://developers.openai.com/api/docs/pricing",
}
ROUTING_SOURCES = {
    "claude": "https://code.claude.com/docs/en/sub-agents",
    "antigravity": "https://antigravity.google/docs/models",
}

AG_DEFAULT_SUBAGENT_MODEL = "gemini-4-hydrogen"
AG_DEFAULT_SUBAGENT_EFFORT = "high"

# The Antigravity conversation picker and its per-invocation subagent tiers are separate APIs.
AG_PICKER = (
    "Gemini 4 Neon", "Gemini 4 Carbon", "Gemini 4 Argon", "Gemini 4 Hydrogen",
    "Orchestrator", "Gemini 3.8 Flash", "Gemini 3.7 Flash", "Gemini 3.6 Flash",
    "Gemini 3.1 Pro", "Claude Sonnet 5.5", "Claude Opus 5.5",
    "Claude Sonnet 4.6", "Claude Opus 4.6", "GPT-OSS-120B",
)
AG_RETIRING = {"Gemini 4 Argon", "Gemini 3.8 Flash", "Claude Sonnet 4.6", "Claude Opus 4.6", "GPT-OSS-120B"}

# Ordered subagent/swarm model catalog for Antigravity 2.0 (excludes "Orchestrator", which is a conversation mode).
AG_SUBAGENT_CATALOG: tuple[dict[str, Any], ...] = (
    {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen", "invoke_tier": "flash", "supports_effort": True, "retiring_on": None},
    {"id": "gemini-4-neon", "label": "Gemini 4 Neon", "invoke_tier": "pro", "supports_effort": True, "retiring_on": None},
    {"id": "gemini-4-carbon", "label": "Gemini 4 Carbon", "invoke_tier": "pro", "supports_effort": True, "retiring_on": None},
    {"id": "gemini-4-argon", "label": "Gemini 4 Argon", "invoke_tier": "pro", "supports_effort": True, "retiring_on": "2026-11-30"},
    {"id": "gemini-3-8-flash", "label": "Gemini 3.8 Flash", "invoke_tier": "flash", "supports_effort": False, "retiring_on": "2026-11-30"},
    {"id": "gemini-3-7-flash", "label": "Gemini 3.7 Flash", "invoke_tier": "flash", "supports_effort": False, "retiring_on": None},
    {"id": "gemini-3-6-flash", "label": "Gemini 3.6 Flash", "invoke_tier": "flash", "supports_effort": False, "retiring_on": None},
    {"id": "gemini-3-1-pro", "label": "Gemini 3.1 Pro", "invoke_tier": "pro", "supports_effort": False, "retiring_on": None},
    {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5", "invoke_tier": "pro", "supports_effort": False, "retiring_on": None},
    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "invoke_tier": "pro", "supports_effort": False, "retiring_on": None},
    {"id": "claude-sonnet-4-6", "label": "Claude Sonnet 4.6", "invoke_tier": "pro", "supports_effort": False, "retiring_on": "2026-11-30"},
    {"id": "claude-opus-4-6", "label": "Claude Opus 4.6", "invoke_tier": "pro", "supports_effort": False, "retiring_on": "2026-11-30"},
    {"id": "gpt-oss-120b", "label": "GPT-OSS-120B", "invoke_tier": "flash", "supports_effort": False, "retiring_on": "2026-11-30"},
    {"id": "flash_lite", "label": "Flash Lite (tier)", "invoke_tier": "flash_lite", "supports_effort": False, "retiring_on": None},
    {"id": "flash", "label": "Flash (tier)", "invoke_tier": "flash", "supports_effort": False, "retiring_on": None},
    {"id": "pro", "label": "Pro (tier)", "invoke_tier": "pro", "supports_effort": False, "retiring_on": None},
)

_AG_BY_ID = {entry["id"]: entry for entry in AG_SUBAGENT_CATALOG}
_AG_ALIASES: dict[str, str] = {
    "hydrogen": "gemini-4-hydrogen",
    "gemini-4-hydrogen": "gemini-4-hydrogen",
    "neon": "gemini-4-neon",
    "gemini-4-neon": "gemini-4-neon",
    "carbon": "gemini-4-carbon",
    "gemini-4-carbon": "gemini-4-carbon",
    "argon": "gemini-4-argon",
    "gemini-4-argon": "gemini-4-argon",
    "gemini-3-8-flash": "gemini-3-8-flash",
    "gemini-3-7-flash": "gemini-3-7-flash",
    "gemini-3-6-flash": "gemini-3-6-flash",
    "gemini-3-1-pro": "gemini-3-1-pro",
    "gemini-3-1-pro-preview": "gemini-3-1-pro",
    "claude-sonnet-5-5": "claude-sonnet-5-5",
    "sonnet-5-5": "claude-sonnet-5-5",
    "claude-opus-5-5": "claude-opus-5-5",
    "opus-5-5": "claude-opus-5-5",
    "claude-sonnet-4-6": "claude-sonnet-4-6",
    "sonnet-4-6": "claude-sonnet-4-6",
    "claude-opus-4-6": "claude-opus-4-6",
    "opus-4-6": "claude-opus-4-6",
    "gpt-oss-120b": "gpt-oss-120b",
    "flash_lite": "flash_lite",
    "flash-lite": "flash_lite",
    "flash": "flash",
    "pro": "pro",
}
_EFFORT_SUFFIX_RE = re.compile(r"(?i)[\s_-]*\(?\b(low|medium|high|xhigh|max)\b\)?\s*$")
_EFFORT_LABELS = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh", "max": "Max"}

# (input, output, cache-read multiplier, cache-write multiplier)
RATES = {
    "claude-opus-5-5": (4, 20, .05, 1.25),
    "claude-sonnet-5-5": (2, 10, .05, 1.25),
    "claude-haiku-5-5": (.10, .50, .10, 1.25),
    "claude-fable-5-2": (8, 40, .025, 1.25),
    "claude-fable-5-1": (10, 50, .025, 1.25),
    "claude-mythos-5-2": (8, 40, .025, 1.25),
    "claude-mythos-5-1": (10, 50, .025, 1.25),
    "claude-opus-5": (5, 25, .10, 1.25),
    "claude-opus-4-8": (5, 25, .10, 1.25),
    "claude-opus-4-7": (5, 25, .10, 1.25),
    "claude-opus-4-6": (5, 25, .10, 1.25),
    "claude-opus-4-5": (5, 25, .10, 1.25),
    "claude-sonnet-5": (2, 10, .10, 1.25),
    "claude-sonnet-4-6": (3, 15, .10, 1.25),
    "claude-sonnet-4-5": (3, 15, .10, 1.25),
    "claude-haiku-4-5": (1, 5, .10, 1.25),
    "gemini-4-neon": (3, 15, .05, 0),
    "gemini-4-carbon": (2, 10, .05, 0),
    "gemini-4-argon": (2, 10, .05, 0),
    "gemini-4-hydrogen": (1.5, 7.5, .05, 0),
    "gemini-3-8-flash": (.75, 3.75, .10, 0),
    "gemini-3-7-flash": (.75, 3.75, .10, 0),
    "gemini-3-6-flash": (.75, 3.75, .10, 0),
    "gemini-3-1-pro-preview": (2, 12, .10, 0),
    "gemini-2-5-pro": (1.25, 10, .10, 0),
    "gemini-2-5-flash": (.30, 2.50, .10, 0),
    "gpt-6-2-sol": (2, 10, .05, 1.25),
    "gpt-6-2-astra": (8, 40, .05, 1.25),
    "gpt-6-1-sol": (2, 10, .05, 1.25),
    "gpt-6-1-terra": (1, 5, .05, 1.25),
    "gpt-6-astra": (10, 50, .10, 1.25),
    "gpt-5-4": (2.5, 15, .10, 0),
    "gpt-5-3-codex": (1.5, 6, .10, 0),
    "gpt-5-2-codex": (1.5, 6, .10, 0),
    "gpt-5-1-codex": (1.5, 6, .10, 0),
    "gpt-oss-120b": (.50, 2.0, .10, 0),
    "o3": (2, 8, .25, 0),
    "o4-mini": (1.10, 4.40, .25, 0),
}


def model_key(model: str) -> str:
    name = model.strip().lower().rsplit("/", 1)[-1].replace(".", "-").replace(" ", "-")
    name = re.sub(r"\[1m\]$", "", name).rstrip("-")
    name = re.sub(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$", "", name)
    name = re.sub(r"-?\(thinking\)$|-(?:low|medium|high|xhigh|max|thinking)$", "", name).rstrip("-")
    return "gemini-3-1-pro-preview" if name == "gemini-3-1-pro" else name


def te_pricing_weights(model: str) -> dict[str, float] | None:
    """Consult vendored TokenEconomizer exact cache-aware multipliers if known."""
    if not model or not model.strip():
        return None
    try:
        from runtime.config import ensure_vendor_paths

        ensure_vendor_paths()
        from tokeneconomizer import pricing as te_pricing  # type: ignore

        return dict(te_pricing.weights_for({"model": model}))
    except Exception:
        return None


def is_model_priced(model: str) -> bool:
    """True when ``model`` resolves to a known pricing entry (fail-closed check)."""
    return api_rates(model) is not None


def api_rates(model: str, on: date | None = None, *, context_tokens: int = 0) -> dict[str, float] | None:
    key = model_key(model)
    rates = RATES.get(key)
    if rates is None:
        return None
    inp, out, read, write = rates
    write_1h = 2.0 if key.startswith("claude-") else write
    te_w = te_pricing_weights(model)
    if te_w:
        read = float(te_w.get("cache_read", read))
        write = float(te_w.get("cache_write", write))
        write_1h = float(te_w.get("cache_write_1h", write_1h))
    day = on or date.today()
    if (key in {"gemini-4-carbon", "gemini-4-argon"} and day >= date(2026, 12, 1)
            or key in {"gemini-3-8-flash", "gemini-3-6-flash"} and day >= date(2027, 1, 1)):
        inp, out = inp * 2, out * 2
    if key == "claude-haiku-5-5" and context_tokens > 100_000:
        inp, out = .50, 2.50
    if key == "gemini-3-1-pro-preview" and context_tokens > 200_000:
        inp, out = 4, 18
    if key in {"gpt-6-2-sol", "gpt-6-2-astra", "gpt-6-astra"} and context_tokens > 272_000:
        # The individual OpenAI model cards specify the per-request long-context multipliers.
        inp, out = inp * 2, out * 1.5
    return dict(
        price_input_per_mtok=inp,
        price_output_per_mtok=out,
        cache_read_mult=read,
        cache_write_mult=write,
        cache_write_1h_mult=write_1h,
    )


def window_for(model: str) -> int:
    key = model_key(model)
    if "[1m]" in model.lower() or key.startswith(("gemini-", "claude-opus-5", "claude-sonnet-5", "claude-haiku-5-5",
                                                    "claude-fable-5", "claude-mythos-5")):
        return 1_000_000
    return 200_000


def _infer_invoke_tier(key: str) -> str:
    if key == "flash_lite" or "flash-lite" in key:
        return "flash_lite"
    if any(tok in key for tok in ("flash", "hydrogen", "mini", "oss")):
        return "flash"
    return "pro"


def normalize_ag_model(raw: str) -> tuple[str | None, str | None]:
    """Normalize an Antigravity model name/ID (optionally with trailing effort like 'Hydrogen High')."""
    text = (raw or "").strip()
    if not text:
        return None, None
    effort: str | None = None
    m = _EFFORT_SUFFIX_RE.search(text)
    if m:
        effort = m.group(1).lower()
        text = text[:m.start()].strip()
    low = text.lower()
    if low == "flash_lite":
        return "flash_lite", effort
    key = model_key(text)
    if key in _AG_ALIASES:
        return _AG_ALIASES[key], effort
    cleaned = re.sub(r"[^a-z0-9]+", "-", low).strip("-")
    if cleaned in _AG_ALIASES:
        return _AG_ALIASES[cleaned], effort
    return None, effort


def ag_subagent_models(*, on: date | None = None, observed: Iterable[str] = ()) -> list[dict[str, Any]]:
    """Return active Antigravity subagent/swarm models, preserving catalog order and dynamic observed models."""
    day = on or date.today()
    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for entry in AG_SUBAGENT_CATALOG:
        ret = entry.get("retiring_on")
        if ret and day > date.fromisoformat(ret):
            continue
        item = dict(entry)
        items.append(item)
        seen_keys.add(entry["id"])
        seen_keys.add(model_key(entry["id"]))

    for raw in observed:
        text = str(raw or "").strip()
        if not text:
            continue
        norm_id, _eff = normalize_ag_model(text)
        key = norm_id or model_key(text)
        if not key or key == "orchestrator" or key in seen_keys:
            continue
        seen_keys.add(key)
        label = text if any(c.isupper() for c in text) else key.replace("-", " ").title()
        items.append({
            "id": key,
            "label": label,
            "invoke_tier": _infer_invoke_tier(key),
            "supports_effort": key.startswith("gemini-4-"),
            "retiring_on": None,
        })
    return items


def ag_invoke_tier(model: str) -> str:
    """Map any Antigravity model ID or display name to a valid invoke_subagent Model enum value."""
    raw = (model or "").strip()
    if not raw:
        return "flash"
    if raw.lower() == "inherit":
        return "inherit"
    norm_id, _ = normalize_ag_model(raw)
    if norm_id and norm_id in _AG_BY_ID:
        return str(_AG_BY_ID[norm_id]["invoke_tier"])
    return _infer_invoke_tier(model_key(raw))


def ag_swarm_model(model: str, effort: str = "") -> str:
    """Map canonical ID + effort to an Antigravity swarm display name (e.g. 'Gemini 4 Hydrogen (High)')."""
    norm_id, parsed_eff = normalize_ag_model(model)
    cid = norm_id or model_key(model)
    entry = _AG_BY_ID.get(cid)
    label = str(entry["label"]) if entry else (model.strip() or "Gemini 4 Hydrogen")
    supports_eff = bool(entry["supports_effort"]) if entry else cid.startswith("gemini-4-")
    eff = (effort or parsed_eff or "").strip().lower()
    if supports_eff and eff in _EFFORT_LABELS:
        return f"{label} ({_EFFORT_LABELS[eff]})"
    return label
