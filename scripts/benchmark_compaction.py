#!/usr/bin/env python3
"""Evaluate supplied compaction and resume labels grouped by held-out session.

This program runs locally and never sends transcripts anywhere. It consumes only
structured annotations: it does not execute an agent or verify the labels. The
same session cannot appear in both calibration and held-out data. Output contains
aggregated counts only, not session IDs or transcript content.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _optional_bool(row, name):
    value = row.get(name)
    if value is not None and type(value) is not bool:
        raise ValueError(f"{name} must be true, false, or null")
    return value


def _optional_nonnegative_int(row, name):
    value = row.get(name)
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError(f"{name} must be a nonnegative integer or null")
    return value


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def _summary(sessions):
    counts = {'sessions': len(sessions), 'decisions': 0, 'true_positive': 0,
              'false_positive': 0, 'false_negative': 0, 'true_negative': 0,
              'checkpoint_fresh': 0, 'checkpoint_stale': 0, 'checkpoint_missing': 0,
              'checkpoint_unknown': 0, 'resume_observed': 0, 'resume_success': 0,
              'action_observed': 0, 'incorrect_action': 0,
              'context_observed': 0, 'context_over_budget': 0}
    for session in sessions:
        for event in session['decisions']:
            counts['decisions'] += 1
            expected, advised = event['expected_compaction'], event['advised_compaction']
            key = ('true_positive' if expected and advised else 'false_positive' if advised else
                   'false_negative' if expected else 'true_negative')
            counts[key] += 1
            if advised:
                counts['checkpoint_' + (event.get('checkpoint') or 'unknown')] += 1
            resume = event.get('cold_resume_success')
            if resume is not None:
                counts['resume_observed'] += 1
                counts['resume_success'] += int(resume)
            incorrect = event.get('incorrect_action')
            if incorrect is not None:
                counts['action_observed'] += 1
                counts['incorrect_action'] += int(incorrect)
            used, budget = event.get('context_tokens'), event.get('context_budget')
            if used is not None and budget is not None:
                counts['context_observed'] += 1
                counts['context_over_budget'] += int(used > budget)
    counts['precision'] = _ratio(counts['true_positive'], counts['true_positive'] + counts['false_positive'])
    counts['recall'] = _ratio(counts['true_positive'], counts['true_positive'] + counts['false_negative'])
    counts['cold_resume_success_rate'] = _ratio(counts['resume_success'], counts['resume_observed'])
    counts['incorrect_action_rate'] = _ratio(counts['incorrect_action'], counts['action_observed'])
    return counts


def evaluate(data):
    if not isinstance(data, dict) or not isinstance(data.get('sessions'), list) or not data['sessions']:
        raise ValueError('expected a nonempty sessions array')
    seen = set()
    held_out = []
    calibration_count = 0
    for session in data['sessions']:
        if not isinstance(session, dict) or not isinstance(session.get('id'), str) or not session['id']:
            raise ValueError('each session needs an id')
        if session['id'] in seen:
            raise ValueError('session IDs must be unique across all splits')
        seen.add(session['id'])
        if session.get('split') not in ('calibration', 'held_out'):
            raise ValueError('session split must be calibration or held_out')
        if session.get('source') not in ('synthetic', 'observed'):
            raise ValueError('session source must be synthetic or observed')
        decisions = session.get('decisions')
        if not isinstance(decisions, list) or not decisions:
            raise ValueError('each session needs a nonempty decisions array')
        for row in decisions:
            if not isinstance(row, dict):
                raise ValueError('decision must be an object')
            if type(row.get('expected_compaction')) is not bool or type(row.get('advised_compaction')) is not bool:
                raise ValueError('expected_compaction and advised_compaction must be booleans')
            if row.get('checkpoint') not in (None, 'fresh', 'stale', 'missing'):
                raise ValueError('checkpoint must be fresh, stale, missing, or null')
            if row.get('checkpoint') is not None and not row['advised_compaction']:
                raise ValueError('checkpoint status is only valid for an advised compaction')
            _optional_bool(row, 'cold_resume_success')
            _optional_bool(row, 'incorrect_action')
            _optional_nonnegative_int(row, 'context_tokens')
            _optional_nonnegative_int(row, 'context_budget')
        if session['split'] == 'held_out':
            held_out.append(session)
        else:
            calibration_count += 1
    if not held_out:
        raise ValueError('at least one held-out session is required')
    return {
        'schema': 1,
        'calibration_sessions_excluded': calibration_count,
        'held_out': _summary(held_out),
        'held_out_by_source': {source: _summary([session for session in held_out if session['source'] == source])
                               for source in ('synthetic', 'observed')},
        'limitations': [
            'All decisions, reference labels, checkpoint states, and outcomes are supplied annotations, not independently verified.',
            'This evaluator does not run a compaction policy or a resumed agent.',
            'Session IDs prevent exact split duplication only; content overlap and held-out selection are not verified.',
            'Decision-level rates may overrepresent longer sessions; synthetic and observed results are reported separately.',
            'Missing outcomes are excluded from each rate and reported using explicit sample counts.',
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path, help='local JSON annotations; no transcript text is required')
    args = parser.parse_args(argv)
    try:
        report = evaluate(json.loads(args.manifest.read_text(encoding='utf-8-sig')))
    except (OSError, ValueError) as exc:
        print(f'compaction benchmark: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
