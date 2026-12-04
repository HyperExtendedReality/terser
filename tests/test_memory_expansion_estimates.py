import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.memory import MemoryStore
from runtime.memory_cli import run_memory_cli


class ExpansionEstimateTests(unittest.TestCase):
    def test_timeline_estimate_uses_serialized_unicode_and_scoped_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(tmp, {"TERSER_HOME": str(Path(tmp) / "state")})
            anchor = store.capture("日本語 café", session_id="one")
            store.capture("other session", session_id="two")
            store.capture("same session", session_id="one")
            output = io.StringIO()
            with patch("runtime.memory.MemoryStore", return_value=store), contextlib.redirect_stdout(output):
                self.assertEqual(run_memory_cli(tmp, ["timeline", anchor["id"], "--same-session", "--estimate-expansion"]), 0)
            result = json.loads(output.getvalue())
            ids = [record["id"] for record in result["results"]]
            self.assertEqual(len(ids), 2)
            payload = json.dumps({"records": store.details(ids), "missing": []}, ensure_ascii=True, indent=2)
            self.assertEqual(result["expansion_estimate"]["estimated_tokens"], (len(payload.encode()) + 3) // 4)
            self.assertEqual(result["expansion_estimate"]["missing_ids"], [])

    def test_estimates_follow_edits_deletions_and_show_serialization(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(str(Path(tmp)), {"TERSER_HOME": str(Path(tmp) / "state")})
            item = store.capture("café <private>secret</private> example", evidence="proof")
            def search():
                output = io.StringIO()
                with patch("runtime.memory.MemoryStore", return_value=store), contextlib.redirect_stdout(output):
                    self.assertEqual(run_memory_cli(tmp, ["search", "--estimate-expansion"]), 0)
                return json.loads(output.getvalue())
            result = search()
            self.assertNotIn("secret", json.dumps(result))
            detail = store.details([item["id"]])[0]
            payload = json.dumps({"records": [detail], "missing": []}, ensure_ascii=True, indent=2)
            self.assertEqual(result["expansion_estimate"]["estimated_tokens"], (len(payload.encode()) + 3) // 4)
            store.edit(item["id"], "a much longer replacement " * 30)
            self.assertGreater(search()["expansion_estimate"]["estimated_tokens"], result["expansion_estimate"]["estimated_tokens"])
            store.delete(item["id"])
            self.assertEqual(search()["expansion_estimate"]["estimated_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
