"""Gate for the labeled class-hierarchy set (tests/fixtures/hierarchy_labeled/cases.json)."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import eval_hierarchy  # noqa: E402

CASES = json.loads(eval_hierarchy.DEFAULT_CASES.read_text(encoding="utf-8"))["cases"]
RESULT = eval_hierarchy.evaluate(CASES)


class LabeledHierarchyGate(unittest.TestCase):
    def test_set_covers_every_required_category(self):
        cats = {c["category"] for c in CASES}
        self.assertTrue({"homonym", "alias", "decorator", "dynamic", "plain"} <= cats)
        self.assertGreaterEqual(len(CASES), 20)
        self.assertEqual(len({c["id"] for c in CASES}), len(CASES))

    def test_no_wrong_links(self):
        self.assertEqual(RESULT["wrong_links"], [], "a wrong link is worse than a missing one")
        self.assertEqual(RESULT["overall"]["link_precision"], 1.0)

    def test_ambiguous_and_unresolved_bases_are_reported_not_linked(self):
        self.assertEqual(RESULT["overall"]["abstention"], 1.0)

    def test_no_unlabeled_gaps(self):
        unexpected = [g for g in RESULT["gaps"] if not g["known_gap"]]
        self.assertEqual(unexpected, [])

    def test_recall_floor_and_known_gaps_stay_visible(self):
        self.assertGreaterEqual(RESULT["overall"]["link_recall"], 0.80)
        # Known gaps are scored in recall; fixing one should flip its label, not silently pass.
        labeled = {tuple(e[:4]) for c in CASES for e in c.get("edges", []) if len(e) > 4 and e[4]}
        missed = {tuple(g["label"]) for g in RESULT["gaps"] if g["kind"] == "missed_edge"}
        self.assertEqual(missed, labeled, "a known gap now resolves: drop its known_gap flag")

    def test_homonyms_are_never_merged_across_categories(self):
        for cat in ("homonym", "alias", "decorator", "dynamic"):
            self.assertEqual(RESULT["by_category"][cat]["fp"], 0, cat)


if __name__ == "__main__":
    unittest.main()
