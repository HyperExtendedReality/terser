import sys
import tempfile
import unittest
from unittest import mock

from runtime import code_sandbox


class SandboxSafetyTests(unittest.TestCase):
    def test_resource_limits_do_not_claim_confinement(self):
        result = code_sandbox.SandboxResult(
            0, b"", b"", "isolated", None,
            {"filesystem": "not-enforced", "network": "not-enforced"},
        )
        self.assertFalse(result.sandboxed)
        self.assertFalse(result.fully_confined)

    def test_brokered_execution_requires_confinement_by_default(self):
        class Broker:
            _cancel = None

            def run(self, program):
                program(None)
                return {}

        caps = {"backend": "fake", "enforcement": {
            "filesystem": "not-enforced", "network": "not-enforced"}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(code_sandbox, "detect", return_value=caps):
            with self.assertRaises(code_sandbox.SandboxUnavailable):
                code_sandbox.run_brokered("raise AssertionError('executed')", Broker(), cwd=tmp)

    def test_rpc_stdout_without_newline_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = code_sandbox.run(
                [sys.executable, "-c", "import sys; sys.stdout.write('x'*100000); sys.stdout.flush()"],
                cwd=tmp, mode="trusted-local", rpc_handler=lambda req: {"ok": True},
                limits=code_sandbox.SandboxLimits(output_bytes=4096, wall_seconds=5),
            )
        self.assertTrue(result.output_truncated)
        self.assertEqual(result.killed_reason, "output_limit")
        self.assertLessEqual(len(result.stdout), 4096)


if __name__ == "__main__":
    unittest.main()
