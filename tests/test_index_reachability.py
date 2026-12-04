"""Entry-point reachability for dead-code and delete-safety (candidate, not proof)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import index_mcp  # noqa: E402

_FILES = {
    "app.py": (
        "import web\n\n\n"
        "@web.route('/x')\ndef decorated_handler():\n    return used_by_handler()\n\n\n"
        "def used_by_handler():\n    return 1\n\n\n"
        "def orphan_helper():\n    return 2\n\n\n"
        "def registry_target():\n    return 3\n\n\n"
        "REGISTRY = {'dispatch': 'registry_target'}\n\n\n"
        "def main():\n    return 0\n\n\n"
        "class Vec:\n    def __add__(self, other):\n        return self\n"
    ),
    "pkg/__init__.py": "from pkg.impl import public_fn\n__all__ = ['public_fn']\n",
    "pkg/impl.py": "def public_fn():\n    return 1\n\n\ndef private_orphan():\n    return 2\n",
}


class ReachabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        tmp = Path(self._td.name)
        self.env = {"TERSER_HOME": str(tmp / "state"), "TERSER_INDEX_PATH": str(tmp / "index")}
        repo_dir = tmp / "proj"
        for rel, body in _FILES.items():
            p = repo_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        self.repo = index_mcp.index_folder(str(repo_dir), env=self.env)["repo"]

    def act(self, action: str, **args):
        return index_mcp.dispatch_action(action, {"repo": self.repo, **args}, env=self.env)

    def test_unreachable_has_evidence_class_and_roots_are_not_dead(self) -> None:
        res = self.act("find_dead_code")
        reach = res["reachability"]
        un = {c["id"]: c for c in reach["unreachable_from_roots"]}
        self.assertIn("app.py::orphan_helper", un)
        self.assertEqual(un["app.py::orphan_helper"]["evidence_class"], "unreachable_from_roots")
        self.assertIn(un["app.py::orphan_helper"]["confidence"], ("low", "medium"))
        self.assertIn("pkg/impl.py::private_orphan", un)
        for alive in ("app.py::decorated_handler", "app.py::used_by_handler", "app.py::main", "pkg/impl.py::public_fn"):
            self.assertNotIn(alive, un)
        self.assertIn("not proof", reach["limitations"].lower())
        self.assertGreaterEqual(reach["roots"]["count"], 3)

    def test_string_dispatched_and_operator_names_are_unknown_not_dead(self) -> None:
        reach = self.act("find_dead_code")["reachability"]
        unknown = {u["id"]: u["reason"] for u in reach["unknown"]}
        # Registry value named only in a module-level string literal: reachable or unknown, never "dead".
        self.assertTrue(any(i.endswith("__add__") for i in unknown))
        self.assertNotIn("app.py::registry_target", {c["id"] for c in reach["unreachable_from_roots"]})

    def test_delete_safety_applies_same_rules(self) -> None:
        op = self.act("check_delete_safe", symbol="__add__")
        self.assertEqual(op["verdict"], "UNKNOWN")
        self.assertEqual(op["reachability"]["class"], "unknown")
        self.assertIn("candidate, not proof", op["reason"])
        self.assertEqual(self.act("check_delete_safe", symbol="orphan_helper")["verdict"], "SAFE")
        self.assertEqual(self.act("check_delete_safe", symbol="used_by_handler")["verdict"], "UNSAFE")


if __name__ == "__main__":
    unittest.main()
