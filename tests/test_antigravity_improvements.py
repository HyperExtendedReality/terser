"""Regression tests for Terser quality fixes, sibling-repo ports, and Antigravity 2.0 routing/HUD."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from runtime import (
    analytics,
    antigravity_proto,
    config,
    context_sandbox,
    hud,
    index_mcp,
    output_compressor,
    smart_crusher,
    subagent_verify,
    unified_hook,
)


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_varint(fnum: int, val: int) -> bytes:
    return _encode_varint((fnum << 3) | 0) + _encode_varint(val)


def _pb_bytes(fnum: int, data: bytes) -> bytes:
    return _encode_varint((fnum << 3) | 2) + _encode_varint(len(data)) + data


class TestQualityAndAntigravityImprovements(unittest.TestCase):
    def test_html_code_not_stripped_outside_web_commands(self) -> None:
        jsx = (
            "export function App() {\n"
            "  return (\n"
            "    <div className='app'>\n"
            "      <nav><a href='/home'>Home</a></nav>\n"
            "      <script>console.log('keep me');</script>\n"
            "      <svg><path d='M0 0 L10 10'/></svg>\n"
            "      <footer>" + ("x" * 400) + "</footer>\n"
            "    </div>\n"
            "  );\n"
            "}\n"
        )
        out, _ = output_compressor.compress_output(jsx, command="git diff", enhanced=True)
        self.assertIn("<script>console.log('keep me');</script>", out)
        self.assertIn("<svg>", out)

    def test_error_pinned_window_preserves_traceback_context(self) -> None:
        lines = [f"routine line {i}" for i in range(120)]
        lines[60] = '  File "app.py", line 42, in run'
        lines[61] = "    result = compute_value(x)"
        lines[62] = "ValueError: bad input"
        raw = "\n".join(lines)
        windowed = output_compressor._error_pinned_window(raw, max_chars=2500, archive_id=None)
        self.assertIn('File "app.py", line 42', windowed)
        self.assertIn("result = compute_value(x)", windowed)
        self.assertIn("ValueError: bad input", windowed)

    def test_smart_crusher_preserves_empty_sibling_keys(self) -> None:
        payload = {
            "errors": [],
            "next_cursor": None,
            "items": [
                {"id": i, "name": f"service_endpoint_{i}", "status": "healthy", "region": "us-east-1", "version": "1.2.3"}
                for i in range(25)
            ],
        }
        crushed = smart_crusher.crush_json(json.dumps(payload), allow_sample=False)
        self.assertIsNotNone(crushed)
        parsed = json.loads(crushed or "{}")
        self.assertIn("errors", parsed)
        self.assertEqual(parsed["errors"], [])
        self.assertIn("next_cursor", parsed)
        self.assertIsNone(parsed["next_cursor"])

    def test_antigravity_proto_decode_and_fail_closed(self) -> None:
        ctx_win = _pb_varint(1, 750_000) + _pb_varint(4, 1_000_000)
        chat_start = _pb_bytes(10, ctx_win)
        usage = _pb_varint(2, 1200) + _pb_varint(3, 400) + _pb_varint(5, 8000) + _pb_varint(9, 250)
        gen = _pb_bytes(4, usage) + _pb_bytes(9, chat_start) + _pb_bytes(21, b"Gemini 4 Neon")
        outer = _pb_bytes(1, gen)
        rec = antigravity_proto.decode_gen_metadata(outer)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["model"], "Gemini 4 Neon")
        self.assertEqual(rec["thinking_tokens"], 250)
        self.assertAlmostEqual(rec["context_fill"], 0.75, places=4)
        self.assertIsNone(antigravity_proto.decode_gen_metadata(b"\xff\xff\xff\xff"))

    def test_model_aware_pricing_and_full_transcript_preference(self) -> None:
        p_flash = analytics.pricing({}, model="gemini-3-flash")
        self.assertEqual(p_flash["cache_write_mult"], 0.0)
        self.assertLess(p_flash["price_input_per_mtok"], 1.0)
        with tempfile.TemporaryDirectory() as td:
            logs = Path(td) / "conv1" / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            (logs / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
            (logs / "transcript_full.jsonl").write_text("{}\n", encoding="utf-8")
            found = analytics.latest_antigravity_transcript({"ANTIGRAVITY_BRAIN_DIR": td})
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found.name, "transcript_full.jsonl")

    def test_sqlite_heal_healthy_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE t (x INTEGER)")
            conn.execute("INSERT INTO t VALUES (1)")
            conn.commit()
            conn.close()
            res = context_sandbox.heal_sqlite_db(db)
            self.assertEqual(res["status"], "ok")

    def test_subagent_verify_multi_citation_and_effort_contract(self) -> None:
        prompt = subagent_verify.routed_prompt("Find where load_config is defined", effort="low")
        self.assertIn(subagent_verify.MARKER, prompt)
        self.assertIn("Effort=low", prompt)
        with tempfile.TemporaryDirectory() as td:
            f1 = Path(td) / "a.py"
            f2 = Path(td) / "b.py"
            f1.write_text("def alpha_fn():\n    return 1\n", encoding="utf-8")
            f2.write_text("def beta_fn():\n    return 2\n", encoding="utf-8")
            reply = "See `alpha_fn` in a.py:1 and `beta_fn` in b.py:1 (flag `--fast`)."
            res = subagent_verify.verify(reply, td)
            self.assertTrue(res["ok"], res)

    def test_antigravity_hud_routing_and_string_toggles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_home = os.environ.get("TERSER_HOME")
            os.environ["TERSER_HOME"] = td
            try:
                res = index_mcp._handle_hud_tool(
                    "terser_hud_set_config",
                    {
                        "updates": {
                            "subagent_model_routing": True,
                            "subagent_cheap_model_antigravity": "flash_lite",
                            "subagent_cheap_effort_antigravity": "medium",
                            "subagent_verify": True,
                            "toolprune": "off",
                            "code_discipline": "minimal",
                        }
                    },
                )
                snap = res["structuredContent"]
                self.assertEqual(snap["routing"]["model"], "flash_lite")
                self.assertEqual(snap["routing"]["effort"], "medium")
                self.assertEqual(snap["routing"]["model_key"], "subagent_cheap_model_antigravity")
                self.assertEqual(snap["routing"]["effort_key"], "subagent_cheap_effort_antigravity")
                self.assertTrue(snap["routing"]["enabled"])
                self.assertEqual(snap["features"]["toolprune"], "off")
                self.assertEqual(snap["features"]["code_discipline"], "minimal")
            finally:
                if old_home is None:
                    os.environ.pop("TERSER_HOME", None)
                else:
                    os.environ["TERSER_HOME"] = old_home

    def test_antigravity_pre_tool_use_routes_and_pre_invocation_verifies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {"TERSER_HOME": td}
            cfg = dict(config.DEFAULT_CONFIG)
            cfg["subagent_model_routing"] = True
            cfg["subagent_cheap_model_antigravity"] = "flash_lite"
            cfg["subagent_cheap_effort_antigravity"] = "low"
            cfg["subagent_verify"] = True

            pre = unified_hook.handle_pre_tool_use(
                "antigravity",
                {
                    "conversationId": "conv-verify-test",
                    "cwd": td,
                    "toolCall": {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": "research",
                            "Prompt": "Find where foo is defined",
                        },
                    },
                },
                cfg,
                env,
            )
            self.assertIsNotNone(pre)
            assert pre is not None
            self.assertEqual(pre["overwrite"]["Model"], "flash_lite")
            self.assertIn(subagent_verify.MARKER, pre["overwrite"]["Prompt"])
            self.assertIn("Effort=low", pre["overwrite"]["Prompt"])

            # Simulate subagent reply landing in transcript with a bad citation
            tp = Path(td) / "transcript.jsonl"
            bad_msg = {
                "type": "SYSTEM_MESSAGE",
                "content": "[Message] sender=sub1 content=Found `missing_fn` at nonexistent.py:99",
            }
            tp.write_text(json.dumps(bad_msg) + "\n", encoding="utf-8")

            inv = unified_hook.handle_pre_invocation(
                "antigravity",
                {
                    "conversationId": "conv-verify-test",
                    "cwd": td,
                    "invocationNum": 2,
                    "transcriptPath": str(tp),
                },
                cfg,
                env,
            )
            steps = inv.get("injectSteps") or []
            joined = "\n".join(str(s) for s in steps)
            self.assertIn("[Terser Verify]", joined)
            self.assertIn("nonexistent.py", joined)
            st = subagent_verify.stats(env)
            self.assertEqual(st["checked"], 1)
            self.assertEqual(st["failed"], 1)

    def test_hydrogen_high_defaults_and_full_hud_catalog(self) -> None:
        from unittest import mock

        self.assertEqual(config.DEFAULT_CONFIG["subagent_cheap_model_antigravity"], "gemini-4-hydrogen")
        self.assertEqual(config.DEFAULT_CONFIG["subagent_cheap_effort_antigravity"], "high")
        self.assertTrue(config.DEFAULT_CONFIG["subagent_auto_spawn"])

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"TERSER_HOME": td, "TERSER_CLIENT_ID": "antigravity"}):
                snap = hud.snapshot(cwd=td, host="antigravity")
                rt = snap["routing"]
                self.assertEqual(rt["model"], "gemini-4-hydrogen")
                self.assertEqual(rt["effort"], "high")
                self.assertTrue(rt["auto_spawn"])
                self.assertIn("gemini-4-hydrogen", rt["available_models"])
                self.assertIn("gemini-4-neon", rt["available_models"])
                self.assertIn("gemini-4-carbon", rt["available_models"])
                self.assertIn("claude-sonnet-5-5", rt["available_models"])
                self.assertIn("claude-opus-5-5", rt["available_models"])
                self.assertIn("flash_lite", rt["available_models"])
                self.assertIn("flash", rt["available_models"])
                self.assertIn("pro", rt["available_models"])
                self.assertNotIn("Orchestrator", rt["available_models"])
                self.assertNotIn("orchestrator", rt["available_models"])
                self.assertEqual(rt["model_labels"]["gemini-4-hydrogen"], "Gemini 4 Hydrogen")
                self.assertIn("xhigh", rt["available_efforts"])

                res = index_mcp._handle_hud_tool(
                    "terser_hud_set_config",
                    {
                        "updates": {
                            "subagent_model_routing": True,
                            "subagent_auto_spawn": False,
                            "subagent_cheap_model_antigravity": "Hydrogen High",
                        }
                    },
                )
                updated = res["structuredContent"]["routing"]
                self.assertEqual(updated["model"], "gemini-4-hydrogen")
                self.assertEqual(updated["effort"], "high")
                self.assertFalse(updated["auto_spawn"])

    def test_orchestrator_phase_auto_spawn_and_routing(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            env = {"TERSER_HOME": td}
            cfg = dict(config.DEFAULT_CONFIG)
            cfg["subagent_model_routing"] = True

            # Broad multi-area prompt in planning/default phase triggers auto-spawn hint once
            broad_prompt = "Audit all modules across the codebase and compare how config loading works."
            inv1 = unified_hook.handle_pre_invocation(
                "antigravity",
                {"conversationId": "orch-1", "cwd": td, "invocationNum": 1, "lastUserInput": broad_prompt},
                cfg,
                env,
            )
            joined1 = "\n".join(str(s) for s in (inv1.get("injectSteps") or []))
            self.assertIn("[Terser Auto-Subagent]", joined1)
            self.assertIn('TypeName="research"', joined1)

            # Repeated same prompt should not re-inject
            inv_repeat = unified_hook.handle_pre_invocation(
                "antigravity",
                {"conversationId": "orch-1", "cwd": td, "invocationNum": 2, "lastUserInput": broad_prompt},
                cfg,
                env,
            )
            self.assertNotIn("[Terser Auto-Subagent]", "\n".join(str(s) for s in (inv_repeat.get("injectSteps") or [])))

            # Transition to Orchestrator execution phase via exit_plan_mode PostToolUse on orch-2
            cfg_disabled = dict(cfg, subagent_auto_spawn=False)
            unified_hook.handle_pre_invocation(
                "antigravity",
                {"conversationId": "orch-2", "cwd": td, "invocationNum": 1, "lastUserInput": broad_prompt},
                cfg_disabled,
                env,
            )
            unified_hook.handle_post_tool_use(
                "antigravity",
                {"conversationId": "orch-2", "cwd": td, "toolCall": {"name": "exit_plan_mode", "args": {}}},
                cfg,
                env,
            )
            inv_exec = unified_hook.handle_pre_invocation(
                "antigravity",
                {"conversationId": "orch-2", "cwd": td, "invocationNum": 2, "lastUserInput": broad_prompt},
                cfg,
                env,
            )
            self.assertNotIn("[Terser Auto-Subagent]", "\n".join(str(s) for s in (inv_exec.get("injectSteps") or [])))

            # [plan review] resets phase to plan (and does not trigger auto-spawn on itself)
            inv_review = unified_hook.handle_pre_invocation(
                "antigravity",
                {"conversationId": "orch-2", "cwd": td, "invocationNum": 3, "lastUserInput": "[plan review] please check"},
                cfg,
                env,
            )
            self.assertNotIn("[Terser Auto-Subagent]", "\n".join(str(s) for s in (inv_review.get("injectSteps") or [])))

            # New broad user prompt after plan review starts a new planning turn and triggers auto-spawn
            inv_new_plan = unified_hook.handle_pre_invocation(
                "antigravity",
                {
                    "conversationId": "orch-2",
                    "cwd": td,
                    "invocationNum": 4,
                    "lastUserInput": "Audit all modules across the codebase for stale flags in parallel.",
                },
                cfg,
                env,
            )
            self.assertIn("[Terser Auto-Subagent]", "\n".join(str(s) for s in (inv_new_plan.get("injectSteps") or [])))

            # invoke_subagent routes Hydrogen High -> valid enum "flash" when parent != hydrogen,
            # and "inherit" when parent is already Gemini 4 Hydrogen
            sub_payload = {
                "conversationId": "orch-1",
                "cwd": td,
                "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "research", "Prompt": "Find where foo is defined"}},
            }
            with mock.patch.object(antigravity_proto, "live_context", return_value={"model": "gemini-4-neon"}):
                pre_neon = unified_hook.handle_pre_tool_use("antigravity", sub_payload, cfg, env)
            self.assertEqual(pre_neon["overwrite"]["Model"], "flash")
            self.assertIn("Effort=high", pre_neon["overwrite"]["Prompt"])

            with mock.patch.object(antigravity_proto, "live_context", return_value={"model": "gemini-4-hydrogen"}):
                pre_h2 = unified_hook.handle_pre_tool_use("antigravity", sub_payload, cfg, env)
            self.assertEqual(pre_h2["overwrite"]["Model"], "inherit")

            # swarm add uses full model+effort display label
            sw_pre = unified_hook.handle_pre_tool_use(
                "antigravity",
                {
                    "conversationId": "orch-1",
                    "cwd": td,
                    "toolCall": {"name": "swarm", "args": {"action": "add", "name": "s1", "brief": "Find where foo is"}},
                },
                cfg,
                env,
            )
            self.assertEqual(sw_pre["overwrite"]["model"], "Gemini 4 Hydrogen (High)")

    def test_standard_quota_no_custom_plugin_agents(self) -> None:
        root = Path(_ROOT)
        self.assertFalse((root / "agents").exists())
        manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
        self.assertNotIn("agents", manifest)
        agents_md = (root / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        routing_skill = (root / "skills" / "terser-routing" / "SKILL.md").read_text(encoding="utf-8")
        for doc in (agents_md, routing_skill):
            self.assertIn("To keep standard quota usage without --agent", doc.replace("`", ""))
            self.assertNotIn("roughly 4x", doc)


class Phase2HardeningTests(unittest.TestCase):
    def test_spool_write_and_drain_with_stale_claim(self) -> None:
        import time
        from runtime import sqlite_store

        with tempfile.TemporaryDirectory() as td:
            spool_dir = Path(td) / "pending"
            p1 = sqlite_store.spool_write(spool_dir, {"op": "event", "n": 1})
            self.assertIsNotNone(p1)
            stale_claim = spool_dir / "0001_old.claim"
            stale_claim.write_text(json.dumps({"op": "event", "n": 0}), encoding="utf-8")
            old_ts = time.time() - 120.0
            os.utime(stale_claim, (old_ts, old_ts))

            seen: list[int] = []
            drained = sqlite_store.drain_spool(spool_dir, lambda d: seen.append(d["n"]) or True, stale_claim_s=30.0)
            self.assertEqual(drained, 2)
            self.assertEqual(seen, [0, 1])

    def test_host_compat_corrupt_args_minimal_schema_and_modelhint(self) -> None:
        from unittest import mock
        from runtime import host_compat

        with tempfile.TemporaryDirectory() as td:
            env = {"TERSER_HOME": td, "TERSER_SCHEMA_COMPAT": "minimal"}
            hint_path = host_compat.write_model_hint(td, "gemini-4-neon-medium", host="antigravity", session_id="s1", env=env)
            self.assertIsNotNone(hint_path)
            loaded = host_compat.read_model_hint(td, env=env)
            self.assertEqual((loaded or {}).get("model"), "gemini-4-neon-medium")

            req = {"jsonrpc": "2.0", "id": 10, "method": "tools/list"}
            # Minimal compat strips numeric minimum constraints when TERSER_SCHEMA_COMPAT=minimal
            with mock.patch.dict(os.environ, env):
                tlist_min = index_mcp._handle_request(req)
            order_tool = next(t for t in tlist_min["result"]["tools"] if t["name"] == "order")
            self.assertNotIn("additionalProperties", order_tool["inputSchema"])

            corrupt = index_mcp._handle_request({
                "jsonrpc": "2.0", "id": 11, "method": "tools/call",
                "params": {"name": "order", "arguments": {"action": "code_edit", "args": {"edits": False}}},
            })
            self.assertTrue(corrupt["result"]["isError"])
            self.assertIn("Do NOT retry", corrupt["result"]["content"][0]["text"])

    def test_powershell_unwrap_pipeline_readonly_cd_hoist_and_cli_index(self) -> None:
        import io
        from unittest import mock
        from runtime import cli, code_mode, shell_safety

        self.assertEqual(code_mode.unwrap_trivial_powershell('powershell -NoProfile -Command "git status -s"'), ["git", "status", "-s"])
        self.assertIsNone(code_mode.unwrap_trivial_powershell('powershell -Command "git status | rm -rf /"'))
        self.assertEqual(code_mode.decode_windows_output(b"hello\nworld\n"), "hello\nworld\n")

        self.assertTrue(shell_safety.is_pipeline_readonly("git log -n 5 | head -n 5"))
        self.assertFalse(shell_safety.is_pipeline_readonly("git log | sh"))
        self.assertFalse(shell_safety.is_pipeline_readonly("git log $(id)"))

        cfg = {"bash_compress": True, "shadow": False}
        wrapped, _ro = unified_hook._wrap_command_for_compression("cd sub && git status", cfg, session_id="s1")
        self.assertIsNotNone(wrapped)
        self.assertTrue((wrapped or "").startswith("cd sub && "))
        self.assertIsNone(unified_hook._wrap_command_for_compression("export FOO=bar", cfg, session_id="s1")[0])
        self.assertIn("__TERSER_EXIT_", unified_hook.wrap_posix_exit_marker("pytest", "cat"))

        with tempfile.TemporaryDirectory() as td:
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                rc = cli.main(["--cwd", td, "index", "menu"])
            self.assertEqual(rc, 0)
            self.assertIn("Terser index actions", out.getvalue())


if __name__ == "__main__":
    unittest.main()
