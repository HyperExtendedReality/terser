"""Compression/archive path audit: every savings category has a documented recovery story, and the
shared archive path behaves on redaction, non-text content, expiry and storage failure."""
import re
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from runtime import context_sandbox as sb
from runtime import output_compressor

ROOT = Path(__file__).resolve().parent.parent
SECRET = "sk-" + "Q1w2E3r4T5y6U7i8O9p0AsDf"

# category -> how the omitted material is recovered (audited; a new category must be added here).
RECOVERY = {
    "output_compress": "archive id + expand/search_sandbox",
    "bash_compress": "archive id + expand/search_sandbox",
    "cmd_delta": "baseline archive id; replay hint names the stored output",
    "fts_sandbox": "archive id + search_sandbox",
    "web_archive": "archive id + search_sandbox",
    "web_compact": "refetch the URL (content is public and re-requestable)",
    "read_dedup": "request_bypass / re-read the file (file is the source of truth)",
    "read_delta": "re-read the file with bypass",
    "read_symbol_delta": "re-read the file with bypass",
    "read_outline": "re-read the file or ranged read",
    "read_trim": "ranged read of the trimmed span",
    "mcp_dedup": "per-call no_dedup / re-issue the call",
    "search_repeat": "per-call no_dedup / re-issue the search",
    "code_mode": "bounded result with explicit full-output option",
    "form_repair": "no content removed (command text repair only)",
}


def _categories() -> set[str]:
    found: set[str] = set()
    pattern = re.compile(r'record_savings\(\s*(?:\n\s*)?"([a-z_]+)"')
    for path in list((ROOT / "runtime").glob("*.py")) + list((ROOT / "native" / "terser-fast" / "src").glob("*.rs")):
        found.update(pattern.findall(path.read_text(encoding="utf-8", errors="replace")))
    # Calls that pass the category on its own line after a conditional expression.
    for path in (ROOT / "runtime" / "read_funnel.py", ROOT / "runtime" / "index_mcp.py"):
        found.update(re.findall(r'"(read_delta|read_symbol_delta|fts_sandbox)"', path.read_text(encoding="utf-8", errors="replace")))
    return found


class CategoryRegistry(unittest.TestCase):
    def test_every_savings_category_has_an_audited_recovery_path(self):
        cats = _categories()
        self.assertTrue(cats, "no categories discovered")
        self.assertEqual(sorted(cats - set(RECOVERY)), [], "new savings category needs a recovery audit entry")
        self.assertEqual(sorted(c for c in RECOVERY if c not in cats and c not in {"bash_compress"}), [])


class SharedArchivePath(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.env = {"TERSER_HOME": str(Path(t.name) / "state")}

    def test_redacted_content_is_never_claimed_byte_exact_and_secret_not_recoverable(self):
        text = "\n".join(f"line {i}" for i in range(400)) + f"\ntoken={SECRET}\n"
        aid = sb.store_output(text, command="x", env=self.env)
        self.assertTrue(aid)
        out = sb.expand_output(aid, env=self.env)
        self.assertNotIn(SECRET, out)
        self.assertNotIn("byte-exact", sb.retrieval_hint(aid, "raw", env=self.env).lower())
        self.assertIsNone(sb.store_output(text, command="x", env=self.env, require_exact=True))

    def test_non_text_bytes_do_not_crash_and_roundtrip_lossily(self):
        text = "head\x00\x01\x02 binary � tail\n" * 50
        aid = sb.store_output(text, command="bin", env=self.env)
        self.assertTrue(aid)
        self.assertIsNotNone(sb.expand_output(aid, env=self.env))
        out, meta = output_compressor.compress_output(("\x00junk\n" * 3000), command="cat blob.bin", env=self.env)
        self.assertIsInstance(out, str)

    def test_expired_archive_is_not_recoverable_and_range_failures_are_none(self):
        aid = sb.store_output("body to expire\n" * 30, command="x", env=self.env)
        with closing(sb._connect(self.env)) as conn, conn:
            conn.execute("UPDATE blobs SET created_at = ? WHERE id = ?", (time.time() - 10 * 86400 * 365, aid))
        self.assertIsNone(sb.expand_output(aid, env=self.env))
        self.assertIsNone(sb.expand_output("not-an-id", env=self.env))

    def test_storage_failure_means_no_recovery_claim(self):
        big = "\n".join(f"row {i} " + "x" * 40 for i in range(4000))
        with mock.patch.object(sb, "store_output", return_value=None), \
                mock.patch.object(output_compressor, "_archive_full_output", return_value=None):
            out, meta = output_compressor.compress_output(big, command="pytest -q", env=self.env)
        self.assertIsNone(meta.get("archive_id"))
        self.assertNotIn("expand_sandbox", out)
        self.assertNotIn("terse expand", out)


if __name__ == "__main__":
    unittest.main()
