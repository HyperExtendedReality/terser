"""Policy, authorization, lifecycle and preservation coverage for the deferred MCP proxy."""
import io
import json
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from runtime import mcp_deferred, mcp_policy, mcp_proxy, mcp_catalog_mode, mcp_catalog_tokens

DEL = {"name": "delete_item", "description": "Delete an item", "annotations": {"destructiveHint": True}}
GET = {"name": "get_item", "description": "Read an item", "annotations": {"readOnlyHint": True}}
BARE = {"name": "touch_item", "description": "Touch an item"}


def pol(mode="rules", rules=()):
    return mcp_policy.parse_policy({"mode": mode, "rules": list(rules)})


class PolicyTests(unittest.TestCase):
    def test_rules_mode_is_default_deny_and_off_allows(self):
        self.assertEqual(mcp_policy.authorize("s", "x", {}, None, policy=pol()).action, "ask")
        self.assertTrue(mcp_policy.authorize("s", "x", {}, None, policy=pol("off")).allowed)
        p = pol("rules", [{"tool": "x", "decision": "allow"}])
        self.assertTrue(mcp_policy.authorize("s", "x", {}, None, policy=p).allowed)
        d = mcp_policy.authorize("s", "del_x", {}, None, policy=pol("off", [{"tool": "del_*", "decision": "deny", "reason": "no"}]))
        self.assertEqual((d.action, d.reason), ("deny", "no"))

    def test_deny_wins_over_allow(self):
        p = pol("annotations", [{"tool": "delete_*", "decision": "allow"}, {"server": "s", "decision": "deny"}])
        self.assertEqual(mcp_policy.authorize("s", "delete_item", {}, DEL["annotations"], policy=p).action, "deny")

    def test_modes(self):
        a = mcp_policy.authorize("s", "delete_item", {}, DEL["annotations"], policy=pol("annotations"))
        self.assertEqual((a.action, a.fallback), ("ask", mcp_policy.FALLBACK_EXPOSE))
        self.assertTrue(mcp_policy.authorize("s", "get_item", {}, GET["annotations"], policy=pol("annotations")).allowed)
        self.assertEqual(mcp_policy.authorize("s", "touch_item", {}, None, policy=pol("strict")).action, "ask")
        self.assertTrue(mcp_policy.authorize("s", "get_item", {}, GET["annotations"], policy=pol("strict")).allowed)
        self.assertTrue(mcp_policy.authorize("s", "delete_item", {}, DEL["annotations"], policy=pol("off")).allowed)

    def test_allow_rule_relaxes_mode_ask_and_args_match(self):
        p = pol("strict", [{"tool": "touch_item", "decision": "allow", "args": {"path": "/safe/*"}}])
        self.assertTrue(mcp_policy.authorize("s", "touch_item", {"path": "/safe/a"}, None, policy=p).allowed)
        self.assertEqual(mcp_policy.authorize("s", "touch_item", {"path": "/etc/a"}, None, policy=p).action, "ask")

    def test_invalid_inputs_and_policy_fail_closed(self):
        self.assertEqual(mcp_policy.authorize("s", "", {}, None, policy=pol()).action, "deny")
        self.assertEqual(mcp_policy.authorize("s", "x", [], None, policy=pol()).action, "deny")
        bad = mcp_policy.parse_policy({"mode": "nope"})
        self.assertEqual(mcp_policy.authorize("s", "x", {}, None, policy=bad).action, "ask")
        self.assertEqual(mcp_policy.parse_policy({"rules": [{"decision": "maybe"}]}).mode, "strict")

    def test_policy_file_and_env(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.json")
            with open(path, "w") as f:
                json.dump({"mode": "rules", "rules": [{"tool": "x", "decision": "deny"}]}, f)
            self.assertEqual(mcp_policy.authorize("s", "x", {}, None, policy=mcp_policy.load_policy({"TERSER_MCP_POLICY_FILE": path})).action, "deny")
            with open(path, "w") as f:
                f.write("{broken")
            self.assertEqual(mcp_policy.load_policy({"TERSER_MCP_POLICY_FILE": path}).mode, "strict")
        self.assertEqual(mcp_policy.load_policy({"TERSER_MCP_POLICY": "annotations"}).mode, "annotations")
        self.assertEqual(mcp_policy.load_policy({"TERSER_MCP_POLICY": "bogus"}).mode, "strict")

    def test_concurrent_authorize_is_consistent(self):
        p = pol("strict")
        results = []
        def work():
            for _ in range(200):
                results.append(mcp_policy.authorize("s", "touch_item", {}, None, policy=p).action)
        threads = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in threads]; [t.join() for t in threads]
        self.assertEqual(set(results), {"ask"})
        self.assertEqual(len(results), 1600)


class ProxyAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.proxy = mcp_proxy._Proxy(["server"], defer_tools=True)
        self.proxy.catalog = {t["name"]: t for t in (DEL, GET, BARE)}
        self.child = SimpleNamespace(stdin=io.BytesIO())
        self.out = []
        self.proxy._emit = self.out.append

    def call(self, tool, rid=1):
        msg = {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
               "params": {"name": mcp_deferred.CALL, "arguments": {"tool": tool, "arguments": {}}}}
        return self.proxy._deferred_request(msg, self.child, b"")

    def reply_text(self):
        return json.loads(self.out[-1])["result"]["content"][0]["text"]

    def test_default_forwards_unchanged_behavior(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TERSER_MCP_POLICY", None); os.environ.pop("TERSER_MCP_POLICY_FILE", None)
            self.assertIsNotNone(self.call("delete_item"))

    def test_destructive_requires_approval_and_points_to_eager(self):
        with patch.dict(os.environ, {"TERSER_MCP_POLICY": "annotations"}):
            self.assertIsNone(self.call("delete_item"))
            self.assertIn("eager", self.reply_text())
            self.assertIsNotNone(self.call("get_item", 2))

    def test_denied_tool_never_forwarded(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.json")
            with open(path, "w") as fh:
                json.dump({"mode": "off", "rules": [{"tool": "get_item", "decision": "deny", "reason": "blocked"}]}, fh)
            with patch.dict(os.environ, {"TERSER_MCP_POLICY_FILE": path}):
                self.assertIsNone(self.call("get_item"))
                self.assertIn("blocked", self.reply_text())
                self.assertEqual(self.proxy.pending, {})

    def test_catalog_refresh_changes_decision(self):
        with patch.dict(os.environ, {"TERSER_MCP_POLICY": "strict"}):
            self.assertIsNotNone(self.call("get_item"))
            self.proxy.catalog = {"get_item": {"name": "get_item", "annotations": {"readOnlyHint": False}}}
            self.assertIsNone(self.call("get_item", 2))
            self.proxy.catalog = None
            self.assertIsNone(self.call("get_item", 3))  # outside catalog -> error, not forwarded

    def test_workflow_step_is_authorized_and_aborts(self):
        spec = {"steps": [{"tool": "delete_item"}]}
        msg = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": mcp_deferred.WORKFLOW, "arguments": {"workflow": spec}}}
        with patch.dict(os.environ, {"TERSER_MCP_POLICY": "annotations"}):
            self.assertIsNone(self.proxy._deferred_request(msg, self.child, b""))
        self.assertEqual(self.child.stdin.getvalue(), b"")
        self.assertIn("requires approval", self.reply_text())

    def test_concurrent_calls_each_decided_independently(self):
        results = []
        def work(i):
            results.append(self.call("get_item" if i % 2 else "delete_item", rid=100 + i) is None)
        with patch.dict(os.environ, {"TERSER_MCP_POLICY": "annotations"}):
            ts = [threading.Thread(target=work, args=(i,)) for i in range(20)]
            [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(sum(results), 10)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.proxy = mcp_proxy._Proxy(["server"], defer_tools=True)
        self.child = SimpleNamespace(stdin=io.BytesIO())

    def test_progress_and_unknown_messages_pass_through(self):
        for raw in (b'{"jsonrpc":"2.0","method":"notifications/progress","params":{"progressToken":1,"progress":5}}\n',
                    b'not json\n', b'[1,2]\n', b'{"jsonrpc":"2.0","id":"zzz","result":{"x":1}}\n',
                    b'{"jsonrpc":"2.0","id":3,"error":{"code":-1,"message":"boom"}}\n'):
            self.assertEqual(self.proxy._rewrite(raw, self.child), raw)

    def test_list_changed_invalidates_and_is_consumed(self):
        self.proxy.catalog = {"a": {"name": "a"}}
        gen = self.proxy.catalog_generation
        out = self.proxy._rewrite(b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n', self.child)
        self.assertEqual(out, b"")
        self.assertIsNone(self.proxy.catalog)
        self.assertEqual(self.proxy.catalog_generation, gen + 1)

    def test_two_clients_discoveries_are_independent(self):
        out = []
        self.proxy._emit = out.append
        for rid in ("c1", "c2"):
            req = {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": mcp_deferred.SEARCH, "arguments": {"query": ""}}}
            self.assertIsNone(self.proxy._deferred_request(req, self.child, b""))
        self.assertEqual(len(self.proxy.discoveries), 2)
        ids = []
        for key in list(self.proxy.discoveries):
            handled, reply = self.proxy._discovery_response({"jsonrpc": "2.0", "id": key, "result": {"tools": [{"name": "t"}]}}, self.child)
            self.assertTrue(handled)
            ids.append(json.loads(reply)["id"])
        self.assertEqual(sorted(ids), ["c1", "c2"])


class PreservationTests(unittest.TestCase):
    def test_incomplete_or_unsafe_results_are_returned_as_is(self):
        text = {"type": "text", "text": json.dumps({"id": 1, "pad": "x" * 2000})}
        cases = [{"content": []}, {"content": [text], "isError": False, "_meta": {"a": 1}},
                 {"content": [text, {"type": "resource_link", "uri": "file:///x"}]},
                 {"content": [{"type": "text", "text": ""}]},
                 {"content": [text], "structuredContent": {"id": 2}},
                 {"content": [{"type": "text", "text": "[1,2,3]" + " " * 10}]}]
        for r in cases:
            for ptr in ("/id", "/missing", "bad", ["/id", "/nope"], "/a/*/b"):
                with self.subTest(r=r, ptr=ptr):
                    self.assertIs(mcp_proxy.project_call_result(r, ptr, "t"), r)

    def test_compress_leaves_metadata_results_alone(self):
        big = {"type": "text", "text": "line\n" * 500}
        for r in ({"content": [big], "_meta": {"k": 1}}, {"content": [big], "structuredContent": {}},
                  {"content": [big], "isError": True}, {"content": [big, {"type": "image", "data": "a", "mimeType": "image/png"}]}):
            self.assertIs(mcp_proxy.compress_call_result(r, "t"), r)

    def test_exit_emits_errors_for_pending_workflow_and_calls(self):
        proxy = mcp_proxy._Proxy(["server"], defer_tools=True)
        out = []
        proxy._emit = out.append
        proxy.pending[5] = ("tools/call", "x", True)
        wf = mcp_proxy._Workflow(6, {"steps": []})
        proxy.workflow_requests[6] = wf

        class Child:
            stdin = io.BytesIO()
            stdout = iter(())
            def wait(self): return 0
        with patch("subprocess.Popen", return_value=Child()), patch("threading.Thread"):
            proxy.run()
        decoded = [json.loads(o) for o in out]
        self.assertTrue(any(d["id"] == 6 and d["result"]["isError"] for d in decoded))
        self.assertTrue(any(d["id"] == 5 and "error" in d for d in decoded))


class ModeAndTokenTests(unittest.TestCase):
    def test_modes(self):
        m = mcp_catalog_mode.select_mode
        self.assertEqual(m({"native_tool_search": True, "native_preserves_approval": True, "catalog_tokens": 9000})["mode"], "native")
        r = m({"native_tool_search": True, "native_preserves_approval": False, "catalog_tokens": 9000})
        self.assertEqual(r["mode"], "eager")
        self.assertTrue(any(f["mode"] == "deferred-proxy" for f in r["fallbacks"]))
        self.assertEqual(m({"policy_enforced": True, "catalog_tokens": 9000})["mode"], "deferred-proxy")
        self.assertEqual(m({"policy_enforced": True, "catalog_tokens": 100})["mode"], "eager")
        self.assertEqual(m({"accept_wrapper_approval": True})["per_tool_approval"], "wrapper-only")
        self.assertIn("native_tool_search", m(None)["unknown_capabilities"])
        self.assertEqual(m({"policy_enforced": True}, requested="eager")["mode"], "eager")

    def test_diagnostics_never_claims_silent_replacement(self):
        d = mcp_catalog_mode.diagnostics({"native_tool_search": False, "catalog_tokens": 9000})
        self.assertFalse(d["silent_approval_replacement"])
        self.assertIn("policy", d)

    def test_declaration_cost_is_labelled_estimate(self):
        empty = mcp_catalog_tokens.declaration_cost()
        self.assertIsNone(empty["eager_tokens"]); self.assertIsNone(empty["break_even_turns"])
        tools = [{"name": f"t{i}", "description": "d" * 400, "inputSchema": {"type": "object"}} for i in range(40)]
        r = mcp_catalog_tokens.declaration_cost(tools, 300, 2)
        self.assertTrue(r["estimate"]); self.assertGreater(r["saving_per_turn"], 0)
        self.assertEqual(r["net_saving_per_turn"], r["saving_per_turn"] - 600)
        small = mcp_catalog_tokens.declaration_cost([{"name": "a"}])
        self.assertIsNone(small["break_even_turns"])


if __name__ == "__main__":
    unittest.main()
