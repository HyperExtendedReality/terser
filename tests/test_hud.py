"""Tests for runtime/hud.py, the JSON feed behind the terser-hud desktop band."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import hud  # noqa: E402


class HudFeedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"TERSER_HOME": str(self.home)})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def _savings(self, rows: list[dict]) -> None:
        with (self.home / "savings.jsonl").open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def test_hud_resumes_append_and_rebuilds_after_replacement(self) -> None:
        transcript = self.home / "resume.jsonl"

        def record(tokens):
            return json.dumps({"type": "assistant", "sessionId": "resume", "message": {
                "id": "same-message", "model": "claude-sonnet-4-6", "usage": {"input_tokens": tokens},
            }}) + "\n"

        transcript.write_text(record(100), encoding="utf-8")
        self._savings([{"cat": "delta", "session_id": "resume", "saved_tok": 8, "raw_tok": 20}])
        self.assertEqual(hud.snapshot(str(transcript))["session"]["input_tok"], 100)
        with transcript.open("a", encoding="utf-8") as stream:
            stream.write(record(120))
        with (self.home / "savings.jsonl").open("a", encoding="utf-8") as stream:
            stream.write('{"cat":"delta","session_id":"resume--agent","saved_tok":5,"raw_tok":10}\n')
        session = hud.snapshot(str(transcript))["session"]
        self.assertEqual((session["input_tok"], session["turns"], session["saved_tok"]), (120, 1, 13))
        transcript.write_text(record(200) + record(220), encoding="utf-8")
        self._savings([{"cat": "delta", "session_id": "resume", "saved_tok": 3, "raw_tok": 20}])
        session = hud.snapshot(str(transcript))["session"]
        self.assertEqual((session["input_tok"], session["turns"], session["saved_tok"]), (220, 1, 3))

    def test_malformed_savings_checkpoint_is_rebuilt(self) -> None:
        self._savings([{"cat": "delta", "session_id": "resume", "saved_tok": 8, "raw_tok": 20}])
        self.assertEqual(hud.snapshot(session_id="resume")["session"]["saved_tok"], 8)
        checkpoint = next((self.home / "hud-checkpoints").glob("*.json"))
        data = json.loads(checkpoint.read_text(encoding="utf-8"))
        data["state"]["groups"]["resume"]["delta"] = [8]
        checkpoint.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(hud.snapshot(session_id="resume")["session"]["saved_tok"], 8)
        repaired = json.loads(checkpoint.read_text(encoding="utf-8"))
        self.assertEqual(repaired["state"]["groups"]["resume"]["delta"], [1, 20, 8, 0])

    def test_lifetime_and_session_split(self) -> None:
        now = time.time()
        self._savings([
            {"ts": now - 1000, "cat": "read_dedup", "raw_tok": 1000, "saved_tok": 900},
            {"ts": now - 10, "cat": "output_compress", "raw_tok": 200, "saved_tok": 80, "session_id": "abc"},
        ])
        flags = self.home / "session-flags"
        flags.mkdir()
        (flags / "abc.json").write_text(json.dumps({"started_at": now - 100}), encoding="utf-8")

        transcript = self.home / "abc.jsonl"
        transcript.write_text(json.dumps({
            "type": "assistant", "timestamp": "2026-11-27T10:00:00Z",
            "message": {"model": "claude-opus-5-5", "role": "assistant", "content": [],
                        "usage": {"input_tokens": 10, "output_tokens": 50,
                                  "cache_read_input_tokens": 900, "cache_creation_input_tokens": 90}},
        }) + "\n", encoding="utf-8")

        data = hud.snapshot(str(transcript))
        self.assertEqual(data["lifetime"]["saved_tok"], 980)
        self.assertEqual(data["lifetime"]["by_cat"][0]["cat"], "read_dedup")
        sess = data["session"]
        self.assertEqual(sess["saved_tok"], 80)
        self.assertEqual(sess["model"], "claude-opus-5-5")
        self.assertGreater(sess["cost_usd"], 0)
        self.assertAlmostEqual(sess["saved_usd"], 80 * 4 / 1_000_000)
        self.assertAlmostEqual(hud.snapshot(str(transcript))["session"]["saved_usd"], sess["saved_usd"])
        self.assertIn("letter", sess["grade"])
        self.assertAlmostEqual(sess["cache_hit"], 900 / 1000, places=3)

    def test_main_prints_one_json_line_without_state(self) -> None:
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.dict(os.environ, {
            "TERSER_CLIENT_ID": "", "CODEX_THREAD_ID": "", "ANTIGRAVITY_CONVERSATION_ID": "",
            "CLAUDE_SESSION_ID": "", "CLAUDE_CODE_SESSION_ID": "", "TERSER_SESSION_ID": "",
        }):
            self.assertEqual(hud.main(["--json"]), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["lifetime"]["saved_tok"], 0)
        self.assertIsNone(data["session"])

    def test_codex_reads_rollout_and_uses_reported_window(self) -> None:
        path = self.home / "rollout-fixture.jsonl"
        self._savings([{"cat": "delta", "raw_tok": 100, "saved_tok": 80, "session_id": "fixture"},
                       {"cat": "delta", "raw_tok": 100, "saved_tok": 90, "session_id": "different"}])
        rows = [
            {"type": "session_meta", "payload": {"id": "fixture"}},
            {"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "model_context_window": 400_000,
                "last_token_usage": {"input_tokens": 100_000},
                "total_token_usage": {"input_tokens": 125_000, "cached_input_tokens": 90_000, "output_tokens": 500},
            }}},
        ]
        path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        data = hud.snapshot(str(path), host="codex")
        self.assertEqual(data["session"]["ctx_window"], 400_000)
        self.assertEqual(data["session"]["ctx_fill"], .25)
        self.assertEqual(data["session"]["ctx_effective_window"], 400_000)
        self.assertEqual(data["session"]["ctx_effective_fill"], .25)
        self.assertEqual(data["session"]["saved_tok"], 80)
        self.assertEqual(data["session"]["model"], "gpt-6.2-sol")
        self.assertFalse(data["routing"]["supported"])

    def test_compact_warning_uses_effective_window(self) -> None:
        path = self.home / "compact.jsonl"
        path.write_text(json.dumps({"type": "assistant", "sessionId": "compact", "message": {
            "id": "m", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 100}}}) + "\n", encoding="utf-8")
        with mock.patch("runtime.analytics.context_window", return_value=200_000), \
             mock.patch("runtime.autopilot.context_fill", return_value=0.45), \
             mock.patch.dict(os.environ, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "100000"}):
            session = hud.snapshot(str(path), host="claude")["session"]
        self.assertEqual(session["ctx_effective_fill"], 0.9)
        self.assertIn("85%", session["urgent_action"])

    def test_unknown_compact_window_does_not_guess_fill(self) -> None:
        path = self.home / "unknown.jsonl"
        path.write_text(json.dumps({"type": "assistant", "sessionId": "unknown", "message": {
            "id": "m", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 100}}}) + "\n", encoding="utf-8")
        with mock.patch("runtime.analytics.context_window", return_value=200_000), \
             mock.patch("runtime.autopilot.context_fill", return_value=0.9), \
             mock.patch("runtime.hud_window.resolve", side_effect=ValueError("bad config")):
            session = hud.snapshot(str(path), host="claude")["session"]
        self.assertIsNone(session["ctx_effective_fill"])
        self.assertEqual(session["ctx_window_source"], "unknown")
        self.assertNotIn("85%", session["urgent_action"])

    def test_statusline_prefers_native_context_and_isolates_savings(self) -> None:
        from runtime import statusline

        self._savings([{"cat": "delta", "raw_tok": 100, "saved_tok": 80, "session_id": "this"},
                       {"cat": "delta", "raw_tok": 100, "saved_tok": 90, "session_id": "different"}])
        text = statusline.render({"session_id": "this", "context_window": {"used_percentage": 12.5}})
        self.assertIn("saved 80", text)
        self.assertIn("ctx 12%", text)

    def test_rates_use_provider_dates_and_prompt_sizes(self) -> None:
        from datetime import date

        from runtime import model_catalog

        before = model_catalog.api_rates("gemini-4-carbon-medium", on=date(2026, 11, 30))
        after = model_catalog.api_rates("gemini-4-carbon-medium", on=date(2026, 12, 1))
        self.assertEqual((before["price_input_per_mtok"], after["price_input_per_mtok"]), (2, 4))
        self.assertEqual(model_catalog.api_rates("claude-haiku-5-5", context_tokens=100_001)["price_input_per_mtok"], .50)

    def test_antigravity_explicit_session_does_not_fall_through_to_latest(self) -> None:
        with mock.patch("runtime.analytics.latest_antigravity_transcript") as latest:
            session = hud.snapshot(session_id="missing", host="antigravity")["session"]
        latest.assert_not_called()
        self.assertEqual(session["session_id"], "missing")
        self.assertNotIn("ctx_fill", session)

    def test_unknown_model_does_not_use_reference_rate_as_session_savings(self) -> None:
        transcript = self.home / "unknown.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "sessionId": "unknown", "message": {
            "model": "unrecognized-model-xyz", "usage": {"input_tokens": 10},
        }}) + "\n", encoding="utf-8")
        self._savings([{"session_id": "unknown", "raw_tok": 40, "saved_tok": 20}])
        data = hud.snapshot(str(transcript), host="claude")
        self.assertEqual(data["session"]["saved_tok"], 20)
        self.assertIsNone(data["session"]["saved_usd"])
        self.assertIsNone(data["session"]["cache_warmth_remaining_s"])
        self.assertIsNone(data["session"]["cache_expiry_basis"])
        self.assertEqual(data["price"]["basis"], "configured reference rate")

    def test_claude_transcript_prefers_recorded_id_over_a_copied_filename(self) -> None:
        path = self.home / "exported-transcript.jsonl"
        path.write_text(json.dumps({"type": "assistant", "sessionId": "original-id", "message": {
            "model": "claude-opus-5-5", "usage": {"input_tokens": 30_000},
        }}), encoding="utf-8")
        self._savings([{"session_id": "original-id", "raw_tok": 40, "saved_tok": 20}])
        session = hud.snapshot(str(path), host="claude")["session"]
        self.assertEqual(session["session_id"], "original-id")
        self.assertEqual(session["saved_tok"], 20)

    def test_claude_session_id_discovers_transcript_and_preserves_small_costs(self) -> None:
        folder = self.home / "projects" / "workspace"
        folder.mkdir(parents=True)
        path = folder / "active.jsonl"
        path.write_text(json.dumps({"type": "assistant", "sessionId": "active", "message": {
            "model": "claude-opus-5-5", "usage": {"input_tokens": 2},
        }}), encoding="utf-8")
        self._savings([{"session_id": "active", "raw_tok": 4, "saved_tok": 1}])
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)}):
            for _ in range(2):
                session = hud.snapshot(session_id="active", host="claude")["session"]
                self.assertAlmostEqual(session["saved_usd"], 0.000004)
                self.assertAlmostEqual(session["cost_usd"], 0.000008)

    def test_antigravity_transcript_auto_discovery_and_parsing(self) -> None:
        now = time.time()
        self._savings([
            {"ts": now - 5, "cat": "read_outline", "raw_tok": 2000, "saved_tok": 1600},
            {"ts": now - 4, "cat": "read_outline", "session_id": "conv-1234", "raw_tok": 20, "saved_tok": 8},
            {"ts": now - 3, "cat": "read_outline", "session_id": "different", "raw_tok": 20, "saved_tok": 10},
        ])
        brain = self.home / "brain"
        logs = brain / "conv-1234" / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        tr = logs / "transcript.jsonl"
        rows = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-11-27T19:00:00Z", "content": "<USER_REQUEST>\nFix bug\n</USER_REQUEST>"},
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-27T19:00:02Z",
                "model": "gemini-4-neon-medium", "input_tokens": 10000, "cache_read_tokens": 40000, "output_tokens": 500,
                "tool_calls": [{"name": "read_file", "args": {"Path": '"a.py"'}}],
            },
            {"step_index": 2, "type": "GENERIC", "status": "ERROR", "error": "tool call denied by pre-tool hook: [Terser] outline", "content": ""},
        ]
        tr.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(brain), "ANTIGRAVITY_CONVERSATION_ID": ""}):
            data = hud.snapshot(host="antigravity")
        self.assertEqual(data["host"], "antigravity")
        sess = data["session"]
        self.assertIsNotNone(sess)
        self.assertEqual(sess["session_id"], "conv-1234")
        self.assertEqual(sess["model"], "gemini-4-neon-medium")
        self.assertEqual(sess["saved_tok"], 8)
        self.assertAlmostEqual(sess["saved_usd"], 0.000024)
        self.assertAlmostEqual(sess["cost_usd"], 0.0435)
        self.assertEqual(sess["ctx_window"], 1_000_000)
        self.assertAlmostEqual(sess["ctx_fill"], 0.05, places=3)
        self.assertAlmostEqual(sess["cache_hit"], 0.8, places=3)
        self.assertEqual(sess["tool_errors"], 0)  # Terser outline hook denial is not a failure
        self.assertEqual(sess["grade"]["letter"], "A")

    def test_mcp_app_protocol_for_antigravity(self) -> None:
        from runtime import index_mcp

        with mock.patch.dict(os.environ, {"TERSER_CLIENT_ID": "antigravity"}):
            init = index_mcp._handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
            self.assertIn("resources", init["result"]["capabilities"])

            tlist = index_mcp._handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            names = {t["name"]: t for t in tlist["result"]["tools"]}
            self.assertIn("terser_hud", names)
            self.assertIn("terser_hud_snapshot", names)
            self.assertIn("terser_hud_set_config", names)
            self.assertEqual(names["terser_hud"]["_meta"]["ui"]["resourceUri"], "ui://terser/hud.html")
            self.assertEqual(names["terser_hud_snapshot"]["_meta"]["ui"]["visibility"], ["app"])

            rlist = index_mcp._handle_request({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
            self.assertEqual(rlist["result"]["resources"][0]["uri"], "ui://terser/hud.html")
            self.assertEqual(rlist["result"]["resources"][0]["mimeType"], "text/html;profile=mcp-app")

            rread = index_mcp._handle_request({"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "ui://terser/hud.html"}})
            html_text = rread["result"]["contents"][0]["text"]
            self.assertIn("ui/initialize", html_text)
            self.assertIn("Terser", html_text)

            call = index_mcp._handle_request({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "terser_hud", "arguments": {}}})
            self.assertIn("structuredContent", call["result"])
            self.assertIn("lifetime", call["result"]["structuredContent"])
            self.assertEqual(call["result"]["structuredContent"]["routing"]["model"], "gemini-4-hydrogen")
            self.assertEqual(call["result"]["structuredContent"]["routing"]["effort"], "high")
            self.assertTrue(call["result"]["content"][0]["text"].startswith("Terser HUD"))

            upd = index_mcp._handle_request({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "terser_hud_set_config", "arguments": {"updates": {"shadow": True, "subagent_model_routing": True, "subagent_cheap_model_antigravity": "gemini-4-neon", "subagent_cheap_effort_antigravity": "xhigh"}}},
            })
            self.assertTrue(upd["result"]["structuredContent"]["shadow"])
            self.assertTrue(upd["result"]["structuredContent"]["routing"]["enabled"])
            self.assertEqual(upd["result"]["structuredContent"]["routing"]["model"], "gemini-4-neon")
            self.assertEqual(upd["result"]["structuredContent"]["routing"]["effort"], "xhigh")

            bad = index_mcp._handle_request({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "terser_hud_set_config", "arguments": {"updates": {"not_a_real_key": True}}},
            })
            self.assertEqual(bad["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
