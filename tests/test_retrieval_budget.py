import json
import unittest
from unittest import mock

from runtime import index_mcp, retrieval_budget


class RetrievalBudgetTests(unittest.TestCase):
    def setUp(self):
        retrieval_budget._SESSIONS.clear()

    def request(self, args):
        return index_mcp._handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "order", "arguments": {"action": "menu", "args": args}}})

    def advisory(self, session, **extra):
        result = self.request({"session_id": session, "session_retrieval_budget": 1, **extra})
        text = result["result"]["content"][0]["text"]
        self.assertIn("menu", text.lower())
        return json.loads(text.split("Retrieval budget advisory: ", 1)[1])

    def test_nonblocking_session_isolation_and_reset(self):
        first = self.advisory("one")
        self.assertTrue(first["exceeded"])
        self.assertEqual(self.advisory("two")["estimated_session_tokens"], first["estimated_session_tokens"])
        self.assertGreater(self.advisory("one")["estimated_session_tokens"], first["estimated_session_tokens"])
        self.assertEqual(self.advisory("one", reset_retrieval_budget=True)["estimated_session_tokens"], first["estimated_session_tokens"])
        self.assertIn("menu", first["by_operation"])
        self.assertIn("not provider usage", first["measurement"])

    def test_invalid_options_rejected_before_execution(self):
        with mock.patch.object(index_mcp, "_handle_tool_call") as call:
            result = self.request({"session_retrieval_budget": 1})
            self.assertEqual(result["error"]["code"], -32602)
            call.assert_not_called()

    def test_opt_in_only(self):
        result = self.request({})
        self.assertNotIn("Retrieval budget advisory", result["result"]["content"][0]["text"])
        self.assertFalse(retrieval_budget._SESSIONS)
