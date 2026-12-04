"""HUD and analytics must tell the same cost-evidence story for the same transcript."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runtime import analytics, hud, model_catalog


class HudAnalyticsAgreement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        p = mock.patch.dict(os.environ, {"TERSER_HOME": str(self.home)})
        p.start()
        self.addCleanup(p.stop)

    def transcript(self, model, name="t.jsonl", sid="s1"):
        path = self.home / name
        path.write_text(json.dumps({"type": "assistant", "sessionId": sid, "message": {
            "model": model, "usage": {"input_tokens": 1000, "output_tokens": 200,
                                      "cache_read_input_tokens": 500, "cache_creation_input_tokens": 300}}}) + "\n",
                        encoding="utf-8")
        return path

    def test_known_model_hud_matches_analytics_breakdown(self):
        path = self.transcript("claude-sonnet-4-6")
        session = hud.snapshot(str(path), session_id="s1")["session"]
        ev = session["cost_evidence"]
        self.assertEqual(ev["pricing_version"], model_catalog.VERIFIED)
        self.assertEqual(ev["provider"], "claude")
        self.assertEqual(ev["usage_source"], "provider-reported")
        self.assertEqual(ev["input_excludes_cache_reads"], "verified")
        self.assertIsNone(session["cost_partial"])
        self.assertEqual(session["cost_basis"], "standard API estimate")
        # Cache reads are a separate priced class, not folded into fresh input.
        self.assertIn("cache_read", ev["priced_components"])
        self.assertIn("fresh_input", ev["priced_components"])

    def test_unknown_future_model_is_partial_and_labeled_not_zero(self):
        path = self.transcript("claude-future-9-9")
        session = hud.snapshot(str(path), session_id="s1")["session"]
        # Costed from reference defaults, so it must be labeled an estimate and partial.
        self.assertTrue(session["cost_partial"])
        self.assertIn("reference-rate estimate", session["cost_basis"])
        self.assertIn("claude-future-9-9", session["cost_basis"])
        self.assertEqual(session["cost_evidence"]["unpriced_models"], ["claude-future-9-9"])
        self.assertEqual(session["cost_evidence"]["pricing_source"], "unverified-defaults")
        # Savings credits cannot be priced either, and say so.
        with (self.home / "savings.jsonl").open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cat": "delta", "session_id": "s1", "saved_tok": 50, "raw_tok": 100}) + "\n")
        session = hud.snapshot(str(path), session_id="s1")["session"]
        self.assertIn(session["saved_usd_quality"], ("unpriced", "estimated"))
        if session["saved_usd_quality"] == "unpriced":
            self.assertIsNone(session["saved_usd"])

    def test_partial_pricing_keeps_evidence_instead_of_dropping_it(self):
        path = self.transcript("claude-sonnet-4-6")
        real = analytics.billed_cost_breakdown

        def partial(st, price):
            out = real(st, {k: v for k, v in price.items() if "cache_write" not in k})
            return out

        with mock.patch.object(analytics, "billed_cost_breakdown", partial):
            session = hud.snapshot(str(path), session_id="s1")["session"]
        self.assertTrue(session["cost_partial"])
        self.assertIn("cache_write", session["cost_evidence"].get("unpriced_components", []))

    def test_other_provider_semantics_are_unverified(self):
        st = analytics.SessionStats(path="s.jsonl", host="codex", turns=1, input_tokens=100, output_tokens=10, cache_read=50)
        out = analytics.billed_cost_breakdown(st, {"input": 1.0, "cache_read": 0.1, "output": 5.0})
        self.assertEqual(out["evidence"]["input_excludes_cache_reads"], "unverified")
        self.assertEqual(out["evidence"]["provider"], "codex")
        self.assertEqual(out["evidence"]["token_counts_are"], "locally-estimated")


if __name__ == "__main__":
    unittest.main()


class LongitudinalWiring(unittest.TestCase):
    def _sessions(self, n, serial):
        out = []
        for i in range(n):
            st = analytics.SessionStats(path="p", host="claude", started=1000 + i, ended=1000 + i, turns=10)
            st.request_usage = []
            st.turn_tool_counts = [1] * 10 if serial else [1, 3] * 5
            out.append(st)
        return out

    def test_coach_shows_advice_only_with_enough_samples_window_and_interval(self):
        few = analytics.longitudinal_advice_text("claude", sessions=self._sessions(3, 9), now=2000)
        self.assertEqual(few, "")
        text = analytics.longitudinal_advice_text("claude", sessions=self._sessions(10, 9), now=2000)
        self.assertIn("not causal", text)
        self.assertIn("95% interval", text)
        self.assertIn("nothing was changed", text)
        self.assertIn("10 session(s)", text)

    def test_stale_advice_expires(self):
        late = analytics.longitudinal_advice_text("claude", sessions=self._sessions(10, 9), now=2000)
        self.assertTrue(late)
        # Advice is only issued while its evidence window still contains the sessions.
        self.assertEqual(analytics.longitudinal_advice_text("claude", sessions=self._sessions(10, 9), now=10 ** 9), "")

    def test_quiet_workload_gets_no_advice(self):
        self.assertEqual(analytics.longitudinal_advice_text("claude", sessions=self._sessions(10, 0), now=2000), "")


class RecoveryNetAttribution(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {"TERSER_HOME": self.tmp.name}
        p = mock.patch.dict(os.environ, self.env)
        p.start()
        self.addCleanup(p.stop)

    def _compress(self, session="s1"):
        from runtime import output_compressor
        text = "\n".join(f"line {i} payload payload payload" for i in range(3000))
        from runtime import config
        tok = config.savings_session.set(session) if hasattr(config.savings_session, "set") else None
        try:
            out, meta = output_compressor.compress_output(text, command="pytest -q", env=self.env)
        finally:
            if tok is not None:
                config.savings_session.reset(tok)
        return meta["archive_id"], meta

    def test_repeated_partial_expansions_reduce_net_and_are_counted(self):
        from runtime import context_sandbox
        aid, meta = self._compress()
        self.assertTrue(aid)
        before = analytics.recovery_net_report(env=self.env)
        self.assertGreater(before["gross_saved_tokens"], 0)
        self.assertEqual(before["net_saved_tokens"], before["gross_saved_tokens"])
        context_sandbox.expand_output(aid, start_line=1, end_line=50, env=self.env)
        context_sandbox.expand_output(aid, start_line=51, end_line=120, env=self.env)
        after = analytics.recovery_net_report(env=self.env)
        self.assertGreater(after["recovery_tokens_attributed"], 0)
        self.assertEqual(after["net_saved_tokens"], after["gross_saved_tokens"] - after["recovery_tokens_attributed"])
        self.assertEqual(after["repeated_recovery_events"], 1)
        self.assertTrue(after["label"].startswith("estimated"))  # chars/4 tokenizer is not provider usage

    def test_unrelated_archive_recovery_and_unlinked_savings_are_not_netted(self):
        from runtime import config, context_sandbox
        aid, _ = self._compress()
        other = context_sandbox.store_output("some other archived body\n" * 50, command="x", env=self.env)
        context_sandbox.expand_output(other, env=self.env)
        config.record_savings("read_dedup", 4000, 100, host="claude", detail="a.py", env=self.env)  # no archive id
        rep = analytics.recovery_net_report(env=self.env)
        self.assertEqual(rep["recovery_tokens_attributed"], 0)
        self.assertGreater(rep["unattributed_recoveries"]["tokens"], 0)
        self.assertGreater(rep["unlinked_savings_tokens"], 0)
        self.assertEqual(rep["net_saved_tokens"], rep["gross_saved_tokens"])

    def test_cross_session_retrieval_attributed_by_archive_id(self):
        from runtime import config, context_sandbox
        aid, _ = self._compress(session="alpha")
        tok = config.savings_session.set("beta")
        try:
            context_sandbox.expand_output(aid, start_line=1, end_line=30, env=self.env)
        finally:
            config.savings_session.reset(tok)
        rep = analytics.recovery_net_report(session_id="alpha", env=self.env)
        self.assertGreater(rep["recovery_tokens_attributed"], 0)
        self.assertIn("any session", rep["recovery_scope"])

    def test_missing_events_and_unknown_sizes_mark_partial(self):
        from runtime import accounting_evidence as ev
        r = ev.net_context_delivered([{"id": "a", "raw_tokens": None, "served_tokens": 3}], [{"event_id": "a", "tokens": None}])
        self.assertTrue(r["partial"])
        empty = analytics.recovery_net_report(env=self.env)
        self.assertEqual((empty["gross_saved_tokens"], empty["net_saved_tokens"], empty["events"]), (0, 0, 0))

    def test_hud_session_exposes_recovery_net_block(self):
        from runtime import context_sandbox
        aid, _ = self._compress(session="hudsess")
        context_sandbox.expand_output(aid, start_line=1, end_line=40, env=self.env)
        session = hud.snapshot(session_id="hudsess")["session"]
        net = session["recovery_net"]
        self.assertGreater(net["gross_saved_tokens"], net["net_saved_tokens"])
        self.assertTrue(net["label"].startswith("estimated"))


class RetrievalTelemetrySurface(unittest.TestCase):
    def test_persisted_counts_reach_analytics_and_hud_with_denominators(self):
        from runtime import index_core_freshness as fresh
        from runtime import index_mcp
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            env = {"TERSER_HOME": str(root / "state"), "TERSER_INDEX_PATH": str(root / "index")}
            src = root / "repo"
            src.mkdir()
            (src / "a.py").write_text("def alpha_one():\n    pass\n\ndef alpha_two():\n    pass\n", encoding="utf-8")
            fresh.LEDGER.reset()
            repo = index_mcp.index_folder(str(src), env=env)["repo"]
            r1 = index_mcp.dispatch_action("search_symbols", {"repo": repo, "query": "alpha one", "session_id": "T1"}, env=env)
            index_mcp.dispatch_action("search_symbols", {"repo": repo, "query": "alpha", "session_id": "T1"}, env=env)
            index_mcp.dispatch_action("get_symbol_source", {"repo": repo, "symbol_id": r1["matches"][0]["id"], "session_id": "T1"}, env=env)
            t = analytics.retrieval_telemetry("T1", env)
            self.assertEqual(t["queries"], 2)
            self.assertEqual(t["served_then_fetched"], 1)
            self.assertIn("denominators", t)
            self.assertIsNone(analytics.retrieval_telemetry("never-seen", env))
            with mock.patch.dict(os.environ, env):
                session = hud.snapshot(session_id="T1")["session"]
            self.assertEqual(session["retrieval"]["served_then_fetched"], 1)
            self.assertIn("Non-causal", session["retrieval"]["note"])
            # Edits invalidate: the re-index drops served entries and the persisted view follows.
            (src / "a.py").write_text("def alpha_one():\n    return 1\n", encoding="utf-8")
            index_mcp.index_folder(str(src), env=env)
            self.assertEqual(analytics.retrieval_telemetry("T1", env)["unique_symbols_served"], 0)
            self.assertNotIn("query", json.dumps(analytics.retrieval_telemetry("T1", env)).lower().replace("queries", ""))
            fresh.LEDGER.reset()
