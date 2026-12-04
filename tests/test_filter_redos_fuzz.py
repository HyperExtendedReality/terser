"""Adversarial regex fuzzing for the declarative filter pipeline (ReDoS bounds)."""
import random
import time
import unittest

from runtime import filter_pipeline as fp

EVIL = ["(a+)+$", "(a|aa)+$", "(a*)*b", "(.*)*x", "(a|a)*c", r"^(\w+\s?)*$", "(x+x+)+y",
        "a*a*a*a*b", "(?=(a+))\1b", r"(\d+)*\.", "[a-z]*[a-z]*!", "(a?){30}a{30}"]
ATOMS = ["a", ".", r"\d", "[ab]", "(a|b)", "(a+)", "x*", r"\w", "(?:ab)", "$", "^"]
QUANT = ["", "*", "+", "?", "{2,9}", "*?"]


class RedosFuzzTests(unittest.TestCase):
    def test_known_evil_patterns_rejected_or_fast(self):
        text = ("a" * 4000 + "!\n") * 20
        for pat in EVIL:
            with self.subTest(pat):
                spec = fp.compile_spec({"replace": [{"pattern": pat, "with": "X"}]})
                started = time.perf_counter()
                if spec:
                    fp.apply_pipeline(text, spec, 0)
                self.assertLess(time.perf_counter() - started, 2.0)

    def test_random_patterns_never_hang_or_raise(self):
        rng = random.Random(1234)
        text = "\n".join(("ab" * 300) + "!" for _ in range(40))
        worst = 0.0
        for _ in range(250):
            pat = "".join(rng.choice(ATOMS) + rng.choice(QUANT) for _ in range(rng.randint(1, 5)))
            spec = fp.compile_spec({"replace": [{"pattern": pat, "with": "X"}],
                                    "match_output": [{"pattern": pat, "message": "m"}]})
            started = time.perf_counter()
            if spec:
                out, _ = fp.apply_pipeline(text, spec, 0)
                self.assertIsInstance(out, str)
            worst = max(worst, time.perf_counter() - started)
        self.assertLess(worst, 2.0)

    def test_overlong_pattern_and_line_bounded(self):
        self.assertFalse(fp.is_safe_pattern("a" * (fp.MAX_PATTERN_LEN + 1)))
        spec = fp.compile_spec({"replace": [{"pattern": "a+b", "with": "X"}]})
        started = time.perf_counter()
        fp.apply_pipeline("a" * 2_000_000, spec, 0)
        self.assertLess(time.perf_counter() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
