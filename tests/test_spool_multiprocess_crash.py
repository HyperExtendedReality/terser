import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from runtime import context_sandbox as sb

ROOT = str(Path(__file__).resolve().parents[1])

WRITER = """
import sys, time
sys.path.insert(0, {root!r})
from runtime import context_sandbox as sb
from runtime.sqlite_store import spool_write
env = {{"TERSER_HOME": sys.argv[1]}}
who = sys.argv[2]
sdir = sb._sandbox_spool_dir(env)
for i in range(10):
    spool_write(sdir, {{"op": "event", "eid": f"{{who}}-{{i}}", "sid": "s", "ws": "w", "kind": "edit",
                       "sum": "same text", "ts": time.time()}})
"""

CRASHER = """
import os, sys
sys.path.insert(0, {root!r})
from contextlib import closing
from runtime import context_sandbox as sb
env = {{"TERSER_HOME": sys.argv[1]}}
orig = sb._write_event_conn
n = [0]
def crash_after_commit(*a, **k):
    orig(*a, **k)
    n[0] += 1
    if n[0] == 3:
        os._exit(7)  # hard kill after the commit but before the claim is removed
sb._write_event_conn = crash_after_commit
with closing(sb._connect(env)) as conn:
    sb._drain_sandbox_spool(conn, env)
"""


def run(code, *args):
    return subprocess.run([sys.executable, "-c", code.format(root=ROOT), *args], capture_output=True, timeout=120)


class SpoolMultiProcessCrashTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = str(Path(self.tmp.name) / "state")
        self.env = {"TERSER_HOME": self.home}
        self.sdir = sb._sandbox_spool_dir(self.env)

    def test_concurrent_writers_then_crashed_drainer_then_recovery_is_exactly_once(self):
        writers = [subprocess.Popen([sys.executable, "-c", WRITER.format(root=ROOT), self.home, f"w{n}"])
                   for n in range(3)]
        for proc in writers:
            self.assertEqual(proc.wait(timeout=120), 0)
        self.assertEqual(len(list(self.sdir.glob("*.json"))), 30)

        crashed = run(CRASHER, self.home)
        self.assertEqual(crashed.returncode, 7)
        claims = list(self.sdir.glob("*.claim"))
        self.assertEqual(len(claims), 1)  # the committed-but-unacknowledged item
        stale = time.time() - 120
        os.utime(claims[0], (stale, stale))

        with closing(sb._connect(self.env)) as conn:
            while sb._drain_sandbox_spool(conn, self.env):
                pass
            total = conn.execute("SELECT COUNT(*) FROM session_events").fetchone()[0]
            applied = conn.execute("SELECT COUNT(*) FROM spool_applied").fetchone()[0]
        # 30 distinct durable event ids with identical text: none lost, none duplicated by replay.
        self.assertEqual(total, 30)
        self.assertEqual(applied, 30)
        self.assertFalse(list(self.sdir.glob("*.json")) or list(self.sdir.glob("*.claim")))

    def test_two_concurrent_drainers_do_not_double_apply(self):
        sub = subprocess.Popen([sys.executable, "-c", WRITER.format(root=ROOT), self.home, "w"])
        self.assertEqual(sub.wait(timeout=120), 0)
        drainer = ("import sys\nsys.path.insert(0, %r)\nfrom contextlib import closing\n"
                   "from runtime import context_sandbox as sb\nenv={'TERSER_HOME': sys.argv[1]}\n"
                   "with closing(sb._connect(env)) as c:\n    while sb._drain_sandbox_spool(c, env): pass\n" % ROOT)
        procs = [subprocess.Popen([sys.executable, "-c", drainer, self.home]) for _ in range(3)]
        for proc in procs:
            self.assertEqual(proc.wait(timeout=120), 0)
        with closing(sb._connect(self.env)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM session_events").fetchone()[0], 10)


if __name__ == "__main__":
    unittest.main()
