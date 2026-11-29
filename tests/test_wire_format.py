"""Tests for #MUNCH/1, GCX1, TOON wire formats, and index_mcp wire format selection."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import index_mcp, smart_crusher, wire_format  # noqa: E402


class WireFormatTests(unittest.TestCase):
    def test_munch_interns_prefixes_and_roundtrips(self) -> None:
        rows = [
            {
                "id": f"pkg.mod.sub::handler_{i}",
                "file": f"src/deeply/nested/package/handler_{i}.py",
                "line": i * 10,
                "kind": "function",
            }
            for i in range(1, 15)
        ]
        payload = {"repo": "demo", "matches": rows}
        raw_json = json.dumps(payload, separators=(",", ":"))
        encoded = wire_format.encode_munch(payload, min_savings_ratio=0.15)
        self.assertTrue(encoded.startswith("#MUNCH/1\n"))
        self.assertIn("@0=src/deeply/nested/package/", encoded)
        self.assertIn("$0=pkg.mod.sub::", encoded)
        self.assertLess(len(encoded), int(len(raw_json) * 0.85))
        decoded = wire_format.decode_munch(encoded)
        self.assertEqual(decoded["repo"], "demo")
        self.assertEqual(len(decoded["matches"]), len(rows))
        self.assertEqual(decoded["matches"][0]["file"], rows[0]["file"])
        self.assertEqual(decoded["matches"][0]["id"], rows[0]["id"])

    def test_munch_gate_falls_back_when_savings_below_threshold(self) -> None:
        payload = {"repo": "x", "matches": [{"a": 1}, {"a": 2}]}
        encoded = wire_format.encode_munch(payload, min_savings_ratio=0.50)
        self.assertTrue(encoded.startswith("{"))

    def test_gcx1_roundtrip_and_escapes(self) -> None:
        rows = [{"name": "fn_a", "note": "line1\nline2\tcol"}, {"name": "fn_b", "note": "plain\\slash"}]
        gcx = wire_format.encode_gcx1("search_symbols", rows, meta={"repo": "r1"})
        self.assertTrue(gcx.startswith("GCX1 tool=search_symbols fields=name,note repo=r1"))
        dec = wire_format.decode_gcx1(gcx)
        self.assertEqual(dec["rows"][0]["note"], "line1\nline2\tcol")
        self.assertEqual(dec["rows"][1]["note"], "plain\\slash")

    def test_toon_lossless_tabular_encoding(self) -> None:
        rows = [{"id": i, "env": "production", "region": "us-east-1"} for i in range(1, 12)]
        toon = smart_crusher.encode_toon(rows)
        self.assertIsNotNone(toon)
        assert toon is not None
        self.assertTrue(toon.startswith("TOON:\n[#id,env,region\n"))
        self.assertLess(len(toon), len(json.dumps(rows, separators=(",", ":"))))

    def test_index_mcp_format_flag_routes_munch_gcx1_json(self) -> None:
        payload = {
            "repo": "demo",
            "matches": [
                {"id": f"src/very/long/module/path/sym_{i}", "start_line": i, "end_line": i + 2, "signature": "def f()"}
                for i in range(10)
            ],
        }
        as_munch = index_mcp.format_mcp_response("search_symbols", payload, fmt="munch")
        as_gcx1 = index_mcp.format_mcp_response("search_symbols", payload, fmt="gcx1")
        as_json = index_mcp.format_mcp_response("search_symbols", payload, fmt="json")
        self.assertTrue(as_munch.startswith("#MUNCH/1"))
        self.assertTrue(as_gcx1.startswith("GCX1 tool=search_symbols"))
        self.assertTrue(as_json.startswith("{"))


if __name__ == "__main__":
    unittest.main()
