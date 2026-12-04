"""End-to-end executor tests for terser_workflow: multi-step composition,
reference resolution, per-step catalog enforcement, structured abort, and
audit provenance -- with a simulated upstream."""
from __future__ import annotations

import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from runtime import mcp_deferred, mcp_proxy


def _text(payload) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload)}]}


class WorkflowExecutorTests(unittest.TestCase):
    def setUp(self):
        from runtime.mcp_policy import parse_policy
        policy = parse_policy({"rules": [{"server": "server", "tool": name, "decision": "allow"}
                                         for name in ("list_items", "get_item", "evil")]})
        policy_patch = patch("runtime.mcp_policy.load_policy", return_value=policy)
        policy_patch.start()
        self.addCleanup(policy_patch.stop)
        self.proxy = mcp_proxy._Proxy(["server"], defer_tools=True)
        self.proxy._emit = lambda data: self.output.append(data)
        self.output = []
        self.child = SimpleNamespace(stdin=io.BytesIO())
        self.proxy.catalog = {
            "list_items": {"name": "list_items", "description": "list"},
            "get_item": {"name": "get_item", "description": "get"},
            "evil": {"name": "evil", "description": "outside catalog test"},
        }

    def _send(self, spec, request_id="client-1"):
        msg = {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
               "params": {"name": mcp_deferred.WORKFLOW, "arguments": {"workflow": spec}}}
        self.assertIsNone(self.proxy._deferred_request(msg, self.child, b""))

    def _upstream_requests(self):
        data = self.child.stdin.getvalue().decode("utf-8")
        return [json.loads(line) for line in data.splitlines() if line]

    def _respond(self, payload, error=False):
        reqs = self._upstream_requests()
        self.assertTrue(reqs, "expected an upstream request")
        last = reqs[-1]
        result = {"isError": True, "content": [{"type": "text", "text": "boom"}]} if error else _text(payload)
        handled, reply = self.proxy._workflow_response(
            {"jsonrpc": "2.0", "id": last["id"], "result": result}, self.child)
        return handled, reply, last

    def test_two_step_workflow_with_reference(self):
        spec = {
            "steps": [
                {"id": "page", "tool": "list_items", "arguments": {"page": 1}, "select": "/items/*/id"},
                {"tool": "get_item", "arguments": {"id": {"$from": {"step": "page", "select": "/0"}}}},
            ],
            "return": {"step": 1, "select": "/name"},
        }
        self._send(spec)
        # Step 0 went upstream.
        self._respond({"items": [{"id": 7}, {"id": 9}]})
        # Step 1 arguments resolved from step 0's projection.
        step2 = self._upstream_requests()[-1]
        self.assertEqual(step2["params"]["name"], "get_item")
        self.assertEqual(step2["params"]["arguments"], {"id": {"value": 7}})
        self._respond({"name": "thing", "extra": "x" * 300})
        self.assertEqual(len(self.output), 1)
        reply = json.loads(self.output[0].decode("utf-8"))
        self.assertNotIn("error", reply)
        texts = [c["text"] for c in reply["result"]["content"]]
        self.assertIn('"value"', texts[0] or json.dumps(json.loads(texts[0])))
        self.assertIn("get_item", texts[-1])  # audit line
        steps = json.loads(texts[-1].split("[workflow steps] ", 1)[1])["steps"]
        self.assertEqual([s["tool"] for s in steps], ["list_items", "get_item"])
        self.assertTrue(all(s["ok"] for s in steps))
        # No workflow state left.
        self.assertFalse(self.proxy.workflow_requests)
        self.assertFalse(self.proxy.workflows)

    def test_step_failure_aborts_with_structured_report(self):
        spec = {"steps": [{"tool": "list_items", "arguments": {}}]}
        self._send(spec)
        handled, reply, _ = self._respond(None, error=True)
        self.assertTrue(handled)
        self.assertEqual(len(self.output), 1)
        out = json.loads(self.output[0].decode("utf-8"))
        self.assertTrue(out["result"].get("isError"))
        self.assertIn("step 0 (list_items) failed", out["result"]["content"][0]["text"])
        self.assertFalse(self.proxy.workflow_requests)

    def test_unsafe_projection_aborts_and_preserves_upstream_result(self):
        self._send({"steps": [{"tool": "list_items", "select": "/rows"}]})
        request = self._upstream_requests()[-1]
        upstream = {"content": [{"type": "text", "text": '{"rows":[1],"warnings":["partial"]}'},
                                {"type": "image", "data": "abc", "mimeType": "image/png"}],
                    "_meta": {"view": "ui://example"}}
        self.proxy._workflow_response({"jsonrpc": "2.0", "id": request["id"], "result": upstream}, self.child)
        result = json.loads(self.output[0])["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["content"][1:], upstream["content"])
        self.assertEqual(result["_meta"], upstream["_meta"])

    def test_unknown_tool_rejected_before_any_call(self):
        spec = {"steps": [{"tool": "not_listed", "arguments": {}}]}
        self._send(spec)
        self.assertEqual(len(self.output), 1)
        out = json.loads(self.output[0].decode("utf-8"))
        self.assertTrue(out["result"].get("isError"))
        self.assertIn("outside the current catalog", out["result"]["content"][0]["text"])
        self.assertEqual(self._upstream_requests(), [])

    def test_catalog_change_mid_workflow_aborts(self):
        spec = {"steps": [{"tool": "list_items", "arguments": {}}, {"tool": "get_item", "arguments": {}}]}
        self._send(spec)
        # Catalog replaced before step 1 runs: second tool disappears.
        self.proxy.catalog = {"list_items": self.proxy.catalog["list_items"]}
        handled, reply, _ = self._respond({"ok": True})
        # The get_item upstream call never happened.
        names = [r["params"]["name"] for r in self._upstream_requests()]
        self.assertEqual(names, ["list_items"])
        self.assertFalse(self.proxy.workflow_requests)
        self.assertIn("catalog changed", self.output[0].decode("utf-8"))

    def test_cancellation_stops_workflow(self):
        spec = {"steps": [{"tool": "list_items", "arguments": {}}, {"tool": "get_item", "arguments": {}}]}
        self._send(spec)
        self.assertIn("client-1", self.proxy.workflow_requests)
        msg = {"jsonrpc": "2.0", "method": "notifications/cancelled",
               "params": {"requestId": "client-1"}}
        self.proxy._deferred_request(msg, self.child, b"")
        self.assertFalse(self.proxy.workflow_requests)


if __name__ == "__main__":
    unittest.main()
