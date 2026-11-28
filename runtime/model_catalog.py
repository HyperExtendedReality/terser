"""Published standard API rates per million text tokens, verified 2026-11-28."""
from __future__ import annotations

import re
from datetime import date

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

# The Antigravity conversation picker and its per-invocation subagent tiers are separate APIs.
AG_PICKER = (
    "Gemini 4 Neon", "Gemini 4 Carbon", "Gemini 4 Argon", "Gemini 4 Hydrogen",
    "Orchestrator", "Gemini 3.8 Flash", "Gemini 3.7 Flash", "Gemini 3.6 Flash",
    "Gemini 3.1 Pro", "Claude Sonnet 5.5", "Claude Opus 5.5",
    "Claude Sonnet 4.6", "Claude Opus 4.6", "GPT-OSS-120B",
)
AG_RETIRING = {"Gemini 4 Argon", "Gemini 3.8 Flash", "Claude Sonnet 4.6", "Claude Opus 4.6", "GPT-OSS-120B"}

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
    "gemini-3-6-flash": (.75, 3.75, .10, 0),
    "gemini-3-1-pro-preview": (2, 12, .10, 0),
    "gpt-6-2-sol": (2, 10, .05, 1.25),
    "gpt-6-2-astra": (8, 40, .05, 1.25),
    "gpt-6-1-sol": (2, 10, .05, 1.25),
    "gpt-6-1-terra": (1, 5, .05, 1.25),
    "gpt-6-astra": (10, 50, .10, 1.25),
}


def model_key(model: str) -> str:
    name = model.strip().lower().rsplit("/", 1)[-1].replace(".", "-").replace(" ", "-")
    name = re.sub(r"\[1m\]$", "", name).rstrip("-")
    name = re.sub(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$", "", name)
    name = re.sub(r"-?\(thinking\)$|-(?:low|medium|high|xhigh|max|thinking)$", "", name).rstrip("-")
    return "gemini-3-1-pro-preview" if name == "gemini-3-1-pro" else name


def api_rates(model: str, on: date | None = None, *, context_tokens: int = 0) -> dict[str, float] | None:
    key = model_key(model)
    rates = RATES.get(key)
    if rates is None:
        return None
    inp, out, read, write = rates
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
    return dict(price_input_per_mtok=inp, price_output_per_mtok=out,
                cache_read_mult=read, cache_write_mult=write)


def window_for(model: str) -> int:
    key = model_key(model)
    if "[1m]" in model.lower() or key.startswith(("gemini-", "claude-opus-5", "claude-sonnet-5", "claude-haiku-5-5",
                                                    "claude-fable-5", "claude-mythos-5")):
        return 1_000_000
    return 200_000
