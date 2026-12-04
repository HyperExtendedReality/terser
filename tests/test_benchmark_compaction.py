import copy
import json
import unittest

from scripts import benchmark_compaction as benchmark


class CompactionBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.manifest = {'sessions': [
            {'id': 'train', 'split': 'calibration', 'source': 'synthetic', 'decisions': [
                {'expected_compaction': True, 'advised_compaction': False}]},
            {'id': 'held-out-a', 'split': 'held_out', 'source': 'observed', 'decisions': [
                {'expected_compaction': True, 'advised_compaction': True, 'checkpoint': 'fresh',
                 'cold_resume_success': True, 'incorrect_action': False, 'context_tokens': 900, 'context_budget': 1000},
                {'expected_compaction': True, 'advised_compaction': False},
                {'expected_compaction': False, 'advised_compaction': True, 'checkpoint': 'stale',
                 'cold_resume_success': False, 'incorrect_action': True, 'context_tokens': 1200, 'context_budget': 1000}]},
            {'id': 'held-out-b', 'split': 'held_out', 'source': 'synthetic', 'decisions': [
                {'expected_compaction': False, 'advised_compaction': False}]},
        ]}

    def test_held_out_counts_and_missing_outcomes(self):
        report = benchmark.evaluate(self.manifest)
        result = report['held_out']
        self.assertEqual(report['calibration_sessions_excluded'], 1)
        self.assertEqual((result['sessions'], result['decisions']), (2, 4))
        self.assertEqual((result['true_positive'], result['false_positive'], result['false_negative'], result['true_negative']), (1, 1, 1, 1))
        self.assertEqual((result['precision'], result['recall']), (0.5, 0.5))
        self.assertEqual((result['checkpoint_fresh'], result['checkpoint_stale'], result['checkpoint_unknown']), (1, 1, 0))
        self.assertEqual((result['resume_observed'], result['cold_resume_success_rate']), (2, 0.5))
        self.assertEqual((result['action_observed'], result['incorrect_action_rate']), (2, 0.5))
        self.assertEqual((result['context_observed'], result['context_over_budget']), (2, 1))
        self.assertEqual(report['held_out_by_source']['synthetic']['decisions'], 1)
        encoded = json.dumps(report, allow_nan=False)
        self.assertNotIn('held-out-a', encoded)
        self.assertNotIn('train', encoded)

    def test_unknown_metrics_are_not_zero_rates(self):
        report = benchmark.evaluate({'sessions': [self.manifest['sessions'][2]]})['held_out']
        self.assertIsNone(report['precision'])
        self.assertIsNone(report['recall'])
        self.assertIsNone(report['cold_resume_success_rate'])
        self.assertEqual(report['resume_observed'], 0)

    def test_rejects_split_leakage_and_bad_labels(self):
        duplicate = copy.deepcopy(self.manifest)
        duplicate['sessions'][1]['id'] = 'train'
        with self.assertRaisesRegex(ValueError, 'unique'):
            benchmark.evaluate(duplicate)
        invalid = copy.deepcopy(self.manifest)
        invalid['sessions'][1]['decisions'][0]['expected_compaction'] = 1
        with self.assertRaisesRegex(ValueError, 'booleans'):
            benchmark.evaluate(invalid)
        invalid = copy.deepcopy(self.manifest)
        invalid['sessions'][1]['decisions'][1]['checkpoint'] = 'fresh'
        with self.assertRaisesRegex(ValueError, 'only valid'):
            benchmark.evaluate(invalid)

    def test_requires_held_out_sessions(self):
        with self.assertRaisesRegex(ValueError, 'held-out'):
            benchmark.evaluate({'sessions': self.manifest['sessions'][:1]})


if __name__ == '__main__':
    unittest.main()
