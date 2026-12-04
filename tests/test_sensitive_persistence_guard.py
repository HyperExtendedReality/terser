import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from runtime import context_sandbox, error_log, output_compressor, read_funnel, redaction, unified_hook


class SensitivePersistenceGuardTests(unittest.TestCase):
    def test_guard_blocks_supported_disk_paths_and_preserves_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"TERSER_HOME": tmp, "TERSER_SENSITIVE_PERSISTENCE_GUARD": "1"}
            cases = ["Traceback (most recent call last):\n  File \"x.py\", line 4\nValueError",
                     "CREATE TABLE clients (name TEXT);", "-----BEGIN PRIVATE KEY-----\nsecret\n-----END PRIVATE KEY-----",
                     "password=supersecret"]
            for text in cases:
                with self.subTest(text=text):
                    self.assertTrue(redaction.blocks_sensitive_persistence({"value": text}, env=env))
                    self.assertIsNone(context_sandbox.store_output(text, env=env))
                    self.assertIsNone(output_compressor._archive_full_output(text, env=env))
                    read_funnel._save_store("session", {"reads": {"file": {"snapshot": text}}}, 0, env)
                    error_log.log_error("test", message=text, env=env)
            self.assertFalse(any(p.is_file() for p in Path(tmp).rglob('*')))
            result, meta = output_compressor.compress_output(cases[0] * 1000, env=env)
            self.assertEqual(result, cases[0] * 1000)
            self.assertIsNone(meta.get("archive_id"))

    def test_guard_is_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"TERSER_HOME": tmp}
            self.assertFalse(redaction.blocks_sensitive_persistence("CREATE TABLE t(id INT)", env=env))
            self.assertTrue(context_sandbox.store_output("CREATE TABLE t(id INT)", env=env))

    def test_guard_refuses_to_ingest_existing_diagnostic_sidecars_and_spools(self):
        from runtime.sqlite_store import spool_write
        with tempfile.TemporaryDirectory() as tmp:
            env = {"TERSER_HOME": tmp, "TERSER_SENSITIVE_PERSISTENCE_GUARD": "1"}
            sidecars = context_sandbox._raw_archives_dir(env)
            sidecars.mkdir(parents=True)
            (sidecars / "abcdef.txt").write_text("CREATE TABLE private_data (id INT);", encoding="utf-8")
            spool_write(context_sandbox._sandbox_spool_dir(env),
                        {"op": "event", "sid": "s", "sum": "Traceback (most recent call last):\nsecret", "ts": time.time()})
            with closing(context_sandbox._connect(env)) as conn:
                self.assertFalse(context_sandbox._ingest_raw_archive(conn, "abcdef", env))
                self.assertEqual(context_sandbox._drain_sandbox_spool(conn, env), 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM session_events").fetchone()[0], 0)

    def test_guard_does_not_wrap_native_or_python_commands(self):
        cfg = {"bash_compress": True, "sensitive_persistence_guard": True}
        for command in ("git status", "git status && git diff", "cd project && git status"):
            with self.subTest(command=command):
                self.assertEqual(unified_hook._wrap_command_for_compression(command, cfg), (None, False))

    def test_memory_guard_blocks_before_writes_and_preserves_existing_record(self):
        from runtime.memory import MemoryStore
        with tempfile.TemporaryDirectory() as tmp:
            env = {"TERSER_HOME": tmp, "TERSER_SENSITIVE_PERSISTENCE_GUARD": "1"}
            store = MemoryStore(tmp, env=env)
            with self.assertRaisesRegex(ValueError, "sensitive persistence guard"):
                store.capture("CREATE TABLE customers (name TEXT)")
            self.assertFalse(any(p.is_file() for p in Path(tmp).rglob('*')))
            saved = store.capture("ordinary note")
            for action in (
                lambda: store.edit(saved["id"], "Traceback (most recent call last):\nsecret"),
                lambda: store.add_provenance(saved["id"], "source", "password=secretvalue"),
                lambda: store.set_claim(saved["id"], "config", "<private>secret</private>"),
            ):
                with self.assertRaisesRegex(ValueError, "sensitive persistence guard"):
                    action()
            self.assertEqual(store.details([saved["id"]])[0]["text"], "ordinary note")
            self.assertEqual(store.provenance(saved["id"]), [])


if __name__ == "__main__":
    unittest.main()
