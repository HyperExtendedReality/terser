"""Command normalization only rewrites unambiguous executable/prefix swaps."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runtime import loop_guard

ROOT = Path(__file__).resolve().parent.parent


class Fact:
    family = "form_repair"

    def __init__(self, bad, good):
        self.params = {"a": bad}
        self._good = good

    def injectable(self):
        return True

    def working_form(self):
        return self._good


class PairRules(unittest.TestCase):
    def test_accepts_plain_swaps(self):
        for bad, good in [("pytest", "python -m pytest"), ("python", "python3"), ("pip install", "python -m pip install")]:
            self.assertTrue(loop_guard.is_safe_repair_pair(bad, good), (bad, good))

    def test_rejects_shell_syntax_and_ambiguity(self):
        for bad, good in [
            ("pytest", "python -m pytest | tee out.txt"), ("pytest", "pytest > log"), ("x", "a && b"), ("x", "a; b"),
            ("x", "$(evil)"), ("x", "`evil`"), ("x", "a\nb"), ("x", "echo 'unbalanced"), ('echo "a', "echo b"),
            ("x", "cd sub"), ("same", "same"), ("", "x"), ("x", ""), ("x", "{a,b}"),
        ]:
            self.assertFalse(loop_guard.is_safe_repair_pair(bad, good), (bad, good))


class ApplyRepair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.env = dict(os.environ, TERSER_HOME=str(Path(self.tmp.name) / "t"), TOKENECONOMIZER_HOME=str(Path(self.tmp.name) / "te"))
        self.facts = [Fact("pytest", "python -m pytest"), Fact("lint", "ruff check | head"), Fact("run", "cd sub && run")]

    def apply(self, command):
        loop_guard.ensure_vendor_paths()
        from tokeneconomizer.microskills.envfacts import EnvFactsDistiller
        from tokeneconomizer.plugin import paths as te_paths

        facts = self.facts
        dist = mock.Mock(facts={i: f for i, f in enumerate(facts)})
        repo = te_paths.repo_identity(str(ROOT), self.env)
        mech = os.path.join(te_paths.repo_state_dir(repo, "claude", self.env), "mechanisms")
        os.makedirs(mech, exist_ok=True)
        with mock.patch.object(EnvFactsDistiller, "load", return_value=dist):
            return loop_guard.apply_form_repair(str(ROOT), command, cfg={"form_repair": True}, host="claude", env=self.env)

    def test_plain_leading_token_is_rewritten_with_rest_untouched(self):
        for cmd, want in [
            ("pytest -q tests/x.py", "python -m pytest -q tests/x.py"),
            ("pytest 'a b' | tail -5", "python -m pytest 'a b' | tail -5"),
            ("pytest > out.txt 2>&1", "python -m pytest > out.txt 2>&1"),
            ("pytest", "python -m pytest"),
        ]:
            self.assertEqual(self.apply(cmd), (want, True), cmd)

    def test_ambiguous_forms_are_left_intact(self):
        for cmd in ["pytest>out", "pytestx -q", "echo pytest", "FOO=1 pytest", 'bash -c "pytest"', "cd x && pytest",
                    "lint src", "run it", "pytest\n-q", " # pytest", "(pytest)"]:
            out, repaired = self.apply(cmd)
            self.assertEqual((out, repaired), (cmd, False), cmd)


if __name__ == "__main__":
    unittest.main()
