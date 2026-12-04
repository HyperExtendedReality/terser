import json
import unittest

from scripts import benchmark_tool_retrieval as benchmark


class RetrievalBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.fixture = {
            'label': 'synthetic sample',
            'tools': [
                {'name': 'find_ticket', 'description': 'Search support issues',
                 'inputSchema': {'$schema': 'dialect', 'properties': {'filters': {'properties': {
                     'invoiceNumber': {'type': 'string', 'description': 'Billing identifier', 'default': 'all'}}}}},
                 'annotations': {'readOnlyHint': True}},
                {'name': 'delete_ticket', 'description': 'Permanently remove an issue',
                 'annotations': {'destructiveHint': True}},
                {'name': 'create_invoice', 'description': 'Create a new billing record'},
            ],
            'queries': [
                {'query': 'find_ticket', 'relevant': ['find_ticket'], 'avoid': ['delete_ticket']},
                {'query': 'permanently remove issue', 'relevant': ['delete_ticket']},
                {'query': 'unmatchedword', 'relevant': ['find_ticket']},
            ],
        }

    def test_labels_scores_hydration_and_missing_hits(self):
        report = benchmark.evaluate(self.fixture, k=1)
        self.assertEqual(report['query_count'], 3)
        self.assertEqual(report['hydration_passed'], 3)
        self.assertEqual(report['queries'][0]['selected'], ['find_ticket'])
        self.assertEqual(report['queries'][1]['selected'], ['delete_ticket'])
        self.assertEqual(report['queries'][2]['recall_at_k'], 0)
        self.assertEqual(report['queries_with_avoid_labels'], 1)
        self.assertEqual(report['queries_with_avoid_selected'], 0)
        self.assertAlmostEqual(report['macro_recall_at_k'], 2 / 3)
        json.dumps(report, allow_nan=False)

    def test_rejects_invalid_fixtures(self):
        self.fixture['queries'][0]['relevant'] = ['missing']
        with self.assertRaises(ValueError):
            benchmark.evaluate(self.fixture)
        self.fixture['queries'][0]['relevant'] = ['find_ticket', 'find_ticket']
        with self.assertRaises(ValueError):
            benchmark.evaluate(self.fixture)
        with self.assertRaises(ValueError):
            benchmark.evaluate(self.fixture, k=0)

    def test_avoid_labels_must_not_overlap_relevance(self):
        self.fixture['queries'][0]['avoid'] = ['find_ticket']
        with self.assertRaises(ValueError):
            benchmark.evaluate(self.fixture)

    def test_precision_denominator_is_requested_k(self):
        self.fixture['queries'] = [{'query': 'find_ticket', 'relevant': ['find_ticket']}]
        report = benchmark.evaluate(self.fixture, k=5)
        self.assertEqual(report['macro_precision_at_k'], 0.2)


if __name__ == '__main__':
    unittest.main()
