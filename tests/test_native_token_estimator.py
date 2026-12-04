"""Parity: Rust `estimate_tokens` kernel vs runtime.token_estimator pure-Python reference."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from runtime import native_kernels as nk  # noqa: E402
from runtime import token_estimator as te  # noqa: E402

TABLE = {"models": {"m": {"prose": {"usable": True, "cpt": 3.7, "n_samples": 50},
                          "code": {"usable": True, "cpt": 2.2, "n_samples": 40},
                          "log": {"usable": False, "cpt": 2.0}}}}
TEXTS = [
    "", "hello world", "plain prose sentence here. " * 30,
    '{"a": 1, "b": 2, "c": 3, "d": [1,2]}', "  \n[\n" + '"k": 1,\n' * 5,
    "def f(x):\n    return {x: 1}\n" * 10, "class A:\n  pass\n\nimport os\nfrom x import y\n",
    "2024-01-02T10:00:00 INFO a\n[12] b\nERROR boom\n12:30:59 tick\nValueError: x\nplain",
    "\n\n   \n2024-01-02 x\n   WARN y\nclasses and letters\n#include <x>\nfn main(){}",
    "日本語のテキストです" * 5, "mostly ascii text with one é char inside it",
    "x" * 25000, "let  x\tvar\nconst y = 1", "Error: only\nABCError: z\nError:",
    "a" * 3 + "\x1c" + "{" + '":' * 3,
]


class Parity(unittest.TestCase):
    def test_batch_matches_python(self):
        for model in ("m", "other", None):
            got = te.estimate_batch_detailed(TEXTS, model, TABLE)
            want = [te.estimate_detailed(t, model, TABLE) for t in TEXTS]
            self.assertEqual(got, want)

    @unittest.skipUnless(nk._binary_for("estimate_tokens"), "native binary lacks estimate_tokens")
    def test_rust_used_and_exact(self):
        os.environ["TERSER_NATIVE_KERNELS"] = "force"
        try:
            res = nk._rust("estimate_tokens", {"texts": TEXTS, "model": "m", "table": TABLE}, 1)
        finally:
            os.environ.pop("TERSER_NATIVE_KERNELS", None)
        answered = 0
        for t, r in zip(TEXTS, res):
            if r is None:
                continue
            answered += 1
            self.assertEqual(r, te.estimate_detailed(t, "m", TABLE), repr(t[:40]))
        self.assertGreater(answered, len(TEXTS) // 2)


if __name__ == "__main__":
    unittest.main()
