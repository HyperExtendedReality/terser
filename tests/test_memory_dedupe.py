import tempfile
import unittest
from pathlib import Path

from runtime.memory import MemoryStore


class MemoryDedupeTests(unittest.TestCase):
    def test_report_is_scoped_read_only_and_respects_kind_and_rare_terms(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = root / "one", root / "two"
            one.mkdir(); two.mkdir()
            env = {"TERSER_HOME": str(root / "state")}
            store = MemoryStore(str(one), env)
            first = store.capture("the deployment pipeline uses blue servers", kind="fact")
            second = store.capture("the deployment pipeline uses blue server", kind="fact")
            store.capture("the deployment pipeline uses red servers", kind="note")
            other = MemoryStore(str(two), env)
            other.capture("the deployment pipeline uses blue servers", kind="fact")
            before = store.export()
            result = store.dedupe_candidates()
            self.assertEqual({first["id"], second["id"]}, set(result["candidates"][0]["ids"]))
            self.assertEqual(before, store.export())
            self.assertEqual(result["records_scanned"], 3)
            store.capture("unrelated material about horses", kind="fact")
            store.capture("another unrelated topic about cats", kind="fact")
            self.assertEqual(store.dedupe_candidates()["candidates"], [])

    def test_cjk_and_bounded_results(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = MemoryStore(str(root), {"TERSER_HOME": str(root / "state")})
            store.capture("部署流水线使用蓝色服务器")
            store.capture("部署流水线使用蓝色服务器运行")
            self.assertEqual(len(store.dedupe_candidates()["candidates"]), 1)
            self.assertTrue(store.dedupe_candidates(max_records=2)["records_scanned"] <= 2)
            self.assertEqual(store.dedupe_candidates(limit=0)["candidates"], [])

if __name__ == "__main__":
    unittest.main()
