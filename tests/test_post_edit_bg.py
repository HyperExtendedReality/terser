"""The detached tail of a native Edit/Write records the session event and queues the reindex."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from runtime import post_edit_bg  # noqa: E402


class PostEditBackground(unittest.TestCase):
    def test_records_one_event_per_path_and_queues_one_reindex(self):
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "TERSER_HOME": d}
            ws = str(Path(d) / "ws")
            Path(ws).mkdir()
            with mock.patch("runtime.context_sandbox.record_session_event") as rec, \
                    mock.patch("runtime.index_bridge.spawn_reindex_files") as reindex:
                post_edit_bg.run({"sid": "s1", "ws": ws, "paths": [f"{ws}/a.py", f"{ws}/b.py"]}, env)
            self.assertEqual([c.args[2:] for c in rec.call_args_list], [("edit", "a.py"), ("edit", "b.py")])
            reindex.assert_called_once()

    def test_reindex_switch_and_shadow_mode_are_honored(self):
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "TERSER_HOME": d, "TERSER_AUTO_REINDEX": "0", "TERSER_SHADOW": "1"}
            with mock.patch("runtime.context_sandbox.record_session_event") as rec, \
                    mock.patch("runtime.index_bridge.spawn_reindex_files") as reindex:
                post_edit_bg.run({"sid": "s1", "ws": d, "paths": [f"{d}/a.py"]}, env)
            rec.assert_not_called()
            reindex.assert_not_called()

    def test_bad_argument_is_ignored(self):
        self.assertEqual(post_edit_bg.main(["x", "not json"]), 0)
        self.assertEqual(post_edit_bg.main(["x"]), 0)


if __name__ == "__main__":
    unittest.main()
