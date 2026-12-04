"""WS6: batch estimator wired into fitting/analytics; real-log calibration."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from runtime import analytics  # noqa: E402
from runtime import token_estimator as te  # noqa: E402


def _records(n=12):
    out = []
    for i in range(n):
        out.append({"type": "user", "sessionId": "s1", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": "plain prose sentence. " * (20 + i)}]}})
        out.append({"type": "assistant", "sessionId": "s1", "message": {
            "id": f"m{i}", "model": "mod", "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 100 + i * 10, "cache_creation_input_tokens": 0, "output_tokens": 5}}})
    return out


class EstimatorWiring(unittest.TestCase):
    def test_samples_class_matches_classify(self):
        samples = te.samples_from_claude_records(_records())
        self.assertTrue(samples)
        self.assertTrue(all(s["class"] == te.classify("plain prose sentence. " * 20) for s in samples))

    def test_native_and_python_samples_identical(self):
        recs = _records()
        a = te.samples_from_claude_records(recs)
        os.environ["TERSER_NATIVE_KERNELS"] = "off"
        try:
            b = te.samples_from_claude_records(recs)
        finally:
            os.environ.pop("TERSER_NATIVE_KERNELS", None)
        self.assertEqual(a, b)

    def test_calibrate_from_logs_reports_counts_and_skips_unreadable(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sess.jsonl"
            p.write_text("\n".join(json.dumps(r) for r in _records()) + "\nnot json\n", encoding="utf-8")
            t = te.calibrate_from_logs([p, Path(d) / "missing.jsonl"])
        self.assertEqual(t["source"]["files"], 1)
        self.assertEqual(t["source"]["unreadable_files"], 1)
        self.assertEqual(t["usable_buckets"], 0)  # too few samples: stays chars/4

    def test_analytics_calibrated_mix_only_with_table(self):
        recs = _records(3)
        recs[1]["message"]["content"].append({"type": "thinking", "thinking": "hmm " * 50})
        st = analytics.parse_claude_transcript(Path("x.jsonl"), records=recs, resume={"est_table": None})
        self.assertIsNone(st.calibrated_mix)
        table = {"models": {"mod": {"prose": {"usable": True, "cpt": 2.0, "n_samples": 99}}}}
        st = analytics.parse_claude_transcript(Path("x.jsonl"), records=recs, resume={"est_table": table})
        mix = st.calibrated_mix
        self.assertGreater(mix["calibrated_items"], 0)
        self.assertGreater(mix["tokens"]["thinking"], 0)
        self.assertIn("tool_result", mix["tokens"])


if __name__ == "__main__":
    unittest.main()
