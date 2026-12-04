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

    def test_uuid_hex_number_path_normalization_and_error_lines_never_merged(self):
        rows = []
        for i in range(30):
            rows.append(f"2026-12-03 10:00:{i:02d} job 123e4567-e89b-12d3-a456-4266141740{i:02d} ptr 0xdeadbeef{i:02x} "
                        f"id 1234567{i:02d}0 file /var/tmp/run{i}/out.log done")
            rows.append(f"ERROR job 123e4567-e89b-12d3-a456-4266141740{i:02d} failed")
        text = chr(10).join(rows)
        result = compressor.collapse_nonadjacent_log_lines(text, min_bytes=0)
        self.assertIn("[x30, last seen line 59]", result)
        self.assertEqual(result.count("ERROR job"), 30)
        self.assertEqual(result.splitlines()[0].split(" [x")[0], rows[0])  # first occurrence kept, order kept

    def test_end_to_end_is_recoverable_via_archive_pointer(self):
        import tempfile
        text = chr(10).join(f"2026-12-03 10:00:00 worker {i:08d} completed task" for i in range(400))
        with tempfile.TemporaryDirectory() as td:
            env = {"TERSER_LOG_DEDUP": "1", "TERSER_HOME": td}
            out = compressor.compress_output(text, command="make test", env=env, max_chars=100000)
            served = out[0] if isinstance(out, tuple) else out
            self.assertIn("lossy log deduplication", served)
            self.assertIn("last seen line", served)
            self.assertLess(len(served), len(text))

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
