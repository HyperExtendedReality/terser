from __future__ import annotations

import json
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runtime import code_mode, index_bridge, index_mcp, index_queue, output_compressor, sqlite_store, unified_hook


class ToolRuntimeRegressions(unittest.TestCase):
    def setUp(self) -> None:
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.home = Path(work.name)
        self.repo = self.home / "test repo"
        self.repo.mkdir()
        self.env = dict(os.environ, TERSER_HOME=str(self.home), TERSER_SESSION_ID="test-session")

    def test_crlf_heredoc_and_literal_payload(self) -> None:
        script = "{ IFS= read -r line; printf '%s\\n' \"$line\"; } <<'DATA'\r\na $HOME `literal`\r\nDATA\r\n"
        self.env.pop("TERSER_BASH", None)
        if not code_mode._interpreter("bash", self.env):
            self.skipTest("Bash unavailable")
        result = code_mode.run_script({"cwd": str(self.repo), "language": "bash", "code": script}, env=self.env)
        if os.name == "nt" and "NtCreateDirectoryObject" in result.get("output", ""):
            self.skipTest("Windows sandbox blocks the MSYS runtime before Bash starts")
        self.assertEqual(result.get("returncode"), 0, result)
        self.assertIn("a $HOME `literal`", result["output"])

    def test_code_mode_uses_bash_and_preserves_explicit_sh(self) -> None:
        env = {"PATH": str(self.home)}
        binaries = {name: str(self.home / name) for name in ("bash", "sh", "custom-shell")}
        with mock.patch.object(shutil, "which", side_effect=lambda name, **_: binaries.get(name)) as lookup:
            self.assertEqual(code_mode._interpreter("bash", env), [binaries["bash"], "--noprofile", "--norc"])
            lookup.assert_called_once_with("bash", path=env["PATH"])
            self.assertEqual(code_mode._interpreter("sh", env), [binaries["sh"]])
            self.assertEqual(code_mode._interpreter("bash", dict(env, TERSER_BASH="custom-shell")), [binaries["custom-shell"]])

    def test_windows_code_mode_prefers_git_bash_to_wsl_launcher(self) -> None:
        launcher = self.home / "System32" / "bash.exe"
        git_bash = self.home / "Git" / "bin" / "bash.exe"
        git_bash.parent.mkdir(parents=True)
        git_bash.touch()
        env = {"PATH": str(launcher.parent), "PROGRAMFILES": str(self.home)}
        with (mock.patch.object(code_mode, "os") as os_module,
              mock.patch.object(shutil, "which", return_value=str(launcher))):
            os_module.name = "nt"
            self.assertEqual(code_mode._interpreter("bash", env), [str(git_bash), "--noprofile", "--norc"])

    def test_failure_classification_keeps_command_and_output_out_of_log(self) -> None:
        result = unified_hook.dispatch("PostToolUseFailure", {
            "session_id": "test-session", "tool_name": "Bash", "tool_input": {"command": "cat <<MARK\nprivate-input"},
            "error": "exit status 2\nunexpected EOF while looking for here-document terminator private-error",
        }, host_hint="claude", env=self.env)
        self.assertIn("run_script", result["hookSpecificOutput"]["additionalContext"])
        log = (self.home / "tool-failures.jsonl").read_text(encoding="utf-8")
        self.assertEqual(json.loads(log)["kind"], "heredoc_parse")
        self.assertEqual(json.loads(log)["exit_code"], 2)
        self.assertNotIn("private", log)

    def test_batch_failure_preserves_other_results_and_emits_mcp_error(self) -> None:
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "order", "arguments": {
            "action": "execute_batch", "args": {"commands": [
                [sys.executable, "-c", "print('first result')"],
                [sys.executable, "-c", "import sys; sys.stderr.write('failure detail'); sys.exit(4)"],
            ]},
        }}}
        with mock.patch.dict(os.environ, self.env):
            result = index_mcp._handle_request(request)["result"]
        self.assertTrue(result["isError"])
        body = result["content"][0]["text"]
        self.assertIn("first result", body)
        self.assertIn("failure detail", body)
        self.assertEqual(json.loads((self.home / "tool-failures.jsonl").read_text())["exit_code"], 4)

    def test_shell_wrapper_keeps_savings_attribution_with_deltas_disabled(self) -> None:
        output = "file.py\n" * 200
        (self.home / "config.json").write_text('{"cmd_delta": false}', encoding="utf-8")
        result = subprocess.CompletedProcess(["git", "status"], 0, stdout=output, stderr="")
        with (mock.patch.dict(os.environ, self.env), mock.patch("subprocess.run", return_value=result),
              mock.patch("runtime.cmd_delta.apply_command_delta") as delta, mock.patch.object(sys, "stdout", io.StringIO()),
              mock.patch("runtime.output_compressor.compress_output", return_value=(output, {})) as compress):
            self.assertEqual(output_compressor.main(["--host", "antigravity", "--sid", "test-session", "--", "git", "status"]), 0)
        delta.assert_not_called()
        self.assertEqual(compress.call_args.kwargs["host"], "antigravity")

    def test_incremental_index_retains_untouched_symbols_and_discovers_shell_edits(self) -> None:
        (self.repo / "stay.py").write_text("def stay():\n    return 'abc123'\n", encoding="utf-8")
        change = self.repo / "change.py"
        change.write_text("def old_code():\n    return 0\n", encoding="utf-8")
        old = index_mcp.index_folder(str(self.repo), env=self.env)
        change.write_text("def updated_code():\n    return 111\n", encoding="utf-8")
        (self.repo / "new.py").write_text("def new_code():\n    return 2222\n", encoding="utf-8")
        newer = index_mcp.index_folder(str(self.repo), env=self.env)
        self.assertEqual(newer["repo"], old["repo"])
        self.assertEqual(newer["reused"], 1)
        self.assertEqual(newer["symbols"], 3)
        self.assertIn("stay.py:1", index_bridge.task_index_hint(str(self.repo), "Explain `stay`", self.env))
        old_lookup = index_mcp.dispatch_action("search_symbols", {"repo": old["repo"], "query": "old_code"}, env=self.env)
        self.assertEqual(old_lookup["matches"], [])
        change.unlink()
        self.assertEqual(index_mcp.index_folder(str(self.repo), env=self.env)["symbols"], 2)

    def test_live_ripgrep_has_exact_locations_and_scope(self) -> None:
        if not shutil.which("rg"):
            self.skipTest("ripgrep unavailable")
        (self.repo / "source.py").write_text("# Alpha7\n# Alpha8\n", encoding="utf-8")
        slug = index_mcp.index_folder(str(self.repo), env=self.env)["repo"]
        result = index_mcp.dispatch_action("search_text", {"repo": slug, "query": r"alpha\d", "regex": True,
                                                          "path": "source.py", "limit": 1}, env=self.env)
        self.assertEqual(result.get("matches"), [{"file": "source.py", "line": 1, "text": "# Alpha7"}])
        self.assertTrue(result["truncated"])
        (self.repo / ".contextignore").write_text("source.py\n", encoding="utf-8")
        ignored = index_mcp.dispatch_action("search_text", {"repo": slug, "query": "Alpha", "live": True}, env=self.env)
        self.assertEqual(ignored.get("matches"), [])

    def test_bulk_refresh_keeps_a_file_added_by_an_edit_hook(self) -> None:
        source = self.repo / "start.py"
        source.write_text("def old():\n    return 1\n", encoding="utf-8")
        index_mcp.index_folder(str(self.repo), env=self.env)
        list_sources = index_mcp._list_source_files

        def add_file_after_listing(root, **kwargs):
            snapshot = list_sources(root, **kwargs)
            added = self.repo / "added.py"
            added.write_text("def added():\n    return 1\n", encoding="utf-8")
            self.assertTrue(index_mcp.reindex_file(str(added), env=self.env))
            return snapshot

        with mock.patch.object(index_mcp, "_list_source_files", side_effect=add_file_after_listing):
            result = index_mcp.index_folder(str(self.repo), env=self.env)
        self.assertEqual(result["files"], 2)
        self.assertEqual(result["symbols"], 2)

    def test_dirty_batch_keeps_a_second_edit_during_reindex(self) -> None:
        source = self.repo / "source.py"
        source.write_text("def original():\n    return 1\n", encoding="utf-8")
        repo = index_mcp.index_folder(str(self.repo), env=self.env)["repo"]
        folder = index_mcp.index_dir(self.env) / "dirty"
        source.write_text("def first_edit():\n    return 2\n", encoding="utf-8")
        lease = index_queue.enqueue(folder, repo, [source, source])
        self.assertIsNotNone(lease)
        calls = []

        def reindex(repo, paths):
            calls.append(paths)
            result = index_mcp.reindex_files(repo, paths, env=self.env)
            if len(calls) == 1:
                source.write_text("def final_edit():\n    return 3\n", encoding="utf-8")
                self.assertIsNone(index_queue.enqueue(folder, repo, [source]))
            return result

        index_queue.drain(folder, repo, lease, reindex)
        self.assertEqual(calls, [[str(source)], [str(source)]])
        found = index_mcp.dispatch_action("search_symbols", {"repo": repo, "query": "final_edit"}, env=self.env)
        self.assertTrue(found["matches"])

    def test_batched_freshness_finds_external_edits(self) -> None:
        for n in range(16):
            (self.repo / f"{n:02}.py").write_text("# original\n", encoding="utf-8")
        repo = index_mcp.index_folder(str(self.repo), env=self.env)["repo"]
        (self.repo / "05.py").write_text("# external needle, larger than original\n", encoding="utf-8")
        found = index_mcp.dispatch_action("search_text", {"repo": repo, "query": "external needle"}, env=self.env)
        self.assertEqual(found["matches"], [{"file": "05.py", "line": 1, "text": "# external needle, larger than original"}])

    def test_dirty_batch_retries_versions_rejected_at_commit(self) -> None:
        source = self.repo / "source.py"
        source.write_text("def original(): pass\n", encoding="utf-8")
        repo = index_mcp.index_folder(str(self.repo), env=self.env)["repo"]
        folder = index_mcp.index_dir(self.env) / "dirty"
        writer = index_mcp._write_index_db
        for deleted in (False, True):
            with self.subTest(deleted=deleted):
                if deleted:
                    source.unlink()
                else:
                    source.write_text("def intermediate(): pass\n", encoding="utf-8")
                lease = index_queue.enqueue(folder, repo, [source])
                calls = 0

                def change_before_commit(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        source.write_text("def final(): return 'changed during indexing'\n", encoding="utf-8")
                    return writer(*args, **kwargs)

                with mock.patch.object(index_mcp, "_write_index_db", side_effect=change_before_commit):
                    self.assertTrue(index_queue.drain(
                        folder, repo, lease,
                        lambda slug, paths: index_mcp.reindex_files(slug, paths, env=self.env),
                    ))
                self.assertEqual(calls, 2)
                found = index_mcp.dispatch_action("search_symbols", {"repo": repo, "query": "final"}, env=self.env)
                self.assertTrue(found["matches"])

    def test_failed_early_queue_item_does_not_block_later_batches(self) -> None:
        folder = index_mcp.index_dir(self.env) / "dirty"
        paths = [self.repo / f"{n:02}.py" for n in range(65)]
        bad = str(paths[0])
        lease = index_queue.enqueue(folder, "repo", paths)
        handled = set()

        def reindex(repo, batch):
            completed = set(batch) - {bad}
            handled.update(completed)
            return completed

        self.assertFalse(index_queue.drain(folder, "repo", lease, reindex))
        self.assertEqual(handled, {str(path) for path in paths[1:]})

    def test_failed_archive_keeps_oversized_diagnostics(self) -> None:
        raw = "\n".join(f"error: source_{n:04}.py: warning and exact diagnostics" for n in range(600))
        with mock.patch.object(output_compressor, "_archive_full_output", return_value=None):
            rendered, stats = output_compressor.compress_output(raw, max_chars=2000, returncode=1, env=self.env)
        self.assertEqual(rendered, raw)
        self.assertIsNone(stats["archive_id"])

    def test_base64_folding_requires_a_recoverable_archive(self) -> None:
        raw = "data:image/png;base64," + ("ABCD" * 256)
        with mock.patch.object(output_compressor, "_archive_full_output", return_value=None):
            self.assertEqual(output_compressor.fold_base64_blobs(raw, env=self.env), (raw, None))

    def test_flat_archive_is_recoverable_through_mcp_with_original_line_numbers(self) -> None:
        from runtime import context_sandbox

        raw = "first line\r\nsecond line\r\n"
        with mock.patch.object(context_sandbox, "store_output", return_value=None):
            with mock.patch.object(output_compressor.os, "rename" if os.name == "nt" else "link", side_effect=PermissionError):
                self.assertIsNone(output_compressor._archive_full_output(raw, "example", env=self.env))
            self.assertEqual(list((self.home / "archive").iterdir()), [])
            archive = output_compressor._archive_full_output(raw, "example", env=self.env)
        self.assertIsNotNone(archive)
        result = index_mcp.dispatch_action("expand_sandbox", {"archive_id": archive, "start_line": 2, "end_line": 2}, env=self.env)
        self.assertEqual(result["content"], "L2: second line")
        latest = index_mcp.dispatch_action("expand_sandbox", {}, env=self.env)
        self.assertEqual(latest["content"], raw)
        self.assertEqual(output_compressor.read_archived_output(archive, env=self.env), raw)
        with mock.patch.object(context_sandbox, "_connect", side_effect=OSError("SQLite unavailable")):
            self.assertEqual(context_sandbox.expand_output(archive, env=self.env), raw)
            self.assertIn("L2: second line", context_sandbox.query_output("--last", "second", env=self.env))
        self.assertEqual(context_sandbox.purge_archives(archive_id=archive, env=self.env)["raw_deleted"], 1)
        self.assertIsNone(context_sandbox.expand_output(archive, env=self.env))
    def test_sqlite_wal_requires_a_fixed_build(self) -> None:
        self.assertEqual(sqlite_store.journal_mode((3, 51, 2)), "DELETE")
        for version in ((3, 51, 3), (3, 50, 7), (3, 44, 6)):
            self.assertEqual(sqlite_store.journal_mode(version), "WAL")

    def test_grep_guard_keeps_original_if_archive_fails(self) -> None:
        from runtime import unified_hook

        raw = "\n".join(f"bundle.js:{i}: " + "x" * 800 for i in range(40))
        payload = {"session_id": "archive-failure", "tool_name": "Grep",
                   "tool_input": {"pattern": "xxx"}, "tool_response": raw}
        with mock.patch.object(output_compressor, "_archive_full_output", return_value=None):
            result = unified_hook.handle_post_tool_use("claude", payload, {
                "archive_large_outputs": True, "search_repeat_elision": False,
            }, self.env)
        self.assertNotIn("updatedToolOutput", result.get("hookSpecificOutput") or {})

    def test_locked_archive_never_returns_unrecoverable_id(self) -> None:
        import sqlite3
        from runtime import context_sandbox

        raw = "unique diagnostic output"
        with mock.patch.object(context_sandbox, "_connect", side_effect=sqlite3.OperationalError("locked")):
            self.assertIsNone(context_sandbox.store_output(raw, env=self.env))
            archive = output_compressor._archive_full_output(raw, env=self.env)
            self.assertIsNotNone(archive)
            self.assertEqual(output_compressor.read_archived_output(archive, env=self.env), raw)

    def test_flat_archive_fallback_refuses_conflicting_db_and_sidecar(self) -> None:
        import hashlib
        from contextlib import closing
        from runtime import context_sandbox

        raw = "fallback conflict payload"
        aid = hashlib.sha256(raw.encode()).hexdigest()[:32]
        with closing(context_sandbox._connect(self.env)) as conn:
            context_sandbox._write_blob_conn(conn, aid, "", 1, "different", "", self.env)
        with mock.patch.object(context_sandbox, "store_output", return_value=None):
            self.assertIsNone(output_compressor._archive_full_output(raw, env=self.env))
        with closing(context_sandbox._connect(self.env)) as conn:
            with conn:
                conn.execute("DELETE FROM blobs WHERE id = ?", (aid,))
        folder = context_sandbox.state_home(self.env) / "archive"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{aid}.txt").write_text("different", encoding="utf-8")
        with mock.patch.object(context_sandbox, "store_output", return_value=None):
            self.assertIsNone(output_compressor._archive_full_output(raw, env=self.env))
        self.assertEqual((folder / f"{aid}.txt").read_text(), "different")

    def test_lossless_json_does_not_conflate_missing_and_null(self) -> None:
        from runtime import smart_crusher

        rows = [{"name": "long repeated item name", "value": None} for _ in range(20)]
        del rows[-1]["value"]
        raw = json.dumps(rows)
        self.assertIsNone(output_compressor.fold_uniform_json(raw))
        self.assertIsNone(smart_crusher._factor_and_columnize(rows))
        rows[-1]["value"] = None
        encoded = smart_crusher._factor_and_columnize(rows)
        self.assertIn("value", encoded["_const"])
        self.assertIsNone(encoded["_const"]["value"])
        self.assertEqual(len(encoded["rows"]), len(rows))

    def test_column_constants_preserve_nested_json_types(self) -> None:
        from runtime import smart_crusher

        rows = [{"value": value} for value in (1, True, 1, True, 1)]
        encoded = smart_crusher._factor_and_columnize(rows)
        self.assertNotIn("value", encoded.get("_const", {}))
        self.assertEqual([type(row[0]) for row in encoded["rows"]], [int, bool, int, bool, int])
        self.assertFalse(smart_crusher._same_json_value({"a": [1]}, {"a": [True]}))

    def test_post_tool_use_caps_oversized_grep_bash_and_webfetch_under_20k(self) -> None:
        from runtime import unified_hook

        cfg = {"bash_compress": True, "enhanced_compression": True, "archive_large_outputs": True}

        # 1. Grep with <= 120 very long lines (40 * 800 = 32K chars) must be archived and capped < 20K.
        long_grep = "\n".join(f"bundle.min.js:{i}: " + ("x" * 780) for i in range(1, 41))
        self.assertGreater(len(long_grep), 20_000)
        grep_res = unified_hook.handle_post_tool_use(
            "claude",
            {
                "session_id": "cap-test-1",
                "tool_name": "Grep",
                "tool_input": {"pattern": "xxx"},
                "tool_response": long_grep,
            },
            cfg,
            self.env,
        )
        grep_out = (grep_res.get("hookSpecificOutput") or {}).get("updatedToolOutput") or ""
        self.assertTrue(grep_out)
        self.assertLess(len(grep_out), 13_000)

        # 2. Bash with 15K stdout + 15K stderr (combined 30K) must keep total < 20K.
        big_stdout = "\n".join(f"stdout line {i:04d} " + ("a" * 60) for i in range(200))
        big_stderr = "\n".join(f"stderr line {i:04d} " + ("b" * 60) for i in range(200))
        bash_res = unified_hook.handle_post_tool_use(
            "claude",
            {
                "session_id": "cap-test-2",
                "tool_name": "Bash",
                "tool_input": {"command": "cargo test"},
                "tool_response": {"stdout": big_stdout, "stderr": big_stderr},
            },
            cfg,
            self.env,
        )
        upd = (bash_res.get("hookSpecificOutput") or {}).get("updatedToolOutput") or {}
        self.assertIsInstance(upd, dict)
        self.assertLess(len(upd.get("stdout", "")) + len(upd.get("stderr", "")), 20_000)

        # 3. Bash with string tool_response (25K chars) must also be compressed < 20K.
        str_bash_res = unified_hook.handle_post_tool_use(
            "claude",
            {
                "session_id": "cap-test-3",
                "tool_name": "Bash",
                "tool_input": {"command": "python run.py"},
                "tool_response": "\n".join(f"log row {i:04d} " + ("z" * 70) for i in range(320)),
            },
            cfg,
            self.env,
        )
        str_upd = (str_bash_res.get("hookSpecificOutput") or {}).get("updatedToolOutput") or ""
        self.assertTrue(str_upd)
        self.assertLess(len(str_upd), 20_000)

        # 4. WebFetch error response with 30K HTML must be capped < 20K.
        big_html = "<html><body>" + ("<div>error detail line</div>\n" * 1100) + "</body></html>"
        self.assertGreater(len(big_html), 20_000)
        web_res = unified_hook.handle_post_tool_use(
            "claude",
            {
                "session_id": "cap-test-4",
                "tool_name": "WebFetch",
                "tool_input": {"url": "https://example.com/err"},
                "tool_response": big_html,
                "error": "HTTP 500",
            },
            cfg,
            self.env,
            is_failure_event=True,
        )
        web_upd = (web_res.get("hookSpecificOutput") or {}).get("updatedToolOutput") or ""
        self.assertTrue(web_upd)
        self.assertLess(len(web_upd), 20_000)
