"""Private-region removal precedes memory persistence and truncation."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.memory import MemoryStore
from runtime.redaction import contains_private_marker, contains_sensitive_data, redact
from runtime import read_funnel, unified_hook


class PrivateRegionTests(unittest.TestCase):
    def test_nested_unclosed_case_and_partial_markers(self):
        cases = {
            'before <private>hidden</private> after': 'before  after',
            'a <PRIVATE>outer <private>inner</private> tail</PRIVATE> b': 'a  b',
            'public <private>hidden': 'public ',
            'public <PRIVATE data="x"': 'public ',
            'public <pri': 'public ',
            'x </private> y': 'x  y',
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(redact(source), expected)

    def test_memory_removes_private_before_html_and_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / 'workspace'
            workspace.mkdir()
            store = MemoryStore(str(workspace), {'TERSER_HOME': str(root / 'state')})
            marker = 'NEVER_PERSIST_THIS_PRIVATE_CONTENT'
            # The script sanitizer must not erase the opening delimiter first.
            text = 'Visible <script><private></script>' + marker + '</private> preserved'
            record = store.capture(text, evidence='public <private>' + marker + '</private> evidence')
            self.assertIn('preserved', record['text'])
            self.assertNotIn(marker, json.dumps(store.export()))
            for file in (root / 'state').rglob('*'):
                if file.is_file():
                    self.assertNotIn(marker.encode(), file.read_bytes())

    def test_private_block_crossing_memory_limit_is_removed_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MemoryStore(str(root), {'TERSER_HOME': str(root / 'state')})
            record = store.capture('a' * 3990 + '<private>SECRET</private>end')
            self.assertNotIn('SECRET', record['text'])
            self.assertTrue(record['text'].endswith('end'))

    def test_background_job_does_not_persist_split_private_markers(self):
        payload = {'hook_event_name': 'Stop', 'content': [{'text': '<pri'}, {'text': 'vate>secret</private>'}]}
        self.assertTrue(contains_private_marker(payload))
        with tempfile.TemporaryDirectory() as tmp:
            env = {'TERSER_HOME': tmp}
            with patch.object(unified_hook, '_spawn_detached') as spawn:
                unified_hook._trigger_background_fold('claude', payload, env)
                spawn.assert_not_called()
            self.assertFalse((Path(tmp) / 'jobs').exists())

    def test_background_jobs_reject_credentials_and_partial_markers_before_lease(self):
        cases = [
            {'password': 'correct-horse-battery'},
            {'password': '123'},
            {'api_key': 'x'},
            {'command': 'curl -H "Authorization: Bearer abcdefghijklmnop"'},
            {'content': ['ghp_' + 'a' * 12, 'b' * 16]},
            {'content': 'public <pri'},
            {'<pri': {'vate>': 'secret'}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for payload in cases:
                with self.subTest(payload=payload):
                    self.assertTrue(contains_sensitive_data(payload))
                    with patch.object(unified_hook, '_touch_lease') as lease, patch.object(unified_hook, '_spawn_detached') as spawn:
                        unified_hook._trigger_background_fold('claude', payload, {'TERSER_HOME': tmp})
                        lease.assert_not_called()
                        spawn.assert_not_called()
            self.assertEqual(list(Path(tmp).rglob('*')), [])

    def test_background_job_guard_retains_ordinary_data(self):
        self.assertFalse(contains_sensitive_data({'event': 'Stop', 'text': 'Finished a normal task.'}))
        cyclic = []
        cyclic.append(cyclic)
        self.assertTrue(contains_sensitive_data(cyclic))

    def test_failed_background_spawn_removes_job_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = {'hook_event_name': 'Stop', 'text': 'ordinary context'}
            with patch.object(unified_hook, '_touch_lease', return_value=True), patch.object(unified_hook, '_spawn_detached', return_value=False):
                unified_hook._trigger_background_fold('claude', payload, {'TERSER_HOME': tmp})
            self.assertEqual(list((Path(tmp) / 'jobs').glob('*.json')), [])

    def test_read_cache_does_not_persist_private_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {'TERSER_HOME': tmp}
            store = {'reads': {'file': {'snapshot': 'visible <private>SECRET</private>'}}}
            read_funnel._save_store('session', store, 100, env)
            self.assertFalse((Path(tmp) / 'read-cache').exists())


if __name__ == '__main__':
    unittest.main()
