"""Tests for the MCP proxy, batch execute, post-compaction recall, and status line."""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runtime import code_mode, context_sandbox, index_mcp, mcp_deferred, mcp_proxy  # noqa: E402


class ProxyModeTests(unittest.TestCase):
    def test_default_keeps_individual_tool_names(self):
        with mock.patch.object(mcp_proxy, "_Proxy") as proxy:
            proxy.return_value.run.return_value = 0
            self.assertEqual(mcp_proxy.main(["--", "server"]), 0)
            self.assertFalse(proxy.call_args.kwargs["defer_tools"])
            self.assertTrue(proxy.call_args.kwargs["keep_desc"])
            mcp_proxy.main(["--eager-tools", "--", "server"])
            self.assertFalse(proxy.call_args.kwargs["keep_desc"])
            mcp_proxy.main(["--defer-tools", "--", "server"])
            self.assertTrue(proxy.call_args.kwargs["defer_tools"])

_FAKE_SERVER = r'''
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "tools/list":
        res = {"tools": [{"name": "search", "description": "Search things.\n\nLong details " + "x" * 900,
               "inputSchema": {"type": "object", "title": "T", "properties": {"q": {"type": "string",
               "description": "query " * 80, "examples": ["a"]}}, "required": ["q"]}}]}
    elif msg.get("method") == "tools/call":
        rows = [{"id": i, "name": f"item-{i}", "zone": "eu"} for i in range(80)]
        res = {"content": [{"type": "text", "text": json.dumps(rows, indent=2)}]}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}) + "\n")
    sys.stdout.flush()
'''

_PAGED_SERVER = r'''
import json, sys
ids = set()
generation = 0
for line in sys.stdin:
    msg = json.loads(line)
    assert msg['id'] not in ids, 'MCP request IDs must be unique'
    ids.add(msg['id'])
    params = msg.get('params', {})
    if msg['method'] == 'tools/list':
        if params.get('cursor') == 'page2':
            result = {'tools': [{'name': 'readItems', 'description': f'Load inventory v{generation}.',
                                 'inputSchema': {'type': 'object', 'required': ['id']}}]}
        else:
            result = {'tools': [{'name': 'other', 'description': 'Hidden.'}], 'nextCursor': 'page2'}
    elif msg['method'] == 'tools/call':
        assert params['name'] == 'readItems'
        assert params['_meta'] == {'progressToken': 'p'}
        data = {'items': [{'a/b~': params['arguments']['id'], 'large': 'x' * 3000}]}
        result = {'content': [{'type': 'text', 'text': json.dumps(data)}], 'structuredContent': data}
        generation += 1
        print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/tools/list_changed'}), flush=True)
    else:
        result = {'echo': msg['method']}
    print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result}), flush=True)
'''


class McpProxyTests(unittest.TestCase):
    def test_proxy_slims_list_and_compresses_call(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srv = Path(td) / "srv.py"
            srv.write_text(_FAKE_SERVER, encoding="utf-8")
            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search", "arguments": {"q": "a"}}},
            ]
            env = dict(os.environ, TERSER_HOME=str(Path(td) / "home"), PYTHONUTF8="1")
            proc = subprocess.run(
                [sys.executable, str(ROOT / "runtime" / "mcp_proxy.py"), "--eager-tools", "--", sys.executable, str(srv)],
                input="".join(json.dumps(r) + "\n" for r in reqs), capture_output=True, text=True, env=env, timeout=60,
            )
            out = [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]
            self.assertEqual(len(out), 2)
            tool = out[0]["result"]["tools"][0]
            self.assertEqual(tool["description"], "Search things.")
            self.assertNotIn("title", tool["inputSchema"])
            self.assertNotIn("examples", tool["inputSchema"]["properties"]["q"])
            self.assertEqual(tool["inputSchema"]["required"], ["q"])
            self.assertLessEqual(len(tool["inputSchema"]["properties"]["q"]["description"]), 163)
            text = out[1]["result"]["content"][0]["text"]
            self.assertLess(len(text), len(json.dumps([{"id": i, "name": f"item-{i}", "zone": "eu"} for i in range(80)], indent=2)))

    def test_error_results_untouched(self) -> None:
        res = {"isError": True, "content": [{"type": "text", "text": "boom " * 1000}]}
        self.assertIs(mcp_proxy.compress_call_result(res, "x"), res)

    def test_structure_aware_schema_strip_keeps_user_description_property(self) -> None:
        schema = {
            "type": "object",
            "title": "CreateItem",
            "properties": {
                "description": {"type": "string", "description": "User text. Extra details."},
                "title": {"type": "string", "description": "Title field."},
                "tuple": {"type": "array", "prefixItems": [{"type": "string", "description": "keep tuple doc"}]},
            },
            "required": ["description", "title"],
        }
        slim = mcp_proxy._slim_schema(schema)
        self.assertNotIn("title", slim)
        self.assertIn("description", slim["properties"])
        self.assertIn("title", slim["properties"])
        stripped = mcp_proxy._strip_param_descriptions(schema)
        self.assertIn("description", stripped["properties"])
        self.assertNotIn("description", stripped["properties"]["description"])
        self.assertEqual(stripped["properties"]["tuple"]["prefixItems"][0]["description"], "keep tuple doc")

    def test_schema_slimming_preserves_validation_literals_and_references(self) -> None:
        literal = {"title": "keep", "description": "keep", "default": 1}
        schema = {"$id": "example.json", "$schema": "dialect", "const": literal,
                  "enum": [literal], "patternProperties": {"title": {"$ref": "example.json"}}}
        for thin in (mcp_proxy._slim_schema, mcp_proxy._strip_param_descriptions):
            self.assertEqual(thin(schema), schema)

    def test_deferred_transport_keeps_catalog_out_of_tools_list(self) -> None:
        requests = [
            {"id": "list", "method": "tools/list"},
            {"id": "search", "method": "tools/call", "params": {
                "name": mcp_deferred.SEARCH, "arguments": {"tool": "readItems"}}},
            {"id": "call", "method": "tools/call", "params": {
                "name": mcp_deferred.CALL, "_meta": {"progressToken": "p"},
                "arguments": {"tool": "readItems", "arguments": {"id": 7}, "select": "/items/0/a~1b~0"}}},
            {"id": "stale", "method": "tools/call", "params": {
                "name": mcp_deferred.CALL, "arguments": {"tool": "readItems"}}},
            {"id": "refresh", "method": "tools/call", "params": {
                "name": mcp_deferred.SEARCH, "arguments": {"tool": "readItems"}}},
            {"id": "ping", "method": "ping"},
        ]
        command = [sys.executable, str(ROOT / "runtime" / "mcp_proxy.py"), "--defer-tools", "--",
                   sys.executable, "-c", _PAGED_SERVER]
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        policy_path = Path(state.name) / "policy.json"
        policy_path.write_text(json.dumps({"rules": [{"tool": "readItems", "decision": "allow"}]}), encoding="utf-8")
        env = dict(os.environ, TERSER_HOME=state.name, TERSER_MCP_POLICY_FILE=str(policy_path))
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding="utf-8", env=env) as proc:
            received = queue.Queue()

            def read_replies() -> None:
                for line in proc.stdout:
                    received.put(json.loads(line))

            reader = threading.Thread(target=read_replies, daemon=True)
            reader.start()
            try:
                replies = {}
                for req in requests:
                    proc.stdin.write(json.dumps(dict(req, jsonrpc="2.0")) + "\n")
                    proc.stdin.flush()
                    response = received.get(timeout=10)
                    replies[response["id"]] = response["result"]
                proc.stdin.close()
                self.assertEqual(proc.wait(timeout=10), 0, proc.stderr.read())
            finally:
                if proc.poll() is None:
                    proc.kill()
                reader.join(timeout=10)
        self.assertEqual(set(replies), {"list", "search", "call", "stale", "refresh", "ping"})
        self.assertEqual([tool["name"] for tool in replies["list"]["tools"]], [mcp_deferred.SEARCH, mcp_deferred.CALL, mcp_deferred.WORKFLOW])
        self.assertEqual(json.loads(replies["search"]["content"][0]["text"])["inputSchema"]["required"], ["id"])
        self.assertEqual(replies["call"]["content"][0], {"type": "text", "text": "7"})
        self.assertIn("Full original tool result", replies["call"]["content"][1]["text"])
        self.assertIn("archive_id", replies["call"]["_meta"]["terser"])
        self.assertTrue(replies["stale"]["isError"])
        self.assertIn("Load inventory v1.", replies["refresh"]["content"][0]["text"])
        self.assertEqual(replies["ping"], {"echo": "ping"})

    def test_deferred_projection_preserves_other_content(self) -> None:
        data = {"id": 4, "extra": "long text"}
        for result in (
            {"isError": True, "structuredContent": data},
            {"content": [{"type": "text", "text": "Warning from upstream"}], "structuredContent": data},
            {"content": [{"type": "image", "data": "encoded"}], "structuredContent": data},
        ):
            self.assertIs(mcp_deferred.select_result(result, "/id"), result)
        plain = mcp_deferred.content(json.dumps(data))
        self.assertIs(mcp_deferred.select_result(plain, "/missing"), plain)
        self.assertEqual(mcp_deferred.select_result(plain, "/id"), mcp_deferred.content("4"))

    def test_menu_targets_exact_schemas_and_paginates_broad_queries(self) -> None:
        _, exact = index_mcp._handle_tool_call("menu", {"query": "code_query"})
        self.assertEqual(list(exact["actions"]), ["code_query"])
        _, first = index_mcp._handle_tool_call("menu", {"offset": 0})
        _, second = index_mcp._handle_tool_call("order", {"action": "menu", "args": {"offset": "8"}})
        self.assertEqual(len(first["actions"]), 8)
        self.assertGreater(first["more"], 0)
        self.assertFalse(first["actions"].keys() & second["actions"].keys())

    @unittest.skipUnless(shutil.which("node"), "Node is required for Gemini CLI")
    def test_gemini_extension_launches_counter_tool_surface(self) -> None:
        manifest = json.loads((ROOT / "gemini-extension.json").read_text(encoding="utf-8"))
        server = manifest["mcpServers"]["terser-index"]
        args = [arg.replace("${extensionPath}", str(ROOT)).replace("${/}", os.sep) for arg in server["args"]]
        with tempfile.TemporaryDirectory() as td:
            reply = subprocess.run(
                [server["command"], *args], cwd=td, timeout=20, capture_output=True, encoding="utf-8",
                env={**os.environ, **server["env"], "TERSER_PYTHON": sys.executable, "TERSER_HOME": td},
                input='{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n',
            )
        self.assertEqual(reply.returncode, 0, reply.stderr)
        tools = json.loads(reply.stdout)["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools},
                         {"menu", "route", "order", "index_folder", "search_symbols", "get_symbol_source"})

    def test_code_query_pages_by_size_and_resumes_at_the_next_match(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            items = [{"value": f"{i}:" + "x" * 1800} for i in range(8)]
            Path(td, "data.json").write_text(json.dumps({"items": items}), encoding="utf-8")
            env = dict(os.environ, TERSER_HOME=td, TERSER_CODE_MODE="1")
            args = {"cwd": td, "path": "data.json", "select": "items[*].value"}
            first = code_mode.code_query(args, env=env)
            offset = first["next_offset"]
            self.assertEqual(offset, 4)
            self.assertNotIn("items[4]", first["code_query"])
            second = code_mode.code_query(dict(args, offset=offset), env=env)
            self.assertIsNone(second["next_offset"])
            self.assertIn("items[4].value\t4:", second["code_query"])
            self.assertIn("items[7].value\t7:", second["code_query"])


class BatchTests(unittest.TestCase):
    def test_batch_runs_each_command(self) -> None:
        r = index_mcp._exec_batch({"commands": [[sys.executable, "-c", "print('alpha')"], [sys.executable, "-c", "print('beta')"]]})
        self.assertIn("alpha", r["batch"])
        self.assertIn("beta", r["batch"])
        self.assertIn("error", index_mcp._exec_batch({"commands": []}))


class RecallTests(unittest.TestCase):
    def test_recall_matches_prompt_terms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, TERSER_HOME=td)
            ws = str(Path(td) / "proj")
            context_sandbox.record_session_event("s1", ws, "edit", "runtime/parser.py: tokenizer rewrite", env=env)
            context_sandbox.record_session_event("s1", ws, "error", "pytest: test_tokenizer failed on unicode", env=env)
            context_sandbox.record_session_event("s1", ws, "cmd", "npm run build", env=env)
            lines = context_sandbox.recall_events(ws, "why is the tokenizer test failing", session_id="s1", env=env)
            self.assertTrue(lines)
            self.assertIn("error", lines[0])
            self.assertFalse(any("npm run build" in l for l in lines))


class StatusLineTests(unittest.TestCase):
    def test_statusline_prints_one_line(self) -> None:
        from runtime import statusline

        line = statusline.render({"session_id": "nope", "transcript_path": ""}, env=dict(os.environ))
        self.assertIn("Terser", line)
        self.assertNotIn("\n", line)


if __name__ == "__main__":
    unittest.main()
