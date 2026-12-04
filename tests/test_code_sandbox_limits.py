import os
import sys
import threading
import time
import unittest

from runtime import code_sandbox as sbx
from runtime import mcp_broker

PY = [sys.executable, "-I", "-X", "utf8", "-c"]
CAPS = sbx.detect()
HAVE = CAPS["backend"] != "none"


def run(code, **kw):
    kw.setdefault("cwd", os.getcwd())
    limits = kw.pop("limits", sbx.SandboxLimits(wall_seconds=10, cpu_seconds=10))
    return sbx.run(PY + [code], limits=limits, **kw)


class DetectTests(unittest.TestCase):
    def test_honest_reporting(self):
        # A capability (CAPS) is not a claim about a run: an unconfined run reports not-enforced.
        enf = sbx.run(PY + ["pass"], cwd=os.getcwd()).enforcement
        self.assertEqual(enf["filesystem"], "not-enforced")
        if sys.platform == "win32":
            self.assertEqual(enf["network"], "not-enforced")
        r = sbx.SandboxResult(0, b"", b"", "isolated", None, enf)
        self.assertFalse(r.fully_confined)
        self.assertIn("NOT confined", r.label())
        self.assertIn("NOT sandboxed", sbx.SandboxResult(0, b"", b"", "trusted-local", None, enf).label())

    def test_fail_closed_when_confinement_required(self):
        if not HAVE:
            self.skipTest("no backend")
        orig = sbx._DETECT
        caps = sbx.detect()
        sbx._DETECT = {**caps, "enforcement": {**caps["enforcement"], "filesystem": "not-enforced", "network": "not-enforced"}}
        try:
            with self.assertRaises(sbx.SandboxUnavailable):
                run("pass", require_confinement=True)
        finally:
            sbx._DETECT = orig

    def test_fail_closed_without_backend(self):
        orig = sbx._DETECT
        sbx._DETECT = {"platform": "x", "backend": "none", "reason": "test", "enforcement": dict(CAPS["enforcement"])}
        try:
            with self.assertRaises(sbx.SandboxUnavailable):
                run("print(1)")
            self.assertEqual(run("print(1)", mode="trusted-local").stdout.strip(), b"1")
            self.assertFalse(run("pass", mode="trusted-local").sandboxed)
        finally:
            sbx._DETECT = orig

    def test_bad_mode(self):
        with self.assertRaises(ValueError):
            run("pass", mode="yolo")


class EnvTests(unittest.TestCase):
    def test_scrub_env_unit(self):
        env = {"PATH": "p", "OPENAI_API_KEY": "k", "MY_SECRET": "s", "GITHUB_TOKEN": "t", "LANG": "C",
               "AWS_REGION": "r", "CUSTOM": "c", "SESSION_ID": "x"}
        out = sbx.scrub_env(env, allow=("CUSTOM",), home="H")
        self.assertEqual(set(out), {"PATH", "LANG", "CUSTOM", "HOME", "USERPROFILE"})

    @unittest.skipUnless(HAVE, "no isolation backend")
    def test_child_does_not_see_secrets(self):
        os.environ["TERSER_TEST_API_KEY"] = "leak-me"
        try:
            r = run("import os;print(sorted(k for k in os.environ if 'KEY' in k or 'TOKEN' in k), os.environ.get('HOME')!=None)",
                    env=dict(os.environ))
        finally:
            del os.environ["TERSER_TEST_API_KEY"]
        self.assertNotIn(b"TERSER_TEST_API_KEY", r.stdout)
        self.assertNotIn(b"leak-me", r.stdout + r.stderr)
        self.assertEqual(r.enforcement["secret_env"], "enforced:scrubbed-allowlist")


@unittest.skipUnless(HAVE, "no isolation backend")
class LimitTests(unittest.TestCase):
    def test_normal_run(self):
        r = run("print('ok')")
        self.assertEqual((r.returncode, r.stdout.strip(), r.killed_reason), (0, b"ok", None))
        self.assertFalse(r.sandboxed)  # resource-limited only; never called a sandbox without confinement
        self.assertEqual(r.mode, "isolated")

    def test_wall_timeout_kills(self):
        t0 = time.monotonic()
        r = run("import time;time.sleep(30)", limits=sbx.SandboxLimits(wall_seconds=0.5))
        self.assertEqual(r.killed_reason, "timeout")
        self.assertLess(time.monotonic() - t0, 8)

    def test_output_flood_is_capped(self):
        r = run("import sys\nwhile True: sys.stdout.write('x'*70000)",
                limits=sbx.SandboxLimits(wall_seconds=10, output_bytes=100_000))
        self.assertEqual(r.killed_reason, "output_limit")
        self.assertLessEqual(len(r.stdout), 100_000)
        self.assertTrue(r.output_truncated)

    def test_memory_exhaustion_blocked(self):
        r = run("b = bytearray(900*1024*1024); b[:] = b'a'*len(b); print('ALLOCATED')",
                limits=sbx.SandboxLimits(wall_seconds=15, memory_bytes=200 * 1024 * 1024))
        self.assertNotIn(b"ALLOCATED", r.stdout)
        self.assertNotEqual(r.returncode, 0)

    def test_cpu_spin_terminated(self):
        t0 = time.monotonic()
        r = run("while True: pass", limits=sbx.SandboxLimits(wall_seconds=20, cpu_seconds=1))
        self.assertLess(time.monotonic() - t0, 15)
        self.assertNotEqual(r.returncode, 0)

    @unittest.skipUnless(sys.platform == "win32", "ActiveProcessLimit is Windows-only here")
    def test_process_explosion_bounded(self):
        code = ("import subprocess,sys\nn=0\nps=[]\n"
                "for _ in range(12):\n"
                "    try: ps.append(subprocess.Popen([sys.executable,'-c','import time;time.sleep(5)'])); n+=1\n"
                "    except OSError: break\n"
                "print('SPAWNED',n)\n[p.kill() for p in ps]")
        r = run(code, limits=sbx.SandboxLimits(wall_seconds=20, max_processes=3))
        spawned = int(r.stdout.split(b"SPAWNED")[1].split()[0]) if b"SPAWNED" in r.stdout else 0
        self.assertLessEqual(spawned, 3)

    def test_cancellation(self):
        ev = threading.Event()
        threading.Timer(0.4, ev.set).start()
        t0 = time.monotonic()
        r = run("import time;time.sleep(30)", cancel=ev)
        self.assertEqual(r.killed_reason, "cancelled")
        self.assertLess(time.monotonic() - t0, 8)

    def test_descendants_killed_on_timeout(self):
        marker = os.path.join(os.environ.get("TEMP", "/tmp"), f"sbx-child-{os.getpid()}.txt")
        try:
            os.unlink(marker)
        except OSError:
            pass
        code = ("import subprocess,sys,time\n"
                f"subprocess.Popen([sys.executable,'-c',\"import time;time.sleep(3);open(r'{marker}','w').write('alive')\"])\n"
                "time.sleep(30)")
        run(code, limits=sbx.SandboxLimits(wall_seconds=0.8, max_processes=4))
        time.sleep(4)
        self.assertFalse(os.path.exists(marker), "descendant survived sandbox teardown")


@unittest.skipUnless(HAVE, "no isolation backend")
class BrokeredTests(unittest.TestCase):
    def broker(self, fake, **kw):
        ann = lambda s, t: {"readOnlyHint": t != "write"}
        auth = lambda s, t, a, n: bool(n and n.get("readOnlyHint"))
        return mcp_broker.Broker(fake, annotations=ann, authorize=auth, **kw)

    def test_program_reaches_tools_only_through_broker(self):
        seen = []
        def fake(server, tool, args):
            seen.append((server, tool))
            return {"structuredContent": {"n": 41}}
        code = ("v = call('s', 'read')\nprint('answer', v['n'] + 1)\n"
                "try:\n    call('s', 'write', {})\nexcept BrokerCallError as e:\n    print('blocked', e.error['code'])\n")
        res = sbx.run_brokered(code, self.broker(fake), cwd=os.getcwd(), require_confinement=False)
        self.assertIn("answer 42", res["program_stdout"])
        self.assertIn("blocked denied", res["program_stdout"])
        self.assertEqual(seen, [("s", "read")])
        self.assertEqual(res["calls"], 1)
        self.assertIn("NOT confined", res["isolation"]["label"])

    def test_brokered_fails_closed_by_default_without_confinement(self):
        if CAPS["enforcement"]["filesystem"].startswith("enforced"):
            self.skipTest("host confines filesystem")
        res = sbx.run_brokered("print(1)", self.broker(lambda s, t, a: 1), cwd=os.getcwd())
        self.assertFalse(res["ok"])
        self.assertIn("confinement", res["error"]["message"])

    def test_program_cancellation_via_broker(self):
        b = self.broker(lambda s, t, a: {"structuredContent": 1})
        threading.Timer(0.5, b.cancel).start()
        res = sbx.run_brokered("import time\ntime.sleep(30)", b, cwd=os.getcwd(), require_confinement=False)
        self.assertEqual(res["killed_reason"], "cancelled")


if __name__ == "__main__":
    unittest.main()
