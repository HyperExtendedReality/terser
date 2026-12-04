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


if __name__ == '__main__':
    unittest.main()

