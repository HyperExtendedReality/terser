import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("bcc", Path(__file__).resolve().parents[1] / "scripts" / "benchmark_catalog_cache.py")
bcc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bcc)


class CatalogCacheBenchmarkTests(unittest.TestCase):
    def test_report_shape_invalidation_and_labels(self):
        rep = bcc.run(sizes=(20, 40), reps=2)
        self.assertIn("not provider-measured", rep["label"])
        for row in rep["results"]:
            self.assertTrue(row["catalog_change_recomputed"])
            self.assertGreater(row["eager_declaration_tokens_est"], row["deferred_proxy_tokens_est"] // 4)
            self.assertEqual(row["rank_entries"], rep["queries"])

    def test_bad_arguments_rejected(self):
        self.assertEqual(bcc.main(["--sizes", "0"]), 2)
        self.assertEqual(bcc.main(["--reps", "99"]), 2)


if __name__ == "__main__":
    unittest.main()
