"""Tests for bounded programmatic MCP workflow specs (validation, reference
resolution, step projection) -- the pure half of the A1 broker."""
from __future__ import annotations

import json
import unittest

from runtime import mcp_workflow


def _result(payload: dict) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload)}]}


class WorkflowSpecTests(unittest.TestCase):
    def test_valid_multi_step_spec_with_references(self):
        spec = {
            "steps": [
                {"id": "page1", "tool": "list_items", "arguments": {"page": 1}, "select": "/items/*/id"},
                {"tool": "get_item", "arguments": {"id": {"$from": {"step": "page1", "select": "/0"}}}},
            ],
            "return": {"step": 1, "select": "/name"},
        }
        self.assertIsNone(mcp_workflow.validate(spec, catalog={"list_items": {}, "get_item": {}}))

    def test_rejects_forward_and_same_step_references(self):
        for step_ref in (1, "later"):
            spec = {"steps": [
                {"tool": "a", "arguments": {"x": {"$from": step_ref}}},
                {"tool": "a", "arguments": {}},
            ]}
            self.assertIsNotNone(mcp_workflow.validate(spec, catalog={"a": {}}))
        spec = {"steps": [{"tool": "a", "arguments": {"x": {"$from": 0}}}]}
        self.assertIsNotNone(mcp_workflow.validate(spec, catalog={"a": {}}))

    def test_rejects_unknown_tool_and_bad_shapes(self):
        self.assertIn("outside the current catalog",
                      mcp_workflow.validate({"steps": [{"tool": "nope", "arguments": {}}]}, catalog={"a": {}}))
        self.assertIsNotNone(mcp_workflow.validate({"steps": []}))
        self.assertIsNotNone(mcp_workflow.validate({"steps": [{"tool": ""}]}))
        self.assertIsNotNone(mcp_workflow.validate({"steps": [{"tool": "a", "select": "/x", "transform": {"count": True}}], "return": 5}))
        too_many = {"steps": [{"tool": "a", "arguments": {}} for _ in range(9)]}
        self.assertIn("1 to 8", mcp_workflow.validate(too_many, catalog={"a": {}}))

    def test_resolve_arguments_inlines_and_wraps(self):
        outputs = [
            {"items": [{"id": 7}, {"id": 9}], "next": {"cursor": "abc"}},
            {"name": "thing"},
        ]
        ids = {"page1": 0}
        args = {"id": {"$from": {"step": "page1", "select": "/items/0/id"}},
                "whole": {"$from": {"step": 1}},
                "flat": {"$from": {"step": "page1", "select": "/next"}}}
        resolved = mcp_workflow.resolve_arguments(args, outputs, ids, 2)
        self.assertEqual(resolved["id"], {"value": 7})
        self.assertEqual(resolved["whole"], {"name": "thing"})
        self.assertEqual(resolved["flat"], {"cursor": "abc"})
        # Scalar reference wraps in {"value": ...}
        args2 = {"c": {"$from": {"step": 0, "select": "/items/1/id"}}}
        self.assertEqual(mcp_workflow.resolve_arguments(args2, outputs, ids, 2)["c"], {"value": 9})

    def test_apply_step_output_projects_and_transforms(self):
        step = {"tool": "t", "arguments": {}, "select": "/items/*/id"}
        out = mcp_workflow.apply_step_output(step, _result({"items": [{"id": 1}, {"id": 2}]}))
        self.assertEqual(out, [1, 2])
        step2 = {"tool": "t", "arguments": {}, "transform": {"count": True}}
        out2 = mcp_workflow.apply_step_output(step2, _result([{"a": 1}, {"a": 2}]))
        self.assertEqual(out2, {"count": 2})
        # Non-JSON or error results pass through untouched.
        bad = {"content": [{"type": "text", "text": "not json"}], "isError": False}
        self.assertEqual(mcp_workflow.apply_step_output(step, bad), bad)

    def test_conflicting_and_multimodal_content_is_not_reduced(self):
        responses = [
            {"structuredContent": {"rows": [1]}, "content": [{"type": "text", "text": "{}"}]},
            {"structuredContent": {"rows": [1]}, "content": [{"type": "text", "text": '{"rows":[1]}'}, {"type": "image", "data": "abc"}]},
            {"content": [{"type": "text", "text": '{"rows":[1],"warning":"incomplete"}'}]},
            {"content": [{"type": "text", "text": '{"rows":[1]}'}], "_meta": {"view": "app"}},
        ]
        for response in responses:
            with self.subTest(response=response):
                self.assertIs(mcp_workflow.apply_step_output({"select": "/rows"}, response), response)

    def test_selection_is_exact_and_unresolved_references_fail(self):
        # Selection must work even when serializing the projection is larger.
        self.assertEqual(mcp_workflow._select({"x": 1}, ["/x"]), {"/x": 1})
        self.assertIsNone(mcp_workflow.resolve_arguments({"v": {"$from": {"step": 0, "select": "/missing"}}}, [{"x": 1}], {}, 1))
        result = _result({"x": 1})
        self.assertIs(mcp_workflow.apply_step_output({"select": "/missing"}, result), result)
        self.assertIn("error", mcp_workflow.final_result({"steps": [{"tool": "t"}], "return": {"step": 0, "select": "/missing"}}, [{"x": 1}]))


if __name__ == "__main__":
    unittest.main()
