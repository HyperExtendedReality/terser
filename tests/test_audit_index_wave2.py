"""Same-version grammar replacement invalidates unchanged files; concurrent refresh stays consistent."""
import importlib.util
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from runtime import index_mcp


class GrammarFixture(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.env = {"TERSER_HOME": str(self.root / "state"), "TERSER_INDEX_PATH": str(self.root / "index")}
        self.pack = self.root / "fake_language_pack"
        (self.pack / "bindings").mkdir(parents=True)
        self.grammar = self.pack / "bindings" / "python.so"
        self.grammar.write_bytes(b"A" * 2048)
        self.src = self.root / "repo"
        self.src.mkdir()
        for i in range(3):
            (self.src / f"m{i}.py").write_text(f"def fn_{i}():\n    return {i}\n", encoding="utf-8")
        real = importlib.util.find_spec
        pack = self.pack

        def fake(name, *a, **k):
            if name == "tree_sitter_language_pack":
                return SimpleNamespace(submodule_search_locations=[str(pack)], origin=None)
            return real(name, *a, **k)

        p = mock.patch("importlib.util.find_spec", fake)
        p.start()
        self.addCleanup(p.stop)
        self._old = os.environ.pop("TERSER_DISABLE_TREE_SITTER", None)
        self.addCleanup(lambda: self._old is None or os.environ.__setitem__("TERSER_DISABLE_TREE_SITTER", self._old))

    def reindex(self):
        return index_mcp.index_folder(str(self.src), env=self.env)

    def replace_grammar(self, data, bump_mtime=True):
        before = self.grammar.stat()
        self.grammar.write_bytes(data)
        if bump_mtime:
            os.utime(self.grammar, ns=(before.st_atime_ns, before.st_mtime_ns + 5_000_000_000))


class SameVersionGrammarReplacement(GrammarFixture):
    def test_unchanged_grammar_reuses_all_rows(self):
        self.reindex()
        res = self.reindex()
        self.assertEqual((res["reused"], res["reparsed"]), (3, 0))

    def test_same_size_same_version_replacement_reparses_unchanged_sources(self):
        self.reindex()
        self.replace_grammar(b"B" * 2048)  # identical size and package version
        res = self.reindex()
        self.assertEqual((res["reused"], res["reparsed"]), (0, 3))
        self.assertEqual(self.reindex()["reused"], 3)

    def test_rollback_to_previous_grammar_reparses_again(self):
        self.reindex()
        self.replace_grammar(b"B" * 2048)
        self.reindex()
        self.replace_grammar(b"A" * 2048)
        res = self.reindex()
        self.assertEqual(res["reparsed"], 3)

    def test_large_grammar_memo_still_detects_replacement(self):
        big = b"x" * (2 * 1024 * 1024)
        self.grammar.write_bytes(big)
        spec = SimpleNamespace(submodule_search_locations=[str(self.pack)], origin=None)
        first = index_mcp._parser_package_fingerprint(spec)
        self.assertEqual(first, index_mcp._parser_package_fingerprint(spec))  # memoized path
        self.replace_grammar(b"y" * len(big))
        self.assertNotEqual(first, index_mcp._parser_package_fingerprint(spec))

    def test_config_toggle_disabling_tree_sitter_rebuilds_rows(self):
        self.reindex()
        with mock.patch.dict(os.environ, {"TERSER_DISABLE_TREE_SITTER": "1"}):
            res = self.reindex()
            self.assertEqual((res["reused"], res["reparsed"]), (0, 3))
        self.assertEqual(self.reindex()["reparsed"], 3)  # re-enabling is a generation change too

    def test_large_grammar_is_hashed_once_until_it_changes(self):
        self.grammar.write_bytes(b"z" * (2 * 1024 * 1024))
        spec = SimpleNamespace(submodule_search_locations=[str(self.pack)], origin=None)
        index_mcp._parser_package_fingerprint(spec)
        opened: list[str] = []
        real_open = Path.open

        def counting(self_, *a, **k):
            opened.append(self_.name)
            return real_open(self_, *a, **k)

        with mock.patch.object(Path, "open", counting):
            index_mcp._parser_package_fingerprint(spec)
        self.assertNotIn("python.so", opened)


class ConcurrentRefresh(GrammarFixture):
    def test_concurrent_refresh_after_grammar_change_converges(self):
        self.reindex()
        self.replace_grammar(b"C" * 2048)
        outcomes: list = []

        def run():
            try:
                outcomes.append(self.reindex())
            except Exception as exc:  # a retry-style failure is acceptable, corruption is not
                outcomes.append(exc)

        threads = [threading.Thread(target=run) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        self.assertEqual(len(outcomes), 3)
        final = self.reindex()
        self.assertEqual(final["reparsed"] + final["reused"], 3)
        again = self.reindex()
        self.assertEqual((again["reused"], again["reparsed"]), (3, 0))
        repo = again["repo"]
        res = index_mcp.dispatch_action("search_symbols", {"repo": repo, "query": "fn_1"}, env=self.env)
        self.assertIn("fn_1", str(res))

    def test_edit_during_grammar_change_is_not_lost(self):
        self.reindex()
        self.replace_grammar(b"D" * 2048)
        (self.src / "m0.py").write_text("def renamed_fn():\n    return 0\n", encoding="utf-8")
        repo = self.reindex()["repo"]
        res = index_mcp.dispatch_action("search_symbols", {"repo": repo, "query": "renamed_fn"}, env=self.env)
        self.assertIn("renamed_fn", str(res))


if __name__ == "__main__":
    unittest.main()
