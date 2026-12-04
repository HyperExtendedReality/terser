import json
import tempfile
import unittest
from pathlib import Path

from scripts.opportunity_report import opportunity_report


class OpportunityReportTests(unittest.TestCase):
    def test_session_isolation_private_and_side_effect_free(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'input.jsonl'
            records = [
                {'host': 'codex', 'session_id': 'a', 'command': 'git status', 'output': 'abcdefgh'},
                {'host': 'codex', 'session_id': 'a', 'command': 'git status', 'output': 'abcdefgh'},
                {'host': 'codex', 'session_id': 'b', 'command': 'git status', 'output': 'abcdefgh'},
                {'host': 'codex', 'command': 'delete important-files', 'output': '<private>secret</private>'},
                {'host': 'codex', 'command': 'git status', 'output': {'content': 'not text'}},
            ]
            path.write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')
            before = path.read_bytes()
            result = opportunity_report(path, inline_chars=4)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual([p.name for p in Path(temp).iterdir()], ['input.jsonl'])
            row = result['groups'][0]
            self.assertEqual(row['records'], 3)
            self.assertEqual(row['estimated_input_tokens'], 6)
            self.assertEqual(row['hypothetical_inline_tokens'], 3)
            self.assertEqual(row['hypothetical_duplicate_tokens'], 2)
            self.assertEqual(result['skipped']['private'], 1)
            self.assertEqual(result['skipped']['missing_output'], 1)
            self.assertNotIn('secret', json.dumps(result))
            self.assertNotIn('abcdefgh', json.dumps(result))
            self.assertEqual(result, opportunity_report(path, inline_chars=4))

    def test_missing_session_does_not_deduplicate(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'input.jsonl'
            path.write_text('{"output":"same"}\n{"output":"same"}\n', encoding='utf-8')
            self.assertEqual(opportunity_report(path)['groups'][0]['hypothetical_duplicate_tokens'], 0)


if __name__ == '__main__':
    unittest.main()
