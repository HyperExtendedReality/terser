import json
import unittest
from unittest.mock import patch

from runtime import mcp_deferred


class DeferredCatalogTests(unittest.TestCase):
    def test_cursor_binds_page_to_query_filters_and_catalog(self):
        catalog = {str(i): {"name": str(i), "description": "find item", "annotations": {"readOnlyHint": True}} for i in range(3)}
        args = {"query": "item", "format": "structured", "readOnly": True, "limit": 1}
        first = json.loads(mcp_deferred.search(catalog, args)["content"][0]["text"])
        cursor = first["nextCursor"]
        second = json.loads(mcp_deferred.search(catalog, {**args, "cursor": cursor})["content"][0]["text"])
        self.assertNotEqual(first["tools"][0]["name"], second["tools"][0]["name"])
        for change in ({"query": "find"}, {"readOnly": False}, {"limit": 2}, {"offset": 1}):
            self.assertTrue(mcp_deferred.search(catalog, {**args, **change, "cursor": cursor})["isError"])
        catalog["new"] = {"name": "new", "description": "find item"}
        self.assertTrue(mcp_deferred.search(catalog, {**args, "cursor": cursor})["isError"])

    def test_rank_cache_reuses_and_invalidates_on_catalog_change(self):
        catalog = {"one": {"name": "one", "description": "search invoices"},
                   "two": {"name": "two", "description": "other"}}
        mcp_deferred._RANK_CACHE.clear()
        with patch.object(mcp_deferred, "ranked_names", wraps=mcp_deferred.ranked_names) as rank:
            args = {"query": "invoices", "format": "structured"}
            first = mcp_deferred.search(catalog, args)
            self.assertEqual(first, mcp_deferred.search(catalog, args))
            self.assertEqual(rank.call_count, 1)
            catalog["two"]["description"] = "invoices"
            changed = json.loads(mcp_deferred.search(catalog, args)["content"][0]["text"])
            self.assertEqual(rank.call_count, 2)
            self.assertEqual(len(changed["tools"]), 2)
        self.assertNotIn("invoices", repr(list(mcp_deferred._RANK_CACHE.keys())))

    def test_argument_paths_follow_local_references_and_report_unknowns(self):
        catalog = {
            "lookup": {"name": "lookup", "inputSchema": {
                "$defs": {"filter/type": {"properties": {"invoiceId": {"type": "string"}}}},
                "properties": {"filter": {"$ref": "#/$defs/filter~1type"}},
            }},
            "remote": {"name": "remote", "inputSchema": {"$ref": "https://example.test/schema"}},
        }
        result = mcp_deferred.search(catalog, {"format": "structured", "argument": "invoiceId"})
        page = json.loads(result["content"][0]["text"])
        self.assertEqual([row["name"] for row in page["tools"]], ["lookup"])
        self.assertIn("filter.invoiceId", page["tools"][0]["arguments"])
        self.assertTrue(page["argumentScanTruncated"])

        cyclic = {"name": "cycle", "inputSchema": {"$ref": "#/$defs/a", "$defs": {"a": {"$ref": "#/$defs/a"}}}}
        self.assertTrue(mcp_deferred._argument_paths(cyclic)[1])

    def test_hydration_preserves_complete_dialect_and_literals(self):
        instruction = "Required calling convention: retain all arguments. " * 200
        tool = {
            "name": "special_tool", "description": instruction,
            "annotations": {"readOnlyHint": False, "custom": [None, True, 0]},
            "inputSchema": {
                "$schema": "https://example.test/custom-dialect", "$id": "urn:example",
                "$defs": {"value": {"enum": [None, False, 0, "", {"nested": [1, 2]}]}},
                "properties": {"x": {"$ref": "#/$defs/value", "default": False,
                                      "examples": ["é", {"critical": instruction}]}},
                "unevaluatedProperties": False,
            },
            "outputSchema": {"type": "object", "description": instruction},
            "_meta": {"vendor": {"extension": "keep"}},
        }
        catalog = {"special_tool": tool, "other": {"name": "other"}}
        for args in ({"tool": "special_tool"}, {"query": "special_tool"}):
            with self.subTest(args=args):
                result = mcp_deferred.search(catalog, args)
                self.assertEqual(json.loads(result["content"][0]["text"]), tool)
        result = mcp_deferred.search(catalog, {"tools": ["special_tool", "missing"]})
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload, {"tools": [tool], "missing": ["missing"]})

    def test_nested_schema_search_and_lossless_hydration(self):
        tool = {"name": "find_record", "description": "Look up a record", "inputSchema": {"$schema": "custom", "properties": {"filter": {"oneOf": [{"properties": {"invoiceNumber": {"description": "Unique billing identifier", "type": "string", "default": "A"}}}]}}}, "annotations": {"readOnlyHint": True}}
        catalog = {"find_record": tool, "delete_record": {"name": "delete_record", "description": "Delete records"}}
        ranked = mcp_deferred.ranked_names({k: v["description"] for k, v in catalog.items()}, "invoice number", catalog=catalog)
        self.assertEqual(ranked[0], "find_record")
        self.assertEqual(json.loads(mcp_deferred.search(catalog, {"tool": "find_record"})["content"][0]["text"]), tool)
        page = json.loads(mcp_deferred.search(catalog, {"query": "", "format": "structured", "limit": 1})["content"][0]["text"])
        self.assertEqual(page["nextOffset"], 1)
        self.assertEqual(page["tools"][0]["name"], "delete_record")
        self.assertNotIn("inputSchema", page["tools"][0])

    def test_search_bounds_and_miss_discovery(self):
        catalog = {"read": {"name": "read", "description": "Read"}}
        self.assertTrue(mcp_deferred.search(catalog, {"limit": -1})["isError"])
        self.assertTrue(mcp_deferred.search(catalog, {"query": []})["isError"])
        self.assertIn("empty query", mcp_deferred.search(catalog, {"query": "unmatched"})["content"][0]["text"])

    def test_invalid_or_unresolved_projection_falls_back_intact(self):
        result = mcp_deferred.content(json.dumps({"id": 1, "detail": "large " * 100}))
        for pointers in (["/id", "bad"], ["/id", "/missing"], ["/id", 7], []):
            with self.subTest(pointers=pointers):
                self.assertIs(mcp_deferred.select_result(result, pointers), result)

    def test_projection_keeps_independent_boolean_and_numeric_content(self):
        result = {"content": [{"type": "text", "text": json.dumps({"id": 1, "detail": "x" * 300})}],
                  "structuredContent": {"id": True, "detail": "x" * 300}}
        self.assertIs(mcp_deferred.select_result(result, "/id"), result)

    def test_structured_filters_paths_and_changed_catalog(self):
        catalog = {
            "read_invoice": {"name": "read_invoice", "description": "Read invoices",
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
                "inputSchema": {"properties": {"filter": {"properties": {"invoiceNumber": {"type": "string"}}}}}},
            "delete_invoice": {"name": "delete_invoice", "description": "Remove invoice",
                "annotations": {"readOnlyHint": False, "destructiveHint": True}},
            "unknown": {"name": "unknown", "description": "Invoice tool"},
        }
        def page(args):
            return json.loads(mcp_deferred.search(catalog, args)["content"][0]["text"])
        first = page({"format": "structured", "limit": 1})
        self.assertEqual(first["nextOffset"], 1)
        generation = first["generation"]
        result = page({"format": "structured", "readOnly": True, "argument": "invoiceNumber"})
        self.assertEqual([row["name"] for row in result["tools"]], ["read_invoice"])
        self.assertIn("filter.invoiceNumber", result["tools"][0]["arguments"])
        result = page({"format": "structured", "query": "delete_invoice", "destructive": True})
        self.assertEqual(result["tools"][0]["name"], "delete_invoice")
        catalog["unknown"]["annotations"] = {"readOnlyHint": True}
        self.assertTrue(mcp_deferred.search(catalog, {"format": "structured", "offset": 1, "generation": generation})["isError"])

    def test_batch_validation_and_bounded_paths(self):
        catalog = {"a": {"name": "a", "inputSchema": {"properties": {str(i): {"type": "string"} for i in range(200)}}}}
        self.assertTrue(mcp_deferred.search(catalog, {"tools": ["a"] * 9})["isError"])
        self.assertTrue(mcp_deferred.search(catalog, {"tools": ["a", 42]})["isError"])
        page = json.loads(mcp_deferred.search(catalog, {"format": "structured"})["content"][0]["text"])
        self.assertEqual(len(page["tools"][0]["arguments"]), 32)
        self.assertTrue(page["tools"][0]["argumentsTruncated"])

    def test_labeled_retrieval_and_read_only_filter(self):
        catalog = {
            "github_find_issue": {"name": "github_find_issue", "description": "Search repository tickets", "annotations": {"readOnlyHint": True}},
            "github_delete_issue": {"name": "github_delete_issue", "description": "Delete a repository issue", "annotations": {"readOnlyHint": False, "destructiveHint": True}},
            "billing_get_invoice": {"name": "billing_get_invoice", "description": "Retrieve billing records", "annotations": {"readOnlyHint": True}, "inputSchema": {"properties": {"filter": {"properties": {"invoiceId": {"description": "Invoice identifier"}}}}}},
            "billing_update_invoice": {"name": "billing_update_invoice", "description": "Edit an invoice", "annotations": {"readOnlyHint": False}},
        }
        for query, expected in (("find repo ticket", "github_find_issue"), ("fetch invoice identifier", "billing_get_invoice")):
            result = mcp_deferred.search(catalog, {"query": query, "readOnly": True, "format": "structured"})
            rows = json.loads(result["content"][0]["text"])["tools"]
            self.assertEqual(rows[0]["name"], expected)
            self.assertTrue(all(catalog[row["name"]]["annotations"]["readOnlyHint"] is True for row in rows))
        # An annotation is a catalog claim, not an authorization decision.
        hydrated = json.loads(mcp_deferred.search(catalog, {"tool": "github_delete_issue"})["content"][0]["text"])
        self.assertTrue(hydrated["annotations"]["destructiveHint"])
