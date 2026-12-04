#!/usr/bin/env python3
"""Run independent functional and security checks on paired agent workspaces.

The manifest contains executable commands and is trusted code. Run only manifests
and checkouts you trust; subprocesses are not sandboxed. Both arms must be produced
independently from the same task and base revision. This program verifies outcomes,
not the provenance of the workspaces or the accuracy of supplied token metrics.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import subprocess
import sys
import time
from pathlib import Path


def _metric(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _passed(outcome):
    return all(row['passed'] for rows in outcome['checks'].values() for row in rows)


def _wilson_interval(successes, count):
    """95% Wilson interval for an observed success fraction, not a causal effect."""
    if not count:
        return None
    z = 1.959963984540054
    fraction = successes / count
    denominator = 1 + z * z / count
    center = (fraction + z * z / (2 * count)) / denominator
    margin = z * math.sqrt(fraction * (1 - fraction) / count + z * z / (4 * count * count)) / denominator
    return [max(0.0, center - margin), min(1.0, center + margin)]


def _latency_distribution(outcomes):
    values = sorted(value for outcome in outcomes
                    if (value := outcome['metrics_reported']['elapsed_seconds']) is not None)
    if not values:
        return {'reported_tasks': 0, 'median_seconds': None, 'p90_seconds': None}
    return {'reported_tasks': len(values), 'median_seconds': statistics.median(values),
            'p90_seconds': values[math.ceil(len(values) * 0.9) - 1]}


def _paired_metric(results, metric):
    """Compare only pairs with both values; missing values must never become zero."""
    pairs = [(task['arms']['baseline']['metrics_reported'][metric],
              task['arms']['treatment']['metrics_reported'][metric]) for task in results]
    pairs = [(baseline, treatment) for baseline, treatment in pairs
             if baseline is not None and treatment is not None]
    baseline = sum(pair[0] for pair in pairs) if pairs else None
    treatment = sum(pair[1] for pair in pairs) if pairs else None
    return {'paired_tasks': len(pairs), 'excluded_tasks': len(results) - len(pairs),
            'baseline_total': baseline, 'treatment_total': treatment,
            'absolute_change': treatment - baseline if pairs else None,
            'percent_change': (treatment - baseline) / baseline * 100 if pairs and baseline else None}


def _validate(manifest):
    if not isinstance(manifest, dict) or not isinstance(manifest.get('tasks'), list) or not manifest['tasks']:
        raise ValueError('manifest requires a nonempty tasks list')
    ids = set()
    for task in manifest['tasks']:
        if not isinstance(task, dict) or not isinstance(task.get('id'), str) or not task['id'] or task['id'] in ids:
            raise ValueError('each task needs a unique nonempty id')
        ids.add(task['id'])
        if not isinstance(task.get('base_revision'), str) or not task['base_revision'].strip():
            raise ValueError('each task needs a base_revision')
        for group in ('functional', 'security', 'recovery'):
            checks = task.get(group)
            if group == 'recovery' and group not in task:
                continue
            if not isinstance(checks, list) or not checks:
                raise ValueError(f"{task['id']}: {group} requires at least one check")
            for check in checks:
                if not isinstance(check, list) or not check or any(not isinstance(s, str) or not s for s in check):
                    raise ValueError(f"{task['id']}: checks must be nonempty argument arrays")
        for arm in ('baseline', 'treatment'):
            item = task.get(arm)
            if not isinstance(item, dict) or not isinstance(item.get('workspace'), str) or not item['workspace']:
                raise ValueError(f"{task['id']}: {arm} requires a workspace")


def evaluate(manifest, *, base_dir, timeout=60):
    _validate(manifest)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('timeout must be a positive finite number')
    results = []
    for task in manifest['tasks']:
        result = {'id': task['id'], 'base_revision': task['base_revision'], 'arms': {}}
        for arm in ('baseline', 'treatment'):
            item = task[arm]
            workspace = (base_dir / item['workspace']).resolve()
            if not workspace.is_dir():
                raise ValueError(f"{task['id']}: workspace is not a directory: {workspace}")
            outcome = {'checks': {}, 'cost_currency': item.get('cost_currency') if isinstance(item.get('cost_currency'), str) and item['cost_currency'].strip() else None,
                       'metrics_reported': {k: _metric(item.get(k)) for k in
                       ('input_tokens', 'uncached_input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens',
                        'elapsed_seconds', 'billed_cost', 'retries', 'tool_calls')}}
            for group in ('functional', 'security', 'recovery'):
                if group not in task:
                    continue
                rows = []
                for argv in task[group]:
                    start = time.monotonic()
                    try:
                        p = subprocess.run(argv, cwd=workspace, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           shell=False, timeout=timeout, check=False)
                        rows.append({'passed': p.returncode == 0, 'exit_code': p.returncode,
                                     'elapsed_seconds': round(time.monotonic() - start, 3)})
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        rows.append({'passed': False, 'error': type(exc).__name__,
                                     'elapsed_seconds': round(time.monotonic() - start, 3)})
                outcome['checks'][group] = rows
            result['arms'][arm] = outcome
        results.append(result)
    summary = {}
    for arm in ('baseline', 'treatment'):
        summary[arm] = {group: sum(all(row['passed'] for row in t['arms'][arm]['checks'][group])
                                   for t in results) for group in ('functional', 'security')}
    economics = {}
    for arm in ('baseline', 'treatment'):
        outcomes = [t['arms'][arm] for t in results]
        successes = sum(_passed(outcome) for outcome in outcomes)
        costs = [outcome['metrics_reported']['billed_cost'] for outcome in outcomes]
        retries = [outcome['metrics_reported']['retries'] for outcome in outcomes]
        currencies = {outcome['cost_currency'] for outcome in outcomes}
        complete_cost = all(cost is not None for cost in costs) and len(currencies) == 1 and None not in currencies
        economics[arm] = {
            'logical_tasks': len(outcomes), 'verified_successes': successes,
            'success_rate': successes / len(outcomes),
            'success_rate_wilson_95': _wilson_interval(successes, len(outcomes)),
            'reported_latency': _latency_distribution(outcomes),
            'cost_reporting_tasks': sum(cost is not None for cost in costs),
            'cost_currency': next(iter(currencies)) if complete_cost else None,
            'total_billed_cost': sum(costs) if complete_cost else None,
            'billed_cost_per_success': sum(costs) / successes if complete_cost and successes else None,
            'reported_retries': sum(retries) if all(value is not None for value in retries) else None,
        }
    paired = {'both_passed': 0, 'both_failed': 0, 'baseline_only_passed': 0, 'treatment_only_passed': 0}
    for task in results:
        baseline, treatment = (_passed(task['arms'][arm]) for arm in ('baseline', 'treatment'))
        key = ('both_passed' if baseline and treatment else 'baseline_only_passed' if baseline
               else 'treatment_only_passed' if treatment else 'both_failed')
        paired[key] += 1
    recovery = {arm: {'tasks_checked': sum('recovery' in t['arms'][arm]['checks'] for t in results),
                      'tasks_passed': sum(all(row['passed'] for row in t['arms'][arm]['checks']['recovery'])
                                          for t in results if 'recovery' in t['arms'][arm]['checks'])}
                for arm in ('baseline', 'treatment')}
    token_comparisons = {metric: _paired_metric(results, metric) for metric in
                         ('input_tokens', 'uncached_input_tokens', 'cache_read_tokens',
                          'cache_write_tokens', 'output_tokens', 'tool_calls')}
    return {'schema': 1, 'task_count': len(results), 'summary': summary, 'economics': economics,
            'paired_reported_metrics': token_comparisons,
            'recovery': recovery,
            'paired_success_counts': paired, 'tasks': results,
            'limitations': ['External commands are trusted and unsandboxed.',
                            'Workspace provenance and supplied metrics are not verified.',
                            'Costs and retries are supplied by the manifest, not measured by this harness.',
                            'Recovery is measured only where recovery checks are supplied; missing checks do not establish recovery.',
                            'Reported latency comes from the manifest and its distribution excludes missing values.',
                            'Paired metrics are supplied, not verified; provider input and cache token definitions vary and may overlap. No cost savings are inferred from token counts.',
                            'Wilson intervals describe per-arm observed success fractions under independent-task assumptions; paired counts are observational, not proof of causality.',
                            'Cost per success includes failed tasks and requires complete costs in one stated currency.',
                            'This measures only the checks and tasks provided.']}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--timeout', type=float, default=60, help='seconds per check')
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_text(encoding='utf-8-sig'))
        report = evaluate(manifest, base_dir=args.manifest.resolve().parent, timeout=args.timeout)
    except (OSError, ValueError) as exc:
        print(f'benchmark: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
