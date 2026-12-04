import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from runtime import archive_batch as ab
from runtime import archive_excerpt as ex
from runtime import archive_recovery as rec
from runtime import context_sandbox as sb

PY = sys.executable


class ExcerptTests(unittest.TestCase):
    TEXT = "\n".join([f"line {i} filler" for i in range(60)] + ["ERROR: database timeout at db.connect", "warning: slow query"]
                       + [f"tail {i}" for i in range(20)])

    def test_keeps_signals_and_intent_in_source_order(self):
        r = ex.select_excerpt(self.TEXT.replace("line 30 filler", "line 30 needle_value"), command="grep needle_value", max_chars=900)
        self.assertIn("ERROR: database timeout", r["text"])
        self.assertIn("warning: slow query", r["text"])
        self.assertIn("needle_value", r["text"])
        lines = [int(l.split(":")[0][1:]) for l in r["text"].splitlines() if l.startswith("L")]
        self.assertEqual(lines, sorted(lines))

    def test_conservative_fallbacks(self):
        self.assertIsNone(ex.select_excerpt(self.TEXT, command=""))
        self.assertIsNone(ex.select_excerpt(self.TEXT, command="zzzqqq unmatched"))
        self.assertIsNone(ex.select_excerpt("", command="x"))
        errs = chr(10).join(f"ERROR number {i} filler" for i in range(50))
        self.assertIsNone(ex.select_excerpt(errs, command="filler", max_chars=300))  # cannot hold all signals

    def test_archive_failure_and_redaction(self):
        with tempfile.TemporaryDirectory() as t:
            env = {"TERSER_HOME": t}
            secret = "sk-" + "Zz9Yy8Xx7Ww6Vv5Uu4Tt3Ss2"
            out = ex.archive_with_excerpt(f"token {secret}\nneedle here\nERROR bad", command="find needle", env=env, session_id="s", workspace=t)
            self.assertNotIn(secret, str(out))
            self.assertIsNotNone(out["archive_id"])
            from unittest.mock import patch
            with patch("runtime.context_sandbox.store_output", return_value=None):
                self.assertEqual(ex.archive_with_excerpt("x", command="y", env=env)["fallback"], "archive_failed")


class RecoveryTests(unittest.TestCase):
    def test_detection_and_bypass(self):
        self.assertTrue(rec.is_recovery_command("terse expand abc123 --raw"))
        self.assertTrue(rec.is_recovery_command('bash -c "terse expand abc123 1 50"'))
        self.assertTrue(rec.is_recovery_command("rtk bypass terse query abc123 foo"))
        self.assertFalse(rec.is_recovery_command("terse doctor"))
        self.assertFalse(rec.is_recovery_command("git status"))
        self.assertTrue(rec.is_recovery_tool_call("mcp__x__order", {"action": "expand_sandbox"}))
        self.assertFalse(rec.is_recovery_tool_call("mcp__x__order", {"action": "code_search"}))
        self.assertTrue(rec.dedup_bypass_requested({"no_dedup": True}, env={"TERSER_HOME": tempfile.gettempdir()}))
        self.assertTrue(rec.dedup_bypass_requested(None, "cat f --fresh", env={"TERSER_HOME": tempfile.gettempdir()}))
        self.assertTrue(rec.dedup_bypass_requested(None, "", env={"TERSER_NO_DEDUP": "1"}))


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {"TERSER_HOME": str(Path(self.tmp.name) / "s")}

    def tearDown(self):
        self.tmp.cleanup()

    def run_batch(self, cmds, **kw):
        return ab.run_batch(cmds, workspace=self.tmp.name, session_id="b", env=self.env, allow_all=True, **kw)

    def test_status_provenance_query_and_no_shell(self):
        res = self.run_batch([[PY, "-c", "print('alpha needle'); print('secret=' + 'abcdefgh12345678')"],
                              [PY, "-c", "import sys; sys.exit(3)"], ["definitely-not-a-command-xyz"],
                              [PY, "-c", "print('$HOME;echo injected')"]], query="needle")
        st = [c["status"] for c in res["commands"]]
        self.assertEqual(st, ["ok", "nonzero_exit", "not_found", "ok"])
        self.assertEqual(res["commands"][1]["exit_code"], 3)
        self.assertTrue(res["commands"][0]["archived"])
        self.assertEqual(res["matches"][0]["index"], 0)
        full = sb.expand_output(res["commands"][0]["archive_id"], env=self.env)
        self.assertNotIn("abcdefgh12345678", full)
        shell = sb.expand_output(res["commands"][3]["archive_id"], env=self.env)
        self.assertIn("$HOME;echo injected", shell)

    def test_permission_denied_default_and_per_command(self):
        res = ab.run_batch([[PY, "-c", "print(1)"]], workspace=self.tmp.name, env=self.env)
        self.assertEqual(res["commands"][0]["status"], "denied")
        res = ab.run_batch([[PY, "-c", "print(1)"], ["whoami"]], workspace=self.tmp.name, env=self.env,
                           permission_check=lambda a: (a[0] == PY, "only python"))
        self.assertEqual([c["status"] for c in res["commands"]], ["ok", "denied"])

    def test_timeout_and_cancellation_and_output_cap(self):
        res = self.run_batch([[PY, "-c", "import time; time.sleep(30)"]], timeout=0.5)
        self.assertEqual(res["commands"][0]["status"], "timeout")
        ev = threading.Event()
        threading.Timer(0.4, ev.set).start()
        res = self.run_batch([[PY, "-c", "import time; time.sleep(30)"], [PY, "-c", "print(1)"]], cancel_event=ev)
        self.assertEqual([c["status"] for c in res["commands"]], ["cancelled", "cancelled"])
        res = self.run_batch([[PY, "-c", "print('x'*5000000)"]], max_output_bytes=4096)
        self.assertTrue(res["commands"][0]["output_truncated"])

    def test_invalid_inputs(self):
        self.assertIn("error", ab.run_batch([], workspace=self.tmp.name))
        res = self.run_batch([42])
        self.assertEqual(res["commands"][0]["status"], "error")


if __name__ == "__main__":
    unittest.main()
