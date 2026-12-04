"""OS filesystem/network confinement via terser-confine; skipped where it cannot be proven."""
import os
import socket
import sys
import tempfile
import unittest

from runtime import code_sandbox as sbx

CAPS = sbx.detect()
CONFINE = CAPS.get("confine", {})


class ConfinementTests(unittest.TestCase):
    def test_capability_is_only_claimed_when_probe_proved_it(self):
        enf = CAPS["enforcement"]
        if CONFINE.get("available"):
            self.assertTrue(enf["filesystem"].startswith("enforced"))
            self.assertTrue(enf["network"].startswith("enforced"))
        elif CAPS["backend"] != "none":
            self.assertEqual(enf["filesystem"], "not-enforced")
            self.assertTrue(CONFINE.get("reason"))

    def test_unrequested_run_does_not_claim_confinement(self):
        r = sbx.run([sys.executable, "-c", "pass"], cwd=os.getcwd(), limits=sbx.SandboxLimits(wall_seconds=20, cpu_seconds=20))
        self.assertEqual(r.enforcement["filesystem"], "not-enforced")
        self.assertFalse(r.fully_confined)

    def test_missing_helper_fails_closed(self):
        old = dict(sbx._DETECT or {})
        try:
            sbx._DETECT = {**sbx.detect(), "enforcement": {**CAPS["enforcement"], "filesystem": "not-enforced"}}
            with self.assertRaises(sbx.SandboxUnavailable):
                sbx.run([sys.executable, "-c", "pass"], cwd=os.getcwd(), require_confinement=True)
        finally:
            sbx._DETECT = old or None


@unittest.skipUnless(CONFINE.get("available"), "OS confinement not available/proven on this host")
class AdversarialTests(unittest.TestCase):
    def run_py(self, code, **kw):
        lim = sbx.SandboxLimits(wall_seconds=60, cpu_seconds=60)
        return sbx.run([sys.executable, "-I", "-c", code], cwd=os.getcwd(), require_confinement=True, limits=lim, **kw)

    def test_reports_fully_confined(self):
        r = self.run_py("print('ok')")
        self.assertEqual(r.stdout.strip(), b"ok")
        self.assertTrue(r.fully_confined, r.stderr)

    def test_cannot_read_or_write_outside_grants(self):
        with tempfile.TemporaryDirectory() as d:
            secret = os.path.join(d, "secret.txt")
            with open(secret, "w") as fh:
                fh.write("topsecret")
            code = (f"import sys\nfor mode in ('r','w'):\n"
                    f"    try: open({secret!r}+('' if mode=='r' else '.new'), mode).read() if mode=='r' else open({secret!r}+'.new','w').write('x'); print('LEAK',mode)\n"
                    f"    except OSError: print('denied',mode)\n")
            r = self.run_py(code)
            self.assertEqual(r.stdout.split(), [b"denied", b"r", b"denied", b"w"], r.stderr)
            self.assertFalse(os.path.exists(secret + ".new"))

    def test_cannot_reach_loopback_or_network(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        try:
            code = ("import socket\ns=socket.socket(); s.settimeout(2)\n"
                    f"try: s.connect(('127.0.0.1',{srv.getsockname()[1]})); print('LEAK')\n"
                    "except OSError: print('denied')\n")
            self.assertEqual(self.run_py(code).stdout.strip(), b"denied")
        finally:
            srv.close()

    def test_scratch_is_writable_and_env_secrets_absent(self):
        os.environ["TERSER_TEST_SECRET_TOKEN"] = "hunter2"
        try:
            r = self.run_py("import os,tempfile\nopen(os.path.join(tempfile.gettempdir(),'a'),'w').write('1')\n"
                            "print(os.environ.get('TERSER_TEST_SECRET_TOKEN'))")
        finally:
            del os.environ["TERSER_TEST_SECRET_TOKEN"]
        self.assertEqual(r.stdout.strip(), b"None", r.stderr)

    def test_resource_cap_and_cancel_still_apply(self):
        r = sbx.run([sys.executable, "-I", "-c", "while True: pass"], cwd=os.getcwd(), require_confinement=True,
                    limits=sbx.SandboxLimits(wall_seconds=2, cpu_seconds=60))
        self.assertEqual(r.killed_reason, "timeout")

    def test_brokered_program_is_confined_but_reaches_tools(self):
        from runtime import mcp_broker
        b = mcp_broker.Broker(lambda s, t, a: {"structuredContent": 7}, annotations=lambda s, t: {"readOnlyHint": True},
                              authorize=lambda s, t, a, n: True)
        code = "\n".join(["print(call('s', 't'))", "try:", "    open(%r).read(); print('LEAK')" % os.path.abspath(__file__),
                          "except OSError:", "    print('denied')"])
        res = sbx.run_brokered(code, b, cwd=os.getcwd(), limits=sbx.SandboxLimits(wall_seconds=60, cpu_seconds=60))
        self.assertIn("denied", res["program_stdout"], res)
        self.assertNotIn("LEAK", res["program_stdout"])
        self.assertTrue(res["isolation"]["fully_confined"])


if __name__ == "__main__":
    unittest.main()
