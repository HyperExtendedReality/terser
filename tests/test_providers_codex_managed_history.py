"""Codex adapter, managed-agent reconcilers and history-round tests (offline)."""
from __future__ import annotations

import hashlib
import hmac
import unittest

from runtime.providers import codex_sdk as cx, history_rounds as hr, managed_agents as ma


class FakeThread:
    id = "th1"

    def __init__(self, events):
        self.events = events

    def run_streamed(self, prompt):
        return iter(self.events)


class FakeClient:
    version = "1.2.0"

    def __init__(self, events):
        self.events, self.calls = events, []

    def start_thread(self, **o):
        self.calls.append(("start", o)); return FakeThread(self.events)

    def resume_thread(self, tid, **o):
        self.calls.append(("resume", tid, o)); return FakeThread(self.events)


EVS = [{"type": "thread.started", "thread_id": "th1"},
       {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
       {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}]


class CodexTests(unittest.TestCase):
    def test_config_and_toml(self):
        c = cx.mcp_server_config("python", ["-m", "runtime.mcp_proxy"], {"K": "v"})
        t = cx.to_toml(c)
        self.assertIn("[mcp_servers.terser]", t)
        self.assertIn('K = "v"', t)

    def test_session_resume_usage_and_settings(self):
        cl = FakeClient(EVS)
        s = cx.CodexSession(cl, {"sandbox_mode": "read-only", "approval_policy": "on-request"})
        r1 = s.run("a")
        r2 = s.run("b")
        self.assertEqual(cl.calls[0][0], "start")
        self.assertEqual(cl.calls[1][:2], ("resume", "th1"))
        self.assertEqual(cl.calls[1][2]["sandbox_mode"], "read-only")
        self.assertEqual(r1.usage["input"], 10)
        self.assertIsNone(r1.usage["cached_input"])  # unknown stays None
        self.assertEqual(r2.final_message, "hi")
        self.assertEqual(s.settings_preserved()["approval_policy"], "on-request")
        self.assertNotIn("sandbox_mode", cx.CodexSession(cl).thread_options)

    def test_interrupted_failed_unknown(self):
        self.assertTrue(cx.handle_events(EVS[:2]).interrupted)
        f = cx.handle_events([{"type": "turn.failed", "error": {"message": "boom"}}, {"type": "weird"}, "x"])
        self.assertEqual(f.failed, "boom")
        self.assertFalse(f.interrupted)
        self.assertEqual(f.unknown_events, 2)

    def test_versions_provenance_compare(self):
        v = cx.check_versions(FakeClient([]), {"sdk": "1.1"})
        self.assertTrue(v["verified"])
        self.assertFalse(cx.check_versions(FakeClient([]))["verified"])
        w = cx.wrap_external_message("do x", "email")
        self.assertEqual(w["provenance"]["trust"], "low")
        self.assertIn("lower trust", w["text"])
        self.assertIsNone(cx.compare_runs({"input": 5}, {"input": None})["input_delta"])
        self.assertEqual(cx.compare_runs({"input": 5}, {"input": 3})["input_delta"], 2)


class ManagedTests(unittest.TestCase):
    def test_events(self):
        r = ma.EventReconciler()
        r.feed({"id": "e1", "thread_id": "t", "message_id": "m", "type": "message.delta", "seq": 0, "text": "he"})
        self.assertFalse(r.feed({"id": "e1", "type": "message.delta"}))
        r.feed({"id": "e3", "thread_id": "t", "message_id": "m", "type": "message.delta", "seq": 2, "text": "!"})
        self.assertEqual(r.preview_gaps(("t", "m")), [1])
        r.feed({"id": "e4", "thread_id": "t", "message_id": "m", "type": "message", "text": "hello"})
        self.assertEqual(r.finals[("t", "m")], "hello")
        self.assertTrue(r.anomalies)
        r.feed({"id": "e5", "thread_id": "t", "message_id": "m", "type": "message.delta", "seq": 3, "text": "late"})
        r.feed({"id": "e6", "thread_id": "t", "message_id": "o", "type": "message.delta", "seq": 0, "text": "orphan"})
        out = r.close_stream()
        self.assertEqual(out["orphaned_previews"], [["t", "o"]])
        self.assertEqual(out["messages"], {"t/m": "hello"})

    def test_usage_cumulative(self):
        u = ma.UsageReconciler()
        u.feed({"type": "usage", "session_id": "s", "seq": 1, "usage": {"input_tokens": 10, "cache_read_input_tokens": 4}})
        u.feed({"type": "usage", "session_id": "s", "seq": 1, "usage": {"input_tokens": 10}})  # repeat
        u.feed({"type": "usage", "session_id": "s", "seq": 2, "usage": {"input_tokens": 25, "cache_read_input_tokens": 4}, "cost": 0.5})
        u.feed({"type": "usage", "session_id": "s", "thread_id": "c1", "usage": {"input_tokens": 9}})
        rep = u.session_report("s")
        self.assertEqual(rep["session_usage"]["input_tokens"], 25)
        self.assertEqual(rep["session_cost"], 0.5)
        self.assertEqual(rep["thread_usage"], {"c1": {"input_tokens": 9}})
        self.assertFalse(rep["children_added_to_total"])
        self.assertFalse(ma.UsageReconciler().session_report("none")["total_known"])

    def test_webhooks(self):
        body = b'{"id":"e1","seq":1}'
        ts = "1000"
        sig = hmac.new(b"sec", ts.encode() + b"." + body, hashlib.sha256).hexdigest()
        hdr = "t=%s,v1=%s" % (ts, sig)
        self.assertTrue(ma.verify_webhook(body, hdr, "sec", now=1100)["valid"])
        self.assertFalse(ma.verify_webhook(body, hdr, "bad", now=1100)["valid"])
        self.assertFalse(ma.verify_webhook(body, hdr, "sec", now=5000)["valid"])
        p = ma.WebhookProcessor("sec", fetch_events=lambda after: [{"id": "e1"}, {"id": "e2", "seq": 2}])
        self.assertEqual(p.receive(body, hdr, {"id": "e1", "seq": 1}, now=1100), "accepted")
        self.assertEqual(p.receive(body, hdr, {"id": "e1", "seq": 1}, now=1100), "duplicate")
        self.assertEqual(p.receive(body, "t=1,v1=00", {"id": "z"}, now=1100), "rejected")
        self.assertEqual([e["id"] for e in p.reconcile()], ["e2"])


A = {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "x"}, {"type": "tool_use", "id": "2", "name": "y"}]}


def U(*pairs, err=()):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": c, **({"is_error": True} if i in err else {})} for i, c in pairs]}


def shrink(c, item):
    return "S"


class HistoryTests(unittest.TestCase):
    def test_parallel_out_of_order(self):
        h = [A, U(("2", "bb"), ("1", "aa"))]
        out, rep = hr.transform_history(h, "anthropic", shrink)
        self.assertEqual([b["tool_use_id"] for b in out[1]["content"]], ["2", "1"])
        self.assertEqual(rep.transformed, 2)
        self.assertEqual(h[1]["content"][0]["content"], "bb")  # input not mutated

    def test_duplicates_and_resume_fallback_original(self):
        dup = [A, U(("1", "a"), ("2", "b")), A, U(("1", "a"), ("2", "b"))]
        out, rep = hr.transform_history(dup, "anthropic", shrink)
        self.assertIs(out, dup)
        self.assertTrue(rep.fatal)

    def test_errors_signed_unresolved_orphans_left_intact(self):
        h = [A, U(("1", "a"), ("2", "b"), err=("2",))]
        out, rep = hr.transform_history(h, "anthropic", shrink)
        self.assertEqual(out[1]["content"][1]["content"], "b")
        self.assertEqual(out[1]["content"][0]["content"], "S")
        signed = [{"role": "assistant", "content": [{"type": "thinking", "signature": "s"}, {"type": "tool_use", "id": "1", "name": "x"}]}, U(("1", "a"))]
        self.assertIs(hr.transform_history(signed, "anthropic", shrink)[0], signed)
        part = [A, U(("1", "a"))]  # call 2 unresolved (interrupted/resumed mid-round)
        o, r = hr.transform_history(part, "anthropic", shrink)
        self.assertIs(o, part)
        self.assertTrue(any("unresolved" in x for x in r.skipped))
        orphan = [U(("9", "a"))]
        o, r = hr.transform_history(orphan, "anthropic", shrink)
        self.assertIs(o, orphan)

    def test_interrupted_and_malformed_and_ordering(self):
        h = [dict(A, status="incomplete"), U(("1", "a"), ("2", "b"))]
        self.assertTrue(hr.validate(h, "anthropic").fatal)
        self.assertTrue(hr.validate([U(("1", "a"), ("2", "b")), A], "anthropic").fatal)  # result before call
        self.assertTrue(hr.validate(["junk"], "anthropic").fatal)
        self.assertTrue(hr.validate([], "bogus").fatal)

    def test_non_adjacent_and_other_dialects(self):
        h = [A, {"role": "user", "content": "interject"}, U(("1", "a"), ("2", "b"))]
        o, r = hr.transform_history(h, "anthropic", shrink)
        self.assertIs(o, h)
        oi = [{"type": "function_call", "call_id": "c", "name": "f"}, {"type": "function_call_output", "call_id": "c", "output": "long"}]
        o, r = hr.transform_history(oi, "openai", shrink)
        self.assertEqual(o[1]["output"], "S")
        gm = [{"type": "function_call", "id": "c", "name": "f", "signature": "S"}, {"type": "function_result", "call_id": "c", "result": "x"}]
        self.assertIs(hr.transform_history(gm, "gemini", shrink)[0], gm)
        gm2 = [{"type": "function_call", "id": "c", "name": "f"}, {"type": "function_result", "call_id": "c", "result": "x"}]
        self.assertEqual(hr.transform_history(gm2, "gemini", shrink)[0][1]["result"], "S")

    def test_identity_transform_returns_original(self):
        h = [A, U(("1", "a"), ("2", "b"))]
        self.assertIs(hr.transform_history(h, "anthropic", lambda c, i: c)[0], h)


if __name__ == "__main__":
    unittest.main()
