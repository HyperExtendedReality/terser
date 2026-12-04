#!/usr/bin/env python3
"""Evaluate deferred catalog search against locally supplied relevance labels.

The fixture is JSON with a ``tools`` array of complete MCP tool declarations and
``queries`` array of {query, relevant: [tool name, ...]} records. This evaluates
search and schema hydration only; it does not execute tools, validate host
authorization, contact providers, or measure agent task success.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import mcp_deferred


def evaluate(fixture: dict, *, k: int = 5) -> dict:
    if not isinstance(fixture, dict) or not isinstance(fixture.get('tools'), list):
        raise ValueError('fixture requires a tools list')
    if type(k) is not int or not 1 <= k <= 12:
        raise ValueError('k must be an integer from 1 through 12')
    catalog = {}
    for tool in fixture['tools']:
        if not isinstance(tool, dict) or not isinstance(tool.get('name'), str) or not tool['name']:
            raise ValueError('each tool needs a nonempty name')
        if tool['name'] in catalog:
            raise ValueError('tool names must be unique')
        catalog[tool['name']] = tool
    queries = fixture.get('queries')
    if not catalog or not isinstance(queries, list) or not queries:
        raise ValueError('fixture requires nonempty tools and queries lists')
    rows = []
    for case in queries:
        if not isinstance(case, dict) or not isinstance(case.get('query'), str) or not case['query'].strip():
            raise ValueError('each query needs nonempty query text')
        relevant = case.get('relevant')
        if (not isinstance(relevant, list) or not relevant or
                any(not isinstance(name, str) or name not in catalog for name in relevant) or
                len(set(relevant)) != len(relevant)):
            raise ValueError('relevant must list unique tool names from the catalog')
        avoid = case.get('avoid')
        if avoid is not None and (not isinstance(avoid, list) or
                                  any(not isinstance(name, str) or name not in catalog for name in avoid) or
                                  len(set(avoid)) != len(avoid) or set(avoid) & set(relevant)):
            raise ValueError('avoid must list unique nonrelevant tool names from the catalog')
        start = time.perf_counter()
        response = mcp_deferred.search(catalog, {'query': case['query'], 'format': 'structured', 'limit': k})
        elapsed_ms = (time.perf_counter() - start) * 1000
        if response.get('isError'):
            raise ValueError('catalog search returned an error')
        payload = json.loads(response['content'][0]['text'])
        # Exact-name lookup hydrates directly regardless of the requested format.
        if isinstance(payload, dict) and isinstance(payload.get('name'), str):
            selected = [payload['name']]
        else:
            selected = [item['name'] for item in payload['tools']]
        hits = sum(name in relevant for name in selected)
        rows.append({'query': case['query'], 'relevant_count': len(relevant), 'selected': selected,
                     'hits': hits, 'recall_at_k': hits / len(relevant),
                     'precision_at_k': hits / k,
                     'avoid_selected': [name for name in selected if name in avoid] if avoid is not None else None,
                     'elapsed_ms': round(elapsed_ms, 3)})
    hydration = []
    for name, original in catalog.items():
        response = mcp_deferred.search(catalog, {'tool': name})
        try:
            restored = json.loads(response['content'][0]['text'])
            passed = not response.get('isError') and restored == original
        except (KeyError, IndexError, TypeError, ValueError):
            passed = False
        hydration.append({'tool': name, 'passed': passed})
    return {'schema': 1, 'fixture_label': fixture.get('label'), 'catalog_size': len(catalog),
            'query_count': len(rows), 'k': k,
            'macro_recall_at_k': sum(row['recall_at_k'] for row in rows) / len(rows),
            'macro_precision_at_k': sum(row['precision_at_k'] for row in rows) / len(rows),
            'queries_with_avoid_labels': sum(row['avoid_selected'] is not None for row in rows),
            'queries_with_avoid_selected': sum(bool(row['avoid_selected']) for row in rows),
            'hydration_passed': sum(row['passed'] for row in hydration),
            'queries': rows, 'hydration': hydration,
            'limitations': ['Offline labeled-catalog evaluation; no provider or agent was run.',
                            'Precision@k divides hits by k even when fewer results are returned.',
                            'Labels are supplied by the fixture and are not independently verified.',
                            'Avoid labels describe retrieval exposure, not unauthorized executions.',
                            'Retrieval does not enforce authorization; this does not test call permissions.',
                            'Search timing includes local process conditions and excludes provider latency.']}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fixture', type=Path)
    parser.add_argument('--k', type=int, default=5)
    args = parser.parse_args(argv)
    try:
        fixture = json.loads(args.fixture.read_text(encoding='utf-8-sig'))
        report = evaluate(fixture, k=args.k)
    except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
        print(f'benchmark: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
