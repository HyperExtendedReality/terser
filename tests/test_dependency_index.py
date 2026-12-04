import tempfile
import unittest
from pathlib import Path
from runtime import index_mcp


class DependencyIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.site = self.root / 'site-packages'
        self.site.mkdir()
        self.pkg = self.site / 'demo'
        self.pkg.mkdir()
        (self.pkg / '__init__.py').write_text('def hello():\n    return 42\n', encoding='utf-8')
        info = self.site / 'demo_dist-1.2.dist-info'
        info.mkdir()
        (info / 'METADATA').write_text('Metadata-Version: 2.1\nName: demo-dist\nVersion: 1.2\n', encoding='utf-8')
        (info / 'RECORD').write_text('demo/__init__.py,,\n', encoding='utf-8')
        self.info = info
        self.env = {'HOME': str(self.root), 'USERPROFILE': str(self.root), 'TERSER_HOME': str(self.root / 'state')}

    def tearDown(self):
        self.tmp.cleanup()

    def invoke(self):
        return index_mcp.dispatch_action('index_python_dependency', {'site_packages': str(self.site), 'distribution': 'demo_dist', 'package': 'demo'}, env=self.env)

    def test_indexes_selected_package_and_reports_provenance(self):
        result = self.invoke()
        self.assertNotIn('error', result)
        self.assertEqual(result['dependency']['version'], '1.2')
        self.assertEqual(Path(result['dependency']['origin']), self.pkg)
        self.assertEqual(result['dependency']['lockfile_match'], 'not checked')

    def test_rejects_unowned_files_and_editable(self):
        (self.pkg / 'foreign.py').write_text('x = 1', encoding='utf-8')
        self.assertIn('not owned', self.invoke()['error'])
        (self.pkg / 'foreign.py').unlink()
        (self.info / 'direct_url.json').write_text('{"dir_info":{"editable":true}}', encoding='utf-8')
        self.assertIn('Editable', self.invoke()['error'])

    def test_missing_metadata_and_invalid_paths_fail_closed(self):
        (self.info / 'RECORD').unlink()
        self.assertIn('RECORD', self.invoke()['error'])
        self.assertIn('error', index_mcp.index_python_dependency('relative', 'demo-dist', 'demo'))
        self.assertIn('error', index_mcp.index_python_dependency(str(self.site), 'demo-dist', '../demo'))

    def test_lockfile_pin_match_mismatch_and_unpinned(self):
        lock = self.root / 'requirements.txt'
        for body, expect in (('demo-dist==1.2\n', 'match'), ('Demo_Dist==9.9 ; python_version>"3"\n', 'mismatch'),
                             ('other==1\n', 'not pinned')):
            lock.write_text(body, encoding='utf-8')
            r = index_mcp.dispatch_action('index_python_dependency', {'site_packages': str(self.site), 'distribution': 'demo_dist',
                                                                      'package': 'demo', 'lockfile': str(lock)}, env=self.env)
            self.assertTrue(r['dependency']['lockfile_match'].startswith(expect), r)
        r = index_mcp.index_python_dependency(str(self.site), 'demo-dist', 'demo', env=self.env, lockfile='rel.txt')
        self.assertEqual(r['dependency']['lockfile_match'], 'lockfile unreadable')

    def test_binary_only_and_ambiguous_environments_fail_closed(self):
        (self.site / 'native').mkdir()
        (self.site / 'native' / 'mod.pyd').write_bytes(b'MZ')
        self.assertIn('error', index_mcp.index_python_dependency(str(self.site), 'demo-dist', 'native', env=self.env))
        dup = self.site / 'demo_dist-2.0.dist-info'
        dup.mkdir()
        (dup / 'METADATA').write_text('Metadata-Version: 2.1\nName: demo-dist\nVersion: 2.0\n', encoding='utf-8')
        self.assertIn('ambiguous', self.invoke()['error'])
        other = self.root / 'other-site'
        other.mkdir()
        self.assertIn('not found', index_mcp.index_python_dependency(str(other), 'demo-dist', 'demo', env=self.env)['error'])

    def test_symlinked_package_and_source_rejected(self):
        target = self.root / 'elsewhere'
        target.mkdir()
        (target / '__init__.py').write_text('x = 1\n', encoding='utf-8')
        try:
            (self.site / 'linked').symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        self.assertIn('error', index_mcp.index_python_dependency(str(self.site), 'demo-dist', 'linked', env=self.env))


if __name__ == '__main__':
    unittest.main()

