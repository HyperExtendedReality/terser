"""Optional provider adapters for Terser-owned LLM clients.

Every adapter here is SDK-optional: it takes an injected ``client`` /
``transport`` object, never imports a vendor SDK at import time, never reads
API keys from the environment, and never touches the network on its own.
Provider field names and versions are *assumptions* recorded in one
``ASSUMPTIONS`` table per module; they could not be verified offline.

See docs/providers.md.
"""
from __future__ import annotations

__all__ = [
    "anthropic_cache",
    "anthropic_messages",
    "capabilities",
    "codex_sdk",
    "gemini_cache",
    "gemini_files",
    "gemini_interactions",
    "history_rounds",
    "managed_agents",
    "openai_responses",
]
