import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from runtime.index_mcp import _parser_package_fingerprint


class ParserPackageFingerprintTests(unittest.TestCase):
    def test_grammar_replacement_and_removal_change_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            grammar = root / 'bindings' / 'language.pyd'
            grammar.parent.mkdir()
            grammar.write_bytes(b'first')
            spec = SimpleNamespace(submodule_search_locations=[str(root)], origin=None)
            original = _parser_package_fingerprint(spec)
            grammar.write_bytes(b'other')  # Same size and package version.
            replacement = _parser_package_fingerprint(spec)
            self.assertNotEqual(original, replacement)
            grammar.unlink()
            self.assertNotEqual(replacement, _parser_package_fingerprint(spec))

    def test_bytecode_cache_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '__init__.py').write_text('pass', encoding='utf-8')
            spec = SimpleNamespace(submodule_search_locations=[str(root)], origin=None)
            original = _parser_package_fingerprint(spec)
            cache = root / '__pycache__'
            cache.mkdir()
            (cache / 'cached.pyc').write_bytes(b'generated')
            self.assertEqual(original, _parser_package_fingerprint(spec))


if __name__ == '__main__':
    unittest.main()
