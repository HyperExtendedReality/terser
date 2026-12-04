"""Offline demo: Anthropic Messages loop + cache planning with a fake transport."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from runtime.providers import anthropic_cache, anthropic_messages as am  # noqa: E402

TOOLS = [{"name": "lookup", "description": "Look something up.", "input_schema": {"type": "object"}}]
REPLIES = [
    {"stop_reason": "tool_use", "content": [{"type": "tool_use", "id": "t1", "name": "lookup", "input": {}}],
     "usage": {"input_tokens": 50, "cache_creation_input_tokens": 0}},
    {"stop_reason": "end_turn", "content": [{"type": "text", "text": "answer"}], "usage": {"input_tokens": 60}},
]

if __name__ == "__main__":
    it = iter(REPLIES)
    plan = anthropic_cache.plan_cache("some-model", tools=TOOLS, system="Be brief.",
                                      volatile_messages=[{"role": "user", "content": "hello"}])
    print("cache warnings:", plan.warnings)
    base = {"model": "some-model", "max_tokens": 256, "tools": am.build_tools(TOOLS, "eager"),
            "messages": plan.request["messages"]}
    st = am.run_loop(lambda req: next(it), base, lambda u: "found",
                     policy=lambda n, a, args=None: True)  # allow only what you intend
    print(am.total_reported_usage(st))
