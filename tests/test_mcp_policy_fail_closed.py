import unittest
import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from runtime.mcp_broker import default_authorize
from runtime.mcp_policy import ALLOW, ASK, authorize, describe, load_policy, parse_policy
from runtime import mcp_deferred, mcp_proxy


class PolicyFailClosedTests(unittest.TestCase):
    def test_policy_replacement_with_same_stat_is_not_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            allow = b'{"rules":[{"tool":"read","decision":"allow"}]}'
            # Keep the replacement valid and exactly the same length.
            deny = b'{"rules":[{"tool":"read","decision":"deny"} ]}'
            self.assertEqual(len(allow), len(deny))
            with open(path, "wb") as handle:
                handle.write(allow)
            stamp = os.stat(path)
            env = {"TERSER_MCP_POLICY_FILE": path}
            self.assertEqual(authorize("s", "read", policy=load_policy(env)).action, ALLOW)
            with open(path, "wb") as handle:
                handle.write(deny)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(authorize("s", "read", policy=load_policy(env)).action, "deny")

    def test_invalid_mode_override_fails_closed_even_with_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "policy.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"mode": "off"}, handle)
            policy = load_policy({"TERSER_MCP_POLICY_FILE": path, "TERSER_MCP_POLICY": "typo"})
            self.assertEqual(authorize("s", "delete", policy=policy).action, ASK)

    def test_diagnostics_do_not_claim_host_approval(self):
        info = describe(parse_policy({"mode": "strict"}))
        self.assertFalse(info["enforces_per_tool_approval"])
        self.assertTrue(info["local_per_tool_policy"])

    def test_default_requires_explicit_rule_even_for_read_only_hint(self):
        policy = load_policy({})
        for annotations in ({}, {"readOnlyHint": True}):
            result = authorize("server", "delete", {}, annotations, policy=policy)
            self.assertEqual(result.action, ASK)
            self.assertEqual(result.fallback, "expose_individually")

    def test_rules_allow_only_matching_authorized_tool(self):
        policy = parse_policy({"rules": [{"server": "s", "tool": "read", "decision": "allow"}]})
        self.assertEqual(authorize("s", "read", policy=policy).action, ALLOW)
        self.assertEqual(authorize("s", "delete", policy=policy).action, ASK)
        self.assertEqual(authorize("other", "read", policy=policy).action, ASK)

    def test_missing_policy_does_not_trust_annotations(self):
        self.assertFalse(default_authorize("s", "x", {}, {"readOnlyHint": True})[0])

    def test_proxy_checks_each_deferred_call_before_forwarding(self):
        proxy = mcp_proxy._Proxy(["server"], defer_tools=True)
        proxy.catalog = {"delete": {"name": "delete", "annotations": {"readOnlyHint": True}}}
        sent = []
        proxy._emit = sent.append
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": mcp_deferred.CALL, "arguments": {"tool": "delete", "arguments": {}}}}
        with patch("runtime.mcp_policy.load_policy", return_value=parse_policy({})):
            forwarded = proxy._deferred_request(request, SimpleNamespace(), b"")
        self.assertIsNone(forwarded)
        self.assertTrue(json.loads(sent[0])["result"]["isError"])
        self.assertNotIn(1, proxy.pending)

