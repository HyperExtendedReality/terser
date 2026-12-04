"""Cross-process parity of Antigravity pre-invocation native dispatch."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
NATIVE = ROOT / "native" / "terser-fast" / "target" / "debug" / ("terser-fast.exe" if os.name == "nt" else "terser-fast")
SCRIPT = ROOT / "runtime" / "unified_hook.py"


@unittest.skipUnless(NATIVE.is_file(), "build debug terser-fast first")
class AntigravityNativeParity(unittest.TestCase):
    def test_intent_hints_match_python_for_ascii_boundaries(self):
        prompts = ["terser_status", "terser workforce", "terser added status",
                   "terser address status", "prefix full outputting suffix",
                   "rest  of\n the log", "terser " + "x" * 70 + " terser status"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "repo"
            workspace.mkdir()
            for index, prompt in enumerate(prompts):
                outputs = []
                for kind in ("python", "native"):
                    home = root / f"{index}-{kind}"
                    flags = home / "session-flags"
                    flags.mkdir(parents=True)
                    (flags / "ag-parity.json").write_text(json.dumps({"started_at": 1}), encoding="utf-8")
                    env = {k: v for k, v in os.environ.items() if not k.startswith("TERSER_")}
                    env.update(TERSER_HOME=str(home), TERSER_PYTHON_WORKER="0",
                               TERSER_LOOP_GUARD_MODE="terser", TERSER_INDEX_AUTO_INIT="0",
                               TOKEN_OPTIMIZER_ANTIGRAVITY_HOME=str(root / "empty-ag"))
                    payload = {"conversationId": "ag-parity", "workspacePaths": [str(workspace)],
                               "invocationNum": 2, "lastUserInput": prompt}
                    prefix = ([sys.executable, str(SCRIPT)] if kind == "python" else
                              [str(NATIVE), "--script", str(SCRIPT), "--python", str(root / "missing-python")])
                    proc = subprocess.run([*prefix, "--host", "antigravity", "--event", "PreInvocation"],
                                          input=json.dumps(payload), text=True, encoding="utf-8", env=env,
                                          cwd=ROOT, capture_output=True, timeout=15, check=True)
                    outputs.append(json.loads(proc.stdout) if proc.stdout.strip() else {})
                with self.subTest(prompt=prompt):
                    self.assertEqual(outputs[0], outputs[1])

    def test_later_invocations_match_python_without_delegation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "repo"
            workspace.mkdir()
            payload = {"conversationId": "ag-parity", "workspacePaths": [str(workspace)],
                       "invocationNum": "4", "lastUserInput": "hello there"}
            outputs, states = [], []
            for kind in ("python", "native"):
                home = root / kind
                flags = home / "session-flags"
                flags.mkdir(parents=True)
                (flags / "ag-parity.json").write_text(json.dumps({"started_at": 1, "index_refresh_checked": 9999999999}), encoding="utf-8")
                env = {k: v for k, v in os.environ.items() if not k.startswith("TERSER_")}
                env.update(TERSER_HOME=str(home), TERSER_PYTHON_WORKER="0",
                           TERSER_LOOP_GUARD_MODE="terser", TERSER_INDEX_AUTO_INIT="0",
                           TOKEN_OPTIMIZER_ANTIGRAVITY_HOME=str(root / "empty-ag"))
                prefix = ([sys.executable, str(SCRIPT)] if kind == "python" else
                          [str(NATIVE), "--script", str(SCRIPT), "--python", str(root / "missing-python")])
                proc = subprocess.run([*prefix, "--host", "antigravity", "--event", "PreInvocation"],
                                      input=json.dumps(payload), text=True, encoding="utf-8",
                                      env=env, cwd=ROOT, capture_output=True, timeout=15, check=True)
                outputs.append(json.loads(proc.stdout) if proc.stdout.strip() else {})
                states.append(json.loads((flags / "ag-parity.json").read_text(encoding="utf-8")))
            self.assertEqual(outputs[0], outputs[1])
            self.assertEqual(states[0], states[1])


if __name__ == "__main__":
    unittest.main()
