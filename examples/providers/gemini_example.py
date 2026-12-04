"""Offline demo: Gemini Interactions session with a fake transport.

Replace ``transport`` with a function that calls your real client. All field names
are unverified assumptions (see ASSUMPTIONS in runtime/providers/gemini_interactions.py).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from runtime.providers import gemini_cache, gemini_interactions as gi  # noqa: E402

TOOLS = [{"name": "read_file", "description": "Read a file.", "annotations": {"readOnlyHint": True}}]


def transport(req):
    n = len(req["input"])
    if n == 1 and "previous_interaction_id" not in req:
        return {"id": "i1", "steps": [{"type": "function_call", "id": "c1", "name": "read_file", "arguments": {}}]}
    return {"id": "i2", "steps": [{"type": "text", "text": "ok"}], "usage": {"total_input_tokens": 12}}


if __name__ == "__main__":
    mode = gi.plan_tool_mode("some-model")  # unknown capability -> proxy fallback
    print("mode:", mode)
    tools = gi.build_tools(TOOLS, mode="native" if mode["mode"] == "native" else "eager")
    cfg = {"tools": tools}
    s = gi.InteractionSession(transport, "some-model")
    r = s.send([{"type": "user_input", "text": "hi"}], cfg)
    s.function_results(r, lambda c: "file body", cfg, annotations={"read_file": TOOLS[0]["annotations"]},
                       policy=lambda n, a, args=None: (a or {}).get("readOnlyHint") is True)
    print(s.total_reported_usage(), s.events)
    plan = gemini_cache.plan_prefix(tools=tools, system="You are helpful.")
    print(gemini_cache.CacheTracker().record(plan, {"cached_tokens": 0})["diagnosis"])
