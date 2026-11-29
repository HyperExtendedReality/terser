"""Regression coverage for typed edges and exact SCIP selection."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from runtime import index_mcp


def _uint(value: int) -> bytes:
    if value < 128:
        return bytes([value])
    return bytes([value & 127 | 128]) + _uint(value >> 7)


def _field(number: int, value: bytes) -> bytes:
    return _uint(number << 3 | 2) + _uint(len(value)) + value


def _doc(path: str, *occurrences: tuple[str, int, bool]) -> bytes:
    data = _field(1, path.encode())
    for identity, line, is_def in occurrences:
        occurrence = _field(1, _uint(line - 1) + b"\x00\x01") + _field(2, identity.encode())
        data += _field(2, occurrence + b"\x18" + bytes([is_def]))
    return _field(2, data)


class EvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = {"TERSER_HOME": str(self.root / "state"), "TERSER_INDEX_PATH": str(self.root / "index")}
        self.repo = self._index("producer", {
            "alpha.py": "def run():\n    return 1\n",
            "beta.py": "def run():\n    return 2\n",
            "service.py": "from alpha import run as first\n\ndef provide():\n    return first()\n",
            "tests/test_service.py": "from service import provide\n\ndef test_provide():\n    assert provide() == 1\n",
            "notes.py": "# first()\nexample = 'first()'\n",
        })

    def _index(self, folder: str, files: dict[str, str]) -> str:
        root = self.root / folder
        for rel, text in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return index_mcp.index_folder(str(root), env=self.env)["repo"]

    def action(self, action: str, **args):
        return index_mcp.dispatch_action(action, dict({"repo": self.repo}, **args), env=self.env)

    def test_graph_and_test_impact_follow_import_alias(self):
        graph = self.action("get_code_graph", symbol="alpha.py::run", direction="in")
        self.assertEqual([(edge["source"], edge["target"], edge["line"]) for edge in graph["edges"]], [
            ("service.py::provide", "alpha.py::run", 4),
            ("tests/test_service.py::test_provide", "service.py::provide", 4),
        ])
        self.assertTrue(all(edge["provenance"] == "python-ast" and edge["kind"] == "calls" for edge in graph["edges"]))
        impact = self.action("get_test_impact", symbol="alpha.py::run")
        self.assertEqual(impact["tests"][0]["depth"], 2)
        self.assertEqual(impact["tests"][0]["evidence"][0]["file"], "tests/test_service.py")
        self.assertEqual(self.action("get_test_impact", symbol="beta.py::run")["tests"], [])
        self.assertIn("error", self.action("get_code_graph", symbol="run"))
        matches = self.action("find_structural_matches", kind="call", name="first")["matches"]
        self.assertEqual([(match["file"], match["line"]) for match in matches], [("service.py", 4)])

    def test_report_coverage_counts_only_measured_lines_in_range(self):
        report = self.root / "producer" / "lcov.info"
        report.write_text("SF:service.py\nDA:1,25\nDA:3,1\nDA:4,0\nend_of_record\n", encoding="utf-8")
        hit = self.action("get_symbol_coverage", symbol="service.py::provide")
        self.assertEqual((hit["measured_lines"], hit["covered_lines"], hit["uncovered_lines"], hit["percent"]),
                         (2, 1, [4], 50.0))
        self.assertIsNone(self.action("get_symbol_coverage", symbol="beta.py::run")["percent"])

    def test_scip_overloads_scope_and_cross_repo_identity(self):
        alpha = "scip-python python producer 1 alpha/run()."
        beta = "scip-python python producer 1 beta/run()."
        producer = self.root / "producer" / "index.scip"
        producer.write_bytes(
            _doc("alpha.py", (alpha, 1, True)) + _doc("beta.py", (beta, 1, True))
            + _doc("service.py", (alpha, 4, False))
        )
        self.assertEqual(self.action("import_scip")["imported"], 3)
        self.assertCountEqual(self.action("find_references", symbol="run")["candidates"], [alpha, beta])
        self.assertEqual(self.action("find_references", symbol="beta.py::run")["references"], [])
        self.assertEqual(self.action("find_references", symbol=alpha, path_prefix="alpha.py")["references"], [])
        self.assertEqual(self.action("find_references", symbol="alpha.py::run")["references"],
                         [{"file": "service.py", "lines": [4]}])
        typed = self.action("get_code_graph", symbol=alpha, direction="in", kinds=["references"])
        self.assertEqual([(edge["kind"], edge["provenance"]) for edge in typed["edges"]],
                         [("references", "scip")])

        consumer = self._index("consumer", {"entry.py": "from alpha import run\nrun()\n"})
        (self.root / "consumer" / "index.scip").write_bytes(
            _doc("entry.py", (alpha, 2, False), (beta, 1, False))
        )
        self.assertEqual(self.action("import_scip", repo=consumer)["imported"], 2)
        cross = self.action("find_cross_repo_references", symbol="alpha.py::run", repos=[consumer])
        self.assertEqual(cross["matches"], [{"repo": consumer, "file": "entry.py", "line": 2,
                                            "kind": "reference", "provenance": "scip"}])

    def test_rename_preview_stages_utf16_occurrences_and_rejects_stale_source(self):
        root = self.root / "producer"
        definition = "def run():\n    return 1\n"
        reference = "from alpha import run\n'🚀'; run()\n"
        (root / "alpha.py").write_bytes(definition.encode())
        (root / "service.py").write_bytes(reference.encode())
        identity = b"scip-python python producer 1 alpha/run()."
        legacy = _field(1, bytes([0, 4, 7])) + _field(2, identity) + b"\x18\x01"
        typed = _field(8, bytes([8, 1, 16, 6, 24, 9])) + _field(2, identity)
        imported = b""
        for rel, body, occurrence in (("alpha.py", definition, legacy), ("service.py", reference, typed)):
            imported += _field(2, _field(1, rel.encode()) + _field(2, occurrence)
                               + _field(5, body.encode()) + b"\x30\x02")
        (root / "index.scip").write_bytes(imported)
        self.assertEqual(self.action("import_scip")["imported"], 2)
        preview = self.action("preview_rename", symbol="run", new_name="execute", stage_session="rename")
        self.assertEqual(preview["files"][1]["edits"], [
            {"line": 2, "start_column": 5, "end_column": 8, "text": "execute"},
        ])
        self.assertEqual(self.action("search_text", query="execute", overlay_session="rename")["matches"][0]["file"],
                         "alpha.py")
        self.assertEqual((root / "service.py").read_bytes(), reference.encode())
        (root / "service.py").write_bytes((reference + "# changed\n").encode())
        self.assertIn("error", self.action("preview_rename", symbol="run", new_name="execute"))

    def test_framework_routes_report_source_and_manifest_evidence(self):
        repo = self._index("web", {
            "api.py": "from fastapi import APIRouter as Router\nrouter = Router(prefix='/v1')\n"
                      "@router.get('/users')\ndef users(): pass\n",
            "site/package.json": '{"dependencies":{"next":"1"}}',
            "site/src/app/(shop)/items/[id]/page.tsx": "export default function Page() {}",
            "plain/src/app/page.tsx": "export default function Page() {}",
        })
        routes = self.action("get_framework_routes", repo=repo)["routes"]
        self.assertEqual([(r["framework"], r["path"], r["line"]) for r in routes],
                         [("fastapi", "/users", 3), ("next", "/items/[id]", 1)])
        self.assertEqual(routes[1]["manifest"], "site/package.json")

    def test_rename_verifies_git_snapshot_when_scip_omits_source(self):
        root = self.root / "producer"
        (root / "alpha.py").write_bytes(b"def run():\n    return 1\n")
        for argv in (["init", "-q"], ["add", "alpha.py"],
                     ["-c", "user.email=fixture@example.com", "-c", "user.name=Fixture",
                      "commit", "-qm", "fixture"]):
            subprocess.run(["git", "-C", str(root), *argv], check=True, capture_output=True)
        identity = b"scip-python python producer 1 alpha/run()."
        occurrence = _field(1, bytes([0, 4, 7])) + _field(2, identity) + b"\x18\x01"
        (root / "index.scip").write_bytes(_field(2, _field(1, b"alpha.py") + _field(2, occurrence)))
        self.assertEqual(self.action("import_scip", source_ref="HEAD", position_encoding="utf-8")["imported"], 1)
        self.assertEqual(self.action("preview_rename", symbol="run", new_name="work")["old_name"], "run")
        (root / "alpha.py").write_bytes(b"def run():\n    return 3\n")
        self.assertIn("error", self.action("preview_rename", symbol="run", new_name="work"))

    def test_structural_query_reads_named_callee_from_tree_sitter(self):
        repo = self._index("script", {"index.ts": "api.fetch();\n// api.fetch()\n"})
        callee = Mock(start_byte=0, end_byte=9)
        call = Mock(type="call_expression", is_missing=False, is_error=False, named_children=[],
                    start_point=(0, 0), end_point=(0, 11))
        call.child_by_field_name.side_effect = {"function": callee, "name": None, "method": None}.__getitem__
        comment = Mock(type="comment", is_missing=False, is_error=False, named_children=[])
        root = Mock(type="program", is_missing=False, is_error=False, named_children=[call, comment])
        parser = Mock()
        parser.parse.return_value.root_node = root
        with patch.object(index_mcp, "_ts_parser", return_value=parser):
            result = self.action("find_structural_matches", repo=repo, language="typescript", name="fetch")
        self.assertEqual(result["matches"], [
            {"file": "index.ts", "line": 1, "end_line": 1, "names": ["api.fetch"],
             "provenance": "tree-sitter:typescript"},
        ])


if __name__ == "__main__":
    unittest.main()
