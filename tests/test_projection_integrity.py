import json
import unittest
from unittest.mock import patch

from runtime import context_sandbox, mcp_deferred, mcp_proxy


class ProjectionIntegrityTests(unittest.TestCase):
    def test_protocol_and_multimodal_results_pass_through(self):
        text = {"type": "text", "text": json.dumps({"id": 1, "body": "x" * 1000})}
        cases = [
            {"error": {"code": -32000, "message": "failure"}},
            {"isError": True, "content": [text]},
            {"content": []},
            {"content": [text, {"type": "image", "data": "abc"}]},
            {"content": [text, {"type": "resource", "resource": {"uri": "file:///a"}}]},
            {"content": [text, {"type": "text", "text": "Warning: partial result"}]},
            {"content": [text], "_meta": {"ui": {"resourceUri": "ui://view"}}},
            {"content": [dict(text, annotations={"audience": ["user"]})]},
            {"content": [text], "structuredContent": {"id": 1, "warning": "partial"}},
        ]
        for result in cases:
            with self.subTest(result=result):
                self.assertIs(mcp_proxy.project_call_result(result, "/id", "test"), result)

    def test_invalid_escape_and_partial_wildcard_fail_closed(self):
        result = mcp_deferred.content(json.dumps({"a~2b": 1, "items": [{"id": 1}, {"other": 2}], "padding": "x" * 1000}))
        for pointer in ("/a~2b", "/a~", "/items/*/id", "/items/01"):
            with self.subTest(pointer=pointer):
                self.assertIs(mcp_deferred.select_result(result, pointer), result)

    def test_wildcard_selection_and_archive_failure(self):
        result = mcp_deferred.content(json.dumps({"items": [{"id": 1}, {"id": 2}], "padding": "x" * 1000}))
        self.assertEqual(json.loads(mcp_deferred.select_result(result, "/items/*/id")["content"][0]["text"]), [1, 2])
        with patch.object(context_sandbox, "store_output", side_effect=OSError("disk full")):
            self.assertIs(mcp_proxy.project_call_result(result, "/items/*/id", "test"), result)

    def test_embedded_diagnostics_are_not_hidden_by_projection(self):
        for diagnostic in ({"warnings": ["truncated"]}, {"nested": {"error": "failed"}},
                           {"partial_failure": True}, {"success": False},
                           {"status": "FAILED"}, {"nested": {"status": "partial_failure"}},
                           {"isError": True}):
            with self.subTest(diagnostic=diagnostic):
                payload = {"id": 1, "padding": "x" * 2000, **diagnostic}
                result = mcp_deferred.content(json.dumps(payload))
                with patch.object(context_sandbox, "store_output") as store:
                    self.assertIs(mcp_proxy.project_call_result(result, "/id", "test"), result)
                    store.assert_not_called()

    def test_empty_diagnostics_allow_recoverable_projection(self):
        result = mcp_deferred.content(json.dumps({"id": 1, "warnings": [], "success": True, "padding": "x" * 2000}))
        original = mcp_deferred.compact(result)
        with patch.object(context_sandbox, "store_output", return_value="0123456789ab"), \
             patch.object(context_sandbox, "read_stored_output", return_value=original):
            projected = mcp_proxy.project_call_result(result, "/id", "test")
        self.assertEqual(json.loads(projected["content"][0]["text"]), 1)
        self.assertEqual(projected["_meta"]["terser"]["archive_id"], "0123456789ab")

    def test_transform_preserves_structured_content_with_distinct_json_types(self):
        payload = [{"id": 1, "padding": "x" * 2000}]
        result = {"content": [{"type": "text", "text": json.dumps(payload)}],
                  "structuredContent": [{"id": True, "padding": "x" * 2000}]}
        with patch.object(context_sandbox, "store_output") as store:
            self.assertIs(mcp_proxy.project_call_result(result, "", "test", {"count": True}), result)
            store.assert_not_called()


if __name__ == "__main__":
    unittest.main()
