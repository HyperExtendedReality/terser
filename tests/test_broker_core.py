import tempfile
import threading
import time
import unittest
import unittest.mock

from runtime import mcp_broker, value_handles
from runtime.mcp_broker import Broker, BrokerLimits

RO = {"readOnlyHint": True}
WR = {"readOnlyHint": False, "destructiveHint": True}


class Fake:
    def __init__(self, delay=0.0):
        self.calls = []
        self.delay = delay
        self.lock = threading.Lock()

    def __call__(self, server, tool, args):
        with self.lock:
            self.calls.append((server, tool, dict(args)))
        if self.delay:
            time.sleep(self.delay)
        if tool == "boom":
            raise RuntimeError("secret-token-123 leaked?")
        if tool == "list":
            c = args.get("cursor", 0)
            return {"structuredContent": {"items": [{"id": c * 2, "g": "a"}, {"id": c * 2 + 1, "g": "b"}],
                                          "nextCursor": c + 1 if c < 2 else None}}
        if tool == "img":
            return {"content": [{"type": "image", "data": "xx"}]}
        if tool == "err":
            return {"isError": True, "content": [{"type": "text", "text": "bad"}]}
        return {"content": [{"type": "text", "text": '[{"a":1},{"a":2},{"a":1}]'}]}


def ann(server, tool):
    return WR if tool in ("write", "del") else RO


def ro_auth(server, tool, args, annotations):
    a = annotations or {}
    return a.get("readOnlyHint") is True and a.get("destructiveHint") is not True


def mk(fake=None, **kw):
    fake = fake or Fake()
    kw.setdefault("annotations", ann)
    kw.setdefault("authorize", ro_auth)  # hermetic: ignore user policy files
    return fake, Broker(fake, **kw)


class BrokerTests(unittest.TestCase):
    def test_paginate_filter_emit_and_provenance(self):
        fake, b = mk()

        def prog(ctx):
            rows = ctx.paginate("s", "list")
            ctx.emit(ctx.aggregate(rows, "g", n=("count",), top=("max", "id")))
        res = b.run(prog)
        self.assertTrue(res["ok"])
        self.assertEqual(res["output"][0], [{"g": "a", "n": 3, "top": 4}, {"g": "b", "n": 3, "top": 5}])
        self.assertEqual(res["calls"], 3)
        self.assertEqual(res["provenance"][0]["calls_total"], 3)
        self.assertFalse(res["atomic"])

    def test_audit_has_digest_not_args(self):
        _, b = mk()
        res = b.run(lambda c: c.call("s", "read", {"password": "hunter2"}))
        self.assertNotIn("hunter2", str(res["audit"]))
        self.assertEqual(len(res["audit"][0]["args_sha256"]), 64)

    def test_deny_write_by_default_and_per_call(self):
        fake, b = mk()
        res = b.run(lambda c: [c.call("s", "read"), c.call("s", "write", {"x": 1})])
        self.assertEqual(res["error"]["code"], "denied")
        self.assertEqual([c[1] for c in fake.calls], ["read"])
        self.assertEqual(res["audit"][-1]["status"], "denied")

    def test_denied_carries_eager_fallback_when_policy_says_so(self):
        _, b = mk(authorize=lambda s, t, a, n: {"action": "ask", "reason": "needs approval", "fallback": "expose_individually"})
        res = b.run(lambda c: c.call("s", "read"))
        self.assertEqual(res["error"]["code"], "denied")
        self.assertEqual(res["error"].get("fallback"), "expose_individually")
        _, b2 = mk(authorize=lambda s, t, a, n: {"action": "deny", "reason": "no"})
        self.assertNotIn("fallback", b2.run(lambda c: c.call("s", "read"))["error"])
        _, b3 = mk(authorize=None)
        with unittest.mock.patch.object(mcp_broker, "_policy_authorize", return_value=None):
            self.assertEqual(b3.run(lambda c: c.call("s", "read"))["error"].get("fallback"), "expose_individually")

    def test_per_tool_policy_mixed_allow_deny_concurrent(self):
        fake, b = mk(authorize=lambda s, t, a, n: t != "write")
        got = []
        b.run(lambda c: got.extend(c.call_many([("s", "read", {}), ("s", "write", {}), ("s", "read", {})])))
        self.assertEqual([g["ok"] for g in got], [True, False, True])
        self.assertEqual(got[1]["error"]["code"], "denied")
        self.assertNotIn("write", [c[1] for c in fake.calls])

    def test_unannotated_denied_without_policy(self):
        fake = Fake()
        b = Broker(fake, annotations=lambda s, t: None, authorize=ro_auth)
        res = b.run(lambda c: c.call("s", "read"))
        self.assertEqual(res["error"]["code"], "denied")
        self.assertEqual(fake.calls, [])

    def test_default_authorizer_fails_closed(self):
        self.assertFalse(mcp_broker.default_authorize("s", "t", {}, RO)[0])

    def test_injected_authorize_decision_objects(self):
        class D:
            allowed = True
            reason = "ok"
        fake, b = mk(authorize=lambda s, t, a, n: D())
        self.assertTrue(b.run(lambda c: c.call("s", "write", {}))["ok"])
        _, b2 = mk(authorize=lambda s, t, a, n: {"action": "deny", "reason": "no"})
        self.assertEqual(b2.run(lambda c: c.call("s", "read"))["error"]["code"], "denied")
        _, b3 = mk(authorize=lambda s, t, a, n: 1 / 0)
        self.assertEqual(b3.run(lambda c: c.call("s", "read"))["error"]["code"], "denied")

    def test_call_limit_and_budget(self):
        _, b = mk(limits=BrokerLimits(max_calls=2, max_output_chars=30))
        res = b.run(lambda c: [c.call("s", "read") for _ in range(3)])
        self.assertEqual(res["error"]["code"], "call_limit")
        _, b = mk(limits=BrokerLimits(max_output_chars=30))
        res = b.run(lambda c: (c.emit("x" * 20), c.emit("y" * 20)))
        self.assertTrue(res["truncated"])
        self.assertEqual(len(res["output"]), 1)

    def test_timeout_and_transport_error_structured(self):
        fake, b = mk(Fake(delay=1.0), limits=BrokerLimits(call_timeout=0.05))
        res = b.run(lambda c: c.call("s", "read"))
        self.assertEqual(res["error"]["code"], "timeout")
        self.assertEqual(res["abandoned_calls"], 1)
        _, b = mk()
        res = b.run(lambda c: c.try_call("s", "boom") and None)
        self.assertNotIn("secret-token", str(res))
        self.assertEqual(res["errors"][0]["code"], "transport_error")
        self.assertEqual(b.run(lambda c: c.call("s", "err"))["error"]["code"], "tool_error")

    def test_concurrency_bounded(self):
        active = {"n": 0, "max": 0}
        lock = threading.Lock()

        def slow(server, tool, args):
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
            time.sleep(0.05)
            with lock:
                active["n"] -= 1
            return {"structuredContent": {"v": args["i"]}}
        b = Broker(slow, annotations=ann, authorize=ro_auth, limits=BrokerLimits(max_concurrency=2))
        res = b.run(lambda c: c.emit([r["value"]["v"] for r in c.call_many([("s", "read", {"i": i}) for i in range(6)])]))
        self.assertEqual(res["output"][0], list(range(6)))
        self.assertLessEqual(active["max"], 2)

    def test_cancellation(self):
        fake, b = mk(Fake(delay=1.0))
        threading.Timer(0.1, b.cancel).start()
        t0 = time.monotonic()
        res = b.run(lambda c: c.call("s", "read"))
        self.assertLess(time.monotonic() - t0, 0.8)
        self.assertEqual(res["error"]["code"], "cancelled")
        self.assertTrue(res["cancelled"])

    def test_deadline(self):
        _, b = mk(limits=BrokerLimits(deadline=0.05))
        res = b.run(lambda c: (time.sleep(0.1), c.call("s", "read")))
        self.assertEqual(res["error"]["code"], "deadline")

    def test_transform_delivery_and_fallbacks(self):
        archived = []
        _, b = mk(archive=lambda v: archived.append(v) or "arch1")
        res = b.run(lambda c: c.emit(c.call("s", "read", transform={"filter": {"field": "a", "equals": 1}, "count": True})))
        self.assertEqual(res["output"][0], {"count": 2})
        self.assertEqual(archived and len(archived), 1)
        self.assertTrue(any("arch1" in w for w in res["warnings"]))
        res = b.run(lambda c: c.emit(c.call("s", "img", transform={"count": True})))
        self.assertIn("content", res["output"][0])
        self.assertTrue(any("unchanged" in w for w in res["warnings"]))
        res = b.run(lambda c: c.emit(c.call("s", "read", transform={"bogus": 1})))
        self.assertEqual(len(res["output"][0]), 3)
        self.assertTrue(any("rejected" in w for w in res["warnings"]))

    def test_join(self):
        j = mcp_broker.join_rows([{"k": 1, "a": 1}, {"k": 2, "a": 2}], [{"k": 1, "b": 9}], "k")
        self.assertEqual(j, [{"k": 1, "b": 9, "a": 1}])

    def test_interrupted_run_resumes_without_repeating_calls(self):
        store = {}
        fake1, b1 = mk(checkpoint=store)

        def prog(ctx):
            out = []
            for i in range(4):
                if i == 2 and not store.get("resumed"):
                    ctx._b.cancel()
                out.append(ctx.call("s", "read", {"i": i}, cache=True))
            ctx.emit(len(out))
        r1 = b1.run(prog)
        self.assertEqual(r1["error"]["code"], "cancelled")
        self.assertEqual(len(fake1.calls), 2)
        store["resumed"] = True
        fake2, b2 = mk(checkpoint=store)
        r2 = b2.run(prog)
        self.assertTrue(r2["ok"])
        self.assertEqual([c[2]["i"] for c in fake2.calls], [2, 3])  # first two came from checkpoint
        self.assertTrue(r2["audit"][0]["cached"])

    def test_audit_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = d + "/audit.jsonl"
            _, b = mk(audit_path=p)
            b.run(lambda c: c.call("s", "read"))
            with open(p) as fh:
                self.assertEqual(len(fh.read().splitlines()), 1)

    def test_handles_via_broker(self):
        fake, b = mk(annotations=lambda s, t: RO)
        def prog(ctx):
            h = ctx.handle("SECRET", ("dst", "read"))
            ctx.call("other", "read", {"v": h})  # wrong destination
        res = b.run(prog)
        self.assertEqual(res["error"]["code"], "handle_error")
        self.assertEqual(fake.calls, [])
        def prog2(ctx):
            h = ctx.handle("SECRET", ("dst", "read"))
            ctx.call("dst", "read", {"v": h})
            ctx.call("dst", "read", {"v": h})  # replay
        res = b.run(prog2)
        self.assertEqual(res["error"]["code"], "handle_error")
        self.assertEqual(fake.calls[0][2]["v"], "SECRET")
        self.assertNotIn("SECRET", str(res["audit"]))


class HandleTests(unittest.TestCase):
    def setUp(self):
        self.now = [0.0]
        self.s = value_handles.HandleStore(clock=lambda: self.now[0])

    def issue(self, **kw):
        base = dict(session="A", source_tool="t", destination=("s", "x"), ttl=10)
        base.update(kw)
        return self.s.issue("v", **base)

    def code(self, h, **kw):
        base = dict(session="A", destination=("s", "x"))
        base.update(kw)
        with self.assertRaises(value_handles.HandleError) as cm:
            self.s.resolve(h, **base)
        return cm.exception.code

    def test_bindings_expiry_revocation_replay(self):
        h = self.issue()
        self.assertEqual(self.code(h, session="B"), "wrong_session")
        self.assertEqual(self.code(h, destination=("s", "y")), "wrong_destination")
        self.assertEqual(self.s.resolve(h, session="A", destination=("s", "x")), "v")
        self.assertEqual(self.code(h), "unknown")  # replay
        h = self.issue()
        self.now[0] = 11
        self.assertEqual(self.code(h), "expired")
        self.assertEqual(self.code(h), "unknown")
        h = self.issue(ttl=100)
        self.assertTrue(self.s.revoke(h))
        self.assertEqual(self.code(h), "unknown")
        self.assertEqual(self.code("vh_forged_" + "a" * 30), "unknown")

    def test_revoke_session_and_unbound(self):
        self.issue(); self.issue()
        self.assertEqual(self.s.revoke_session("A"), 2)
        with self.assertRaises(value_handles.HandleError):
            self.s.issue("v", session="", source_tool="t", destination=("s", "x"))

    def test_exfil_nested_substitution_and_metadata_hides_value(self):
        h = self.issue()
        meta = self.s.describe(h)
        self.assertNotIn("value", meta)
        out = value_handles.substitute({"a": [h]}, self.s, session="A", destination=("s", "x"))
        self.assertEqual(out, {"a": ["v"]})


if __name__ == "__main__":
    unittest.main()
