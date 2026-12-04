import json
import unittest

from runtime import mcp_deferred


class CatalogProjectionTests(unittest.TestCase):
    def test_projection_and_cursor_binding(self):
        catalog = {name: {"name": name, "description": "record", "annotations": {"readOnlyHint": True},
                          "inputSchema": {"properties": {"id": {"type": "string"}}}}
                   for name in ("first", "second")}
        args = {"format": "structured", "fields": ["annotations"], "limit": 1}
        first = json.loads(mcp_deferred.search(catalog, args)["content"][0]["text"])
        self.assertEqual(set(first["tools"][0]), {"name", "annotations"})
        next_args = {**args, "cursor": first["nextCursor"]}
        second = json.loads(mcp_deferred.search(catalog, next_args)["content"][0]["text"])
        self.assertNotEqual(first["tools"][0]["name"], second["tools"][0]["name"])
        self.assertTrue(mcp_deferred.search(catalog, {**next_args, "fields": []})["isError"])
        for invalid in (["bad"], ["annotations", "annotations"], "description"):
            self.assertTrue(mcp_deferred.search(catalog, {**args, "fields": invalid})["isError"])
        self.assertTrue(mcp_deferred.search(catalog, {"fields": []})["isError"])


if __name__ == "__main__":
    unittest.main()
