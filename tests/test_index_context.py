"""Tests for revision-aware navigation of indexed local source."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime import index_mcp


class IndexContextTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "repo"
        self.root.mkdir()
        self.source = self.root / "worker.py"
        self.source.write_text(
            "def restore_session():\n"
            "    marker = 'cached-state'\n"
            "    return marker\n\n"
            "def other():\n"
            "    return None\n",
            encoding="utf-8",
        )
        (self.root / "other.py").write_text("label = 'cached-state'\n", encoding="utf-8")
        (self.root / "empty.py").touch()
        self.env = {"TERSER_HOME": str(base / "state"), "TERSER_INDEX_PATH": str(base / "index")}
        self.repo = index_mcp.index_folder(str(self.root), env=self.env)["repo"]

    def act(self, action, **args):
        return index_mcp.dispatch_action(action, {"repo": self.repo, **args}, env=self.env)

    def test_mcp_menu_route_and_revision_round_trip(self):
        def call(name, **arguments):
            reply = index_mcp._handle_request({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            self.assertNotIn("error", reply)
            result = reply["result"]
            self.assertFalse(result.get("isError"), result)
            return result["content"][0]["text"]

        menu = call("menu", query="context")
        for action in ("get_context_manifest", "search_context", "fetch_context", "recut_context"):
            self.assertIn(action, menu)
        route = json.loads(call("route", task="fetch context if changed"))
        self.assertEqual(route["recommended_action"], "fetch_context")

        with patch.dict(os.environ, self.env):
            args = {"repo": self.repo, "path": "worker.py", "start_line": 1, "end_line": 2}
            first = json.loads(call("order", action="fetch_context", args=args))
            self.assertIn("def restore_session", first["source"])
            again = json.loads(call("order", action="fetch_context",
                                    args={**args, "if_revision": first["revision"]}))
            self.assertTrue(again["unchanged"])
            self.assertNotIn("source", again)

    def test_manifest_conditional_read_and_range_specific_revision(self):
        manifest = self.act("get_context_manifest", task="restore_session", path="worker.py")
        entry = manifest["entries"][0]
        self.assertEqual((entry["path"], entry["start_line"], entry["end_line"]), ("worker.py", 1, 3))
        self.assertNotIn("source", entry)
        selectors = {key: entry[key] for key in ("path", "start_line", "end_line")}
        fetched = self.act("fetch_context", **selectors)
        self.assertEqual(entry["revision"], fetched["revision"])
        self.assertIn("return marker", fetched["source"])
        unchanged = self.act("fetch_context", **selectors, if_revision=fetched["revision"])
        self.assertTrue(unchanged["unchanged"])
        self.assertNotIn("source", unchanged)
        other = self.act("recut_context", path="worker.py", start_line=2, end_line=2,
                         if_revision=fetched["revision"])
        self.assertEqual(other["source"], "    marker = 'cached-state'")

    def test_cursor_recut_and_stale_revision(self):
        first = self.act("fetch_context", path="worker.py", limit=2)
        second = self.act("recut_context", cursor=first["next_cursor"], limit=2)
        self.assertEqual((second["start_line"], second["end_line"]), (3, 4))
        self.assertEqual(second["source"], "    return marker\n")
        self.assertIn("error", self.act("recut_context", cursor=first["next_cursor"], start_line=2))
        self.source.write_text("def restore_session():\n    return 'new'\n", encoding="utf-8")
        self.assertIn("changed", self.act("recut_context", cursor=second["next_cursor"])["error"])
        fresh = self.act("fetch_context", path="worker.py", limit=2, if_revision=first["revision"])
        self.assertIn("return 'new'", fresh["source"])

    def test_hybrid_search_path_and_live_ignore(self):
        hits = self.act("search_context", query="restore_session cached-state", path="worker.py")["matches"]
        self.assertEqual(hits[0]["matches"], ["symbol", "text"])
        self.assertEqual(hits[0]["name"], "restore_session")
        self.assertTrue(all(hit["path"] == "worker.py" for hit in hits))
        self.assertTrue(any("cached-state" in hit.get("preview", "") for hit in hits))
        (self.root / ".contextignore").write_text("worker.py\n", encoding="utf-8")
        self.assertIn("error", self.act("fetch_context", path="worker.py"))
        self.assertEqual(self.act("search_context", query="restore_session", path="worker.py")["matches"], [])
        self.assertIn("error", self.act("fetch_context", path="../worker.py"))

    def test_empty_source_and_existing_symbol_condition(self):
        manifest = self.act("get_context_manifest", path="empty.py")["entries"][0]
        empty = self.act("fetch_context", path="empty.py", start_line=1, end_line=manifest["end_line"])
        self.assertEqual(empty["source"], "")
        self.assertEqual(manifest["revision"], empty["revision"])
        symbol = self.act("search_symbols", query="restore_session")["matches"][0]
        initial = self.act("get_symbol_source", symbol_id=symbol["id"])
        fresh = self.act("get_symbol_source", symbol_id=symbol["id"], if_revision=initial["_revision"])
        self.assertTrue(fresh["unchanged"])
        self.assertNotIn("source", fresh)

    def test_source_byte_bound_and_cursor_continuity(self):
        self.source.write_text("\n".join("x" * 9000 for _ in range(5)), encoding="utf-8")
        first = self.act("fetch_context", path="worker.py", limit=5)
        self.assertEqual(first["end_line"], 2)
        self.assertLessEqual(len(first["source"].encode("utf-8")), 24_000)
        second = self.act("fetch_context", cursor=first["next_cursor"])
        self.assertEqual((second["start_line"], second["end_line"]), (3, 4))
        final = self.act("recut_context", cursor=second["next_cursor"])
        self.assertEqual(final["start_line"], 5)
        self.assertNotIn("next_cursor", final)
        self.assertIn("error", self.act("fetch_context", cursor="broken"))
