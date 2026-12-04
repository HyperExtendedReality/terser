"""Rust archive kernels vs the Python reference (private strip, redaction, dedup ids)."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from runtime import archive_native as an  # noqa: E402
from runtime import native_kernels as nk  # noqa: E402

SAMPLES = [
    "plain output\nline two",
    "keep <private>secret one</private> tail <PRIVATE>x<private>nested</private>y</private> end",
    "unclosed <private> never ends password=hunter2",
    "token=abcd1234efgh5678 and Authorization: Bearer abc.def.ghi\n",
    "-----BEGIN PRIVATE KEY-----\nMIIabc\n-----END PRIVATE KEY-----\nok",
    "Traceback (most recent call last):\n  File \"x\", line 1\nValueError: x",
    "CREATE TABLE t (id int);\nALTER TABLE t ADD c int;",
    "h\u00e9llo \U0001F600 \u65e5\u672c\u8a9e trailing <priv",
    "",
]


class ArchiveParity(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("TERSER_NATIVE_KERNELS")
        os.environ["TERSER_NATIVE_KERNELS"] = "force"
        nk._reset_binary_cache()

    def tearDown(self):
        if self._old is None:
            os.environ.pop("TERSER_NATIVE_KERNELS", None)
        else:
            os.environ["TERSER_NATIVE_KERNELS"] = self._old
        nk._reset_binary_cache()

    def test_python_reference_properties(self):
        r = an.prepare_archive_text_py(SAMPLES[1])
        self.assertNotIn("secret one", r["safe_text"])
        self.assertTrue(r["had_private"])
        self.assertEqual(r["id"], an._py_id(r["safe_text"]))

    def test_prepare_parity(self):
        if nk._binary_for("archive_prepare") is None:
            self.skipTest("terser-fast binary without archive kernels")
        for s in SAMPLES:
            for cmd in (False, True):
                rust = nk._rust("archive_prepare", {"text": s, "command": cmd}, len(s))
                rust["sensitive_kinds"] = sorted(rust["sensitive_kinds"])
                self.assertEqual(rust, an.prepare_archive_text_py(s, command=cmd), (s, cmd))

    def test_digest_parity(self):
        if nk._binary_for("archive_digests") is None:
            self.skipTest("terser-fast binary without archive kernels")
        self.assertEqual(an.content_ids(SAMPLES), [an._py_id(s) for s in SAMPLES])

    def test_fallback_without_native(self):
        os.environ["TERSER_NATIVE_KERNELS"] = "0"
        self.assertEqual(an.prepare_archive_text(SAMPLES[3]), an.prepare_archive_text_py(SAMPLES[3]))


if __name__ == "__main__":
    unittest.main()
