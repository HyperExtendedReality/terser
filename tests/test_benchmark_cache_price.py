import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from scripts import benchmark_workflow as bw


def arm(i, c, o):
    return {"input_tokens": i, "cache_read_tokens": c, "output_tokens": o}


class CachePriceTests(unittest.TestCase):
    def test_direction_flips_when_cache_reads_dominate(self):
        # "after" trades cache reads for fewer uncached tokens: wins at cheap cache, loses at full price.
        res = bw.cache_price_sensitivity(arm(1000, 100, 100), arm(500, 3000, 100), ratios=(0.0, 0.1, 1.0))
        rows = {r["cache_read_price_ratio"]: r["delta"] for r in res["rows"]}
        self.assertLess(rows[0.0], 0)
        self.assertGreater(rows[1.0], 0)
        self.assertFalse(res["direction_stable"])

    def test_stable_when_after_uses_fewer_of_everything(self):
        res = bw.cache_price_sensitivity(arm(1000, 1000, 100), arm(500, 500, 50))
        self.assertTrue(res["direction_stable"])
        self.assertTrue(all(r["delta"] < 0 for r in res["rows"]))

    def test_unknown_when_usage_incomplete_and_bad_ratio_rejected(self):
        self.assertEqual(bw.cache_price_sensitivity(arm(1, None, 1), arm(1, 1, 1))["status"], "unknown")
        with self.assertRaises(ValueError):
            bw.cache_price_sensitivity(arm(1, 1, 1), arm(1, 1, 1), ratios=(-1,))
        with self.assertRaises(ValueError):
            bw.cache_price_sensitivity(arm(1, 1, 1), arm(1, 1, 1), ratios=(float("nan"),))

    def test_cli_emits_sensitivity(self):
        def transcript(path, cache):
            rows = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "go"},
                    {"type": "PLANNER_RESPONSE", "model": "m", "input_tokens": 100, "cache_read_tokens": cache,
                     "output_tokens": 10}]
            path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            b, a = Path(tmp) / "b.jsonl", Path(tmp) / "a.jsonl"
            transcript(b, 100)
            transcript(a, 900)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = bw.main(["--before", str(b), "--after", str(a), "--before-result", "pass",
                                "--after-result", "pass", "--cache-read-price-ratio", "0", "--cache-read-price-ratio", "1"])
            self.assertEqual(code, 0)
            data = json.loads(out.getvalue())["cache_price_sensitivity"]
            self.assertEqual([r["cache_read_price_ratio"] for r in data["rows"]], [0.0, 1.0])
            self.assertFalse(data["direction_stable"] and data["rows"][0]["delta"] == data["rows"][1]["delta"])


if __name__ == "__main__":
    unittest.main()
