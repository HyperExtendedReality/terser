"""Regression tests for intent-shaped catalog ranking (P1 A4/A6):
read-oriented queries drop declared-destructive and write-named tools;
write-oriented queries drop declared read-only tools; mixed or verbless
queries leave ranking untouched."""
from __future__ import annotations

import json
import unittest

from runtime import mcp_deferred


def _catalog() -> dict[str, dict]:
    return {
        "issue_search": {"name": "issue_search", "description": "Find issues",
                         "annotations": {"readOnlyHint": True}},
        "issue_get": {"name": "issue_get", "description": "Show one issue",
                      "annotations": {"readOnlyHint": True}},
        "issue_delete": {"name": "issue_delete", "description": "Delete an issue",
                         "annotations": {"destructiveHint": True}},
        "invoice_create": {"name": "invoice_create", "description": "Create an invoice",
                            "annotations": {"readOnlyHint": False}},
        "invoice_search": {"name": "invoice_search", "description": "Find invoices",
                            "annotations": {"readOnlyHint": True}},
        "neutral_widget": {"name": "neutral_widget", "description": "Widget with issue context"},
    }


def _ranked(query: str) -> list[str]:
    cat = _catalog()
    return mcp_deferred.ranked_names(
        {k: v["description"] for k, v in cat.items()}, query, catalog=cat
    )


class IntentShapingTests(unittest.TestCase):
    def test_read_query_drops_destructive_and_write_named_tools(self):
        ranked = _ranked("show a specific issue")
        self.assertNotIn("issue_delete", ranked)
        self.assertIn("issue_get", ranked)

        ranked = _ranked("find invoices by number")
        self.assertNotIn("invoice_create", ranked)
        self.assertIn("invoice_search", ranked)

    def test_write_query_keeps_write_tools_and_drops_read_only(self):
        ranked = _ranked("create an invoice")
        self.assertEqual(ranked[0], "invoice_create")
        self.assertNotIn("invoice_search", ranked)

        ranked = _ranked("remove an issue")
        self.assertIn("issue_delete", ranked)
        self.assertNotIn("issue_search", ranked)

    def test_mixed_and_verbless_queries_unshaped(self):
        ranked = _ranked("find and delete old invoice")
        self.assertIn("issue_delete", ranked)
        self.assertIn("invoice_create", ranked)
        self.assertIn("invoice_search", ranked)
        ranked = _ranked("widget")
        self.assertIn("neutral_widget", ranked)

    def test_undeclared_tools_never_guessed_away(self):
        ranked = _ranked("issue widget")
        self.assertIn("neutral_widget", ranked)
        self.assertIn("issue_search", ranked)

    def test_structured_search_respects_shaping(self):
        cat = _catalog()
        mcp_deferred._RANK_CACHE.clear()
        res = mcp_deferred.search(cat, {"query": "find invoices", "format": "structured", "limit": 12})
        page = json.loads(res["content"][0]["text"])
        names = [row["name"] for row in page["tools"]]
        self.assertIn("invoice_search", names)
        self.assertNotIn("invoice_create", names)


if __name__ == "__main__":
    unittest.main()
