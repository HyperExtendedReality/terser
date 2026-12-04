"""Parity tests: Rust ``tokenize_rows`` / ``fuzzy_expand`` kernels vs the pure-Python references."""
from __future__ import annotations

import os
import random
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from runtime import index_core_ranking as ranking  # noqa: E402
from runtime import native_kernels as nk  # noqa: E402

WEIGHTS = list(ranking.FIELD_WEIGHTS.values())
SAMPLES = [
    "", "a", "ABc", "parseHTTPResponse2", "snake_case_name", "HTTPServer", "XMLHttpRequest", "x1y22Z333",
    "naïve café ΩmegaΣ 日本語 camelCase", "ALLCAPS", "mixedUPPERlower", "über_straße.py", "ÀÉÎ ok_1", "a1B2c3",
    "\U0001f600emoji_Name9", "lower UPPER Title", "ABCdef GHIjkl", "  \t\n", "def f(a, b=1): return a",
]


def _force():
    return mock.patch.dict(os.environ, {"TERSER_NATIVE_KERNELS": "force"})


def _py_only():
    return mock.patch.dict(os.environ, {"TERSER_NATIVE_KERNELS": "0"})


def _rows(rng: random.Random, n: int) -> list[list[str]]:
    alphabet = "abcXYZ019_ -.éÜ"
    rows = []
    for _ in range(n):
        row = []
        for _f in WEIGHTS:
            if rng.random() < 0.3:
                row.append(rng.choice(SAMPLES))
            else:
                row.append("".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40))))
        rows.append(row)
    return rows


class TokenizeRowsParity(unittest.TestCase):
    def test_matches_original_field_tf(self) -> None:
        rng = random.Random(7)
        rows = _rows(rng, 300) + [[s] * len(WEIGHTS) for s in SAMPLES]
        dict_rows = [dict(zip(ranking.FIELD_WEIGHTS, r)) for r in rows]
        with _py_only():
            expect = [ranking._field_tf(d) for d in dict_rows]
        with _force():
            got = nk.tokenize_rows(rows, WEIGHTS)
            backend = nk.last_backend("tokenize_rows")
        self.assertEqual(len(got), len(expect))
        for (tf, length), (etf, elen) in zip(got, expect):
            self.assertEqual(dict(tf), dict(etf))
            self.assertEqual(max(length, 1.0), elen)
        with _py_only():
            self.assertEqual(nk.tokenize_rows(rows, WEIGHTS), got)
            self.assertEqual(nk.last_backend("tokenize_rows"), "python")
        if backend != "rust":
            self.skipTest("terser-fast binary with tokenize_rows not built")

    def test_rank_rows_identical_with_native(self) -> None:
        rng = random.Random(3)
        rows = [dict(zip(ranking.FIELD_WEIGHTS, r), id=f"id{i}", start_line=i) for i, r in enumerate(_rows(rng, 200))]
        with _py_only():
            base = ranking.rank_rows(["parseHttp"], rows, limit=10)
        with _force():
            nat = ranking.rank_rows(["parseHttp"], rows, limit=10)
        self.assertEqual(base, nat)


class FuzzyExpandParity(unittest.TestCase):
    def test_matches_reference(self) -> None:
        rng = random.Random(11)
        alpha = "abcdefghéü日"
        vocab = ["".join(rng.choice(alpha) for _ in range(rng.randint(2, 12))) for _ in range(6000)]
        vocab += ["response", "respons", "parse", "config", "session", "résumé", "cafés", "tran", "tarn"]
        tokens = ["respnse", "confg", "sessionn", "abc", "parse", "cafes", "resume", "abcdefgh", "trna", "tést",
                  "respnse", "ab日defg"]
        with _py_only():
            expect = ranking.fuzzy_expand(tokens, vocab)
        with _force():
            got = ranking.fuzzy_expand(tokens, vocab)
            backend = nk.last_backend("fuzzy_expand")
        self.assertEqual(got, expect)
        self.assertEqual(list(got), list(expect))
        self.assertTrue(expect)
        if backend != "rust":
            self.skipTest("terser-fast binary with fuzzy_expand not built")

    def test_small_inputs_stay_python(self) -> None:
        with mock.patch.dict(os.environ, {"TERSER_NATIVE_KERNELS": ""}):
            nk.fuzzy_expand(["respnse"], ["response"])
            self.assertEqual(nk.last_backend("fuzzy_expand"), "python")


if __name__ == "__main__":
    unittest.main()
