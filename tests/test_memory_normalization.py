"""Memory matching remains consistent regardless of SQLite FTS availability."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.memory import MemoryStore


class MemoryNormalizationTests(unittest.TestCase):
    def test_full_scan_keeps_best_matches_across_kinds_and_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            store = MemoryStore(str(workspace), {"TERSER_HOME": str(root / "state")})
            expected = store.capture("Straße number", kind="fact")
            store.capture("Strasse unrelated", kind="fact")
            store.capture("STRASSE NUMBER", kind="episode", session_id="session", evidence="observed")
            for index in range(100):
                store.capture(f"unrelated record {index}", kind="fact")
            results = store.recall("strasse number", kind="fact", limit=1, explain=True)
            self.assertEqual([row["id"] for row in results], [expected["id"]])
            self.assertTrue(results[0]["recall_reason"]["phrase_in_text"])

    def test_casefold_and_token_boundaries_with_and_without_fts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            store = MemoryStore(str(workspace), {"TERSER_HOME": str(root / "state")})
            cases = [
                ("Straße", "STRASSE"),
                ("café", "CAFÉ"),
                ("prefix_under_score suffix", "prefix_under_score"),
                ("日本語 test", "日本語"),
                ("mixed 日本語 text", "日本語"),
            ]
            for text, _ in cases:
                store.capture(text)
            for _, query in cases:
                with self.subTest(query=query):
                    with_fts = [item["id"] for item in store.recall(query)]
                    with patch("runtime.memory._has_fts", return_value=False):
                        without_fts = [item["id"] for item in store.recall(query)]
                    self.assertTrue(with_fts)
                    self.assertEqual(with_fts, without_fts)
            self.assertEqual(store.recall("not_present"), [])


if __name__ == "__main__":
    unittest.main()
