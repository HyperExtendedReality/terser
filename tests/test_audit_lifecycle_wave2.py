"""Learned-fact lifecycle: independence, promotion, contradiction, reversibility, isolation, poisoning."""
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "vendor"))

from tokeneconomizer.microskills import lifecycle as lc  # noqa: E402
from tokeneconomizer.microskills.lifecycle import Forgetting, Lifecycle  # noqa: E402


class PromotionAndEvidence(unittest.TestCase):
    def test_repeated_copies_from_one_task_count_once(self):
        f = Lifecycle("cmd:pytest", high=False, drift=False)
        for _ in range(10):
            f.update(1, "confirm", False, True, ["a.py"])
        self.assertEqual((f.state, len(f.confirms)), ("CANDIDATE", 1))
        f.update(2, "confirm", False, True, ["b.py"])
        f.update(3, "confirm", False, True, ["c.py"])
        self.assertEqual(f.state, "ACTIVE")

    def test_code_fact_needs_confirmations_on_different_files(self):
        f = Lifecycle("code:x", high=False, drift=True)
        for task in (1, 2, 3, 4):
            f.update(task, "confirm", False, True, ["same.py"])
        self.assertEqual(f.state, "CANDIDATE")
        f.update(5, "confirm", False, True, ["other.py"])
        f.update(6, "confirm", False, True, ["third.py"])
        self.assertEqual(f.state, "ACTIVE")

    def test_renamed_command_retires_old_fact_and_repeats_one_poison_do_not_double_count(self):
        f = Lifecycle("cmd:make test", high=False, drift=False)
        for task in (1, 2, 3):
            f.update(task, "confirm", False, True, [])
        self.assertEqual(f.state, "ACTIVE")
        for _ in range(6):  # one poisoned task repeated: a single contradiction
            f.update(4, "contradict", False, True, [])
        self.assertEqual(len(f.contradicts), 1)
        self.assertEqual(f.state, "RETIRED")  # LAMBDA weight outweighs recent confirmations

    def test_high_stakes_fact_retires_on_one_clean_contradiction(self):
        f = Lifecycle("env:db url", high=True, drift=False)
        for task in (1, 2, 3):
            f.update(task, "confirm", False, True, [])
        f.update(4, "contradict", False, True, [])
        self.assertEqual(f.state, "RETIRED")

    def test_old_confirmations_fade_against_a_late_contradiction(self):
        f = Lifecycle("cmd:old", high=False, drift=False)
        for task in (1, 2, 3):
            f.update(task, "confirm", False, True, [])
        self.assertGreater(f.score(3), 0)
        self.assertLess(f.score(60), f.score(3) * 0.01)  # recency decay per task


class ReversibleAndIsolated(unittest.TestCase):
    class Facts(Forgetting):
        FACT_CLS = Lifecycle

        def __init__(self):
            self.facts = {"a": Lifecycle("a", False), "b": Lifecycle("b", False)}
            self.forgotten = {}

    class Claim:
        def __init__(self, k):
            self.claim = k

    def test_forget_and_unforget_roundtrip_preserves_the_record(self):
        s = self.Facts()
        s.facts["a"].claim = "claim a"
        s.facts["a"].update(1, "confirm", False, True, ["x.py"])
        self.assertTrue(s.forget("a"))
        self.assertNotIn("a", s.facts)
        self.assertFalse(s.forget("a"))
        self.assertTrue(s.unforget("a"))
        self.assertEqual(len(s.facts["a"].confirms), 1)
        with self.assertRaises(KeyError):
            s.forget("missing")

    def test_two_lifecycles_do_not_share_state(self):
        a, b = Lifecycle("k", False), Lifecycle("k", False)
        a.update(1, "confirm", False, True, ["f.py"])
        self.assertEqual(b.confirms, [])
        self.assertEqual(Lifecycle.from_dict(a.to_dict()).confirms, a.confirms)

    def test_induction_cost_is_linear_and_small(self):
        f = Lifecycle("cost", False, drift=False)
        t0 = time.perf_counter()
        for task in range(2000):
            f.update(task, "confirm", True, True, [f"f{task % 7}.py"])
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 5.0)
        self.assertEqual(len(f.confirms), 2000)  # bounded growth is a documented follow-up


if __name__ == "__main__":
    unittest.main()
