"""Anthropic / OpenAI adapter tests (fake transports)."""
from __future__ import annotations

import unittest

from runtime.providers import anthropic_cache as ac, anthropic_messages as am, capabilities, openai_responses as orr


def ALLOW(name, ann, args=None):
    return name != "danger"


TOOLS = [{"name": "z", "description": "z"}, {"name": "a", "description": "a"}]


class MessagesTests(unittest.TestCase):
    def test_build_tools(self):
        n = am.build_tools(TOOLS, "native", always_loaded=["a"], programmatic=["z"])
        self.assertEqual(n[0]["type"], "tool_search_tool_bm25")
        z = [t for t in n if t.get("name") == "z"][0]
        a = [t for t in n if t.get("name") == "a"][0]
        self.assertTrue(z["defer_loading"] and z["allowed_callers"])
        self.assertNotIn("defer_loading", a)
        self.assertEqual(am.build_tools(TOOLS, "eager"), TOOLS)

    def test_loop_container_caller_permissions_and_verbatim(self):
        sent = []
        replies = [
            {"stop_reason": "unknown_new_reason", "container": {"id": "cont1"},
             "content": [{"type": "server_tool_use", "id": "s1", "name": "x"},
                         {"type": "tool_use", "id": "t1", "name": "ok", "input": {}, "caller": {"type": "code_execution"}},
                         {"type": "tool_use", "id": "t2", "name": "danger", "input": {}}],
             "usage": {"input_tokens": 5}},
            {"stop_reason": "end_turn", "content": [{"type": "text", "text": "fin"}], "usage": {"input_tokens": 7}},
        ]

        def transport(req):
            sent.append(req)
            return replies[len(sent) - 1]
        st = am.run_loop(transport, {"model": "m", "messages": [{"role": "user", "content": "hi"}], "tools": []},
                         lambda u: "result", policy=ALLOW)
        self.assertEqual(sent[1]["container"], "cont1")
        self.assertEqual(st.callers["t1"]["type"], "code_execution")
        self.assertEqual(st.denied, ["danger"])
        asst = sent[1]["messages"][1]["content"]
        self.assertEqual(asst[0]["type"], "server_tool_use")  # echoed verbatim
        res = sent[1]["messages"][2]["content"]
        self.assertEqual(res[0]["content"], "result")
        self.assertTrue(res[1]["is_error"])
        self.assertEqual(am.total_reported_usage(st)["input_tokens"], 12)
        self.assertIsNone(am.total_reported_usage(st)["output_tokens"])

    def test_unknown_stop_reason_without_tools_stops(self):
        st = am.LoopState()
        r = {"stop_reason": "weird", "content": [{"type": "text", "text": "x"}]}
        self.assertEqual(am.step(st, r, lambda u: None), "done")

    def test_pause_turn_continues_bounded(self):
        st = am.LoopState()
        cfg = am.ToolConfig(max_pause_continuations=1)
        r = {"stop_reason": "pause_turn", "content": []}
        self.assertEqual(am.step(st, r, lambda u: None, cfg=cfg), "continue")
        self.assertEqual(am.step(st, r, lambda u: None, cfg=cfg), "done")


class CachePlanTests(unittest.TestCase):
    def test_breakpoints_and_minimums(self):
        big = "x" * 8000
        p = ac.plan_cache("m", tools=TOOLS, system=big, stable_messages=[{"role": "user", "content": big}],
                          volatile_messages=[{"role": "user", "content": "q"}], min_tokens_by_model={"m": 1000})
        self.assertIn("system", p.breakpoints)
        self.assertEqual([t["name"] for t in p.request["tools"]], ["a", "z"])
        self.assertIn("cache_control", p.request["system"][-1])
        self.assertNotIn("cache_control", p.request["messages"][-1].get("content", [{}])[-1] if isinstance(p.request["messages"][-1]["content"], list) else {})
        small = ac.plan_cache("m", system="tiny", min_tokens_by_model={"m": 1000})
        self.assertEqual(small.breakpoints, [])
        self.assertTrue(small.skipped)
        self.assertTrue(ac.plan_cache("m", system="s").warnings)  # unknown minimum flagged

    def test_ttl_order_and_limit(self):
        p = ac.plan_cache("m", tools=TOOLS, system="s", ttl="5m", system_ttl="1h", max_breakpoints=1)
        self.assertTrue(p.warnings)
        self.assertEqual(len(p.breakpoints), 1)

    def test_tracker_explains_divergence(self):
        t = ac.CacheTracker()
        p1 = ac.plan_cache("m", system="s1", stable_messages=[{"role": "user", "content": "a"}])
        t.record(p1, {"cache_creation_input_tokens": 100})
        p2 = ac.plan_cache("m", system="s2", stable_messages=[{"role": "user", "content": "a"}])
        e = t.record(p2, {"cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "input_tokens": 3})
        self.assertEqual(e["first_divergent_block"], 0)
        self.assertIn("diverged", e["explanation"])
        self.assertEqual(ac.normalize_usage({"cache_read_input_tokens": 4})["cache_write"], None)


class OpenAITests(unittest.TestCase):
    def test_tools_searches_and_calls(self):
        n = orr.build_tools(TOOLS, "native", namespace="ns", allowed_callers={"a": ["code"]})
        self.assertTrue(n[1]["defer_loading"] and n[1]["namespace"] == "ns")
        self.assertEqual([t for t in n if t.get("name") == "a"][0]["allowed_callers"], ["code"])
        items = [{"type": "tool_search_call", "call_id": "c1", "arguments": {"query": "q"}},
                 {"type": "function_call", "call_id": "f1", "name": "danger"},
                 {"type": "function_call", "call_id": "f2", "name": "a"},
                 {"type": "mcp_approval_request", "id": "ap1", "name": "danger"}]
        rep = orr.answer_searches(items, lambda q: [{"name": "a"}, {"name": "danger"}], ALLOW)
        self.assertEqual(rep[0]["call_id"], "c1")
        self.assertEqual([t["name"] for t in rep[0]["tools"]], ["a"])
        out = orr.answer_calls(items, lambda i: "r", policy=ALLOW)
        self.assertTrue(out[0]["output"].startswith("denied"))
        self.assertEqual(out[1]["output"], "r")
        self.assertFalse(out[2]["approve"])

    def test_compaction_preserved_and_logs_minimal(self):
        m = orr.CompactionManager(required_tools=["a"])
        h = m.absorb([{"type": "message", "content": "secret text"}],
                     [{"type": "compaction", "encrypted_content": "OPAQUE"}])
        self.assertEqual(h[-1]["encrypted_content"], "OPAQUE")
        self.assertNotIn("secret", str(m.log))
        self.assertNotIn("OPAQUE", str(m.log))
        self.assertEqual(m.stateless_history(h)[0]["type"], "compaction")
        self.assertTrue(m.check_request({"tools": []}))
        self.assertFalse(m.check_request({"tools": [{"name": "a"}]}))

    def test_cache_diag_and_compare(self):
        d = orr.CacheDiagnostics()
        d.record({"tools": [1], "input": [1, 2]}, {"usage": {"input_tokens": 9}})
        e = d.record({"tools": [2], "input": [1, 2]}, {"usage": {"input_tokens": 9, "input_tokens_details": {"cached_tokens": 0}}})
        self.assertIn("tools", e["inferred"])
        self.assertIsNone(e["reported_diagnostics"])
        c = orr.compare_modes({"native": [{"recall": 1.0}, {"recall": 0.5, "latency_s": 2}], "proxy": []})
        self.assertEqual(c["native"]["recall"], 0.75)
        self.assertEqual(c["native"]["latency_s_known"], 1)
        self.assertIsNone(c["proxy"]["recall"])


class CapabilityTests(unittest.TestCase):
    def test_resolution(self):
        r = capabilities.resolve("anthropic", "claude-x", "tool_search", config={"anthropic": {"tool_search": {"models": ["claude-*"]}}})
        self.assertTrue(r.supported)
        self.assertIsNone(capabilities.resolve("anthropic", "q", "tool_search").supported)

        class C:
            def capabilities(self):
                return {"tool_search": False}
        self.assertEqual(capabilities.choose_tool_mode("p", "m", client=C())["mode"], "proxy")
        self.assertEqual(capabilities.choose_tool_mode("p", "m", proxy_available=False)["mode"], "eager")
        self.assertTrue(capabilities.version_at_least("1.10.0", "1.9"))
        self.assertIsNone(capabilities.version_at_least(None, "1.0"))


if __name__ == "__main__":
    unittest.main()
