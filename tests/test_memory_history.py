import tempfile
import unittest
from pathlib import Path
from runtime.memory import MemoryStore

class MemoryHistoryTests(unittest.TestCase):
    def test_edit_restore_and_delete_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = MemoryStore(str(root), {"TERSER_HOME": str(root / "state")})
            item = store.capture("original", evidence="source")
            store.set_claim(item["id"], "color", "blue")
            store.add_provenance(item["id"], "file", "file.txt")
            store.edit(item["id"], "changed")
            self.assertEqual(store.history(item["id"])[0]["text"], "original")
            self.assertEqual(store.restore(item["id"], 1)["text"], "original")
            self.assertEqual(store.history(item["id"])[0]["text"], "changed")
            self.assertTrue(store.provenance(item["id"]))
            store.delete(item["id"])
            self.assertEqual(store.history(item["id"]), [])

if __name__ == "__main__": unittest.main()
