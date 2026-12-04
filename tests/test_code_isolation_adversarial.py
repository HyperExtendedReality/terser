"""Adversarial checks for the OS-enforced isolation backend (resource limits, honest labels, fail-closed)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runtime import code_mode, code_sandbox as sbx

PY = [sys.executable, "-I", "-X", "utf8", "-c"]
CAPS = sbx.detect()
HAVE = CAPS["backend"] != "none"


def run(code, **kw):
    kw.setdefault("cwd", os.getcwd())
    kw.setdefault("limits", sbx.SandboxLimits(wall_seconds=10, cpu_seconds=10))
    return sbx.run(PY + [code], **kw)


@unittest.skipUnless(HAVE, "no limiting backend")
class BackendAdversarial(unittest.TestCase):
    def test_child_cannot_break_away_from_job(self):
        if sys.platform != "win32":
            self.skipTest("job-object breakaway is Windows specific")
        code = (
            "import subprocess,sys\n"
            "try:\n"
            "    p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],creationflags=0x01000000)\n"  # CREATE_BREAKAWAY_FROM_JOB
            "    print('SPAWNED',p.pid,flush=True)\n"
            "    p.wait()\n"
            "except OSError as e:\n"
            "    print('DENIED',flush=True)\n"
        )
        r = run(code, limits=sbx.SandboxLimits(wall_seconds=3, cpu_seconds=10))
        self.assertTrue(b"DENIED" in r.stdout or r.killed_reason == "timeout")
        if b"SPAWNED" in r.stdout:
            pid = int(r.stdout.split()[1])
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            alive = False
            if h:
                code_ = ctypes.c_ulong()
                ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code_))
                alive = code_.value == 259
                ctypes.windll.kernel32.CloseHandle(h)
            self.assertFalse(alive, "descendant survived job termination")

    def test_secrets_and_terser_env_not_inherited(self):
        env = {"PATH": os.environ.get("PATH", ""), "GITHUB_TOKEN": "t0k", "AWS_SECRET_ACCESS_KEY": "s3c",
               "TERSER_HOME": "/x", "MY_PASSWORD": "pw", "OK_VAR": "fine"}
        r = run("import os;print(sorted(k for k in os.environ if k in ('GITHUB_TOKEN','AWS_SECRET_ACCESS_KEY','MY_PASSWORD','TERSER_HOME')))", env=env)
        self.assertEqual(r.stdout.strip(), b"[]")

    def test_unterminated_flood_is_bounded(self):
        r = run("import sys\nwhile True: sys.stdout.write('A'*100000); sys.stdout.flush()",
                limits=sbx.SandboxLimits(wall_seconds=10, cpu_seconds=10, output_bytes=50_000))
        self.assertEqual(r.killed_reason, "output_limit")
        self.assertLessEqual(len(r.stdout), 50_000)

    def test_stdin_is_closed_not_inherited(self):
        r = run("import sys;print(repr(sys.stdin.read()))")
        self.assertEqual(r.stdout.strip(), b"''")

    def test_file_size_limit_posix(self):
        if os.name != "posix":
            self.skipTest("RLIMIT_FSIZE is POSIX only")
        with tempfile.TemporaryDirectory() as d:
            r = run("open('big','wb').write(b'x'*5_000_000)", cwd=d,
                    limits=sbx.SandboxLimits(wall_seconds=10, cpu_seconds=10, file_size_bytes=1_000_000))
            self.assertNotEqual(r.returncode, 0)

    def test_enforcement_table_never_overclaims(self):
        r = run("pass")  # unconfined run: must not claim what the host could do but this run did not
        self.assertFalse(r.enforcement["filesystem"].startswith("enforced"))
        self.assertFalse(r.fully_confined)
        self.assertFalse(r.sandboxed)
        self.assertNotIn("sandbox boundary", r.label())

    def test_cancel_kills_whole_tree_quickly(self):
        import threading, time
        ev = threading.Event()
        threading.Timer(0.5, ev.set).start()
        t = time.monotonic()
        r = run("import subprocess,sys,time\nsubprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\ntime.sleep(60)", cancel=ev,
                limits=sbx.SandboxLimits(wall_seconds=30, cpu_seconds=30))
        self.assertEqual(r.killed_reason, "cancelled")
        self.assertLess(time.monotonic() - t, 10)


class RunScriptFailClosed(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.ws = Path(self._t.name) / "ws"
        self.ws.mkdir()
        p = mock.patch.dict(os.environ, {"TERSER_HOME": str(Path(self._t.name) / "home")})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._t.cleanup)

    def act(self, **args):
        return code_mode.dispatch("run_script", {"cwd": str(self.ws), "isolation": "isolated", **args}, env=dict(os.environ))

    def test_require_confinement_refuses_when_not_enforceable(self):
        res = self.act(code="open('marker.txt','w').write('x')", require_confinement=True)
        enf = CAPS["enforcement"]
        if enf["filesystem"].startswith("enforced") and enf["network"].startswith("enforced"):
            self.skipTest("host enforces confinement")
        self.assertIn("failing closed", res["error"])
        self.assertFalse((self.ws / "marker.txt").exists(), "script must not run when confinement is required but unavailable")

    def test_no_backend_fails_closed_without_running(self):
        orig = sbx._DETECT
        sbx._DETECT = {"platform": "x", "backend": "none", "reason": "test", "enforcement": dict(CAPS["enforcement"])}
        try:
            res = self.act(code="open('marker2.txt','w').write('x')")
        finally:
            sbx._DETECT = orig
        self.assertIn("failing closed", res["error"])
        self.assertFalse((self.ws / "marker2.txt").exists())

    def test_output_is_capped_and_labelled(self):
        if not HAVE:
            self.skipTest("no backend")
        res = self.act(code="import sys\nfor _ in range(200):\n    sys.stdout.write('z'*20000)", timeout=20)
        self.assertFalse(res["isolation"]["fully_confined"])
        self.assertIn("NOT confined", res["isolation"]["label"])


if __name__ == "__main__":
    unittest.main()
