import unittest
from unittest.mock import patch

from runtime import output_compressor as compressor


class LogDedupTests(unittest.TestCase):
    def test_nonadjacent_normalization_and_signal_preservation(self):
        lines = [
            "2026-12-03 10:00:01 worker 12345678 /tmp/one completed",
            "WARNING worker failed 12345678",
            "2026-12-03 10:00:02 worker 87654321 /tmp/two completed",
            "other line",
            "2026-12-03 10:00:03 worker 55555555 /tmp/three completed",
            "WARNING worker failed 87654321",
        ]
        result = compressor.collapse_nonadjacent_log_lines("\n".join(lines), min_bytes=0)
        self.assertIn("[x3, last seen line 5]", result)
        self.assertIn(lines[1], result)
        self.assertIn(lines[5], result)
        self.assertIn("other line", result)
        self.assertNotIn(lines[2], result)

    def test_size_gate(self):
        text = "a\nb\na\nb\na"
        self.assertEqual(compressor.collapse_nonadjacent_log_lines(text), text)

    def test_archive_failure_does_not_apply_dedup(self):
        text = "\n".join(f"worker {i:08d} completed" for i in range(500))
        with patch.object(compressor, "_archive_full_output", return_value=None), patch.object(
            compressor, "collapse_nonadjacent_log_lines", wraps=compressor.collapse_nonadjacent_log_lines
        ) as dedup:
            compressor.compress_output(text, env={"TERSER_LOG_DEDUP": "1"}, max_chars=100000)
            dedup.assert_called_once()

    def test_not_enabled_by_default(self):
        with patch.object(compressor, "collapse_nonadjacent_log_lines") as dedup:
            compressor.compress_output("line\n" * 4000, env={}, max_chars=100000)
            dedup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
