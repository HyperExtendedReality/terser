"""Protocol and preservation regressions for deferred MCP discovery."""
import io
import json
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from runtime import mcp_deferred, mcp_proxy


class DeferredLifecycleTests(unittest.TestCase):
    def test_projection_does_not_archive_when_recovery_notice_is_larger(self):
        from runtime import context_sandbox
        result = {"content": [{"type": "text", "text": json.dumps({"id": 1, "padding": "x" * 40})}]}
        with patch.object(context_sandbox, "store_output") as store:
            self.assertIs(mcp_proxy.project_call_result(result, "/id", "test"), result)
            store.assert_not_called()

    def setUp(self):
        self.proxy = mcp_proxy._Proxy(["server"], defer_tools=True)
        self.child = SimpleNamespace(stdin=io.BytesIO())
        self.output = []
        self.proxy._emit = self.output.append

    def start(self, request_id="client"):
        request = {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                   "params": {"name": mcp_deferred.SEARCH, "arguments": {"query": ""}}}
        self.assertIsNone(self.proxy._deferred_request(request, self.child, b""))
        return next(iter(self.proxy.discoveries))

    def response(self, request_id, result):
        return self.proxy._discovery_response({"jsonrpc": "2.0", "id": request_id, "result": result}, self.child)

    def test_repeated_cursor_is_an_error_and_catalog_is_not_cached(self):
        first = self.start()
        self.assertEqual(self.response(first, {"tools": [{"name": "read"}], "nextCursor": "p"}), (True, b""))
        second = next(iter(self.proxy.discoveries))
        handled, reply = self.response(second, {"tools": [{"name": "write"}], "nextCursor": "p"})
        self.assertTrue(handled)
        self.assertTrue(json.loads(reply)["result"]["isError"])
        self.assertIsNone(self.proxy.catalog)

    def test_discovery_timeout_discards_late_pages_and_allows_retry(self):
        self.proxy.discovery_timeout = 0.03
        delivered = threading.Event()
        self.proxy._emit = lambda result: (self.output.append(result), delivered.set())
        upstream = self.start()
        self.assertTrue(delivered.wait(3))
        reply = json.loads(self.output[0])
        self.assertEqual(reply['id'], 'client')
        self.assertTrue(reply['result']['isError'])
        self.assertIn('timed out', reply['result']['content'][0]['text'])
        self.assertEqual(self.response(upstream, {'tools': [{'name': 'late'}]}), (True, b''))
        self.assertIsNone(self.proxy.catalog)
        self.proxy.discovery_timeout = 3
        retry = self.start('retry')
        handled, response = self.response(retry, {'tools': [{'name': 'read'}]})
        self.assertTrue(handled)
        self.assertEqual(json.loads(response)['id'], 'retry')
        self.assertIn('read', self.proxy.catalog)

    def test_discovery_timeout_covers_entire_pagination(self):
        self.proxy.discovery_timeout = 0.05
        delivered = threading.Event()
        self.proxy._emit = lambda result: (self.output.append(result), delivered.set())
        first = self.start()
        self.response(first, {'tools': [{'name': 'read'}], 'nextCursor': 'next'})
        second = next(iter(self.proxy.discoveries))
        self.assertTrue(delivered.wait(3))
        self.assertEqual(self.response(second, {'tools': [{'name': 'late'}]}), (True, b''))
        self.assertIsNone(self.proxy.catalog)

    def test_malformed_and_duplicate_entries_fail_closed(self):
        for page in ({"tools": [None]}, {"tools": [{"name": "x"}, {"name": "x"}]},
                     {"tools": [], "nextCursor": 0}):
            with self.subTest(page=page):
                proxy = mcp_proxy._Proxy(["server"], defer_tools=True)
                self.proxy = proxy
                request = self.start()
                _, reply = self.response(request, page)
                self.assertTrue(json.loads(reply)["result"]["isError"])
                self.assertIsNone(proxy.catalog)

    def test_discovery_redacts_upstream_error_and_rejects_unserializable_schema(self):
        request = self.start()
        _, reply = self.proxy._discovery_response({"id": request, "error": {"message": "api_key=sk-abcdef0123456789abcdef"}}, self.child)
        self.assertNotIn("sk-abcdef0123456789abcdef", reply.decode())
        request = self.start("next")
        original_compact = mcp_deferred.compact
        calls = iter([True])
        def fail_once(value):
            if next(calls, False):
                raise RecursionError()
            return original_compact(value)
        with patch.object(mcp_deferred, "compact", side_effect=fail_once):
            _, reply = self.response(request, {"tools": [{"name": "read"}]})
        self.assertTrue(json.loads(reply)["result"]["isError"])
        self.assertIsNone(self.proxy.catalog)

    def test_discovery_rejects_oversized_catalog_across_pages(self):
        first = self.start()
        self.response(first, {"tools": [{"name": f"tool_{i}"} for i in range(4096)], "nextCursor": "next"})
        second = next(iter(self.proxy.discoveries))
        _, reply = self.response(second, {"tools": [{"name": "overflow"}]})
        self.assertIn("4096-tool", json.loads(reply)["result"]["content"][0]["text"])
        self.assertIsNone(self.proxy.catalog)

    def test_cancelled_lookup_discards_late_response(self):
        upstream = self.start()
        cancel = {"method": "notifications/cancelled", "params": {"requestId": "client"}}
        forwarded = self.proxy._deferred_request(cancel, self.child, b"")
        self.assertEqual(json.loads(forwarded)["params"]["requestId"], upstream)
        self.assertEqual(self.response(upstream, {"tools": [{"name": "read"}]}), (True, b""))
        self.assertIsNone(self.proxy.catalog)

    def test_cancel_during_final_page_does_not_publish_catalog(self):
        upstream = self.start()
        actual_search = mcp_deferred.search

        def cancel_during_search(catalog, arguments):
            cancel = {"method": "notifications/cancelled", "params": {"requestId": "client"}}
            self.proxy._deferred_request(cancel, self.child, b"")
            return actual_search(catalog, arguments)

        with patch.object(mcp_deferred, "search", side_effect=cancel_during_search):
            self.assertEqual(self.response(upstream, {"tools": [{"name": "read"}]}), (True, b""))
        self.assertIsNone(self.proxy.catalog)

    def test_cached_reply_serializes_with_catalog_invalidation(self):
        self.proxy.catalog = {"read": {"name": "read"}}
        entered, release, invalidated = threading.Event(), threading.Event(), threading.Event()
        actual_search = mcp_deferred.search

        def slow_search(catalog, args):
            entered.set()
            self.assertTrue(release.wait(5))
            return actual_search(catalog, args)

        req = {"id": "client", "method": "tools/call", "params": {
            "name": mcp_deferred.SEARCH, "arguments": {"query": ""}}}
        def invalidate():
            self.proxy._rewrite(b'{"method":"notifications/tools/list_changed"}', self.child)
            invalidated.set()

        with patch.object(mcp_deferred, "search", side_effect=slow_search):
            search_thread = threading.Thread(target=self.proxy._deferred_request, args=(req, self.child, b""))
            search_thread.start()
            self.assertTrue(entered.wait(5))
            invalidation_thread = threading.Thread(target=invalidate)
            invalidation_thread.start()
            self.assertFalse(invalidated.wait(0.05))
            release.set()
            search_thread.join(5)
            invalidation_thread.join(5)
        self.assertTrue(invalidated.is_set())
        self.assertIsNone(self.proxy.catalog)
        self.assertEqual(len(self.output), 1)

    def test_catalog_change_during_pagination_requires_retry(self):
        upstream = self.start()
        self.response(upstream, {"tools": [{"name": "read"}], "nextCursor": "p"})
        second = next(iter(self.proxy.discoveries))
        self.proxy._rewrite(b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n', self.child)
        _, reply = self.response(second, {"tools": [{"name": "write"}]})
        self.assertTrue(json.loads(reply)["result"]["isError"])
        self.assertIsNone(self.proxy.catalog)

    def test_mixed_metadata_and_multimodal_results_remain_unchanged(self):
        text = {"type": "text", "text": "long " * 200}
        cases = [
            {"content": [text, {"type": "image", "data": "abc"}]},
            {"content": [text, {"type": "text", "text": "warning"}]},
            {"content": [text], "structuredContent": {"warning": "preserve"}},
            {"content": [dict(text, annotations={"audience": ["user"]})]},
            {"content": [text], "_meta": {"ui": {"resourceUri": "ui://widget"}}},
        ]
        with patch("runtime.output_compressor.compress_output") as compress:
            for result in cases:
                self.assertIs(mcp_proxy.compress_call_result(result, "test"), result)
            compress.assert_not_called()

    def test_oversized_schema_is_not_cached(self):
        upstream = self.start()
        _, reply = self.response(upstream, {"tools": [{"name": "large", "description": "x" * (1024 * 1024)}]})
        self.assertTrue(json.loads(reply)["result"]["isError"])
        self.assertIsNone(self.proxy.catalog)

    def test_failed_projection_does_not_fall_back_to_compression(self):
        self.proxy.pending["call"] = ("tools/call", "read", True)
        self.proxy.selections["call"] = ("/missing", None)
        raw = json.dumps({"jsonrpc": "2.0", "id": "call", "result": {
            "content": [{"type": "text", "text": json.dumps({"value": "x" * 900})}]}}).encode()
        with patch.object(mcp_proxy, "compress_call_result") as compress:
            self.assertEqual(self.proxy._rewrite(raw), raw)
            compress.assert_not_called()

    def test_projection_archives_full_result_or_preserves_it(self):
        from runtime import context_sandbox
        result = {"content": [{"type": "text", "text": json.dumps({"id": 7, "extra": "x" * 800})}]}
        with patch.object(context_sandbox, "store_output", return_value="0123456789ab") as store, \
             patch.object(context_sandbox, "read_stored_output", return_value=json.dumps(result, separators=(",", ":"))):
            projected = mcp_proxy.project_call_result(result, "/id", "mcp:test")
        self.assertEqual(projected["content"][0]["text"], "7")
        self.assertIn("0123456789ab", projected["content"][1]["text"])
        self.assertEqual(projected["_meta"]["terser"]["archive_id"], "0123456789ab")
        self.assertEqual(json.loads(store.call_args.args[0]), result)
        self.assertTrue(store.call_args.kwargs["require_exact"])
        with patch.object(context_sandbox, "store_output", return_value=None):
            self.assertIs(mcp_proxy.project_call_result(result, "/id", "mcp:test"), result)
        with patch.object(context_sandbox, "store_output", side_effect=OSError):
            self.assertIs(mcp_proxy.project_call_result(result, "/id", "mcp:test"), result)
        with patch.object(context_sandbox, "store_output", return_value="0123456789ab"), \
             patch.object(context_sandbox, "read_stored_output", return_value="other archived content"):
            self.assertIs(mcp_proxy.project_call_result(result, "/id", "mcp:test"), result)

    def test_projection_never_rewrites_protocol_or_content_metadata(self):
        from runtime import context_sandbox
        text = json.dumps({"id": 7, "extra": "x" * 800})
        cases = [
            {"content": [{"type": "text", "text": text}], "_meta": {"ui": {"resourceUri": "ui://x"}}},
            {"content": [{"type": "text", "text": text, "annotations": {"audience": ["user"]}}]},
            {"content": [{"type": "text", "text": text}, {"type": "image", "data": "x"}]},
            {"content": [{"type": "text", "text": text}], "isError": True},
        ]
        with patch.object(context_sandbox, "store_output") as store:
            for result in cases:
                self.assertIs(mcp_proxy.project_call_result(result, "/id", "mcp:test"), result)
            store.assert_not_called()

    def test_projection_archive_is_recoverable_and_private_content_falls_back(self):
        from runtime import context_sandbox
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"TERSER_HOME": root}):
            result = {"content": [{"type": "text", "text": json.dumps({"id": 7, "data": "x" * 1000})}]}
            projected = mcp_proxy.project_call_result(result, "/id", "mcp:test")
            archive_id = projected["_meta"]["terser"]["archive_id"]
            self.assertEqual(json.loads(context_sandbox.read_stored_output(archive_id)), result)
            private = {"content": [{"type": "text", "text": json.dumps({
                "id": 7, "data": "x" * 1000 + "<private>secret</private>"})}]}
            self.assertIs(mcp_proxy.project_call_result(private, "/id", "mcp:test"), private)

    def test_projection_never_archives_credentials_in_json_text(self):
        from runtime import context_sandbox
        for payload in (
            {"id": 7, "password": "supersecretvalue", "padding": "x" * 1000},
            {"id": 7, "password": "a", "padding": "x" * 1000},
            {"id": 7, "nested": json.dumps({"api_key": "a"}), "padding": "x" * 1000},
        ):
            result = {"content": [{"type": "text", "text": json.dumps(payload)}]}
            with self.subTest(payload=payload), patch.object(context_sandbox, "store_output") as store:
                self.assertIs(mcp_proxy.project_call_result(result, "/id", "mcp:test"), result)
                store.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class ServerExitDuringDiscoveryTests(unittest.TestCase):
    def test_upstream_exit_mid_discovery_errors_both_clients_and_clears_state(self):
        proxy = mcp_proxy._Proxy(["server"], defer_tools=True)
        out = []
        proxy._emit = out.append
        child_stub = SimpleNamespace(stdin=io.BytesIO())
        for rid in ("c1", "c2"):
            req = {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                   "params": {"name": mcp_deferred.SEARCH, "arguments": {"query": ""}}}
            self.assertIsNone(proxy._deferred_request(req, child_stub, b""))

        class Child:
            stdin = io.BytesIO()
            stdout = iter(())

            def wait(self):
                return 3

        with patch("subprocess.Popen", return_value=Child()), patch("threading.Thread"):
            self.assertEqual(proxy.run(), 3)
        decoded = [json.loads(o) for o in out]
        for rid in ("c1", "c2"):
            hit = [d for d in decoded if d.get("id") == rid]
            self.assertEqual(len(hit), 1)
            self.assertTrue(hit[0]["result"]["isError"])
        self.assertEqual(proxy.discoveries, {})
        self.assertIsNone(proxy.catalog)

