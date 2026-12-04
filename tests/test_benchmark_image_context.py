import unittest

from scripts.benchmark_image_context import evaluate


class ImageContextBenchmarkTests(unittest.TestCase):
    def fixture(self):
        def run(answer, uncached, cached, image, output):
            return {'answer': answer, 'usage': dict(uncached_input=uncached, cached_input=cached,
                                                     image_input=image, output=output)}
        return {'cases': [{'id': 'hex', 'expected': 'abcd0123',
                           'text': run('abcd0123', 100, 50, 0, 10),
                           'image': run('abed0123', 10, 0, 20, 10)}],
                'rates_per_million': dict(uncached_input=4, cached_input=0.4, image_input=4, output=20)}

    def test_exactness_and_cache_adjusted_cost(self):
        result = evaluate(self.fixture())
        self.assertEqual(result['totals']['text']['accuracy'], 1)
        self.assertEqual(result['totals']['image']['accuracy'], 0)
        self.assertAlmostEqual(result['totals']['text']['cost'], 0.00062)
        self.assertAlmostEqual(result['totals']['image']['cost'], 0.00032)
        self.assertNotIn('abcd0123', str(result))

    def test_requires_complete_and_valid_usage(self):
        data = self.fixture()
        data['cases'][0]['image']['usage']['image_input'] = -1
        with self.assertRaises(ValueError):
            evaluate(data)
        data = self.fixture()
        del data['cases'][0]['text']['usage']['cached_input']
        with self.assertRaises(ValueError):
            evaluate(data)

    def test_no_prices_are_not_zero_cost(self):
        data = self.fixture()
        del data['rates_per_million']
        self.assertIsNone(evaluate(data)['totals']['text']['cost'])


if __name__ == '__main__':
    unittest.main()
