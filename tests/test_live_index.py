"""Live checkout and editor-buffer regression coverage."""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from runtime import index_live, index_mcp, index_queue


class LiveIndexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "checkout"
        self.root.mkdir()
        self.env = {"TERSER_INDEX_PATH": str(self.base / "index")}
        self.file = self.root / "one.py"
        self.file.write_text("def on_disk(): pass\n", encoding="utf-8")
        self.repo = index_mcp.index_folder(str(self.root), env=self.env)["repo"]

    def action(self, action, **args):
        return index_mcp.dispatch_action(action, {"repo": self.repo, **args}, env=self.env)

    def test_watch_reconciles_external_addition_and_deletion(self):
        folder = index_mcp.index_dir(self.env) / "dirty"
        lease = index_queue.enqueue(folder, self.repo, ())
        self.assertIsNotNone(lease)
        self.assertIsNone(index_queue.enqueue(folder, self.repo, ()))
        (self.root / "new.py").write_text("def external_edit(): pass\n", encoding="utf-8")
        self.file.unlink()
        results = []
        thread = threading.Thread(
            target=lambda: results.append(index_live.run_worker(
                self.repo, lease, env=self.env, interval=0.05, idle_timeout=0.5,
            )),
        )
        thread.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and self.action("index_status")["last_reconciliation"] != "ready":
            time.sleep(0.03)
        self.assertEqual(self.action("get_file_tree")["files"], ["new.py"])
        thread.join(3)
        self.assertEqual(results, [True])
        status = self.action("index_status")
        self.assertEqual(status["pending"], 0)
        self.assertIsNotNone(status["reconciled_at"])
        self.assertFalse(status["worker_running"])

    def test_versioned_overlay_shadows_disk_only_for_selected_session(self):
        scope = {"overlay_session": "editor", "file_path": "one.py"}
        content = "def unsaved_symbol(): pass\n"
        self.assertTrue(self.action("overlay_update", **scope, version=2, text=content)["active"])
        self.assertIn("error", self.action("overlay_update", **scope, version=1, text=""))
        result = self.action("get_file_outline", **scope)
        self.assertEqual(result["symbols"][0]["name"], "unsaved_symbol")
        self.assertEqual(self.action("get_file_outline", file_path="one.py")["symbols"][0]["name"], "on_disk")
        self.assertEqual(self.action("search_text", query="on_disk", overlay_session="editor")["matches"], [])
        hits = self.action("search_text", query="unsaved_symbol", overlay_session="editor")["matches"]
        self.assertEqual(hits[0]["file"], "one.py")
        self.assertEqual(self.action("search_text", query="unsaved_symbol", overlay_session="other")["matches"], [])
        self.assertFalse(self.action("overlay_clear", **scope, version=3)["active"])
        self.assertIn("error", self.action("overlay_update", **scope, version=2, text=content))
        self.assertEqual(self.file.read_text(encoding="utf-8"), "def on_disk(): pass\n")

    def test_overlay_checks_checkout_containment_and_supports_new_files(self):
        self.assertIn("error", self.action(
            "overlay_update", overlay_session="editor", file_path="../outside.py", version=1, text="hi",
        ))
        self.assertTrue(self.action(
            "overlay_update", overlay_session="editor", file_path="new.py", version=1, text="def from_buffer(): pass",
        )["active"])
        self.assertEqual(self.action("search_text", query="from_buffer", overlay_session="editor")["matches"][0]["file"], "new.py")
        self.assertFalse((self.root / "new.py").exists())

    def test_fork_is_independent_and_copies_version_tombstones(self):
        self.action("overlay_update", overlay_session="editor", file_path="one.py", version=3,
                    text="def before_fork(): pass")
        self.action("overlay_clear", overlay_session="editor", file_path="new.py", version=5)
        self.assertEqual(self.action("overlay_fork", overlay_session="editor", new_session="try")["buffers"], 1)
        self.assertIn("error", self.action("overlay_fork", overlay_session="editor", new_session="try"))
        self.action("overlay_update", overlay_session="editor", file_path="one.py", version=4,
                    text="def after_fork(): pass")
        self.assertEqual(self.action("get_file_outline", overlay_session="try",
                                     file_path="one.py")["symbols"][0]["name"], "before_fork")
        self.assertIn("error", self.action("overlay_update", overlay_session="try", file_path="new.py",
                                           version=4, text="def stale(): pass"))
        self.assertEqual(self.action("overlay_drop", overlay_session="try")["dropped"], 2)
        self.assertEqual(self.action("get_file_outline", overlay_session="editor",
                                     file_path="one.py")["symbols"][0]["name"], "after_fork")
