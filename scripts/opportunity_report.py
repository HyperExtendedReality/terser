"""Offline estimates from explicitly supplied JSONL tool-output records.

This does not invoke commands, replay tools, read caches, or alter production state.
Each line is a JSON object with host, session_id, output and optionally command or
server. Output is used only for aggregate estimates and is never included in the
report. Results model a lossy inline cap, not a measured Terser implementation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runtime.config import estimate_tokens
from runtime.redaction import contains_private_marker, redact

_HOSTS = {'claude', 'codex', 'antigravity', 'gemini'}
_COMMANDS = {'git', 'rg', 'grep', 'find', 'ls', 'cat', 'python', 'node', 'npm', 'cargo', 'go', 'pytest'}
_MAX_LINE_BYTES = 8 * 1024 * 1024


def _identifier(value: object) -> str:
    """Keep potentially sensitive names out of the report."""
    if not isinstance(value, str) or not value:
        return 'unknown'
    return 'id:' + hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]


def _command(value: object) -> str:
    if not isinstance(value, str):
        return 'unknown'
    first = value.strip().split(maxsplit=1)[0] if value.strip() else ''
    return first if first in _COMMANDS else 'other'


def opportunity_report(path: Path, *, inline_chars: int = 4000) -> dict:
    if inline_chars < 0 or inline_chars > 1_000_000:
        raise ValueError('inline_chars must be between 0 and 1000000')
    buckets = defaultdict(lambda: {'records': 0, 'estimated_input_tokens': 0,
                                   'hypothetical_inline_tokens': 0,
                                   'hypothetical_duplicate_tokens': 0})
    # Never reuse a cache across sessions or beyond this invocation.
    seen: dict[tuple[str, str], set[str]] = defaultdict(set)
    skipped = {'invalid_or_oversized': 0, 'private': 0, 'missing_output': 0}
    with path.open('rb') as source:
        for raw in source:
            if len(raw) > _MAX_LINE_BYTES:
                skipped['invalid_or_oversized'] += 1
                continue
            try:
                item = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                skipped['invalid_or_oversized'] += 1
                continue
            if not isinstance(item, dict):
                skipped['invalid_or_oversized'] += 1
                continue
            if contains_private_marker(item):
                skipped['private'] += 1
                continue
            output = item.get('output')
            if not isinstance(output, str):
                skipped['missing_output'] += 1
                continue
            cleaned = redact(output)
            host = item.get('host')
            host = host if isinstance(host, str) and host in _HOSTS else 'unknown'
            session = item.get('session_id')
            # Missing session IDs must not create accidental cross-session deduplication.
            digest = hashlib.sha256(cleaned.encode('utf-8')).hexdigest()
            session_key = (host, session) if isinstance(session, str) and session else None
            duplicate = session_key is not None and digest in seen[session_key]
            if session_key is not None:
                seen[session_key].add(digest)
            key = (host, _command(item.get('command')), _identifier(item.get('server')))
            row = buckets[key]
            row['records'] += 1
            row['estimated_input_tokens'] += estimate_tokens(cleaned)
            row['hypothetical_inline_tokens'] += estimate_tokens(cleaned[:inline_chars])
            if duplicate:
                row['hypothetical_duplicate_tokens'] += estimate_tokens(cleaned)
    rows = []
    for (host, command, server), counts in sorted(buckets.items()):
        rows.append({'host': host, 'command': command, 'server': server, **counts})
    return {'version': 1, 'estimator': 'approximately 4 characters per token',
            'notes': ['Hypothetical inline clipping is lossy and excludes wrapper and recovery costs.',
                      'Duplicate figures are independent of clipping and must not be added to clipping savings.',
                      'Provider usage, actual compression behavior, task outcomes and recovery costs are unavailable.',
                      'Server identifiers are hashed; unrecognized commands are grouped as other.'],
            'inline_character_limit': inline_chars, 'groups': rows, 'skipped': skipped}


def _mcp_server(name: str) -> str:
    parts = name.split('__')
    return _identifier(parts[1]) if name.startswith('mcp__') and len(parts) > 2 else 'unknown'


def native_opportunity_report(transcripts, *, env=None) -> dict:
    """Replay recorded tool outputs from native Claude/Codex transcripts through the real compressor.

    ``transcripts`` is an iterable of (path, kind) with kind in {'claude', 'codex'}. Historical commands are
    never executed: only the recorded output text is compressed. Each session file gets its own fresh
    throwaway TERSER_HOME (deleted afterwards), so the user's archives, caches and logs are untouched.
    Private-marked outputs are skipped, text is redacted before replay, and nothing but aggregate
    counts leaves this function. Savings are hypothetical, and may be lossy; recovery cost is unavailable.
    """
    import os
    import shutil
    import tempfile
    from runtime import analytics
    from runtime.config import load_config

    real_env = dict(os.environ if env is None else env)
    cfg = load_config(real_env)
    buckets = defaultdict(lambda: {'records': 0, 'estimated_input_tokens': 0, 'replayed_served_tokens': 0,
                                   'compressed_records': 0, 'hypothetical_avoided_tokens': 0})
    skipped = {'private': 0, 'unreadable': 0, 'not_replayable': 0}
    sessions = 0
    prev_home = os.environ.get('TERSER_HOME')
    for path, kind in transcripts:
        tmp = tempfile.mkdtemp(prefix='terser-opportunity-')
        sandbox = dict(real_env, TERSER_HOME=tmp)
        os.environ['TERSER_HOME'] = tmp
        try:
            sessions += 1
            try:
                outputs = list(analytics.iter_tool_outputs(Path(path), kind))
            except OSError:
                skipped['unreadable'] += 1
                continue
            for out in outputs:
                if contains_private_marker(out.text):
                    skipped['private'] += 1
                    continue
                out.text = redact(out.text)
                cat = analytics._category(out)
                key = (out.host, cat, _command(analytics._shell_cmd(out.inp)) if cat == 'shell' else 'n/a',
                       _mcp_server(out.name) if cat == 'mcp' else 'n/a')
                row = buckets[key]
                tok = estimate_tokens(out.text)
                row['records'] += 1
                row['estimated_input_tokens'] += tok
                if cat in ('terser', 'other'):
                    skipped['not_replayable'] += 1
                    row['replayed_served_tokens'] += tok
                    continue
                try:
                    served = analytics._replay_one(out, cat, cfg, sandbox)
                except Exception:
                    served = None
                if served is not None and len(served) < int(len(out.text) * analytics._KEEP_RATIO):
                    st = estimate_tokens(served)
                    row['replayed_served_tokens'] += st
                    row['compressed_records'] += 1
                    row['hypothetical_avoided_tokens'] += max(0, tok - st)
                else:
                    row['replayed_served_tokens'] += tok
        finally:
            if prev_home is None:
                os.environ.pop('TERSER_HOME', None)
            else:
                os.environ['TERSER_HOME'] = prev_home
            shutil.rmtree(tmp, ignore_errors=True)
    rows = [{'host': h, 'category': c, 'command': cmd, 'server': srv, **v}
            for (h, c, cmd, srv), v in sorted(buckets.items())]
    return {'version': 2, 'source': 'native transcripts', 'sessions': sessions, 'groups': rows, 'skipped': skipped,
            'estimator': 'approximately 4 characters per token',
            'notes': ['Replays the real compressor on recorded text in a fresh isolated cache per session; no command is executed.',
                      'Avoided tokens are hypothetical, may be lossy, and exclude recovery/expansion cost and task outcomes (unavailable).',
                      'Provider-reported usage is not consulted; all token counts are estimates.']}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('transcript', type=Path, help='Local JSONL file; never executed')
    parser.add_argument('--inline-chars', type=int, default=4000)
    parser.add_argument('--native', choices=['claude', 'codex'], help='treat transcript as a native host transcript and replay the real compressor')
    args = parser.parse_args()
    if args.native:
        print(json.dumps(native_opportunity_report([(args.transcript, args.native)]), indent=2))
        return
    print(json.dumps(opportunity_report(args.transcript, inline_chars=args.inline_chars), indent=2))


if __name__ == '__main__':
    main()
