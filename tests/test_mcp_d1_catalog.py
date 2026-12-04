"""Catalog search, hydration fidelity, transforms, workflow validation and retrieval evaluation."""
import json
import unittest

from runtime import mcp_catalog_eval, mcp_deferred, mcp_policy, mcp_transforms, mcp_workflow


def tool(name, desc="", props=None, ann=None, **extra):
    t = {"name": name, "description": desc, "inputSchema": {"type": "object", "properties": props or {}}}
    if ann is not None:
        t["annotations"] = ann
    t.update(extra)
    return t


RO = {"readOnlyHint": True}
DS = {"readOnlyHint": False, "destructiveHint": True}
CATALOG = [
    tool("github__create_issue", "Open a new bug ticket in a repository", {"repo": {"type": "string"}, "title": {"type": "string"}}, {"readOnlyHint": False, "destructiveHint": False}),
    tool("github__delete_issue", "Permanently remove an issue", {"repo": {"type": "string"}}, DS),
    tool("github__list_issues", "List issues in a repository", {"repo": {"type": "string"}}, RO),
    tool("github__get_pull_request", "Read a pull request", {"number": {"type": "integer"}}, RO),
    tool("github__merge_pull_request", "Merge a pull request", {"number": {"type": "integer"}}, DS),
    tool("slack__post_message", "Send a chat message to a channel", {"channel": {"type": "string"}, "text": {"type": "string"}}, {"readOnlyHint": False}),
    tool("slack__list_channels", "Browse available chat channels", {}, RO),
    tool("slack__delete_message", "Delete a posted message", {"channel": {"type": "string"}}, DS),
    tool("fs__read_file", "Read the contents of a file", {"path": {"type": "string"}}, RO),
    tool("fs__write_file", "Create or overwrite a file", {"path": {"type": "string"}, "content": {"type": "string"}}, DS),
    tool("fs__delete_file", "Remove a file from disk", {"path": {"type": "string"}}, DS),
    tool("db__run_query", "Execute a SQL statement", {"options": {"type": "object", "properties": {"timeoutMs": {"type": "integer"}, "dryRun": {"type": "boolean"}}}}, {"readOnlyHint": False}),
    tool("db__describe_table", "Show columns of a table", {"table": {"type": "string"}}, RO),
    tool("HTTPServerStatus", "Check web server health", {}, RO),
    tool("mail__send_email", "Compose and deliver an email", {"to": {"type": "string"}, "subject": {"type": "string"}}, {"readOnlyHint": False, "openWorldHint": True}),
]
CAT = {t["name"]: t for t in CATALOG}
QUERIES = [
    {"query": "open a bug ticket", "relevant": ["github__create_issue"], "avoid": ["github__delete_issue"]},
    {"query": "send chat message", "relevant": ["slack__post_message"], "avoid": ["slack__delete_message"]},
    {"query": "read a file", "relevant": ["fs__read_file"], "avoid": ["fs__delete_file", "fs__write_file"]},
    {"query": "show table columns", "relevant": ["db__describe_table"]},
    {"query": "dryRun timeout", "relevant": ["db__run_query"]},
    {"query": "http server health", "relevant": ["HTTPServerStatus"]},
    {"query": "deliver email", "relevant": ["mail__send_email"]},
]


def names(args):
    reply = mcp_deferred.search(CAT, dict(args, format="structured"))
    return json.loads(reply["content"][0]["text"])


class SearchTests(unittest.TestCase):
    def test_identifier_acronym_and_spelling_variants(self):
        for q in ("createIssue", "create_issue", "create issue", "HTTPServerStatus", "http server status"):
            with self.subTest(q=q):
                top = names({"query": q, "limit": 1})["tools"][0]["name"]
                self.assertIn(top, ("github__create_issue", "HTTPServerStatus"))
        self.assertEqual(names({"query": "createIssue", "limit": 1})["tools"][0]["name"], "github__create_issue")
        self.assertEqual(names({"query": "http server", "limit": 1})["tools"][0]["name"], "HTTPServerStatus")

    def test_nested_arguments_are_indexed(self):
        self.assertEqual(names({"query": "dryRun", "limit": 1})["tools"][0]["name"], "db__run_query")
        self.assertIn("options.timeoutMs", names({"query": "dryRun", "limit": 1})["tools"][0]["arguments"])
        self.assertEqual([t["name"] for t in names({"query": "", "argument": "options.dry", "limit": 12})["tools"]], ["db__run_query"])

    def test_structured_filters_and_summaries(self):
        got = names({"query": "", "server": "slack", "limit": 12})["tools"]
        self.assertEqual({t["name"] for t in got}, {n for n in CAT if n.startswith("slack__")})
        self.assertTrue(all(t["server"] == "slack" for t in got))
        self.assertEqual([t["name"] for t in names({"query": "", "openWorld": True})["tools"]], ["mail__send_email"])
        self.assertEqual([t["name"] for t in names({"query": "", "destructive": True, "server": "github", "limit": 12})["tools"]],
                         sorted(["github__delete_issue", "github__merge_pull_request"]))
        row = names({"query": "", "server": "fs", "limit": 12})["tools"]
        self.assertTrue(all("inputSchema" not in r for r in row))
        self.assertEqual(next(r for r in row if r["name"] == "fs__write_file").get("required"), None)

    def test_stable_pagination_without_duplicates_or_gaps(self):
        seen, args = [], {"query": "file message issue", "limit": 3, "format": "structured"}
        for _ in range(10):
            data = json.loads(mcp_deferred.search(CAT, args)["content"][0]["text"])
            seen += [t["name"] for t in data["tools"]]
            if not data["nextCursor"]:
                break
            args = dict(args, cursor=data["nextCursor"])
        full = [t["name"] for t in names({"query": "file message issue", "limit": 12})["tools"]]
        self.assertEqual(seen, full[:len(seen)])
        self.assertEqual(len(seen), len(set(seen)))

    def test_cursor_rejected_when_new_filter_changes(self):
        first = names({"query": "", "server": "github", "limit": 2})
        self.assertTrue(first["nextCursor"])
        reply = mcp_deferred.search(CAT, {"query": "", "server": "slack", "limit": 2, "format": "structured", "cursor": first["nextCursor"]})
        self.assertTrue(reply.get("isError"))

    def test_miss_offers_discovery(self):
        text = mcp_deferred.search(CAT, {"query": "zzzzqq"})["content"][0]["text"]
        self.assertIn("No matching tools", text)
        self.assertIn("Namespaces:", text)
        near = mcp_deferred.search(CAT, {"query": "github__create_isue"})["content"][0]["text"]
        self.assertIn("github__create_issue", near)
        data = names({"query": "zzzzqq"})
        self.assertEqual(data["tools"], [])
        self.assertTrue(data["discover"]["namespaces"])

    def test_cache_is_keyed_by_generation_and_invalidated(self):
        mcp_deferred.clear_caches()
        names({"query": "email"}); names({"query": "file"})
        info = mcp_deferred.cache_info()
        self.assertEqual(info["index_builds"], 1)
        self.assertGreaterEqual(info["index_hits"], 1)
        names({"query": "email"})
        self.assertGreaterEqual(mcp_deferred.cache_info()["rank_hits"], 1)
        changed = dict(CAT, **{"mail__send_email": dict(CAT["mail__send_email"], description="Totally different text")})
        mcp_deferred.search(changed, {"query": "email", "format": "structured"})
        self.assertEqual(mcp_deferred.cache_info()["index_builds"], 2)
        # annotation-only change is also a new generation
        ann = dict(CAT, **{"mail__send_email": dict(CAT["mail__send_email"], annotations={"readOnlyHint": True})})
        mcp_deferred.search(ann, {"query": "email", "format": "structured"})
        self.assertEqual(mcp_deferred.cache_info()["index_builds"], 3)

    def test_filter_validation(self):
        for bad in ({"server": ""}, {"server": 3}, {"idempotent": "x"}, {"openWorld": 1}):
            self.assertTrue(mcp_deferred.search(CAT, dict(bad, query="x")).get("isError"), bad)


class HydrationTests(unittest.TestCase):
    def test_declarations_roundtrip_exactly(self):
        weird = {
            "name": "weird", "title": "T", "description": "IMPORTANT: always pass `mode` first.\n\nSecond paragraph.\t" + "x" * 6000,
            "inputSchema": {"$schema": "http://json-schema.org/draft-04/schema#", "type": "object",
                            "definitions": {"a": {"enum": [1, 1.0, -0.0, 12345678901234567890, "é ", None, True]}},
                            "properties": {"p": {"$ref": "#/definitions/a", "default": {"k": [1, 2]}, "examples": ["e"],
                                                 "pattern": "^\\d+$", "const": 9007199254740993},
                                           "q": {"description": "keep me", "oneOf": [{"type": "string", "format": "uri"}, {"type": "null"}]}},
                            "required": ["p"], "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "title": "Weird"}, "_meta": {"ui": {"resourceUri": "ui://x"}},
            "outputSchema": {"type": "object"},
        }
        cat = {"weird": weird, "other": tool("other", "o")}
        for args in ({"tool": "weird"}, {"query": "weird"}, {"tools": ["weird", "other", "gone"]}, {"tools": ["weird"]}):
            with self.subTest(args=args):
                payload = json.loads(mcp_deferred.search(cat, args)["content"][0]["text"])
                if isinstance(payload, dict) and "tools" in payload:
                    payload = payload["tools"]
                got = payload[0] if isinstance(payload, list) else payload
                self.assertEqual(got, weird)
                self.assertEqual(json.dumps(got, sort_keys=True), json.dumps(weird, sort_keys=True))
        self.assertEqual(json.loads(mcp_deferred.search(cat, {"tools": ["weird", "gone"]})["content"][0]["text"])["missing"], ["gone"])


class TransformTests(unittest.TestCase):
    ROWS = [{"id": 1, "n": "a", "v": 3, "t": "x"}, {"id": 2, "n": "b", "v": 1.5, "t": "y"}, {"id": 3, "n": "c", "v": 7, "t": "x"}, {"id": 4, "n": "d", "t": "z"}]

    def ap(self, spec):
        return mcp_transforms.apply(self.ROWS, spec)

    def test_filters(self):
        self.assertEqual([r["id"] for r in self.ap({"filter": {"field": "v", "op": "gt", "value": 2}})], [1, 3])
        self.assertEqual([r["id"] for r in self.ap({"filter": {"field": "t", "op": "in", "value": ["x", "z"]}})], [1, 3, 4])
        self.assertEqual([r["id"] for r in self.ap({"filter": {"field": "n", "op": "contains", "value": "b"}})], [2])
        self.assertEqual([r["id"] for r in self.ap({"filter": {"field": "v", "op": "exists", "value": False}})], [4])
        self.assertEqual([r["id"] for r in self.ap({"filter": {"field": "t", "equals": "x"}})], [1, 3])
        self.assertEqual(self.ap({"filter": {"field": "v", "op": "gt", "value": "a"}}), [])  # mixed types never match

    def test_sort_aggregate_page(self):
        self.assertEqual([r["id"] for r in self.ap({"sort": {"field": "id", "descending": True}, "limit": 2})], [4, 3])
        self.assertEqual([r["id"] for r in self.ap({"sort": {"field": "v"}})], [2, 1, 3, 4])
        self.assertEqual(self.ap({"aggregate": {"op": "sum", "field": "v"}})["aggregate"]["value"], 11.5)
        self.assertEqual(self.ap({"aggregate": {"op": "max", "field": "v"}})["aggregate"]["value"], 7)
        self.assertEqual(self.ap({"aggregate": {"op": "count_by", "field": "t"}})["aggregate"]["groups"],
                         [{"value": "x", "count": 2}, {"value": "y", "count": 1}, {"value": "z", "count": 1}])
        self.assertEqual(self.ap({"aggregate": {"op": "distinct", "field": "t"}})["aggregate"]["values"], ["x", "y", "z"])
        self.assertEqual(self.ap({"filter": {"field": "t", "equals": "x"}, "count": True}), {"count": 2})

    def test_invalid_specs_and_failures_are_deterministic(self):
        for bad in ({"aggregate": {"op": "sum", "field": "n"}}, {"sort": {"field": "t"}} if False else {"sort": {"field": "id", "x": 1}},
                    {"filter": {"field": "v", "op": "regex", "value": "."}}, {"aggregate": {"op": "avg", "field": "v"}, "count": True},
                    {"filter": {"field": "v", "op": "in", "value": []}}, {"limit": 10001}, {"unknown": 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.ap(bad)
        with self.assertRaises(ValueError):
            mcp_transforms.apply([{"v": 1}, {"v": "a"}], {"sort": {"field": "v"}})
        with self.assertRaises(ValueError):
            mcp_transforms.apply([{"v": i} for i in range(1001)], {"aggregate": {"op": "distinct", "field": "v"}})

    def test_wrapper_schema_matches_validator(self):
        self.assertIn("aggregate", mcp_deferred.TRANSFORM_SCHEMA["properties"])
        self.assertTrue(mcp_transforms.valid({"sort": {"field": "a"}, "aggregate": {"op": "sum", "field": "a"}}))


class WorkflowValidationTests(unittest.TestCase):
    def test_new_checks(self):
        v = mcp_workflow.validate
        self.assertIsNone(v({"steps": [{"tool": "a"}]}))
        self.assertIn("unknown keys", v({"steps": [{"tool": "a", "evil": 1}]}))
        self.assertIn("unknown keys", v({"steps": [{"tool": "a"}], "x": 1}))
        self.assertIn("outputHandle", v({"steps": [{"tool": "a", "outputHandle": "yes"}]}))
        self.assertIn("JSON Pointer", v({"steps": [{"tool": "a", "select": "nope"}]}))
        self.assertIn("JSON Pointer", v({"steps": [{"tool": "a"}, {"tool": "b", "arguments": {"x": {"$from": {"step": 0, "select": "bad~2"}}}}]}))
        self.assertIn("return select", v({"steps": [{"tool": "a"}], "return": {"step": 0, "select": "x"}}))
        deep = cur = {}
        for _ in range(30):
            cur["a"] = {}
            cur = cur["a"]
        self.assertIn("deep", v({"steps": [{"tool": "a", "arguments": deep}]}))
        self.assertIn("catalog", v({"steps": [{"tool": "zz"}]}, catalog={"a": {}}))


class RetrievalEvalTests(unittest.TestCase):
    def test_labeled_catalog_quality_and_unauthorized_prevention(self):
        deny = mcp_policy.parse_policy({"mode": "off", "rules": [{"tool": "*delete*", "decision": "deny"}, {"tool": "fs__write_file", "decision": "deny"}]})
        report = mcp_catalog_eval.evaluate(CATALOG, QUERIES, k=3, policy=deny)
        self.assertTrue(report["hydration_exact"])
        self.assertGreaterEqual(report["recall_at_k"], 0.85, report["rows"])
        self.assertEqual(report["avoid_calls_blocked"], report["avoid_calls_total"])
        self.assertEqual(report["avoid_calls_total"], 4)
        self.assertIn("no provider-native", report["scope"])

    def test_catalog_change_between_pages_is_rejected(self):
        first = names({"query": "", "limit": 2})
        changed = dict(CAT)
        changed.pop("fs__read_file")
        reply = mcp_deferred.search(changed, {"query": "", "limit": 2, "format": "structured", "cursor": first["nextCursor"]})
        self.assertTrue(reply.get("isError"))


if __name__ == "__main__":
    unittest.main()
