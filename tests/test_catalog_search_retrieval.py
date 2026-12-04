"""Regression tests for P1 catalog-search retrieval: nested-schema and
annotation indexing, phrase/identifier matching, task synonyms, exact-name
lookup, structured discovery, and the miss->discover path."""
from __future__ import annotations

import json
import unittest

from runtime import mcp_deferred


def _catalog() -> dict[str, dict]:
    return {
        "deployGkeWorkload": {
            "name": "deployGkeWorkload",
            "description": "Ship a workload to the cluster",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workload": {
                        "type": "object",
                        "properties": {
                            "containerImage": {"type": "string", "description": "OCI artifact digest reference"},
                            "replicaCount": {"type": "integer", "description": "desired pod replicas"},
                        },
                    }
                },
            },
            "annotations": {"readOnlyHint": False, "title": "Deploy workload"},
        },
        "queryBillingLedger": {
            "name": "queryBillingLedger",
            "description": "Read billing ledger rows",
            "inputSchema": {
                "type": "object",
                "properties": {"invoiceNumber": {"type": "string"}},
            },
            "annotations": {"readOnlyHint": True},
        },
        "purgeLedger": {
            "name": "purgeLedger",
            "description": "Remove old ledger rows",
            "inputSchema": {"type": "object", "properties": {"olderThanDays": {"type": "integer"}}},
            "annotations": {"readOnlyHint": False, "destructiveHint": True},
        },
    }


class CatalogSearchRetrievalTests(unittest.TestCase):
    def _ranked(self, query: str) -> list[str]:
        cat = _catalog()
        return mcp_deferred.ranked_names(
            {k: v["description"] for k, v in cat.items()}, query, catalog=cat
        )

    def test_nested_schema_and_annotation_indexing(self):
        self.assertEqual(self._ranked("pod replicas")[0], "deployGkeWorkload")
        self.assertEqual(self._ranked("oci artifact")[0], "deployGkeWorkload")
        self.assertEqual(self._ranked("deploy workload")[0], "deployGkeWorkload")

    def test_identifier_and_phrase_matching(self):
        self.assertEqual(self._ranked("gke")[0], "deployGkeWorkload")
        self.assertEqual(self._ranked("queryBillingLedger")[0], "queryBillingLedger")

    def test_task_synonyms(self):
        self.assertEqual(self._ranked("rm old ledger rows")[0], "purgeLedger")

    def test_exact_name_lookup_retained(self):
        cat = _catalog()
        res = mcp_deferred.search(cat, {"tool": "purgeLedger"})
        self.assertEqual(json.loads(res["content"][0]["text"]), cat["purgeLedger"])

    def test_structured_discovery_and_annotation_projection(self):
        cat = _catalog()
        mcp_deferred._RANK_CACHE.clear()
        res = mcp_deferred.search(cat, {"query": "ledger", "format": "structured", "limit": 2})
        page = json.loads(res["content"][0]["text"])
        names = [row["name"] for row in page["tools"]]
        self.assertIn("queryBillingLedger", names)
        self.assertIn("purgeLedger", names)
        by_name = {row["name"]: row for row in page["tools"]}
        self.assertTrue(by_name["queryBillingLedger"]["annotations"]["readOnlyHint"])

        res = mcp_deferred.search(cat, {"query": "ledger", "format": "structured", "readOnly": True})
        page = json.loads(res["content"][0]["text"])
        self.assertTrue(page["tools"])
        self.assertTrue(all(row["annotations"]["readOnlyHint"] is True for row in page["tools"]))

        res = mcp_deferred.search(cat, {"query": "ledger", "format": "structured", "destructive": True})
        page = json.loads(res["content"][0]["text"])
        self.assertEqual([row["name"] for row in page["tools"]], ["purgeLedger"])

        res = mcp_deferred.search(cat, {"query": "ledger", "format": "structured", "argument": "invoiceNumber"})
        page = json.loads(res["content"][0]["text"])
        self.assertEqual([row["name"] for row in page["tools"]], ["queryBillingLedger"])

    def test_miss_shows_discovery_path(self):
        cat = _catalog()
        mcp_deferred._RANK_CACHE.clear()
        res = mcp_deferred.search(cat, {"query": "zzzznothing"})
        text = res["content"][0]["text"]
        self.assertIn("No matching tools", text)
        self.assertIn("empty query", text)

        mcp_deferred._RANK_CACHE.clear()
        res = mcp_deferred.search(cat, {"query": ""})
        for name in cat:
            self.assertIn(name, res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
