"""Exercise native exec with an isolated state directory and real subprocesses."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "native" / "terser-fast" / "target" / "debug" / ("terser-fast.exe" if os.name == "nt" else "terser-fast")


@unittest.skipUnless(NATIVE.is_file(), "build debug terser-fast first")
class NativeSensitiveGuardTests(unittest.TestCase):
    def test_guard_passthrough_and_environment_override(self):
        payload = "Traceback (most recent call last):\n" + "".join(f"private diagnostic é {i:05d}\n" for i in range(2000))
        script = "import sys; s='Traceback (most recent call last):\\n' + ''.join(f'private diagnostic é {i:05d}\\n' for i in range(2000)); sys.stdout.buffer.write(s.encode()); sys.stderr.buffer.write(s.encode())"
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            (state / "config.json").write_text(json.dumps({"sensitive_persistence_guard": True}), encoding="utf-8")
            env = dict(os.environ, TERSER_HOME=temp)
            env.pop("TERSER_SENSITIVE_PERSISTENCE_GUARD", None)
            for host in ("antigravity", "codex"):
                with self.subTest(host=host):
                    result = subprocess.run([str(NATIVE), "exec", "--host", host, "--sid", "test", "--", sys.executable, "-c", script], env=env, capture_output=True, check=True)
                    self.assertEqual(result.stdout, payload.encode())
                    self.assertEqual(result.stderr, payload.encode())
                    self.assertFalse((state / "raw-archives").exists())
            (state / "config.json").write_text('{"sensitive_persistence_guard": false}', encoding="utf-8")
            env["TERSER_SENSITIVE_PERSISTENCE_GUARD"] = "true"
            result = subprocess.run([str(NATIVE), "exec", "--host", "antigravity", "--", sys.executable, "-c", script], env=env, capture_output=True, check=True)
            self.assertEqual(result.stdout, payload.encode())
            self.assertEqual(result.stderr, payload.encode())
            self.assertFalse((state / "raw-archives").exists())
