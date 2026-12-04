#!/usr/bin/env python3
"""Evaluate manually collected image-context answers and usage, entirely offline.

The input contains sensitive prompts/answers only if you put them there. The report
does not include answer text. No provider is invoked and no images are generated.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path


def _count(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def evaluate(data: dict) -> dict:
    """Compare exact answers and caller-reported token usage; do not infer prices."""
    if not isinstance(data, dict) or not isinstance(data.get('cases'), list) or not data['cases']:
        raise ValueError('cases must be a non-empty list')
    rates = data.get('rates_per_million')
    if rates is not None:
        if not isinstance(rates, dict):
            raise ValueError('rates_per_million must be an object')
        for key in ('uncached_input', 'cached_input', 'image_input', 'output'):
            v = rates.get(key)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                raise ValueError(f'rates_per_million.{key} must be a non-negative finite number')
    ids = set()
    rows = []
    totals = {arm: {'correct': 0, 'tokens': 0, 'cost': 0.0} for arm in ('text', 'image')}
    for case in data['cases']:
        if not isinstance(case, dict) or not isinstance(case.get('id'), str) or not case['id'] or case['id'] in ids:
            raise ValueError('each case must have a unique, non-empty string id')
        ids.add(case['id'])
        if not isinstance(case.get('expected'), str):
            raise ValueError('expected answers must be strings')
        row = {'id': case['id']}
        for arm in ('text', 'image'):
            run = case.get(arm)
            if not isinstance(run, dict) or not isinstance(run.get('answer'), str):
                raise ValueError(f'{case["id"]}.{arm}.answer must be a string')
            usage = run.get('usage')
            if not isinstance(usage, dict):
                raise ValueError(f'{case["id"]}.{arm}.usage must be an object')
            counts = {k: _count(usage.get(k), f'{case["id"]}.{arm}.usage.{k}')
                      for k in ('uncached_input', 'cached_input', 'image_input', 'output')}
            correct = run['answer'] == case['expected']
            tokens = sum(counts.values())
            cost = sum(counts[k] * rates[k] for k in counts) / 1_000_000 if rates is not None else None
            row[arm] = {'exact': correct, 'tokens': tokens, 'cost': cost}
            totals[arm]['correct'] += int(correct)
            totals[arm]['tokens'] += tokens
            if cost is not None:
                totals[arm]['cost'] += cost
        rows.append(row)
    for arm in totals:
        totals[arm]['accuracy'] = totals[arm]['correct'] / len(rows)
        if rates is None:
            totals[arm]['cost'] = None
    return {'cases': rows, 'count': len(rows), 'totals': totals,
            'limitations': ['Exact string comparison only; no semantic or agent task scoring.',
                            'Usage, prices, answers, and model identity are supplied by the caller and not verified.',
                            'No provider calls, image rendering, or automatic production enablement.']}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='Local JSON fixture with paired results')
    args = parser.parse_args(argv)
    try:
        report = evaluate(json.loads(args.input.read_text(encoding='utf-8')))
    except (OSError, ValueError, TypeError) as exc:
        print(f'Image-context evaluation: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
