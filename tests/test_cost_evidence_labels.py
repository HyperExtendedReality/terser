"""Tests for cost evidence labels (P1 D3): measured vs estimated usage,
pricing provenance, unpriced components, partial totals, and cache
double-count semantics for known and unknown providers."""
from __future__ import annotations

import unittest

from runtime import analytics


def _stats(**kw):
    base = dict(path="s.jsonl", host="claude", turns=2, input_tokens=0,
                output_tokens=0, cache_read=0, cache_write=0)
    base.update(kw)
    return analytics.SessionStats(**base)


class CostEvidenceLabelTests(unittest.TestCase):
    def test_reported_usage_and_pricing_provenance_labeled(self):
        st = _stats(input_tokens=1_000_000, request_usage=[("claude-3-5-haiku", 1.0, 1_000_000, 0, 0, 0, 500_000)])
        out = analytics.billed_cost_breakdown(st, {"input": 1.0, "output": 5.0})
        ev = out["evidence"]
        self.assertEqual(ev["usage_source"], "provider-reported")
        self.assertEqual(ev["token_counts_are"], "provider-reported")
        self.assertEqual(ev["pricing_verified"], "2026-11-28")
        self.assertIn("platform.claude.com", ev["pricing_source"])
        self.assertIn("fresh_input", ev["priced_components"])
        self.assertEqual(ev["unpriced_components"], [])
        self.assertEqual(ev["input_excludes_cache_reads"], "verified")
        self.assertFalse(out["partial"])

    def test_estimated_usage_labeled(self):
        st = _stats(input_tokens=100_000)
        out = analytics.billed_cost_breakdown(st, {"input": 1.0, "output": 5.0})
        self.assertEqual(out["evidence"]["usage_source"], "session-estimates")
        self.assertEqual(out["evidence"]["token_counts_are"], "locally-estimated")

    def test_unknown_provider_marks_input_cache_semantics_unverified(self):
        st = _stats(host="mystery-host", input_tokens=10_000, cache_read=5_000)
        out = analytics.billed_cost_breakdown(st, {"input": 1.0, "cache_read": 0.1, "output": 5.0})
        self.assertEqual(out["evidence"]["input_excludes_cache_reads"], "unverified")
        self.assertEqual(out["evidence"]["pricing_source"], "unverified-defaults")

    def test_unpriced_component_marks_partial_and_names_it(self):
        st = _stats(input_tokens=10_000, cache_write=20_000)
        out = analytics.billed_cost_breakdown(st, {"input": 1.0, "output": 5.0})
        self.assertIn("cache_write", out["evidence"]["unpriced_components"])
        self.assertTrue(out["partial"])
        self.assertNotIn("cache_write", out["evidence"]["priced_components"])
        self.assertEqual(out["evidence"]["missing_rates_mean"], "unknown price, not zero cost")

    def test_cache_read_never_double_counted_when_rate_missing(self):
        # A missing cache-read rate yields an unpriced label, not a zero cost.
        st = _stats(input_tokens=10_000, cache_read=50_000)
        out = analytics.billed_cost_breakdown(st, {"input": 1.0, "output": 5.0})
        self.assertIn("cache_read", out["evidence"]["unpriced_components"])
        self.assertIsNone(out["cache_read_usd"])
        self.assertTrue(out["partial"])

    def test_unknown_future_model_total_partial(self):
        st = _stats(host="codex", input_tokens=20)
        out = analytics.billed_cost_breakdown(st, {})
        self.assertIsNone(out["total_usd"])
        self.assertTrue(out["partial"])


if __name__ == "__main__":
    unittest.main()
