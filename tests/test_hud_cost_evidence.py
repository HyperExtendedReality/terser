"""Tests for HUD cost/savings evidence labels (P1 D3): the session feed
carries the cost evidence block and savings dollars state their basis."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import hud  # noqa: E402


class HudCostEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"TERSER_HOME": str(self.home)})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def _transcript(self, name: str = "cost.jsonl") -> Path:
        path = self.home / name
        path.write_text(json.dumps({
            "type": "assistant", "sessionId": "cost", "message": {
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 1000, "output_tokens": 200,
                          "cache_read_input_tokens": 500},
            }}) + "\n", encoding="utf-8")
        return path

    def _savings(self, row: dict) -> None:
        with (self.home / "savings.jsonl").open("w", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def test_session_carries_cost_evidence_block(self):
        transcript = self._transcript()
        session = hud.snapshot(str(transcript), session_id="cost")["session"]
        self.assertIsNotNone(session.get("cost_usd"))
        ev = session["cost_evidence"]
        self.assertIn(ev["usage_source"], ("provider-reported", "session-estimates"))
        self.assertEqual(ev["pricing_verified"], "2026-11-28")
        self.assertIn("platform.claude.com", ev["pricing_source"])
        self.assertIn("fresh_input", ev["priced_components"])
        self.assertIsNone(session.get("cost_partial"))

    def test_savings_dollars_declare_basis_and_quality(self):
        self._transcript()
        self._savings({"cat": "delta", "session_id": "cost", "saved_tok": 40, "raw_tok": 100})
        session = hud.snapshot(session_id="cost")["session"]
        self.assertEqual(session["saved_usd_basis"], "modeled: saved_tokens x input_rate")
        self.assertIn(session["saved_usd_quality"], ("estimated", "unpriced"))

    def test_unpriced_savings_marked_not_zero(self):
        # No transcript and no configured price: savings dollars are unpriced.
        self._savings({"cat": "delta", "session_id": "cost", "saved_tok": 40, "raw_tok": 100})
        session = hud.snapshot(session_id="cost")["session"]
        self.assertEqual(session["saved_usd_quality"], "unpriced")
        self.assertIn("saved_tokens x input_rate", session["saved_usd_basis"])


if __name__ == "__main__":
    unittest.main()
