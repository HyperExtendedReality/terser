"""Proxy-integration tests for scoped handles: a workflow step's
outputHandle stores the value, the return carries only the id, and a later
terser_tool_call consumes the $handle with the real arguments upstream."""
from __future__ import annotations

import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from runtime import mcp_deferred, mcp_proxy, mcp_workflow


def _text(payload) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload)}]}


class HandleIntegrationTests(unittest.TestCase):
    def setUp(self):
        from runtime.mcp_policy import parse_policy
        policy = parse_policy({"rules": [{"server": "server", "tool": name, "decision": "allow"}
                                         for name in ("issue_token", "use_token")]})
        policy_patch = patch("runtime.mcp_policy.load_policy", return_value=policy)
        policy_patch.start()
        self.addCleanup(policy_patch.stop)
        self.proxy = mcp_proxy._Proxy(["server"], defer_tools=True)
        self.output = []
        self.proxy._emit = lambda data: self.output.append(data)
        self.child = SimpleNamespace(stdin=io.BytesIO())
        self.proxy.catalog = {
            "issue_token": {"name": "issue_token", "description": "issue"},
            "use_token": {"name": "use_token", "description": "use"},
        }

    def _upstream(self):
        data = self.child.stdin.getvalue().decode("utf-8")
        return [json.loads(line) for line in data.splitlines() if line]

    def _respond(self, payload):
        last = self._upstream()[-1]
        return self.proxy._workflow_response(
            {"jsonrpc": "2.0", "id": last["id"], "result": _text(payload)}, self.child)

    def test_output_handle_returns_only_the_id(self):
        spec = {
            "steps": [{"tool": "issue_token", "arguments": {}, "outputHandle": True}],
        }
        msg = {"jsonrpc": "2.0", "id": "c1", "method": "tools/call",
               "params": {"name": mcp_deferred.WORKFLOW, "arguments": {"workflow": spec}}}
        self.proxy._deferred_request(msg, self.child, b"")
        self._respond({"secret": "abc123", "pad": "x" * 400})
        self.assertEqual(len(self.output), 1)
        reply = json.loads(self.output[0].decode("utf-8"))
        texts = [c["text"] for c in reply["result"]["content"]]
        final = json.loads(texts[0])
        self.assertIn("handle", final)
        self.assertNotIn("abc123", self.output[0].decode("utf-8"))
        self.assertIn("expiresAt", final)

    def test_tool_call_consumes_handle_in_arguments(self):
        hid = mcp_workflow.create_handle({"secret": "abc123"})
        msg = {"jsonrpc": "2.0", "id": "c2", "method": "tools/call",
               "params": {"name": mcp_deferred.CALL,
                          "arguments": {"tool": "use_token",
                                        "arguments": {"auth": {"$handle": hid}}}}}
        raw = json.dumps(msg).encode("utf-8") + b"\n"
        line = self.proxy._deferred_request(msg, self.child, raw)
        self.assertIsNotNone(line)
        forwarded = json.loads(line)
        self.assertEqual(forwarded["params"]["name"], "use_token")
        self.assertEqual(forwarded["params"]["arguments"], {"auth": {"secret": "abc123"}})
        self.assertIn("c2", line.decode("utf-8"))
        # Single use: the same call again is rejected before reaching upstream.
        self.assertIsNone(self.proxy._deferred_request(msg, self.child, raw))
        self.assertTrue(any(json.loads(o.decode("utf-8"))["result"].get("isError") for o in self.output))

    def test_unknown_handle_rejected_before_upstream(self):
        msg = {"jsonrpc": "2.0", "id": "c3", "method": "tools/call",
               "params": {"name": mcp_deferred.CALL,
                          "arguments": {"tool": "use_token",
                                        "arguments": {"auth": {"$handle": "deadbeef"}}}}}
        self.proxy._deferred_request(msg, self.child, json.dumps(msg).encode("utf-8") + b"\n")
        self.assertEqual(self._upstream(), [])
        out = json.loads(self.output[0].decode("utf-8"))
        self.assertTrue(out["result"]["isError"])
        self.assertIn("handle", out["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
