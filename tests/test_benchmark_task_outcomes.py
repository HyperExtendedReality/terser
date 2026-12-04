import json
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import benchmark_task_outcomes as benchmark


class OutcomeBenchmarkTests(unittest.TestCase):
    def test_optional_recovery_checks_contribute_to_success(self):
        success = [sys.executable, '-c', 'pass']
        failure = [sys.executable, '-c', 'raise SystemExit(1)']
        task = {'id': 'recovery', 'base_revision': 'abc',
                'baseline': {'workspace': '.'}, 'treatment': {'workspace': '.'},
                'functional': [success], 'security': [success], 'recovery': [failure]}
        report = benchmark.evaluate({'tasks': [task]}, base_dir=Path.cwd())
        self.assertEqual(report['recovery']['baseline'], {'tasks_checked': 1, 'tasks_passed': 0})
        self.assertEqual(report['economics']['baseline']['verified_successes'], 0)
        del task['recovery']
        report = benchmark.evaluate({'tasks': [task]}, base_dir=Path.cwd())
        self.assertEqual(report['recovery']['baseline'], {'tasks_checked': 0, 'tasks_passed': 0})
        self.assertEqual(report['economics']['baseline']['verified_successes'], 1)
        task['recovery'] = None
        with self.assertRaises(ValueError):
            benchmark.evaluate({'tasks': [task]}, base_dir=Path.cwd())

    def test_executes_same_independent_checks_for_each_arm(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, value in [('before', 'bad'), ('after', 'good')]:
                (root / name).mkdir()
                (root / name / 'result.txt').write_text(value)
            task = {'id': 'fixture', 'base_revision': 'abc123',
                    'baseline': {'workspace': 'before', 'input_tokens': 120},
                    'treatment': {'workspace': 'after', 'input_tokens': 70},
                    'functional': [[sys.executable, '-c', 'import pathlib; assert pathlib.Path("result.txt").read_text() == "good"']],
                    'security': [[sys.executable, '-c', 'import sys; sys.exit(0)']]}
            report = benchmark.evaluate({'tasks': [task]}, base_dir=root)
            self.assertEqual(report['summary']['baseline'], {'functional': 0, 'security': 1})
            self.assertEqual(report['summary']['treatment'], {'functional': 1, 'security': 1})
            self.assertEqual(report['tasks'][0]['arms']['treatment']['metrics_reported']['input_tokens'], 70)
            json.dumps(report, allow_nan=False)

    def test_rejects_duplicate_tasks_and_shell_strings(self):
        task = {'id': 'x', 'base_revision': 'abc', 'baseline': {'workspace': '.'},
                'treatment': {'workspace': '.'}, 'functional': ['echo hello'], 'security': [['true']]}
        with self.assertRaises(ValueError):
            benchmark.evaluate({'tasks': [task]}, base_dir=Path.cwd())
        task['functional'] = [['true']]
        with self.assertRaises(ValueError):
            benchmark.evaluate({'tasks': [task, task]}, base_dir=Path.cwd())

    def test_reports_missing_executable_as_failure(self):
        task = {'id': 'x', 'base_revision': 'abc', 'baseline': {'workspace': '.'},
                'treatment': {'workspace': '.'}, 'functional': [['terser-nonexistent-benchmark-command']],
                'security': [[sys.executable, '-c', 'pass']]}
        report = benchmark.evaluate({'tasks': [task]}, base_dir=Path.cwd())
        self.assertEqual(report['summary']['baseline']['functional'], 0)
        self.assertEqual(report['tasks'][0]['arms']['baseline']['checks']['functional'][0]['error'], 'FileNotFoundError')

    def test_cost_per_success_includes_failed_tasks_and_requires_complete_costs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'ok').mkdir()
            (root / 'bad').mkdir()
            (root / 'ok' / 'result').write_text('ok')
            check = [sys.executable, '-c', 'import pathlib; assert pathlib.Path("result").exists()']
            tasks = []
            for name, workspace, cost in [('success', 'ok', 2), ('failure', 'bad', 4)]:
                tasks.append({'id': name, 'base_revision': 'abc',
                              'baseline': {'workspace': workspace, 'billed_cost': cost, 'cost_currency': 'USD', 'retries': 1},
                              'treatment': {'workspace': workspace},
                              'functional': [check], 'security': [[sys.executable, '-c', 'pass']]})
            report = benchmark.evaluate({'tasks': tasks}, base_dir=root)
            self.assertEqual(report['economics']['baseline']['billed_cost_per_success'], 6)
            self.assertEqual(report['economics']['baseline']['reported_retries'], 2)
            self.assertEqual(report['paired_success_counts']['both_passed'], 1)
            self.assertEqual(report['paired_success_counts']['both_failed'], 1)
            self.assertEqual(report['economics']['baseline']['success_rate'], 0.5)
            low, high = report['economics']['baseline']['success_rate_wilson_95']
            self.assertLess(low, 0.5)
            self.assertGreater(high, 0.5)
            self.assertEqual(report['economics']['baseline']['reported_latency']['reported_tasks'], 0)
            self.assertIsNone(report['economics']['treatment']['billed_cost_per_success'])
            self.assertIsNone(report['economics']['treatment']['total_billed_cost'])
            tasks[1]['baseline']['cost_currency'] = 'EUR'
            mixed = benchmark.evaluate({'tasks': tasks}, base_dir=root)
            self.assertIsNone(mixed['economics']['baseline']['total_billed_cost'])

    def test_latency_distribution_labels_missing_values(self):
        outcomes = [{'metrics_reported': {'elapsed_seconds': value}} for value in (1, None, 2, 9, 3)]
        self.assertEqual(benchmark._latency_distribution(outcomes),
                         {'reported_tasks': 4, 'median_seconds': 2.5, 'p90_seconds': 9})
        self.assertIsNone(benchmark._wilson_interval(0, 0))

    def test_paired_usage_excludes_missing_values_and_keeps_zero(self):
        def task(baseline, treatment):
            return {'arms': {arm: {'metrics_reported': {'input_tokens': value}}
                             for arm, value in [('baseline', baseline), ('treatment', treatment)]}}
        comparison = benchmark._paired_metric([task(100, 60), task(None, 50), task(0, 0)], 'input_tokens')
        self.assertEqual(comparison, {'paired_tasks': 2, 'excluded_tasks': 1,
                                      'baseline_total': 100, 'treatment_total': 60,
                                      'absolute_change': -40, 'percent_change': -40})
        self.assertIsNone(benchmark._paired_metric([task(0, 3)], 'input_tokens')['percent_change'])
        missing = benchmark._paired_metric([task(None, 0)], 'input_tokens')
        self.assertIsNone(missing['baseline_total'])
        self.assertIsNone(missing['absolute_change'])

    def test_evaluate_reports_separate_cache_and_uncached_comparisons(self):
        ok = [[sys.executable, '-c', 'pass']]
        task = {'id': 'usage', 'base_revision': 'abc', 'functional': ok, 'security': ok,
                'baseline': {'workspace': '.', 'input_tokens': 100, 'uncached_input_tokens': 80,
                             'cache_read_tokens': 20, 'tool_calls': 3},
                'treatment': {'workspace': '.', 'input_tokens': 90, 'uncached_input_tokens': 50,
                              'cache_read_tokens': 40, 'tool_calls': 2}}
        metrics = benchmark.evaluate({'tasks': [task]}, base_dir=Path.cwd())['paired_reported_metrics']
        self.assertEqual(metrics['uncached_input_tokens']['absolute_change'], -30)
        self.assertEqual(metrics['cache_read_tokens']['absolute_change'], 20)
        self.assertEqual(metrics['tool_calls']['absolute_change'], -1)
        self.assertEqual(metrics['cache_write_tokens']['paired_tasks'], 0)


if __name__ == '__main__':
    unittest.main()
