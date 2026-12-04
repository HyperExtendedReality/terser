import os
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

from runtime import context_sandbox as sb
from runtime import redaction

SECRET = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEvQIBADANBgkq\n-----END RSA PRIVATE KEY-----"


def disk_bytes(root: Path, skip=()) -> bytes:
    data = b""
    for p in root.rglob("*"):
        if p.is_file() and not any(part in skip for part in p.relative_to(root).parts):
            data += p.read_bytes()
    return data


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "state"
        self.env = {"TERSER_HOME": str(self.root)}
        self.ws = str(Path(self.tmp.name) / "ws")

    def tearDown(self):
        self.tmp.cleanup()

    def store(self, text, sid="s1", ws=None, command="cmd", env=None):
        return sb.store_output(text, command=command, session_id=sid, workspace=ws or self.ws, env=env or self.env)


class OwnershipTests(Base):
    def test_shared_content_survives_one_session_purge_and_explicit_id_purge_removes_all(self):
        a = self.store("shared body line", "one")
        self.assertEqual(a, self.store("shared body line", "two"))
        sb.purge_archives(session_id="one", env=self.env)
        self.assertIn("shared body", sb.expand_output(a, env=self.env))
        sb.purge_archives(archive_id=a, env=self.env)
        self.assertIsNone(sb.expand_output(a, env=self.env))

    def test_concurrent_writers_keep_every_owner(self):
        errors = []

        def work(i):
            try:
                for _ in range(3):
                    self.store("same concurrent content", f"sess{i}")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        with closing(sb._connect(self.env)) as conn:
            owners = {r[0] for r in conn.execute("SELECT session_id FROM blob_references")}
        self.assertTrue({f"sess{i}" for i in range(4)} <= owners)
        for i in range(3):
            sb.purge_archives(session_id=f"sess{i}", env=self.env)
        self.assertIsNotNone(sb.expand_output(self.store("same concurrent content", "sess3"), env=self.env))

    def test_ownerless_blob_is_pinned_on_reopen_and_integrity_repairs_orphans(self):
        aid = self.store("legacy content")
        with closing(sb._connect(self.env)) as conn, conn:
            conn.execute("DELETE FROM blob_references")
            conn.execute("INSERT INTO blob_references VALUES ('deadbeefdead', 'ghost')")
        rep = sb.archive_integrity(env=self.env)
        self.assertEqual((rep["ownerless_blobs"], rep["dangling_references"]), (1, 1))
        rep = sb.archive_integrity(repair=True, env=self.env)
        self.assertTrue(rep["repaired"])
        again = sb.archive_integrity(env=self.env)
        self.assertEqual((again["ownerless_blobs"], again["dangling_references"]), (0, 0))
        sb.purge_archives(session_id="s1", env=self.env)
        self.assertIsNotNone(sb.expand_output(aid, env=self.env))  # legacy pin keeps it

    def test_epoch_advances_on_delete_and_reference_validity(self):
        from runtime import archive_recovery as rec
        aid = self.store("epoch content")
        epoch = sb.archive_epoch(self.env)
        self.assertTrue(rec.reference_still_valid(aid, epoch, env=self.env))
        self.assertFalse(rec.reference_still_valid(aid, None, env=self.env))
        sb.purge_archives(archive_id=aid, env=self.env)
        self.assertNotEqual(sb.archive_epoch(self.env), epoch)
        self.assertFalse(rec.reference_still_valid(aid, epoch, env=self.env))


class PrivacyTests(Base):
    def test_private_regions_never_reach_disk_on_any_path(self):
        marker = "TOPSECRETMARKER"
        text = f"visible one\n<private>{marker} a\n<PRIVATE>{marker} nested</private>{marker} b</private>\nvisible two\n<private>{marker} unclosed"
        aid = self.store(text, command=f"run <private>{marker}</private> x")
        sb.record_session_event("s1", self.ws, "cmd", f"did <private>{marker}</private> thing", env=self.env)
        f = Path(self.tmp.name) / "doc.txt"
        f.write_text(text, encoding="utf-8")
        sb.index_file(str(f), env=self.env)
        side = self.root / "raw-archives"
        side.mkdir(parents=True, exist_ok=True)
        (side / "abcdef123456.txt").write_text(text, encoding="utf-8")
        sb.expand_output("abcdef123456", env=self.env)
        out = sb.expand_output(aid, env=self.env) + (sb.query_output(aid, "visible", env=self.env) or "")
        self.assertIn("visible one", out)
        self.assertIn("visible two", out)
        self.assertNotIn(marker, out)
        from runtime import error_log
        error_log._reset_rate_limits()
        error_log.log_error("c", ValueError(f"x <private>{marker}</private>"), event="e", env=self.env)
        # The native `terser-fast exec` sidecar is raw by design (the test wrote it); everything
        # Python persists must be clean.
        self.assertNotIn(marker.encode(), disk_bytes(self.root, skip=("raw-archives",)))

    def test_error_log_redacts_metadata_fields(self):
        from runtime import error_log
        error_log._reset_rate_limits()
        error_log.log_error("comp", RuntimeError("x"), event=f"token={SECRET}", session_id=f"password=hunter2hunter2", env=self.env)
        raw = disk_bytes(self.root)
        self.assertNotIn(SECRET.encode(), raw)
        self.assertNotIn(b"hunter2hunter2", raw)

    def test_split_private_filter_matches_whole_input_result(self):
        text = "a<priv" + "ate>hidden</pri" + "vate>b <PRIVATE>tail"
        f = redaction.PrivateRegionFilter()
        out = "".join(f.feed(text[i:i + 3]) for i in range(0, len(text), 3)) + f.finish()
        self.assertEqual(out, redaction.strip_private_regions(text))
        self.assertNotIn("hidden", out)
        self.assertNotIn("tail", out)

    def test_split_long_private_tag_does_not_leak(self):
        text = "visible <private attr='" + "x" * 400 + "'>TOPSECRET</private> after"
        expected = redaction.strip_private_regions(text)
        for size in (1, 32, 256, 300, 420):
            f = redaction.PrivateRegionFilter()
            out = "".join(f.feed(text[i:i + size]) for i in range(0, len(text), size)) + f.finish()
            self.assertEqual(out, expected)
            self.assertNotIn("TOPSECRET", out)

    def test_split_tag_with_nested_angle_bracket_does_not_leak(self):
        text = "before <private attr='<unfinished'>TOPSECRET</private> after"
        expected = redaction.strip_private_regions(text)
        for size in (1, 4, 20, 35):
            f = redaction.PrivateRegionFilter()
            out = "".join(f.feed(text[i:i + size]) for i in range(0, len(text), size)) + f.finish()
            self.assertEqual(out, expected)

    def test_strict_mode_differential_on_disk_artifacts(self):
        samples = {
            "traceback": "Traceback (most recent call last):\n  File \"x.py\", line 1, in f\nValueError: boom",
            "migration": "CREATE TABLE users_zzmark (id int);",
            "pem": f"key\n{PEM}\n",
            "secret": f"token line\nOPENAI_API_KEY={SECRET}\n",
        }
        strict = dict(self.env, TERSER_SENSITIVE_PERSISTENCE_GUARD="1")
        for kind, text in samples.items():
            self.assertIn(kind, redaction.sensitive_kinds(text))
            self.assertIsNone(self.store(text, env=strict), kind)
        self.assertNotIn(b"users_zzmark", disk_bytes(self.root))
        self.assertNotIn(b"MIIEvQIBADANBgkq", disk_bytes(self.root))
        # default mode: stored, but credentials are still redacted on disk
        self.assertIsNotNone(self.store(samples["secret"]))
        self.assertNotIn(SECRET.encode(), disk_bytes(self.root))
        self.assertIsNotNone(self.store(samples["migration"]))

    def test_strict_mode_blocks_sidecar_recovery(self):
        side = self.root / "raw-archives"
        side.mkdir(parents=True)
        (side / "abcdef123456.txt").write_text(samples_tb := "Traceback (most recent call last):\n  File \"a.py\", line 2\n", encoding="utf-8")
        strict = dict(self.env, TERSER_SENSITIVE_PERSISTENCE_GUARD="1")
        self.assertIsNone(sb.expand_output("abcdef123456", env=strict))

    def test_binary_file_not_indexed(self):
        p = Path(self.tmp.name) / "b.bin"
        p.write_bytes(b"abc\x00\x01\x02" * 10)
        self.assertIn("error", sb.index_file(str(p), env=self.env))


class SearchTests(Base):
    def search(self, query="needle", **kw):
        return sb.search_archives(query, workspace=self.ws, env=self.env, **kw)

    def test_multi_workspace_authorization_and_restart_flag(self):
        other = str(Path(self.tmp.name) / "other")
        self.store("needle in one", "a")
        self.store("needle in two", "b", ws=other)
        both = sb.search_archives("needle", workspace=[self.ws, other], env=self.env)
        self.assertEqual(len(both["results"]), 2)
        denied = sb.search_archives("needle", workspace=[self.ws, other], allowed_workspaces=[self.ws], env=self.env)
        self.assertIn("error", denied)
        self.assertFalse(denied["authorized"])
        first = sb.search_archives("needle", workspace=[self.ws, other], limit=1, env=self.env)
        self.store("needle in three", "c")
        stale = sb.search_archives("needle", workspace=[self.ws, other], limit=1, cursor=first["next_cursor"], env=self.env)
        self.assertTrue(stale["restart_required"])

    def test_byte_budget_never_skips_and_truncates_oversized_hit(self):
        for i in range(6):
            self.store("needle " + ("word%d " % i) * 300, f"s{i}")
        seen, cursor, pages = [], None, 0
        while True:
            page = self.search(limit=50, max_bytes=2048, cursor=cursor)
            self.assertNotIn("error", page)
            seen += [r["archive_id"] for r in page["results"]]
            pages += 1
            cursor = page["next_cursor"]
            self.assertLess(len(str(page).encode()), 6000)
            if not cursor:
                break
        self.assertEqual(len(seen), 6)
        self.assertEqual(len(set(seen)), 6)
        self.assertGreater(pages, 1)

    def test_unicode_equal_scores_and_deletion_between_pages(self):
        for i in range(3):
            self.store(f"needle héllo wörld {i}", f"u{i}")
        first = self.search(limit=1)
        sb.purge_archives(session_id="u0", env=self.env)
        self.assertTrue(self.search(limit=1, cursor=first["next_cursor"]).get("restart_required"))


class ChunkTests(unittest.TestCase):
    def test_long_single_line_multibyte_and_reconstruction(self):
        from runtime import archive_chunks as ac
        text = "x\n" + ("héllo😀" * 4000) + "\n" + "tail\n"
        chunks = ac.chunk_by_bytes(text, 30, 512)
        self.assertEqual(ac.reconstruct(chunks), text)
        self.assertTrue(all(len(c["text"].encode()) <= 512 for c in chunks))
        pos = 0
        for c in chunks:
            self.assertEqual(c["byte_start"], pos)
            pos = c["byte_end"]
        self.assertEqual(pos, len(text.encode()))

    def test_indexed_chunks_bounded_and_original_recoverable(self):
        with tempfile.TemporaryDirectory() as t:
            env = {"TERSER_HOME": t}
            minified = "{" + ",".join(f'"k{i}":"vé{i}"' for i in range(6000)) + "}"
            text = "```\n" + minified + "\n```\nneedlefind here\n"
            aid = sb.store_output(text, command="c", env=env, session_id="s", workspace=t)
            self.assertEqual(sb.expand_output(aid, env=env), text)
            for s, e, body in sb._chunk_lines(text.splitlines()):
                self.assertLessEqual(len(body.encode()), sb._MAX_CHUNK_BYTES)
            self.assertIn("needlefind", sb.query_output(aid, "needlefind", env=env))

    def test_native_result_is_verified(self):
        from unittest.mock import patch
        from runtime import archive_chunks as ac
        class K:
            @staticmethod
            def chunk_by_bytes(t, l, b):
                return [{"start_line": 1, "end_line": 1, "byte_start": 0, "byte_end": 1, "text": "WRONG"}]
        with patch.dict("sys.modules", {"runtime.native_kernels": K}), patch("runtime.native_kernels", K, create=True):
            self.assertEqual(ac.reconstruct(ac.chunk_by_bytes("abc\n", 5, 100)), "abc\n")


if __name__ == "__main__":
    unittest.main()
