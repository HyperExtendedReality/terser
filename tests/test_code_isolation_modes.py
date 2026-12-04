import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runtime import code_mode, code_mode_helpers, edit_journal


class Crash(BaseException):
    pass


class ModeTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.ws = Path(self._t.name) / "ws"
        self.ws.mkdir()
        self.home = Path(self._t.name) / "home"
        p = mock.patch.dict(os.environ, {"TERSER_HOME": str(self.home)})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._t.cleanup)

    def act(self, action, **args):
        return code_mode.dispatch(action, {"cwd": str(self.ws), **args}, env=dict(os.environ))

    def test_default_run_is_labelled_trusted_local(self):
        res = self.act("run_script", code="print('hi')")
        self.assertEqual(res["isolation"]["mode"], "trusted-local")
        self.assertIn("NOT sandboxed", res["isolation"]["label"])

    def test_isolated_run_scrubs_secrets_and_is_honest(self):
        with mock.patch.dict(os.environ, {"TERSER_X_API_KEY": "leak-me"}):
            res = self.act("run_script", language="python", isolation="isolated",
                           code="import os\nprint('K' , os.environ.get('TERSER_X_API_KEY'))")
        if "error" in res:
            self.assertIn("failing closed", res["error"])
            return
        self.assertIn("K None", res["output"])
        self.assertNotIn("leak-me", str(res))
        self.assertFalse(res["isolation"]["fully_confined"])
        self.assertIn("NOT confined", res["isolation"]["label"])

    def test_isolated_refuses_apply_and_bad_mode(self):
        self.assertIn("dry run", self.act("run_script", code="pass", isolation="isolated", apply=True)["error"])
        self.assertIn("isolation must be", self.act("run_script", code="pass", isolation="yolo")["error"])

    def test_crash_mid_code_edit_is_recoverable(self):
        a, b = self.ws / "a.py", self.ws / "b.py"
        a.write_bytes(b"x = 1\n")
        b.write_bytes(b"y = 1\n")
        real = code_mode_helpers._write_atomic

        def crash_on_b(p, text):
            if p.name == "b.py":
                raise Crash()
            return real(p, text)
        with mock.patch.object(code_mode_helpers, "_write_atomic", side_effect=crash_on_b):
            with self.assertRaises(Crash):
                self.act("code_edit", apply=True, edits=[{"path": "a.py", "old": "1", "new": "2"},
                                                        {"path": "b.py", "old": "1", "new": "2"}])
        self.assertEqual(a.read_bytes(), b"x = 2\n")
        res = code_mode.code_edit_recover({"include_live": True}, env=dict(os.environ))
        self.assertEqual(res["reports"][0]["state"], "rolled_back")
        self.assertEqual((a.read_bytes(), b.read_bytes()), (b"x = 1\n", b"y = 1\n"))
        self.assertIn("No interrupted", code_mode.code_edit_recover({}, env=dict(os.environ))["code_edit_recover"])

    def test_cancel_marker_stops_batch_with_rollback(self):
        a, b = self.ws / "a.py", self.ws / "b.py"
        a.write_bytes(b"x = 1\n")
        b.write_bytes(b"y = 1\n")
        marker = Path(self._t.name) / "cancel"
        calls = {"n": 0}
        real = code_mode_helpers._write_atomic

        def write_then_cancel(p, text):
            real(p, text)
            marker.write_text("x")
        with mock.patch.object(code_mode_helpers, "_write_atomic", side_effect=write_then_cancel), \
                mock.patch.dict(os.environ, {"TERSER_CODE_MODE_CANCEL_FILE": str(marker)}):
            res = self.act("code_edit", apply=True, edits=[{"path": "a.py", "old": "1", "new": "2"},
                                                          {"path": "b.py", "old": "1", "new": "2"}])
        self.assertIn("cancelled", res["error"])
        self.assertEqual((a.read_bytes(), b.read_bytes()), (b"x = 1\n", b"y = 1\n"))


if __name__ == "__main__":
    unittest.main()
