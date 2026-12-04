import unittest

from runtime import analytics


class CostEvidenceTests(unittest.TestCase):
    def test_canonical_prices_and_unknown_one_hour_write(self):
        stats = analytics.SessionStats(path='', host='claude', turns=2, input_tokens=1000000,
                                       cache_read=1000000, output_tokens=1000000)
        prices = {'price_input_per_mtok': 3.0, 'price_output_per_mtok': 15.0,
                  'cache_read_mult': 0.1, 'cache_write_mult': 1.25}
        result = analytics.billed_cost_breakdown(stats, prices)
        self.assertAlmostEqual(result['total_usd'], 18.3)
        self.assertFalse(result['partial'])
        stats.cache_write = stats.cache_write_1h = 100
        result = analytics.billed_cost_breakdown(stats, prices)
        self.assertTrue(result['partial'])
        self.assertIsNone(result['total_usd'])
        self.assertIsNone(result['cache_write_usd'])

    def test_unknown_prices_not_zero(self):
        stats = analytics.SessionStats(path='', host='unknown', input_tokens=20)
        result = analytics.billed_cost_breakdown(stats, {})
        self.assertIsNone(result['total_usd'])
        self.assertTrue(result['partial'])
