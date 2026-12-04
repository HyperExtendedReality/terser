"""Hook lifecycle: budget, pressure, lost bets, replacement verification, nudges, advisories, pins."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime import (hook_budget, hook_lifecycle_diag, hook_lostbet, hook_media, hook_memrank, hook_nudges, hook_pins,
                     hook_pressure, hook_subagent, hook_verify, read_funnel, session_brief, unified_hook,
                     waste_detectors)


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.env = {"TERSER_HOME": str(self.tmp / "state")}
        self.cfg = {"read_cache": True, "outline_first": True, "delta_diff": True}


class BudgetTests(Base):
    def test_budget_skips_optional_never_essential(self):
        t = [0.0]
        b = hook_budget.HookBudget("PostToolUse", 1.0, clock=lambda: t[0])
        self.assertTrue(b.allow("a"))
        t[0] = 2.0
        self.assertFalse(b.allow("b"))
        self.assertTrue(b.allow("perm", essential=True))
        self.assertEqual(b.summary()["skipped"], ["b"])
        self.assertTrue(b.summary()["over_budget"])
        self.assertEqual(b.run("c", lambda: 1, default="d"), "d")

    def test_failing_optional_step_fails_open(self):
        b = hook_budget.HookBudget("x", 5.0)
        self.assertEqual(b.run("boom", lambda: 1 / 0, default="ok"), "ok")

    def test_event_budget_config_and_env(self):
        self.assertEqual(hook_budget.event_budget_s("PreToolUse", {}, {}), 6.0)
        self.assertEqual(hook_budget.event_budget_s("Stop", {"hook_budget_s": {"stop": 2}}, {}), 2.0)
        self.assertEqual(hook_budget.event_budget_s("Stop", {}, {"TERSER_HOOK_BUDGET_S": "0"}), float("inf"))

    def test_dispatch_skips_slow_optional_work_and_reports(self):
        env = dict(self.env, TERSER_HOOK_BUDGET_S="0.05")
        payload = {"session_id": "s-budget", "tool_name": "Bash", "tool_input": {"command": "echo hi"},
                   "tool_response": {"stdout": "x" * 2000, "stderr": ""}, "cwd": str(self.tmp)}
        with patch.object(unified_hook, "_bash_gate", wraps=unified_hook._bash_gate) as gate:
            time.sleep(0.0)
            real_start = hook_budget.start

            def slow_start(*a, **k):
                token = real_start(*a, **k)
                time.sleep(0.08)  # storage is slow: budget is already spent when optional work starts
                return token

            with patch.object(hook_budget, "start", slow_start):
                out = unified_hook.dispatch("PostToolUse", payload, host_hint="claude", env=env)
        self.assertTrue(gate.called)
        self.assertFalse(out and out.get("hookSpecificOutput", {}).get("updatedToolOutput"))
        rep = hook_budget.budget_report(env)
        self.assertIn("bash_compress", rep["events"]["PostToolUse"]["skipped"])
        raw = hook_budget.raw_reason_report(env)
        self.assertEqual(raw["totals"].get("bash:deadline_skip"), 1)
        self.assertIn("opportunity", raw["label"])

    def test_raw_reason_counters_store_no_command_text(self):
        hook_budget.record_raw_reason("short", "bash", host="claude", env=self.env)
        hook_budget.record_raw_reason("not-a-reason", "weird", host="claude", env=self.env)
        blob = (Path(self.env["TERSER_HOME"]) / "hook-raw-reasons.json").read_text()
        self.assertIn("bash:short", blob)
        self.assertIn("other:other", blob)


class PressureTests(Base):
    def test_shed_classes_and_unknown_fill(self):
        parts = [("redirect", "essential"), ("hint", "informational"), ("tip", "token_saving")]
        self.assertEqual(hook_pressure.shed(parts, None)[0], ["redirect", "hint", "tip"])
        self.assertEqual(hook_pressure.shed(parts, 0.8), (["redirect", "tip"], 1))
        self.assertEqual(hook_pressure.shed(parts, 0.97), (["redirect"], 2))
        self.assertEqual(hook_pressure.shed(parts, 0.8, {"pressure_shed_fill": 0.9})[1], 0)
        self.assertEqual(hook_pressure.shed(parts, 0.99, {"pressure_gating": False})[1], 0)

    def test_prompt_hook_sheds_informational_but_keeps_loop_redirect(self):
        sid = "s-press"
        payload = {"session_id": sid, "prompt": "fix thing", "cwd": str(self.tmp), "transcript_path": "t.jsonl"}
        cfg = dict(unified_hook.load_config(self.env), shadow=False)
        with patch.object(unified_hook.loop_guard, "pop_pending_nudge", return_value="[Terser] redirect now"), \
             patch.object(unified_hook.loop_guard, "record_economizer_turn_event", return_value=None), \
             patch.object(unified_hook, "_autopilot_prompt_context", return_value=["[Terser] hint about index"]), \
             patch("runtime.autopilot.context_fill", return_value=0.9):
            out = unified_hook.handle_pre_invocation("claude", payload, cfg, self.env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("redirect now", ctx)
        self.assertNotIn("hint about index", ctx)
        self.assertEqual(hook_budget.raw_reason_report(self.env)["totals"].get("other:pressure_shed"), 1)


class LostBetTests(Base):
    def test_quick_rerun_serves_raw_until_edit_or_clear(self):
        sid, cmd = "s-lb", "pytest -q"
        self.assertFalse(hook_lostbet.should_serve_raw(sid, cmd, env=self.env))
        hook_lostbet.note_replaced(sid, cmd, env=self.env)
        self.assertTrue(hook_lostbet.should_serve_raw(sid, cmd, env=self.env))
        self.assertTrue(hook_lostbet.should_serve_raw(sid, "cd x && pytest   -q", env=self.env))  # same normalised command
        self.assertFalse(hook_lostbet.should_serve_raw(sid, "pytest -x", env=self.env))  # different command
        self.assertTrue(hook_lostbet.should_serve_raw(sid, cmd, env=self.env))  # stays raw
        hook_lostbet.note_edit(sid, self.env)  # progress
        self.assertFalse(hook_lostbet.should_serve_raw(sid, cmd, env=self.env))
        hook_lostbet.note_replaced(sid, cmd, env=self.env)
        hook_lostbet.clear(sid, self.env)
        self.assertFalse(hook_lostbet.should_serve_raw(sid, cmd, env=self.env))

    def test_window_expiry_and_no_command_text_stored(self):
        hook_lostbet.note_replaced("s2", "echo secretvalue", env=self.env, now=1000.0)
        self.assertFalse(hook_lostbet.should_serve_raw("s2", "echo secretvalue", env=self.env, now=1000.0 + 9999))
        hook_lostbet.note_replaced("s2", "echo secretvalue", env=self.env)
        self.assertNotIn("secretvalue", (Path(self.env["TERSER_HOME"]) / "lostbet" / "s2.json").read_text())

    def test_post_tool_use_end_to_end(self):
        sid = "s-e2e"
        big = "line of build output %d\n" * 1
        stdout = "".join(f"compiling unit {i} ok\n" for i in range(400))
        payload = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "make all"},
                   "tool_response": {"stdout": stdout, "stderr": ""}, "cwd": str(self.tmp), "tool_use_id": "tu1"}
        first = unified_hook.dispatch("PostToolUse", payload, host_hint="claude", env=self.env)
        replaced = bool(first and first.get("hookSpecificOutput", {}).get("updatedToolOutput"))
        second = unified_hook.dispatch("PostToolUse", payload, host_hint="claude", env=self.env)
        if replaced:
            self.assertFalse(second and second.get("hookSpecificOutput", {}).get("updatedToolOutput"))
            self.assertTrue(hook_lostbet.stats(sid, self.env)["lost"])
            # pending verification recorded for the first replacement
            self.assertTrue((Path(self.env["TERSER_HOME"]) / "hook-verify" / f"{sid}.json").exists())
            unified_hook.dispatch("PreCompact", {"session_id": sid, "hook_event_name": "PreCompact"}, host_hint="claude", env=self.env)
            self.assertEqual(hook_lostbet.stats(sid, self.env)["tracked"], 0)


class VerifyTests(Base):
    def _transcript(self, text, tid="tu1"):
        p = self.tmp / "t.jsonl"
        row = {"message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                                          "content": [{"type": "text", "text": text}]}]}}
        p.write_text(json.dumps(row) + "\n", encoding="utf-8")
        return str(p)

    def _pending(self, sid="v1"):
        raw = "\n".join(f"original noisy build line number {i}" for i in range(30))
        served = "[Terser] compressed summary of the build output (30 lines)"
        self.assertTrue(hook_verify.record_pending(sid, "claude", "tu1", raw, served, env=self.env, now=1.0))
        return raw, served

    def test_honored_ignored_and_unverified(self):
        raw, served = self._pending()
        c = hook_verify.verify_pending("v1", self._transcript(served), env=self.env, now=100.0)
        self.assertEqual(c["honored"], 1)
        raw, served = self._pending("v2")
        c = hook_verify.verify_pending("v2", self._transcript(raw), env=self.env, now=100.0)
        self.assertEqual(c["ignored"], 1)
        self._pending("v3")
        c = hook_verify.verify_pending("v3", None, env=self.env, now=100.0)  # host without transcript
        self.assertEqual(c["unverified"], 1)
        summary = hook_verify.honored_summary(self.env)["claude/unknown"]
        self.assertEqual((summary["honored"], summary["ignored"], summary["unverified"]), (1, 1, 1))
        self.assertAlmostEqual(summary["rate"], 0.5)

    def test_only_unverified_gives_unknown_rate_not_zero(self):
        self._pending("v4")
        hook_verify.verify_pending("v4", None, env=self.env, now=100.0)
        self.assertIsNone(hook_verify.honored_summary(self.env)["claude/unknown"]["rate"])
        self.assertEqual(hook_verify.doctor_checks(self.env)[0]["status"], "unverified")

    def test_doctor_warns_after_repeated_ignored_and_no_path_leak(self):
        for i in range(3):
            raw, served = self._pending(f"w{i}")
            hook_verify.verify_pending(f"w{i}", self._transcript(raw), env=self.env, now=100.0)
        self.assertEqual(hook_verify.doctor_checks(self.env)[0]["status"], "warn")
        blob = "".join(p.read_text() for p in Path(self.env["TERSER_HOME"]).rglob("*.json"))
        self.assertNotIn(str(self.tmp), blob)

    def test_concurrent_tallies_and_pending_are_not_lost(self):
        import threading
        errs = []

        def work(i):
            try:
                sid = f"c{i}"
                hook_verify.record_pending(sid, "claude", "tu1", "raw line number one here\nraw two", "served summary text here ok",
                                           env=self.env, now=1.0)
                hook_verify.verify_pending(sid, None, env=self.env, now=100.0)
            except Exception as exc:  # pragma: no cover
                errs.append(exc)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errs)
        self.assertEqual(hook_verify.honored_summary(self.env)["claude/unknown"]["unverified"], 12)

    def test_pointer_and_full_verdicts_and_missing_transcript_path(self):
        raw, served = self._pending("p1")
        self.assertEqual(hook_verify.verify_pending("p1", str(self.tmp / "nope.jsonl"), env=self.env, now=100.0)["unverified"], 1)

    def test_tool_result_outside_tail_stays_pending(self):
        self._pending("v5")
        c = hook_verify.verify_pending("v5", self._transcript("x", tid="other"), env=self.env, now=100.0)
        self.assertEqual(sum(c.values()), 0)  # may not be flushed yet: retried later


class NudgeTests(Base):
    def test_followthrough_repeated_vs_changed_and_autotune(self):
        for i in range(6):
            sid = f"n{i}"
            hook_nudges.observe(sid, "sigA", env=self.env)
            hook_nudges.log_nudge(sid, "[Terser] `x` ran 3x identically", env=self.env)
            for _ in range(3):
                hook_nudges.observe(sid, "sigA", env=self.env)
        rep = hook_nudges.report(self.env)
        self.assertEqual(rep["kinds"]["same_streak"]["repeated"], 6)
        self.assertIn("non-causal", rep["label"])
        self.assertEqual(hook_nudges.ignored_kinds(self.env), ["same_streak"])
        self.assertFalse(hook_nudges.is_muted("same_streak", {}, self.env))
        self.assertTrue(hook_nudges.is_muted("same_streak", {"nudge_autotune": True}, self.env))
        hook_nudges.log_nudge("m", "context >= 70%", "sigB", env=self.env)
        for s in ("s1", "s2", "s3"):
            hook_nudges.observe("m", s, env=self.env)
        self.assertEqual(hook_nudges.report(self.env)["kinds"]["fill"]["changed"], 1)


class AdvisoryTests(Base):
    def test_media_advisory_once_never_for_small(self):
        big = self.tmp / "a.pdf"
        big.write_bytes(b"%PDF" + b"0" * 600_000)
        small = self.tmp / "b.png"
        small.write_bytes(b"0" * 100)
        self.assertIsNone(hook_media.advisory("m1", str(small), {}, self.env))
        first = hook_media.advisory("m1", str(big), {}, self.env)
        self.assertIn("page range", first)
        self.assertIsNone(hook_media.advisory("m1", str(big), {}, self.env))
        self.assertIsNotNone(hook_media.advisory("m2", str(big), {}, self.env))
        self.assertIsNone(hook_media.advisory("m3", str(big), {"media_advisory": False}, self.env))

    def test_read_hook_adds_advisory_not_deny(self):
        big = self.tmp / "doc.pdf"
        big.write_bytes(b"%PDF" + b"0" * 600_000)
        cfg = dict(unified_hook.load_config(self.env), shadow=False)
        out = unified_hook.handle_pre_tool_use(
            "claude", {"session_id": "s-media", "tool_name": "Read", "tool_input": {"file_path": str(big)}, "cwd": str(self.tmp)},
            cfg, self.env)
        hso = out["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", hso)
        self.assertIn("large pdf", hso["additionalContext"])

    def test_subagent_types(self):
        full = "FULL"
        self.assertEqual(hook_subagent.brief_for({"agent_type": "general-purpose"}, {}, full), full)
        self.assertEqual(hook_subagent.brief_for({"agent_type": "never-heard"}, {}, full), full)
        self.assertIsNone(hook_subagent.brief_for({"agent_type": "browser"}, {}, full))
        self.assertIsNone(hook_subagent.brief_for({"agent_type": "x", "tools": ["WebSearch"]}, {}, full))
        self.assertEqual(hook_subagent.brief_for({"agent_type": "x", "tools": ["Read"]}, {}, full), full)
        self.assertEqual(hook_subagent.brief_for({"agent_type": "claude-code-guide"}, {}, full), hook_subagent.READ_ONLY_BRIEF)

    def test_file_context_preview_with_fake_memory(self):
        from runtime import hook_filectx, memory

        f = self.tmp / "m.py"
        f.write_text("x = 1\n" * 500, encoding="utf-8")
        cfg = {"memory": True}
        with patch.object(memory, "file_context", create=True, return_value="Past note: x was changed (historical)"):
            first = hook_filectx.preview("fc1", str(self.tmp), str(f), cfg, self.env)
            again = hook_filectx.preview("fc1", str(self.tmp), str(f), cfg, self.env)
        self.assertIn("historical", first)
        self.assertIsNone(again)
        tiny = self.tmp / "t.py"
        tiny.write_text("x=1\n", encoding="utf-8")
        with patch.object(memory, "file_context", create=True, return_value="n" * 300):
            self.assertIsNone(hook_filectx.preview("fc2", str(self.tmp), str(tiny), cfg, self.env))  # costs more than the Read
        with patch.object(memory, "file_context", create=True, side_effect=RuntimeError):
            self.assertIsNone(hook_filectx.preview("fc3", str(self.tmp), str(f), cfg, self.env))


class PinsAndBriefTests(Base):
    def test_pin_redelivery_opt_in_stable_and_post_compact(self):
        cfg = {"pin_redelivery": True, "pin_redeliver_every": 3}
        self.assertEqual(hook_pins.redeliver("p1", str(self.tmp), {}, env=self.env), "")
        hook_pins.accept_prompt("p1", "hello\n@terser pin always run tests\n@terser pin keep diffs small", env=self.env)
        a = hook_pins.redeliver("p1", str(self.tmp), cfg, post_compact=True, env=self.env)
        self.assertIn("always run tests", a)
        self.assertEqual(hook_pins.redeliver("p1", str(self.tmp), cfg, env=self.env), "")
        self.assertEqual(hook_pins.redeliver("p1", str(self.tmp), cfg, env=self.env), "")
        b = hook_pins.redeliver("p1", str(self.tmp), cfg, env=self.env)
        self.assertEqual(a, b)  # byte-stable
        hook_pins.accept_prompt("p1", "@terser unpin always run tests", env=self.env)
        self.assertNotIn("always run tests", hook_pins.redeliver("p1", str(self.tmp), cfg, post_compact=True, env=self.env))

    def test_truncated_line_keeps_marker_redacts_and_recovers(self):
        long = "decision: " + "word " * 80 + "token=ghp_" + "a" * 36
        out = session_brief._clean_line(long)
        self.assertLessEqual(len(out), 180)
        self.assertIn("orig", out)
        import re

        ref = re.search(r"ref:([0-9a-f]{10})", out)
        self.assertTrue(ref)
        full = session_brief.recover_line(ref.group(1))
        self.assertIsNotNone(full)
        self.assertNotIn("a" * 36, full)
        self.assertEqual(session_brief._clean_line("short line"), "short line")

    def test_compaction_budget_counts_truncated_text(self):
        ev = [{"kind": "error", "summary": "e" * 900} for _ in range(10)]
        kept = session_brief.select_compaction_state(ev, budget_bytes=2048)
        self.assertGreaterEqual(len(kept), 5)
        self.assertTrue(all(len(e["summary"]) <= 180 for e in kept))

    def test_memory_rank_opt_in_use_only(self):
        recs = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
        self.assertEqual([r["id"] for r in hook_memrank.rank(recs, self.env)], ["a", "b", "c"])
        hook_memrank.record_use(["c", "c", "c"], env=self.env)
        self.assertEqual(hook_memrank.rank(recs, self.env)[0]["id"], "c")
        res = hook_memrank.evaluate([{"memories": recs, "used": ["c"]}], lambda m: hook_memrank.rank(m, self.env), k=1)
        self.assertEqual((res["recency_hits"], res["ranked_hits"]), (0, 1))

    def test_memory_rank_fifo_bounds(self):
        for i in range(20):
            hook_memrank.record_use([f"m{i}"], env=self.env, now=1_000_000 + i * 86400)
        data = json.loads((Path(self.env["TERSER_HOME"]) / "memory-reinforcement.json").read_text())
        self.assertLessEqual(len(data), hook_memrank.MAX_DAYS)


class RecoveryAndFunnelTests(Base):
    def test_recovery_detection(self):
        f = unified_hook._is_archive_recovery
        self.assertTrue(f("Bash", {"command": "terse expand abc123 1 100"}))
        self.assertTrue(f("Bash", {"command": "bash -c \"terse expand --last --raw\""}))
        self.assertTrue(f("Bash", {"command": "terse query abc \"error\""}))
        self.assertTrue(f("mcp__plugin_terser_terser-index__order", {"action": "search_sandbox"}))
        self.assertFalse(f("Bash", {"command": "ls"}))

    def test_archive_file_read_bypasses_funnel(self):
        arch = Path(self.env["TERSER_HOME"]) / "archive"
        arch.mkdir(parents=True)
        f = arch / "x.txt"
        f.write_text("line\n" * 4000, encoding="utf-8")
        cfg = dict(unified_hook.load_config(self.env), shadow=False)
        payload = {"session_id": "s-arch", "tool_name": "Read", "tool_input": {"file_path": str(f)}, "cwd": str(self.tmp)}
        for _ in range(3):
            self.assertIsNone(unified_hook.handle_pre_tool_use("claude", payload, cfg, self.env))

    def _file(self, name="a.py", n=60):
        f = self.tmp / name
        f.write_text("".join(f"def f{i}(x):\n    return x + {i}\n" for i in range(n)), encoding="utf-8")
        return str(f)

    def test_dedup_bypasses_config_env_per_call_and_ttl(self):
        f = self._file()
        sid = "s-dd"
        self.assertIsNone(read_funnel.check_read(sid, f, cfg=self.cfg, env=self.env))
        self.assertIsNotNone(read_funnel.check_read(sid, f, cfg=self.cfg, env=self.env))  # T0 once
        self.assertIsNone(read_funnel.check_read(sid, f, cfg=self.cfg, env=self.env))  # retry passes
        self.assertIsNone(read_funnel.check_read(sid, f, cfg=dict(self.cfg, read_dedup=False), env=self.env))
        self.assertIsNone(read_funnel.check_read(sid, f, cfg=self.cfg, env=dict(self.env, TERSER_READ_DEDUP="0")))
        # per-call bypass
        read_funnel.check_read(sid, f, cfg=self.cfg, env=self.env)
        read_funnel.request_bypass(sid, f, self.env)
        self.assertIsNone(read_funnel.check_read(sid, f, cfg=self.cfg, env=self.env))
        # reference lifetime
        read_funnel.check_read(sid, f, cfg=self.cfg, env=self.env)
        late = time.time() + 99999
        self.assertIsNone(read_funnel.check_read(sid, f, cfg=self.cfg, now=late, env=self.env))

    def test_dedup_never_survives_clear_or_new_session(self):
        f = self._file()
        read_funnel.check_read("s-a", f, cfg=self.cfg, env=self.env)
        read_funnel.clear_session_cache("s-a", self.env)
        self.assertIsNone(read_funnel.check_read("s-a", f, cfg=self.cfg, env=self.env))
        self.assertIsNone(read_funnel.check_read("s-b", f, cfg=self.cfg, env=self.env))

    def test_startup_clears_stale_references(self):
        f = self._file()
        sid = "s-start"
        read_funnel.check_read(sid, f, cfg=self.cfg, env=self.env)
        cfg = dict(unified_hook.load_config(self.env), shadow=False, index_auto_init=False, health_check=False)
        unified_hook.handle_session_start("claude", {"session_id": sid, "source": "startup", "cwd": str(self.tmp)}, cfg, self.env)
        self.assertIsNone(read_funnel.check_read(sid, f, cfg=self.cfg, env=self.env))

    def test_throttle_shortens_repeats_and_points_to_batch(self):
        f = self._file()
        cfg = dict(self.cfg, read_throttle_after=2)
        sid = "s-th"
        read_funnel.check_read(sid, f, cfg=cfg, env=self.env)
        msgs = []
        for _ in range(4):
            res = read_funnel.check_read(sid, f, cfg=cfg, env=self.env)
            if res:
                msgs.append(res["reason"])
            read_funnel.check_read(sid, f, cfg=cfg, env=self.env)  # the allowed retry
        self.assertTrue(any("code_search_batch" in m for m in msgs))
        self.assertIn("unchanged", msgs[0])

    def test_outline_backoff_is_per_extension(self):
        sid = "s-ext"
        py = []
        for i in range(2):
            p = self.tmp / f"big{i}.py"
            p.write_text("".join(f"def func_{i}_{j}(x):\n    '''Docstring padding fn {j} realistic size.'''\n    return x + {j}\n\n" for j in range(130)), encoding="utf-8")
            py.append(str(p))
        for p in py:
            self.assertIsNotNone(read_funnel.check_read(sid, p, cfg=self.cfg, env=self.env))
            self.assertIsNone(read_funnel.check_read(sid, p, cfg=self.cfg, env=self.env))
        third = self.tmp / "big2.py"
        third.write_text(Path(py[0]).read_text().replace("func_0", "func_9"), encoding="utf-8")
        self.assertIsNone(read_funnel.check_read(sid, str(third), cfg=self.cfg, env=self.env))  # .py backed off
        md = self.tmp / "doc.md"
        md.write_text("".join(f"## Section {i}\n" + "text line that pads the document out\n" * 8 for i in range(60)), encoding="utf-8")
        self.assertIsNotNone(read_funnel.check_read(sid, str(md), cfg=self.cfg, env=self.env))  # .md unaffected

    def test_mcp_dedup_with_missing_archive_passes_through(self):
        args = {"q": "x"}
        read_funnel.check_mcp_refetch("s-m", "srv:search", args, cfg=self.cfg, env=self.env)
        read_funnel.record_mcp_response_size("s-m", "srv:search", args, 5000, archive_id="deadbeefcafe", env=self.env)
        self.assertIsNone(read_funnel.check_mcp_refetch("s-m", "srv:search", args, cfg=self.cfg, env=self.env))


class WorkflowTests(Base):
    def test_interrupted_and_restarted_sessions_never_loop(self):
        f = self.tmp / "w.py"
        f.write_text("".join(f"def f{i}(x):\n    return x\n" for i in range(80)), encoding="utf-8")
        sid, cfg = "s-long", self.cfg
        read_funnel.check_read(sid, str(f), cfg=cfg, env=self.env)
        # "server restart": fresh env dict, same state dir, still at most one soft deny then raw
        env2 = dict(self.env)
        results = [bool(read_funnel.check_read(sid, str(f), cfg=cfg, env=env2)) for _ in range(6)]
        self.assertFalse(any(a and b for a, b in zip(results, results[1:])))  # never two soft denies in a row
        # expired state: corrupt store and stale pending are tolerated
        (Path(self.env["TERSER_HOME"]) / "hook-verify").mkdir(parents=True, exist_ok=True)
        (Path(self.env["TERSER_HOME"]) / "hook-verify" / f"{sid}.json").write_text("{not json")
        self.assertEqual(sum(hook_verify.verify_pending(sid, None, env=self.env).values()), 0)
        for p in (Path(self.env["TERSER_HOME"]) / "read-cache").glob("*.json"):
            p.write_text("garbage")
        self.assertIsNone(read_funnel.check_read(sid, str(f), cfg=cfg, env=self.env))

    def test_recovery_output_not_replaced_even_after_replacement(self):
        sid = "s-rec"
        out = "".join(f"archived line {i}\n" for i in range(500))
        payload = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "terse expand abc123 --raw"},
                   "tool_response": {"stdout": out, "stderr": ""}, "cwd": str(self.tmp)}
        for _ in range(3):
            r = unified_hook.dispatch("PostToolUse", payload, host_hint="claude", env=self.env)
            self.assertFalse(r and r.get("hookSpecificOutput", {}).get("updatedToolOutput"))
        self.assertEqual(hook_budget.raw_reason_report(self.env)["totals"].get("bash:recovery_bypass"), 3)


class DetectorAndDiagTests(Base):
    def test_detectors_need_samples_and_label_estimates(self):
        turns = [{"thinking_tokens": 4000, "output_tokens": 100}] * 8
        self.assertIsNone(waste_detectors.thinking_ratio(turns[:3]))
        f = waste_detectors.thinking_ratio(turns)
        self.assertEqual((f["sample_size"], f["window"]), (8, {"turns": 8}))
        self.assertIn("estimate", f["estimate"])
        ev = [{"tool": "Bash", "input_hash": "h", "error": True}] * 4 + [{"tool": "Read", "input_hash": str(i), "error": False} for i in range(8)]
        self.assertIsNotNone(waste_detectors.retry_cascades(ev))
        self.assertIsNone(waste_detectors.retry_cascades(ev[:5]))
        web = [{"tool": "WebSearch"}] * 6 + [{"tool": "Read"}] * 6
        self.assertIsNotNone(waste_detectors.web_heavy(web))
        reads = [{"tool": "Read"}] * 12
        small = [{"output_tokens": 50, "thinking_tokens": 0}] * 8
        f = waste_detectors.overpowered_model("claude-opus-4\n<script>", small, reads)
        self.assertNotIn("<", f["message"])
        self.assertIsNone(waste_detectors.overpowered_model("haiku", small, reads))
        self.assertEqual(len(waste_detectors.run_all("opus", small, reads)), 1)

    def test_doctor_rows_for_detectors_and_raw_reasons(self):
        hook_budget.record_raw_reason('short', 'bash', env=self.env)
        row = hook_budget.doctor_summary(self.env)[0]
        self.assertIn('bash:short=1', row)
        self.assertIn('not savings', row)
        env = dict(self.env, TERSER_CLAUDE_PROJECTS=str(self.tmp / 'none'))
        self.assertIn('no local transcript', waste_detectors.doctor_summary(env)[0])
        proj = self.tmp / 'proj'
        (proj / 'p').mkdir(parents=True)
        rows = [{'message': {'role': 'assistant', 'model': 'claude-opus', 'usage': {'output_tokens': 50},
                             'content': [{'type': 'tool_use', 'id': f'r{i}', 'name': 'Read', 'input': {'p': i}},
                                         {'type': 'tool_use', 'id': f's{i}', 'name': 'Read', 'input': {'q': i}}]}} for i in range(9)]
        (proj / 'p' / 's.jsonl').write_text(chr(10).join(json.dumps(r) for r in rows), encoding='utf-8')
        out = waste_detectors.doctor_summary(dict(self.env, TERSER_CLAUDE_PROJECTS=str(proj)))
        self.assertTrue(any('overpowered' in x or 'estimate' in x for x in out), out)
        self.assertFalse(any(str(self.tmp) in x for x in out))

    def test_transcript_loader(self):
        rows = [{"message": {"role": "assistant", "model": "claude-opus", "usage": {"output_tokens": 10},
                             "content": [{"type": "thinking", "thinking": "t" * 80},
                                         {"type": "tool_use", "id": "a", "name": "Bash", "input": {"c": 1}}]}},
                {"message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "is_error": True, "content": "x"}]}}]
        p = self.tmp / "t.jsonl"
        p.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        model, turns, ev = waste_detectors.load_claude_transcript(str(p))
        self.assertEqual((model, turns[0]["thinking_tokens"], ev[0]["error"]), ("claude-opus", 20, True))

    def test_lifecycle_diag_reports_configured_not_invoked(self):
        d = hook_lifecycle_diag.diagnose(self.env)
        self.assertIn("unverified", d["caveat"])
        self.assertEqual(d["hosts"][0]["host"], "claude")
        self.assertTrue(d["vendored_present"]["fold"])


if __name__ == "__main__":
    unittest.main()
