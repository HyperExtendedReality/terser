import json
import unittest
from unittest import mock

from runtime import index_mcp


class RuntimeIdentityTests(unittest.TestCase):
    def request(self, method, params=None):
        return index_mcp._handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})["result"]

    def test_resource_available_without_mcp_apps_and_stable_across_clients(self):
        with mock.patch.object(index_mcp, "_mcp_apps_enabled", return_value=False):
            self.assertIn("resources", self.request("initialize")["capabilities"])
            self.assertIn(index_mcp._IDENTITY_URI, [r["uri"] for r in self.request("resources/list")["resources"]])
            def read():
                return json.loads(self.request("resources/read", {"uri": index_mcp._IDENTITY_URI})["contents"][0]["text"])
            first = read()
            self.assertEqual(first, read())
            self.assertEqual(set(first), {"schema_version", "product", "version", "transport", "instance_id", "started_at"})
            self.assertIsNone(first["started_at"])
            self.assertEqual(first["transport"], "stdio")

    def test_fork_changes_instance_id(self):
        old = index_mcp._runtime_identity()["instance_id"]
        with mock.patch.object(index_mcp.os, "getpid", return_value=index_mcp.os.getpid() + 1):
            self.assertNotEqual(old, index_mcp._runtime_identity()["instance_id"])
            self.assertEqual(index_mcp._runtime_identity(), index_mcp._runtime_identity())


if __name__ == "__main__":
    unittest.main()
