import json
import tempfile
import unittest
from pathlib import Path

from runtime import index_mcp, index_openapi

SPEC = {
    "openapi": "3.0.0", "info": {"title": "t", "version": "1"},
    "security": [{"bearer": []}],
    "paths": {
        "/users/{id}": {"get": {"operationId": "getUser", "tags": ["users"], "summary": "Fetch a user by id",
                                "responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/User"}}}}}},
                        "delete": {"operationId": "deleteUser", "tags": ["admin"], "summary": "Remove user"}},
        "/orders": {"post": {"operationId": "createOrder", "tags": ["orders"], "summary": "Create an order",
                             "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Order"}}}}}},
        "/invoices": {"get": {"operationId": "listInvoices", "summary": "List billing invoices",
                              "responses": {"200": {"$ref": "https://other.example/x.json#/R"}}}},
    },
    "components": {"schemas": {
        "User": {"type": "object", "properties": {"friend": {"$ref": "#/components/schemas/User"}, "bad": {"$ref": "#/nope"}}},
        "Order": {"type": "object", "properties": {"user": {"$ref": "#/components/schemas/User"}}}}},
}


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.env = {"TERSER_HOME": str(self.root / "state"), "TERSER_INDEX_PATH": str(self.root / "index")}

    def index(self, folder, files):
        root = self.root / folder
        for rel, text in files.items():
            tgt = root / rel
            tgt.parent.mkdir(parents=True, exist_ok=True)
            tgt.write_text(text, encoding="utf-8")
        return index_mcp.index_folder(str(root), env=self.env)["repo"]

    def act(self, action, **args):
        return index_mcp.dispatch_action(action, args, env=self.env)


class OpenApiTests(Base):
    def setUp(self):
        super().setUp()
        self.repo = self.index("api", {"openapi.json": json.dumps(SPEC), "app.py": "def x():\n    pass\n"})

    def test_search_recall_and_no_schemas_in_results(self):
        labeled = [("fetch user", "getUser"), ("create order", "createOrder"), ("billing invoices", "listInvoices"),
                   ("remove user", "deleteUser")]
        hit = 0
        for q, want in labeled:
            res = self.act("search_openapi_operations", repo=self.repo, query=q, limit=3)
            ids = [o["operation_id"] for o in res["operations"]]
            hit += want in ids
            self.assertNotIn("responses", json.dumps(res))
        self.assertEqual(hit, len(labeled))

    def test_hydrate_expands_local_refs_cycles_invalid_and_external(self):
        res = self.act("get_openapi_operation", repo=self.repo, spec="openapi.json", operation_id="getUser")
        text = json.dumps(res)
        self.assertIn('"cycle": true', text)
        self.assertIn("invalid_ref", text)
        self.assertEqual(res["source"]["pointer"], "#/paths/~1users~1{id}/get")
        ext = self.act("get_openapi_operation", repo=self.repo, spec="openapi.json", operation_id="listInvoices")
        self.assertIn("external_ref_not_loaded", ext["limitations"])
        self.assertIn("returned_bytes", res["overhead"])

    def test_changed_spec_new_generation(self):
        g1 = self.act("search_openapi_operations", repo=self.repo, query="user")["generation"]["openapi.json"]
        spec = dict(SPEC, info={"title": "t2", "version": "2"})
        (self.root / "api" / "openapi.json").write_text(json.dumps(spec), encoding="utf-8")
        g2 = self.act("search_openapi_operations", repo=self.repo, query="user")["generation"]["openapi.json"]
        self.assertNotEqual(g1, g2)

    def test_policy_denies_operations_and_rejects_escape(self):
        (self.root / "api" / ".terser").mkdir()
        (self.root / "api" / ".terser" / "config.toml").write_text('[openapi]\ndeny_tags = ["admin"]\n', encoding="utf-8")
        res = self.act("search_openapi_operations", repo=self.repo, query="user")
        self.assertEqual(res["denied_by_policy"], 1)
        self.assertNotIn("deleteUser", json.dumps(res["operations"]))
        denied = self.act("get_openapi_operation", repo=self.repo, spec="openapi.json", operation_id="deleteUser")
        self.assertEqual(denied["error"], "denied_by_policy")
        bad = self.act("get_openapi_operation", repo=self.repo, spec="../outside.json", operation_id="x")
        self.assertIn("error", bad)

    def test_invalid_and_oversized_specs_report_errors(self):
        r = index_openapi.load_spec(self.root / "api", "app.py")
        self.assertIn("error", r)


class ContractTests(Base):
    def test_grpc_graphql_messaging_openapi_and_dynamic_http(self):
        provider = self.index("prov", {
            "svc.proto": 'syntax = "proto3";\npackage shop.v1;\nservice Cart {\n  rpc AddItem(Req) returns (Res);\n}\n// service Ghost { rpc X(A) returns (B); }\n',
            "schema.graphql": "type Query {\n  product(id: ID!): Product\n  # hidden(id: ID): X\n}\n",
            "openapi.json": json.dumps(SPEC),
            "api.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/items/{item_id}')\ndef item(item_id): pass\n"
                      "def pub(bus):\n    bus.publish('orders.created', b'x')\n",
        })
        consumer = self.index("cons", {
            "client.py": "import requests\nimport cart_pb2_grpc\nstub = cart_pb2_grpc.CartStub(ch)\nstub.AddItem(r)\n"
                         "def go(i, bus):\n    requests.get(f'/items/{i}')\n    requests.get(u)\n    bus.subscribe('orders.created')\n    bus.subscribe(name)\n"
                         "    requests.post('https://x/orders')\n# CartStub Ghost\n",
            "web.ts": "const q = gql`query P { product(id: 1) { id } }`;\nfetch(`/items/${id}`);\nfetch('items/relative');\n",
        })
        res = self.act("find_cross_repo_contracts", repo=provider, repos=[consumer], with_impact=True)
        pc = res["protocol_contracts"]
        m = pc["matches"]
        self.assertTrue(any(x["declaration"]["service"] == "Cart" and "AddItem" in x["methods_called_evidence"] for x in m["grpc"]))
        self.assertFalse(any(x["declaration"]["service"] == "Ghost" for x in m["grpc"]))
        self.assertTrue(any(x["declaration"]["field"] == "product" for x in m["graphql"]))
        self.assertEqual([x["topic"] for x in m["messaging"]], ["orders.created"])
        self.assertTrue(any(x["declaration"]["operation_id"] == "createOrder" for x in m["openapi"]))
        dyn = {(x["call_site"]["file"], x["evidence"]) for x in m["http_dynamic"]}
        self.assertIn(("client.py", "template_param_segments"), dyn)
        self.assertIn(("web.ts", "template_param_segments"), dyn)
        reasons = {u["reason"] for u in pc["unresolved"]}
        self.assertTrue({"non_literal_url", "relative_url", "dynamic_topic_or_queue"} <= reasons)
        for rows in m.values():
            for x in rows:
                self.assertEqual(x["confidence"], "candidate")
        self.assertIn("not proof", pc["limitations"])
        self.assertIn("matches", res)  # legacy key retained

    def test_base_prefix_is_labelled_and_protocols_can_be_disabled(self):
        provider = self.index("p2", {"api.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/items/{item_id}')\ndef item(item_id): pass\n"})
        consumer = self.index("c2", {"client.py": "import requests\ndef go(i):\n    requests.get(f'/api/items/{i}')\n"})
        res = self.act("find_cross_repo_contracts", repo=provider, repos=[consumer])
        self.assertEqual(res["protocol_contracts"]["matches"]["http_dynamic"], [])
        res = self.act("find_cross_repo_contracts", repo=provider, repos=[consumer], base_prefixes=["/api"])
        self.assertEqual(res["protocol_contracts"]["matches"]["http_dynamic"][0]["evidence"], "prefix_assumed")
        self.assertNotIn("protocol_contracts", self.act("find_cross_repo_contracts", repo=provider, repos=[consumer], protocols=[]))

    def test_file_budget_truncates(self):
        from runtime import index_contracts
        old = index_contracts.FILE_BUDGET
        index_contracts.FILE_BUDGET = 1
        try:
            provider = self.index("p3", {"a.proto": "service S { rpc M(A) returns (B); }\n", "b.py": "x = 1\n"})
            consumer = self.index("c3", {"c.py": "S = 1\n", "d.py": "y = 2\n"})
            res = self.act("find_cross_repo_contracts", repo=provider, repos=[consumer])
            self.assertTrue(res["protocol_contracts"]["truncated"])
            self.assertIn("file_budget", res["protocol_contracts"]["truncation_reasons"])
        finally:
            index_contracts.FILE_BUDGET = old


if __name__ == "__main__":
    unittest.main()
