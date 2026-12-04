"""Tests for scoped intermediate-value handles (P1 A7): creation, single use,
destination binding, expiry, revocation, cap, and argument resolution."""
from __future__ import annotations

import time
import unittest

from runtime import mcp_workflow as w


class HandleTests(unittest.TestCase):
    def setUp(self):
        with w._HANDLE_LOCK:
            w._HANDLES.clear()

    def test_create_resolve_single_use(self):
        hid = w.create_handle({"secret": "s3cr3t"})
        # Peek reveals metadata only, never the value.
        meta = w.peek_handle(hid)
        self.assertIn("expiresAt", meta)
        self.assertNotIn("secret", str(meta))
        value = w.resolve_handle(hid, dest_tool="upload")
        self.assertEqual(value, {"secret": "s3cr3t"})
        # Single use: second resolution fails.
        self.assertIsNone(w.resolve_handle(hid, dest_tool="upload"))

    def test_destination_binding_blocks_other_tools_after_first_use(self):
        # First use binds the destination; a different tool is refused even
        # within the same resolve (defensive: binding recorded before value).
        hid = w.create_handle([1, 2, 3])
        self.assertEqual(w.resolve_handle(hid, dest_tool="a"), [1, 2, 3])
        self.assertIsNone(w.resolve_handle(hid, dest_tool="b"))

    def test_expiry_and_sweep(self):
        hid = w.create_handle({"x": 1}, ttl=0.01)
        time.sleep(0.02)
        self.assertIsNone(w.resolve_handle(hid, dest_tool="a"))
        hid2 = w.create_handle({"y": 2}, ttl=0.01)
        time.sleep(0.02)
        self.assertEqual(w.sweep_handles(), 1)
        self.assertIsNone(w.peek_handle(hid2))

    def test_revocation(self):
        hid = w.create_handle("v")
        self.assertTrue(w.revoke_handle(hid))
        self.assertIsNone(w.resolve_handle(hid, dest_tool="a"))
        self.assertFalse(w.revoke_handle(hid))

    def test_cap_evicts_oldest(self):
        for i in range(w._MAX_HANDLES):
            w.create_handle(i)
        self.assertEqual(len(w._HANDLES), w._MAX_HANDLES)
        w.create_handle("new")
        self.assertEqual(len(w._HANDLES), w._MAX_HANDLES)
        self.assertIn("new", [h.value for h in w._HANDLES.values()])

    def test_handle_id_reveals_nothing_and_is_long_random(self):
        hid = w.create_handle("topsecret")
        self.assertEqual(len(hid), 32)
        self.assertNotIn("topsecret", hid)

    def test_resolve_arguments_consumes_handle_for_destination_tool(self):
        hid = w.create_handle({"token": "abc"})
        args = {"payload": {"$handle": hid}}
        resolved = w.resolve_arguments(args, [], {}, 0, dest_tool="upload")
        self.assertEqual(resolved["payload"], {"token": "abc"})
        # Consumed: a replay fails.
        self.assertIsNone(w.resolve_arguments(args, [], {}, 0, dest_tool="upload"))
        # Unknown handle fails closed.
        self.assertIsNone(w.resolve_arguments({"p": {"$handle": "nope"}}, [], {}, 0, dest_tool="t"))

    def test_validate_accepts_handle_refs_and_still_rejects_bad_from(self):
        spec = {"steps": [{"tool": "a", "arguments": {"p": {"$handle": "abc"}}}]}
        self.assertIsNone(w.validate(spec, catalog={"a": {}}))
        bad = {"steps": [{"tool": "a", "arguments": {"p": {"$from": 3}}}]}
        self.assertIsNotNone(w.validate(bad, catalog={"a": {}}))


if __name__ == "__main__":
    unittest.main()
