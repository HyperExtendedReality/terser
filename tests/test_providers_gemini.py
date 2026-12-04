"""Gemini adapter tests (fake transports; no network)."""
from __future__ import annotations

import unittest

from runtime.providers import gemini_cache, gemini_files, gemini_interactions as gi

TOOLS = [{"name": "b_read", "description": "Read thing. More.", "annotations": {"readOnlyHint": True}},
         {"name": "a_write", "description": "Write thing."}]


def READ_ONLY(name, ann, args=None):
    return (ann or {}).get("readOnlyHint") is True


class Err(Exception):
    def __init__(self, status):
        super().__init__("err %s" % status)
        self.status = status


class InteractionsTests(unittest.TestCase):
    def test_build_tools_modes_and_no_mutation(self):
        n = gi.build_tools(TOOLS, mode="native", always_loaded=["b_read"], short_descriptions=True)
        self.assertEqual(n[0], {"type": "tool_search"})
        self.assertNotIn("defer_loading", n[1])
        self.assertTrue(n[2]["defer_loading"])
        self.assertEqual(n[1]["short_description"], "Read thing")
        self.assertNotIn("defer_loading", TOOLS[1])
        self.assertEqual(len(gi.build_tools(TOOLS, mode="eager")), 2)
        self.assertEqual(gi.build_tools(TOOLS, mode="proxy", proxy_tools=[{"name": "terser_tool_search"}])[0]["name"], "terser_tool_search")

    def test_function_calls_scanned_in_all_steps(self):
        resp = {"steps": [{"type": "function_call", "id": "1", "name": "x", "signature": "S"},
                          {"type": "text"}, {"type": "function_call", "id": "2", "name": "y"}]}
        self.assertEqual([c["id"] for c in gi.extract_function_calls(resp)], ["1", "2"])

    def test_full_tools_every_turn_and_signed_steps_kept(self):
        sent = []
        replies = [{"id": "i1", "steps": [{"type": "function_call", "id": "c1", "name": "b_read", "signature": "SIG"}],
                    "usage": {"total_input_tokens": 10}},
                   {"id": "i2", "steps": [{"type": "text", "text": "done"}]}]

        def transport(req):
            sent.append(req)
            return replies[len(sent) - 1]
        s = gi.InteractionSession(transport, "m")
        cfg = {"tools": gi.build_tools(TOOLS, mode="eager"), "system": "sys"}
        r = s.send([{"type": "user_input", "text": "hi"}], cfg)
        s.function_results(r, lambda c: "ok", cfg, annotations={t["name"]: t.get("annotations") for t in TOOLS}, policy=READ_ONLY)
        self.assertEqual(sent[1]["tools"], sent[0]["tools"])
        self.assertEqual(sent[1]["system"], "sys")
        self.assertEqual(sent[1]["previous_interaction_id"], "i1")
        self.assertEqual(sent[1]["input"][0]["result"], "ok")
        self.assertIn("SIG", str(s.transcript))
        self.assertEqual(s.usage_log[1]["input"], None)  # unknown stays None

    def test_write_tool_denied_by_default(self):
        replies = [{"id": "i1", "steps": [{"type": "function_call", "id": "c1", "name": "a_write"}]}, {"id": "i2", "steps": []}]
        sent = []
        s = gi.InteractionSession(lambda r: (sent.append(r), replies[len(sent) - 1])[1], "m")
        r = s.send([], {})
        ran = []
        s.function_results(r, lambda c: ran.append(c), {}, policy=READ_ONLY)
        self.assertEqual(ran, [])
        self.assertTrue(sent[1]["input"][0]["is_error"])

    def test_retry_and_expiry_fallback(self):
        calls = []

        def transport(req):
            calls.append(req)
            if len(calls) == 1:
                return {"id": "i1", "steps": [{"type": "text", "text": "a"}]}
            if len(calls) == 2:
                raise Err(503)
            if len(calls) == 3:
                raise Err(404)  # previous id expired
            return {"id": "i3", "steps": []}
        s = gi.InteractionSession(transport, "m", sleep=lambda x: None)
        s.send([{"type": "user_input", "text": "1"}], {"tools": []})
        s.send([{"type": "user_input", "text": "2"}], {"tools": []})
        self.assertIn("retry:1", s.events)
        self.assertIn("chain_expired:stateless_fallback", s.events)
        self.assertNotIn("previous_interaction_id", calls[-1])
        self.assertEqual(len(calls[-1]["input"]), 3)  # full transcript resent

    def test_store_false_is_stateless(self):
        calls = []
        s = gi.InteractionSession(lambda r: (calls.append(r), {"id": "x", "steps": []})[1], "m", store=False)
        s.send([{"type": "user_input", "text": "1"}], {})
        s.send([{"type": "user_input", "text": "2"}], {})
        self.assertNotIn("previous_interaction_id", calls[1])
        self.assertFalse(calls[1]["store"])
        self.assertIn("store_false:stateless", s.events)

    def test_client_search_multiple_empty_and_filtering(self):
        catalog = {"git": [{"name": "git_log", "annotations": {"readOnlyHint": True}}, {"name": "git_push"}], "none": []}
        r = gi.ClientSideRetrieval(lambda q: catalog.get(q, []), policy=READ_ONLY)
        resp = {"steps": [{"type": "tool_search_call", "id": "s1", "arguments": {"query": "git"}},
                          {"type": "tool_search_call", "id": "s2", "arguments": {"query": "none"}}]}
        out = r.answer(resp)
        self.assertEqual([d["name"] for d in out[0]["declarations"]], ["git_log"])
        self.assertTrue(out[1]["empty"] and out[1]["declarations"] == [])
        self.assertEqual(r.round_trips, 1)
        self.assertIn("git_log", r.loaded)

    def test_mode_combination_warning(self):
        self.assertTrue(gi.validate_mode_combination(["server", "client"]))
        self.assertFalse(gi.validate_mode_combination(["server"]))
        p = gi.plan_tool_mode("unknown-model")
        self.assertEqual(p["mode"], "proxy")
        self.assertEqual(gi.plan_tool_mode("m", overrides={"gemini": {"tool_search": True}})["mode"], "native")


class CacheTests(unittest.TestCase):
    def test_deterministic_and_volatile(self):
        a = gemini_cache.plan_prefix(tools=TOOLS, system="s")
        b = gemini_cache.plan_prefix(tools=list(reversed(TOOLS)), system="s")
        self.assertEqual(a.fingerprints, b.fingerprints)
        c = gemini_cache.plan_prefix(system="now is 2026-12-03T10:00:00")
        self.assertTrue(c.warnings)

    def test_diagnosis(self):
        t = gemini_cache.CacheTracker(min_tokens=10**6)
        p1 = gemini_cache.plan_prefix(tools=TOOLS, system="s", thinking={"b": 1})
        self.assertIn("unknown", t.record(p1, {})["diagnosis"])
        p2 = gemini_cache.plan_prefix(tools=TOOLS, system="s", thinking={"b": 2})
        e = t.record(p2, {"cached_content_token_count": 0})
        self.assertIn("thinking", e["diagnosis"])
        e = t.record(p2, {"cached_content_token_count": 0})
        self.assertIn("below configured minimum", e["diagnosis"])
        e = t.record(p2, {"cached_content_token_count": 500})
        self.assertTrue(e["diagnosis"].startswith("hit"))
        self.assertIn("not", e["note"].lower())

    def test_explicit_cache_expiry(self):
        p = gemini_cache.plan_prefix(system="s")
        h = gemini_cache.ExplicitCacheHandle("c", 0, 10, dict(p.fingerprints))
        self.assertTrue(h.usable_for(p, now=5)["usable"])
        self.assertEqual(h.usable_for(p, now=11)["reason"], "expired")
        p2 = gemini_cache.plan_prefix(system="t")
        self.assertIn("system", h.usable_for(p2, now=5)["reason"])


class FilesTests(unittest.TestCase):
    def test_pages(self):
        r = gemini_files.normalize_page_ranges([(1, 3), (3, 5), 8], page_count=10)
        self.assertEqual(r.ranges, [(1, 5), (8, 8)])
        self.assertTrue(r.merged)
        self.assertFalse(gemini_files.normalize_page_ranges([(0, 2)]).ok)
        self.assertFalse(gemini_files.normalize_page_ranges([(5, 2)]).ok)
        self.assertFalse(gemini_files.normalize_page_ranges([(1, 20)], page_count=10).ok)

    def test_time_and_sheet(self):
        r = gemini_files.normalize_time_ranges([(0, 10), (5, 20), (30, 99)], duration=50)
        self.assertEqual(r.ranges, [(0.0, 20.0), (30.0, 50.0)])
        self.assertFalse(gemini_files.normalize_time_ranges([(60, 70)], duration=50).ok)
        s = gemini_files.normalize_sheet_ranges([{"sheet": "Q1", "range": "a1:d5"}, {"sheet": "Q1", "range": "A1:D5"}], ["Q1"])
        self.assertEqual(len(s.ranges), 1)
        self.assertFalse(gemini_files.normalize_sheet_ranges([{"sheet": "Q1", "range": "D5:A1"}]).ok)

    def test_part_and_fallback(self):
        ok = gemini_files.build_file_part("files/1", "pdf", [(2, 4)], page_count=9)
        self.assertFalse(ok["fallback"])
        self.assertEqual(ok["part"]["page_ranges"], [[2, 4]])
        bad = gemini_files.build_file_part("files/1", "pdf", [(2, 40)], page_count=9)
        self.assertTrue(bad["fallback"])
        self.assertEqual(bad["part"], {"file_data": "files/1"})
        self.assertTrue(bad["provenance"]["original_preserved"])
        self.assertIsNone(gemini_files.build_file_part("f", "media", [(5, 1)], fallback_complete=False)["part"])

    def test_progressive(self):
        segs = [gemini_files.Segment("a", 0, 10, "intro"), gemini_files.Segment("b", 10, 20, "billing error here"),
                gemini_files.Segment("c", 20, 30, "outro")]
        p = gemini_files.plan_progressive_inspection(segs, query="billing error", media_hints={"fps": 1})
        self.assertEqual([x["id"] for x in p["stage2_inspect"]], ["b"])
        self.assertEqual(p["skipped"], ["a", "c"])
        none = gemini_files.plan_progressive_inspection(segs, query="zzz")
        self.assertTrue(none["no_match_fallback_complete"])
        c = gemini_files.compare_progressive_to_full(None, 100)
        self.assertIsNone(c["reported_token_delta"])


if __name__ == "__main__":
    unittest.main()
