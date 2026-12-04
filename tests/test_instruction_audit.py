import tempfile
import sqlite3
from unittest.mock import patch
from contextlib import closing
import unittest
from pathlib import Path

from runtime.config_auditor import audit_workspace, format_audit


class InstructionAuditTests(unittest.TestCase):
    def test_scoped_paths_and_duplicate_are_advisory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'src').mkdir()
            repeated = 'Always examine the existing tests before modifying application behavior.'
            (root / 'AGENTS.md').write_text(repeated + '\nSee `missing/config.py`.\n', encoding='utf-8')
            (root / 'src' / 'AGENTS.md').write_text(repeated + '\n', encoding='utf-8')
            report = audit_workspace(tmp, home=root / 'home')
            self.assertEqual(report['scoped_files'][0]['path'], 'src/AGENTS.md')
            self.assertTrue(any('PATH REVIEW' in w and 'conditional' in w for w in report['warnings']))
            self.assertTrue(any('REPEATED INSTRUCTION' in w for w in report['warnings']))
            self.assertIn('subtree scope', format_audit(report))
            self.assertEqual((root / 'AGENTS.md').read_text(encoding='utf-8'), repeated + '\nSee `missing/config.py`.\n')

    def test_existing_and_dynamic_paths_are_not_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'src').mkdir()
            (root / 'src' / 'main.py').write_text('', encoding='utf-8')
            (root / 'AGENTS.md').write_text('See `src/main.py` and `src/{name}.py`.\n', encoding='utf-8')
            report = audit_workspace(tmp, home=root / 'home')
            self.assertFalse(any('PATH REVIEW' in w for w in report['warnings']))

    def test_symbol_suggestions_are_indexed_advisory_names(self):
        from runtime.config_auditor import _stale_symbol_warnings
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'index.db'
            with closing(sqlite3.connect(db)) as conn:
                conn.execute('CREATE TABLE symbols (name TEXT)')
                conn.executemany('INSERT INTO symbols VALUES (?)', [('save_record',), ('load_record',)])
                conn.commit()
            with patch('runtime.index_bridge.workspace_index_summary', return_value={'repo': 'repo'}), \
                 patch('runtime.index_mcp._db_path', return_value=db):
                warnings = _stale_symbol_warnings(root, 'AGENTS.md', 'Use `save_recrod` and `load_record`.')
            self.assertEqual(len(warnings), 1)
            self.assertIn('save_recrod', warnings[0])
            self.assertIn('save_record', warnings[0])
            self.assertIn('only suggestions', warnings[0])
            self.assertNotIn('`load_record`', warnings[0])

    def test_repeated_instruction_has_locations_without_assuming_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('a', 'b'):
                (root / name).mkdir()
                (root / name / 'AGENTS.md').write_text(
                    'Always examine the existing tests before modifying application behavior.\n', encoding='utf-8')
            report = audit_workspace(tmp, home=root / 'home')
            repeated = next(w for w in report['warnings'] if 'REPEATED INSTRUCTION' in w)
            self.assertIn('a/AGENTS.md:1', repeated)
            self.assertIn('b/AGENTS.md:1', repeated)
            self.assertIn('whether these files apply', repeated)

    def test_scope_overlap_and_per_file_tokens_are_reported_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'sub').mkdir()
            body = 'Prefer small focused changes in this repository' + chr(10)
            for p in ('AGENTS.md', 'CLAUDE.md', 'sub/AGENTS.md'):
                (root / p).write_text(body, encoding='utf-8')
            report = audit_workspace(tmp, home=root / 'home')
            self.assertTrue(any('SCOPE OVERLAP' in w for w in report['warnings']))
            self.assertTrue(all(f['tokens'] > 0 for f in report['files']))
            self.assertEqual(report['scoped_files'][0]['path'], 'sub/AGENTS.md')
            for p in ('AGENTS.md', 'CLAUDE.md', 'sub/AGENTS.md'):
                self.assertEqual((root / p).read_text(encoding='utf-8'), body)


if __name__ == '__main__':
    unittest.main()
