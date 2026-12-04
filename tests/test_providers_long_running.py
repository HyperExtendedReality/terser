"""Long-running workflow scenarios for provider adapters (offline, injected fakes).

Covers interrupted sessions, resumed threads, expired provider state, restarts
(rebuilt sessions from a persisted transcript), and no repeated tool execution.
"""
from __future__ import annotations

import unittest

from runtime.providers import codex_sdk as cx, gemini_interactions as gi, managed_agents as ma


class Err(Exception):
    def __init__(self, status):
        super().__init__("err %s" % status)
        self.status = status


ALLOW = lambda name, ann, args=None: True  # noqa: E731


class GeminiLongRunning(unittest.TestCase):
    def test_expired_chain_midway_falls_back_without_rerunning_tools(self):
        sent, ran = [], []
        script = [
            {"id": "i1", "steps": [{"type": "function_call", "id": "c1", "name": "t", "signature": "SIG"}]},
            Err(404),  # chained follow-up expired
            {"id": "i2", "steps": [{"type": "text", "text": "done"}]},
        ]

        def transport(req):
            sent.append(req)
            r = script[len(sent) - 1]
            if isinstance(r, Exception):
                raise r
            return r

        s = gi.InteractionSession(transport, "m", sleep=lambda x: None)
        cfg = {"tools": [{"name": "t"}]}
        r1 = s.send([{"type": "user", "text": "go"}], cfg)
        r2 = s.function_results(r1, lambda c: ran.append(c["id"]) or "ok", cfg, policy=ALLOW)
        self.assertEqual(ran, ["c1"])  # the tool ran once; fallback resends results, not the call
        self.assertIn("chain_expired:stateless_fallback", s.events)
        fallback = sent[2]
        self.assertNotIn("previous_interaction_id", fallback)
        self.assertEqual(fallback["tools"], cfg["tools"])
        self.assertIn("SIG", repr(fallback["input"]))  # signed step preserved verbatim
        self.assertEqual(r2["id"], "i2")

    def test_restart_rebuilds_from_persisted_transcript_statelessly(self):
        sent = []
        s1 = gi.InteractionSession(lambda r: (sent.append(r), {"id": "i1", "steps": [{"type": "text", "text": "a", "signature": "S"}]})[1], "m")
        s1.send([{"type": "user", "text": "q"}], {})
        saved = list(s1.transcript)
        s2 = gi.InteractionSession(lambda r: (sent.append(r), {"id": "i9", "steps": []})[1], "m", transcript=list(saved))
        s2.send([{"type": "user", "text": "again"}], {})
        self.assertNotIn("previous_interaction_id", sent[-1])  # no id after restart: full resend
        self.assertEqual(sent[-1]["input"][:2], saved)

    def test_retry_then_expiry_not_retried(self):
        calls = []

        def transport(req):
            calls.append(1)
            raise Err(410)

        s = gi.InteractionSession(transport, "m", sleep=lambda x: None)
        with self.assertRaises(Err):
            s.send([{"type": "user", "text": "x"}], {})
        self.assertEqual(len(calls), 1)  # expired is never retried


class FakeThread:
    def __init__(self, tid, events):
        self.id, self.events = tid, events

    def run_streamed(self, prompt):
        return iter(self.events)


class FakeClient:
    version = "1.0"

    def __init__(self, scripts):
        self.scripts, self.calls = list(scripts), []

    def start_thread(self, **o):
        self.calls.append(("start", o)); return FakeThread("th1", self.scripts.pop(0))

    def resume_thread(self, tid, **o):
        self.calls.append(("resume", tid, o)); return FakeThread(tid, self.scripts.pop(0))


def turn(inp):
    return [{"type": "thread.started", "thread_id": "th1"},
            {"type": "turn.completed", "usage": {"input_tokens": inp, "output_tokens": 1}}]


class CodexLongRunning(unittest.TestCase):
    def test_resume_keeps_settings_and_reports_usage_per_turn(self):
        cl = FakeClient([turn(10), turn(25)])
        s = cx.CodexSession(cl, {"sandbox_mode": "read-only"})
        s.run("a"); s.run("b")
        self.assertEqual([c[0] for c in cl.calls], ["start", "resume"])
        self.assertEqual(cl.calls[1][2], {"sandbox_mode": "read-only"})
        self.assertEqual(len(s.records), 2)

    def test_interrupted_stream_keeps_thread_id_for_resume(self):
        cl = FakeClient([[{"type": "thread.started", "thread_id": "th1"}], turn(5)])
        s = cx.CodexSession(cl)
        s.run("a")  # stream ended without turn.completed
        self.assertEqual(s.thread_id, "th1")
        s.run("b")
        self.assertEqual(cl.calls[1][0], "resume")


class ManagedLongRunning(unittest.TestCase):
    def test_reconnect_replay_is_deduplicated_and_dropped_stream_orphans_previews(self):
        r = ma.EventReconciler()
        evs = [{"id": "e1", "type": "message.delta", "thread_id": "t", "message_id": "m", "seq": 0, "text": "he"},
               {"id": "e2", "type": "message", "thread_id": "t", "message_id": "m", "text": "hello"},
               {"id": "e3", "type": "message.delta", "thread_id": "t", "message_id": "n", "seq": 0, "text": "par"}]
        for e in evs:
            r.feed(e)
        for e in evs:  # replay after reconnect
            self.assertFalse(r.feed(e))
        out = r.close_stream()
        self.assertEqual(out["messages"], {"t/m": "hello"})
        self.assertEqual(out["orphaned_previews"], [["t", "n"]])

    def test_usage_snapshots_replayed_out_of_order_not_double_counted(self):
        u = ma.UsageReconciler()
        for seq, n in ((2, 50), (1, 20), (2, 50)):
            u.feed({"type": "usage", "session_id": "s", "seq": seq, "usage": {"input_tokens": n}})
        self.assertEqual(u.session_report("s")["session_usage"], {"input_tokens": 50})


if __name__ == "__main__":
    unittest.main()


class DoctorProviderRows(unittest.TestCase):
    def test_doctor_surfaces_selected_path_and_fallback_reasons(self):
        from runtime import doctor_capabilities as d
        text = "\n".join(d.optional_lines({}))
        self.assertIn("MCP path", text)
        self.assertIn("fallback reasons", text)
        self.assertIn("Provider path", text)
        self.assertIn("never assumed", text)
