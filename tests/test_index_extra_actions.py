"""Tests for runtime.index_extra_actions and the pure index_* analysis modules (backlog 242/243/244/269/270)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from runtime import (index_antipatterns, index_coupling, index_dataflow, index_extra_actions, index_preview,
                     index_refactor_plan)


class FakeCtx:
    def __init__(self, root: Path, files: dict[str, str]):
        self.root, self.slug = root, "fake"
        self.files = sorted(files)
        self.symbols = [{"id": f"{f}::x", "file": f} for f in files]
        self._files = files

    def text(self, rel):
        return self._files.get(rel)


class AntiPatternTests(unittest.TestCase):
    SRC = (
        "import os\n"
        "API_KEY = 'abcd1234efgh5678'\n"
        "def f(x):\n"
        "    try:\n        eval(x)\n    except Exception:\n        pass\n"
        "def g(a):\n"
        "    if a:\n        for i in a:\n            while i:\n                if i:\n                    with a:\n"
        "                        if i:\n                            pass\n"
    )

    def test_presets_and_redaction(self):
        r = index_antipatterns.find_antipatterns({"a.py": self.SRC, "b.js": "x"})
        presets = {f["preset"] for f in r["findings"]}
        self.assertTrue({"swallowed_exception", "eval_exec", "hardcoded_secret", "deep_nesting"} <= presets)
        self.assertNotIn("abcd1234efgh5678", repr(r))
        secret = next(f for f in r["findings"] if f["preset"] == "hardcoded_secret")
        self.assertEqual(secret["value"], "REDACTED")
        self.assertEqual(r["coverage"]["skipped_unsupported_language"], 1)
        self.assertTrue(all(f["heuristic"] for f in r["findings"]))

    def test_caps_and_unknown_preset(self):
        files = {f"m{i}.py": "try:\n    pass\nexcept:\n    pass\n" for i in range(5)}
        r = index_antipatterns.find_antipatterns(files, ["swallowed_exception"], max_findings=2, max_files=3)
        self.assertEqual(len(r["findings"]), 2)
        self.assertTrue(r["truncated"])
        self.assertIn("error", index_antipatterns.find_antipatterns(files, ["nope"]))

    def test_god_function(self):
        src = "def big(" + ", ".join(f"a{i}" for i in range(10)) + "):\n    pass\n"
        r = index_antipatterns.find_antipatterns({"a.py": src}, ["god_function"])
        self.assertEqual(r["findings"][0]["preset"], "god_function")


class CouplingTests(unittest.TestCase):
    def test_metrics_and_determinism(self):
        edges = [("a", "b"), ("a", "c"), ("b", "c"), ("x", "y")]
        m = index_coupling.compute_metrics(edges, ["lonely"])
        self.assertEqual(m["c"]["afferent"], 2)
        self.assertEqual(m["a"]["instability"], 1.0)
        self.assertIsNone(m["lonely"]["instability"])
        r1 = index_coupling.coupling_report(edges, ["lonely"], unresolved={"a": 2})
        r2 = index_coupling.coupling_report(list(reversed(edges)), ["lonely"], unresolved={"a": 2})
        self.assertEqual(r1, r2)
        self.assertEqual(r1["cluster_count"], 3)
        self.assertEqual(r1["unresolved_edges"]["total"], 2)

    def test_node_cap(self):
        r = index_coupling.coupling_report([("a", "b")], [f"n{i}" for i in range(50)], max_nodes=10)
        self.assertTrue(r["node_cap_hit"])
        self.assertEqual(r["nodes"], 10)

    def test_python_import_edges(self):
        files = {"pkg/a.py": "from pkg import b\nimport os\nimport pkg.missing\n", "pkg/b.py": "", "pkg/__init__.py": ""}
        edges, unresolved, external = index_coupling.python_import_edges(files)
        self.assertIn(("pkg/a.py", "pkg/b.py"), edges)
        self.assertEqual(unresolved.get("pkg/a.py"), 1)
        self.assertEqual(external, 1)


class PreviewTests(unittest.TestCase):
    FILES = {
        "lib.py": "def keep():\n    return 1\n\ndef gone():\n    return 2\n",
        "app.py": "from lib import gone\n\ndef run():\n    return gone()\n",
        "tests/test_lib.py": "from lib import keep\n\ndef test_keep():\n    assert keep() == 1\n",
    }

    def test_removed_symbol_breaks_references(self):
        before = dict(self.FILES)
        r = index_preview.preview_edit(
            self.FILES, [{"file": "lib.py", "old": "def gone():\n    return 2\n", "new": ""}],
            is_test=lambda rel: rel.startswith("tests/"))
        self.assertEqual(self.FILES, before)
        lib = r["files"][0]
        self.assertEqual(lib["removed_symbols"], ["gone"])
        self.assertTrue(any(b["file"] == "app.py" for b in r["newly_broken_imports"]))
        self.assertTrue(any(b["file"] == "app.py" for b in r["newly_broken_references"]))
        self.assertTrue(any(t["file"] == "tests/test_lib.py" for t in r["affected_tests"]))
        self.assertFalse(r["written_to_disk"])

    def test_changed_signature_and_errors(self):
        r = index_preview.preview_edit(self.FILES, [{"file": "lib.py", "old": "def keep():", "new": "def keep(a):"}])
        self.assertEqual(r["files"][0]["signature_changed"], ["keep"])
        bad = index_preview.preview_edit(self.FILES, [{"file": "lib.py", "old": "nomatch", "new": "x"},
                                                      {"file": "../evil.py", "content": "x"}])
        self.assertFalse(bad["applied"])
        self.assertEqual(len(bad["edit_errors"]), 2)
        syn = index_preview.preview_edit(self.FILES, [{"file": "lib.py", "content": "def (:"}])
        self.assertTrue(syn["syntax_errors"])
        self.assertIn("error", index_preview.preview_edit(self.FILES, []))

    def test_size_and_count_caps(self):
        big = 'x = 1' + chr(10) + 'y = 2' * index_preview.MAX_EDIT_BYTES
        r = index_preview.preview_edit(self.FILES, [{'file': 'lib.py', 'content': big}])
        self.assertFalse(r['applied'])
        self.assertTrue(any('size cap' in e for e in r['edit_errors']), r)
        many = [{'file': 'lib.py', 'old': 'return 1', 'new': 'return 1'}] * (index_preview.MAX_EDITS + 1)
        self.assertIn('error', index_preview.preview_edit(self.FILES, many))

    def test_non_python_unknown(self):
        r = index_preview.preview_edit({"a.js": "x"}, [{"file": "a.js", "content": "y"}])
        self.assertIn("unknown", r["files"][0]["symbols"])


class DataflowTests(unittest.TestCase):
    def test_direct_and_interprocedural(self):
        files = {"a.py": (
            "import os\n"
            "def clean(v):\n    return v.strip()\n"
            "def main():\n    x = input()\n    y = clean(x)\n    os.system(y)\n")}
        r = index_dataflow.trace_dataflow(files)
        self.assertEqual(r["status"], "paths_found")
        p = r["paths"][0]
        self.assertEqual(p["sink"]["line"], 7)
        self.assertEqual(p["source"]["line"], 5)
        self.assertTrue(any(h["kind"] == "call-arg" for h in p["path"]))

    def test_unresolved_hop_and_sanitizer(self):
        files = {"a.py": "import os\ndef f():\n    x = input()\n    y = mystery(x)\n    os.system(y)\n"
                         "def g():\n    z = int(input())\n    os.system(z)\n"}
        r = index_dataflow.trace_dataflow(files)
        self.assertEqual(len(r["paths"]), 1)
        self.assertEqual(r["paths"][0]["unresolved_hops"], 1)
        self.assertFalse(r["proof_of_safety"])

    def test_no_path_is_unknown_when_incomplete(self):
        r = index_dataflow.trace_dataflow({"a.py": "def f():\n    return 1\n", "b.js": "x"})
        self.assertEqual(r["status"], "unknown")
        r = index_dataflow.trace_dataflow({"a.py": "def f():\n    return 1\n"})
        self.assertEqual(r["status"], "no_path_found_in_scanned_code")
        self.assertFalse(r["proof_of_safety"])

    def test_source_params_and_entry(self):
        files = {"a.py": "def h(q):\n    eval(q)\n"}
        r = index_dataflow.trace_dataflow(files, source_params=["q"], entry="h")
        self.assertEqual(r["status"], "paths_found")
        self.assertIn("error", index_dataflow.trace_dataflow(files, entry="missing"))


class RefactorPlanTests(unittest.TestCase):
    FILES = {
        "pkg/a.py": "def helper(x, y=1):\n    return x + y\n\ndef user():\n    return helper(1)\n",
        "pkg/b.py": "from pkg.a import helper\n\ndef go():\n    return helper(1, 2)\n",
        "pkg/c.py": "def other():\n    pass\n",
    }

    def test_move_plan(self):
        r = index_refactor_plan.plan_move(self.FILES, "helper", "pkg/c.py", "pkg/a.py")
        self.assertFalse(r["applied"])
        self.assertEqual(r["import_lines"][0]["file"], "pkg/b.py")
        self.assertEqual(r["same_file_uses_needing_import"][0]["line"], 5)
        self.assertTrue(r["ready"])
        clash = index_refactor_plan.plan_move({**self.FILES, "pkg/c.py": "def helper():\n    pass\n"}, "helper", "pkg/c.py", source_file="pkg/a.py")
        self.assertTrue(clash["collisions"])
        self.assertEqual(index_refactor_plan.plan_move({"a.js": ""}, "x", "b.js")["status"], "unsupported")

    def test_signature_plan(self):
        r = index_refactor_plan.plan_signature_change(self.FILES, "helper", "x, *, z")
        statuses = {s["line"]: s["status"] for s in r["call_sites"] if s["file"] == "pkg/b.py"}
        self.assertEqual(statuses[4], "breaks")
        self.assertEqual(r["removed_params_still_used_in_body"], ["y"])
        ok = index_refactor_plan.plan_signature_change(self.FILES, "helper", "x, y=1, z=2")
        self.assertEqual(ok["call_site_counts"]["breaks"], 0)
        self.assertIn("error", index_refactor_plan.plan_signature_change(self.FILES, "helper", "x, x"))
        self.assertIn("error", index_refactor_plan.plan_signature_change(self.FILES, "helper", "(("))


class HandlerTests(unittest.TestCase):
    def test_registry_and_handlers_leave_disk_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {"lib.py": "def a():\n    return 1\n", "app.py": "from lib import a\n\ndef r():\n    return a()\n"}
            for rel, text in files.items():
                (root / rel).write_text(text, encoding="utf-8")
            ctx = FakeCtx(root, files)
            self.assertEqual(set(index_extra_actions.ACTIONS),
                             {"find_antipatterns", "get_coupling_metrics", "preview_edit", "trace_dataflow", "plan_refactor"})
            for spec in index_extra_actions.ACTIONS.values():
                self.assertTrue(spec["readonly"] and callable(spec["handler"]) and spec["doc"])
            A = index_extra_actions.ACTIONS
            r = A["preview_edit"]["handler"]({"edits": [{"file": "lib.py", "content": "x = 1\n"}]}, ctx)
            self.assertTrue(r["verified_disk_unchanged"] and r["verified_index_unchanged"])
            self.assertEqual((root / "lib.py").read_text(encoding="utf-8"), files["lib.py"])
            self.assertTrue(r["newly_broken_imports"])
            self.assertIn("files", A["get_coupling_metrics"]["handler"]({}, ctx))
            self.assertIn("findings", A["find_antipatterns"]["handler"]({}, ctx))
            self.assertIn("status", A["trace_dataflow"]["handler"]({}, ctx))
            self.assertIn("call_sites", A["plan_refactor"]["handler"](
                {"kind": "signature", "symbol": "a", "new_params": "b"}, ctx))
            self.assertIn("error", A["plan_refactor"]["handler"]({"kind": "move", "symbol": "a", "dest_file": "../x.py"}, ctx))


if __name__ == "__main__":
    unittest.main()
