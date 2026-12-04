import unittest

from runtime import context_sandbox


class SandboxChunkBytesTests(unittest.TestCase):
    def test_long_unicode_line_is_bounded_and_reconstructable(self):
        line = "é🙂alpha" * 5000
        chunks = context_sandbox._chunk_lines([line])
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(body for _, _, body in chunks), line)
        for start, end, body in chunks:
            self.assertEqual((start, end), (1, 1))
            self.assertLessEqual(len(body.encode("utf-8")), context_sandbox._MAX_CHUNK_BYTES)

    def test_large_fence_preserves_line_numbers(self):
        lines = ["# Title", "```", "🙂" * 9000, "needle", "```"]
        chunks = context_sandbox._chunk_lines(lines)
        self.assertEqual("".join(body for _, _, body in chunks), "\n".join(lines))
        self.assertTrue(any(start <= 4 <= end and "needle" in body for start, end, body in chunks))
        self.assertTrue(all(len(body.encode("utf-8")) <= context_sandbox._MAX_CHUNK_BYTES for _, _, body in chunks))

    def test_whitespace_only_fragment_is_not_lost(self):
        limit = context_sandbox._MAX_CHUNK_BYTES
        line = "a" * limit + " " * limit + "終"
        chunks = context_sandbox._chunk_lines([line])
        self.assertEqual("".join(body for _, _, body in chunks), line)
        self.assertTrue(all((start, end) == (1, 1) for start, end, _ in chunks))


if __name__ == "__main__":
    unittest.main()
