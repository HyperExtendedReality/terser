import tempfile
import unittest

from runtime import savings_explain as s


class ExplainTests(unittest.TestCase):
    def test_measured_vs_estimated_and_missing_not_zero(self):
        out = s.explain([{"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 5}, {"input_tokens": 4}],
                        [{"id": "a", "raw_tokens": 1000, "served_tokens": 100}], archive_available=lambda a: True)
        self.assertEqual(out["measured"]["tokens"]["fresh_input"], 14)
        self.assertEqual(out["measured"]["tokens"]["cache_read"], 90)
        self.assertEqual(out["measured"]["unreported_records"]["output"], 1)
        self.assertEqual(out["estimated"]["gross_saved_tokens"], 900)
        self.assertEqual(out["token_reduction_vs_cache_discount"]["cache_read_tokens_measured"], 90)

    def test_no_usage_is_unavailable_not_zero(self):
        out = s.explain([], [], archive_available=lambda a: True)
        self.assertEqual(out["measured"]["label"], "unavailable")
        self.assertIsNone(out["measured"]["tokens"]["output"])

    def test_recovery_never_claimed_for_failed_or_missing_archives(self):
        comps = [{"id": "1", "raw_tokens": 10, "served_tokens": 1, "archive_id": "x"},
                 {"id": "2", "raw_tokens": 10, "served_tokens": 1, "archive_id": "gone"},
                 {"id": "3", "raw_tokens": 10, "served_tokens": 1, "archive_id": "y", "archive_failed": True},
                 {"id": "4", "raw_tokens": 10, "served_tokens": 1},
                 {"id": "5", "raw_tokens": 10, "served_tokens": 1, "archive_id": "boom"}]

        def check(a):
            if a == "boom":
                raise RuntimeError("secret path /home/x")
            return a == "x"
        r = s.explain([], comps, archive_available=check)["recovery"]
        self.assertEqual((r["recoverable"], r["not_recoverable"], r["archive_failed"], r["not_archived"]), (1, 2, 1, 1))

    def test_recovery_cost_nets_and_default_check_is_safe(self):
        with tempfile.TemporaryDirectory() as d:
            out = s.explain([], [{"id": "1", "raw_tokens": 100, "served_tokens": 10, "archive_id": "nope"}],
                            [{"event_id": "1", "tokens": 100}], env={"TERSER_HOME": d})
        self.assertEqual(out["estimated"]["net_saved_tokens"], -10)
        self.assertEqual(out["recovery"]["recoverable"], 0)


if __name__ == "__main__":
    unittest.main()
