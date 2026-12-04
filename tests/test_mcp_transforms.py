import json
import unittest
from unittest.mock import patch

from runtime import mcp_transforms, mcp_proxy, mcp_deferred


class MCPTransformTests(unittest.TestCase):
    def test_filter_projection_pagination_and_count(self):
        rows = [{"kind": "a", "id": n} for n in range(5)] + [{"kind": "b", "id": 8}]
        self.assertEqual(mcp_transforms.apply(rows, {"filter": {"field": "kind", "equals": "a"}, "offset": 1, "limit": 2, "fields": ["id"]}), [{"id": 1}, {"id": 2}])
        self.assertEqual(mcp_transforms.apply(rows, {"filter": {"field": "kind", "equals": "a"}, "count": True}), {"count": 5})

    def test_limits_and_type_sensitive_matching(self):
        self.assertEqual(mcp_transforms.apply([{"v": True}, {"v": 1}], {"filter": {"field": "v", "equals": 1}, "count": True}), {"count": 1})
        for invalid in ({"limit": -1}, {"fields": ["x"] * 33}, {"filter": {"field": "v", "equals": []}}, {"unknown": 1}, {"filter": {"field": "v", "equals": float('nan')}}, {"filter": {"field": "v", "equals": "x" * 1025}}):
            self.assertFalse(mcp_transforms.valid(invalid))
        with self.assertRaises(ValueError):
            mcp_transforms.apply([1], {})
        with self.assertRaises(ValueError):
            mcp_transforms.apply([{}] * 10001, {})

    def test_malformed_operations_and_numeric_overflow_fail_closed(self):
        for spec in ({"filter": {"field": "x", "op": [], "value": 1}},
                     {"aggregate": {"field": "x", "op": {}}}):
            self.assertFalse(mcp_transforms.valid(spec))
            with self.assertRaises(ValueError):
                mcp_transforms.apply([{"x": 1}], spec)
        huge = 10 ** 400
        self.assertEqual(mcp_transforms.apply([{"x": huge}], {"aggregate": {"op": "sum", "field": "x"}})
                         ["aggregate"]["value"], huge)
        with self.assertRaises(ValueError):
            mcp_transforms.apply([{"x": huge}, {"x": 0.5}], {"aggregate": {"op": "sum", "field": "x"}})
        for value in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                mcp_transforms.apply([{"x": value}], {"aggregate": {"op": "distinct", "field": "x"}})
        original = {"content": [{"type": "text", "text": json.dumps([{"x": huge}, {"x": 0.5}])}]}
        self.assertIs(mcp_proxy.project_call_result(original, "", "test", {"aggregate": {"op": "sum", "field": "x"}}), original)

    def test_unsafe_or_unrecoverable_responses_are_unchanged(self):
        original = {"content": [{"type": "text", "text": json.dumps([{"id": n, "data": "x" * 100} for n in range(20)])}]}
        with patch('runtime.context_sandbox.store_output', return_value=None):
            self.assertIs(mcp_proxy.project_call_result(original, "", "test", {"count": True}), original)
        warned = {"content": [{"type": "text", "text": '[{"warning":"incomplete"}]'}]}
        self.assertIs(mcp_proxy.project_call_result(warned, "", "test", {"count": True}), warned)
        mixed = {"content": [original["content"][0], {"type": "image", "data": "a"}]}
        self.assertIs(mcp_proxy.project_call_result(mixed, "", "test", {"count": True}), mixed)
        huge = {"content": [{"type": "text", "text": '["' + 'x' * 2_000_000 + '"]'}]}
        self.assertIs(mcp_proxy.project_call_result(huge, "", "test", {"count": True}), huge)

    def test_successful_transform_stores_and_verifies_full_result(self):
        original = {"content": [{"type": "text", "text": json.dumps([{"id": n, "data": "x" * 100} for n in range(30)])}]}
        compact = mcp_deferred.compact(original)
        with patch('runtime.context_sandbox.store_output', return_value='a' * 12) as store, patch('runtime.context_sandbox.read_stored_output', return_value=compact):
            transformed = mcp_proxy.project_call_result(original, '', 'test', {"offset": 1, "limit": 2, "fields": ["id"]})
        self.assertEqual(json.loads(transformed['content'][0]['text']), [{"id": 1}, {"id": 2}])
        self.assertEqual(transformed['_meta']['terser']['archive_id'], 'a' * 12)
        self.assertTrue(store.call_args.kwargs['require_exact'])
        self.assertEqual(store.call_args.args[0], compact)

    def test_archive_mismatch_returns_original(self):
        original = {"content": [{"type": "text", "text": json.dumps([{"id": n, "data": "x" * 100} for n in range(20)])}]}
        with patch('runtime.context_sandbox.store_output', return_value='a' * 12), patch('runtime.context_sandbox.read_stored_output', return_value='different'):
            self.assertIs(mcp_proxy.project_call_result(original, '', 'test', {"count": True}), original)


if __name__ == '__main__':
    unittest.main()
