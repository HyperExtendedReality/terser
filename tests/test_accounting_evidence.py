import json
import tempfile
import unittest
from pathlib import Path

from runtime import accounting_advice as adv
from runtime import accounting_evidence as ev
from runtime import accounting_host_audit as audit
from runtime import accounting_stats as stats
from runtime import analytics, learn_rules, token_estimator

PRICE = {"price_input_per_mtok": 3.0, "price_output_per_mtok": 15.0, "cache_read_mult": 0.1, "cache_write_mult": 1.25}


class StatsTests(unittest.TestCase):
    def test_missing_is_not_zero(self):
        r = stats.paired_bootstrap([(1, 2), (None, 3), (2, 3)], seed=1)
        self.assertEqual(r["n"], 2)
        self.assertEqual(r["pairs_dropped_missing"], 1)
        self.assertEqual(stats.bootstrap_ci([None, None])["estimate"], None)

    def test_mcnemar(self):
        self.assertEqual(stats.mcnemar_exact(0, 0)["p_value"], 1.0)
        self.assertLess(stats.mcnemar_exact(0, 10)["p_value"], 0.01)


class EvidenceTests(unittest.TestCase):
    def test_usage_semantics_no_double_count(self):
        o = ev.normalize_usage("codex", {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 800},
                                         "output_tokens": 50, "output_tokens_details": {"reasoning_tokens": 20}})
        self.assertEqual((o["fresh_input"], o["cache_read"], o["thinking"]), (200, 800, 20))
        g = ev.normalize_usage("gemini", {"promptTokenCount": 500, "cachedContentTokenCount": 400,
                                          "candidatesTokenCount": 10, "thoughtsTokenCount": 5})
        self.assertEqual((g["fresh_input"], g["billed_output"]), (100, 15))
        c = ev.normalize_usage("claude", {"input_tokens": 5, "cache_read_input_tokens": 100, "output_tokens": 7})
        self.assertIsNone(c["thinking"])
        self.assertEqual(c["labels"]["thinking"], ev.UNAVAILABLE)
        self.assertIsNone(ev.normalize_usage("mystery", {})["fresh_input"])

    def test_unknown_model_unpriced_and_partial(self):
        rows = [("claude-sonnet-4-6", 0, 1000, 0, 0, 0, 100), ("claude-future-9", 0, 500, 0, 0, 0, 50)]
        acct = ev.account_requests(rows)
        self.assertTrue(acct["partial"])
        self.assertIn("claude-future-9", acct["unpriced"])
        self.assertEqual(acct["total_label"], ev.ESTIMATED)
        self.assertIsNotNone(acct["total_usd"])
        self.assertTrue(acct["pricing"]["pricing_version"])
        none = ev.account_requests([("claude-future-9", 0, 5, 0, 0, 0, 5)])
        self.assertIsNone(none["total_usd"])

    def test_reconcile(self):
        self.assertEqual(ev.reconcile_to_billed(1.0, 1.01)["status"], "reconciled")
        self.assertEqual(ev.reconcile_to_billed(1.0, 2.0)["status"], "mismatch")
        self.assertEqual(ev.reconcile_to_billed(None, 2.0)["status"], ev.UNAVAILABLE)

    def test_thinking_dedupe_max_and_unknown(self):
        mk = lambda i, t: {"message": {"id": i, "usage": ({"output_tokens_details": {"thinking_tokens": t}} if t is not None else {"output_tokens": 1})}}
        r = ev.reported_thinking_tokens([mk("a", 5), mk("a", 9), mk("b", None)])
        self.assertEqual(r["tokens"], 9)
        self.assertTrue(r["partial"])
        self.assertIsNone(ev.reported_thinking_tokens([mk("a", None)])["tokens"])

    def test_saved_cost_observed_vs_fallback(self):
        obs = ev.saved_cost_observed(1000, PRICE, observed_later_calls=10)
        fb = ev.saved_cost_observed(1000, PRICE)
        self.assertEqual(obs["basis"], "observed_later_calls")
        self.assertEqual(fb["basis"], "constant_fallback")
        self.assertEqual(fb["usd"], round(analytics.saved_cost(1000, PRICE), 6))
        rows = [("m", 1.0, 0, 1000, 0, 0, 0), ("m", 2.0, 0, 1000, 0, 0, 0), ("m", 3.0, 0, 100, 0, 0, 0), ("m", 4.0, 0, 100, 0, 0, 0)]
        self.assertEqual(ev.calls_after(rows, 1.0), {"calls": 1, "bounded_by": "compaction"})

    def test_anatomy_sums_to_total(self):
        rows = [("claude-sonnet-4-6", 0, 100, 5000, 200, 0, 300)]
        a = ev.cost_anatomy(rows, thinking_tokens=100, billed_usd=None)
        self.assertAlmostEqual(sum(a["parts_usd"].values()), a["accounted_total_usd"], places=5)
        self.assertEqual(a["reconciliation"]["status"], ev.UNAVAILABLE)
        self.assertGreater(a["thinking_within_output_usd"], 0)

    def test_terser_caused_miss(self):
        rows = [("claude-sonnet-4-6", 100.0, 0, 5000, 0, 0, 1), ("claude-sonnet-4-6", 110.0, 0, 100, 5000, 0, 1)]
        r = ev.terser_caused_misses(rows, [{"ts": 105, "kind": "tool_pruning"}])
        self.assertEqual(r["terserCausedMiss"], 1)
        self.assertGreater(r["premium_usd"], 0)
        late = [rows[0], ("claude-sonnet-4-6", 900.0, 0, 100, 5000, 0, 1)]
        r2 = ev.terser_caused_misses(late, [{"ts": 500, "kind": "brief_change"}])
        self.assertEqual((r2["terserCausedMiss"], r2["inferred_coincident"]), (0, 1))

    def test_net_context_delivered(self):
        c = [{"id": "a", "raw_tokens": 1000, "served_tokens": 100, "tokenizer": "x"}, {"id": "b", "raw_tokens": None, "served_tokens": 1}]
        r = ev.net_context_delivered(c, [{"event_id": "a", "tokens": 300}, {"event_id": "a", "tokens": 200}, {"event_id": "zz", "tokens": 50}])
        self.assertEqual((r["gross_saved_tokens"], r["net_saved_tokens"]), (900, 400))
        self.assertEqual(r["unattributed_recoveries"]["tokens"], 50)
        self.assertTrue(r["partial"])
        self.assertEqual(r["repeated_recovery_events"], 1)

    def test_sensitivity_unknown(self):
        self.assertIsNone(ev.cost_sensitivity({"fresh_input": 1, "cache_read": None, "cache_write": 0, "output": 1}, PRICE)["grid"])
        self.assertTrue(ev.cost_sensitivity({"fresh_input": 1, "cache_read": 1, "cache_write": 0, "output": 1}, PRICE)["grid"])


class AnalyticsIntegrationTests(unittest.TestCase):
    def test_reported_thinking_in_parser_and_miss_events(self):
        recs = [
            {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z", "sessionId": "s",
             "message": {"id": "m1", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "hi"}],
                         "usage": {"input_tokens": 1, "cache_read_input_tokens": 5000, "output_tokens": 9,
                                   "output_tokens_details": {"thinking_tokens": 4}}}},
            {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z", "sessionId": "s",
             "message": {"id": "m1", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "hi"}],
                         "usage": {"input_tokens": 1, "cache_read_input_tokens": 5000, "output_tokens": 9,
                                   "output_tokens_details": {"thinking_tokens": 6}}}},
        ]
        st = analytics.parse_claude_transcript(Path("x.jsonl"), records=recs)
        self.assertEqual(st.thinking_reported_tokens, 6)
        plain = analytics.parse_claude_transcript(Path("y.jsonl"), records=[{"type": "assistant", "message": {"id": "q", "content": [], "usage": {"output_tokens": 1}}}])
        self.assertIsNone(plain.thinking_reported_tokens)
        self.assertNotIn("terserCausedMiss", analytics.attribute_cache_misses(st))
        self.assertIn("terserCausedMiss", analytics.attribute_cache_misses(st, mutation_events=[]))


class EstimatorTests(unittest.TestCase):
    def _records(self, sid, n, text, ratio=3):
        recs = []
        for i in range(n):
            recs.append({"type": "user", "sessionId": sid, "message": {"content": [{"type": "text", "text": text}]}})
            recs.append({"type": "assistant", "sessionId": sid, "message": {
                "id": f"{sid}-{i}", "model": "m1", "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": len(text) // ratio, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 99999, "output_tokens": 1}}})
        return recs

    def test_fit_validate_and_fallback(self):
        text = "The quick brown fox jumps over the lazy dog. " * 8
        samples = []
        for s in range(20):
            samples += token_estimator.samples_from_claude_records(self._records(f"s{s}", 8, text, ratio=3))
        self.assertTrue(samples)
        self.assertTrue(all(x["chars"] / x["tokens"] < 3.6 for x in samples))  # cache reads excluded
        table = token_estimator.fit_table(samples, min_samples=10)
        entry = table["models"]["m1"]["prose"]
        self.assertTrue(entry["usable"], entry)
        self.assertEqual(token_estimator.estimate_detailed(text, "m1", table)["basis"], "calibrated")
        self.assertEqual(token_estimator.estimate_detailed(text, "other", table)["basis"], "fallback_chars4")
        self.assertEqual(token_estimator.estimate(text), (len(text) + 3) // 4)
        strict = token_estimator.fit_table(samples, min_samples=10 ** 6)
        self.assertFalse(strict["models"]["m1"]["prose"]["usable"])

    def test_persistence_roundtrip(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "e.json"
            token_estimator.save_table({"version": 1, "models": {}}, path=p)
            self.assertEqual(token_estimator.load_table(path=p)["version"], 1)
            self.assertIsNone(token_estimator.load_table(path=Path(t) / "none.json"))


class AdviceTests(unittest.TestCase):
    def test_subagent_cache(self):
        good = [[("claude-sonnet-4-6", 1.0, 0, 50000, 1000, 0, 10)] for _ in range(12)]
        bad = [[("claude-sonnet-4-6", 1.0, 0, 0, 50000, 0, 10)] for _ in range(12)]
        self.assertIsNone(adv.subagent_cache_analysis(good)["recommendation"])
        r = adv.subagent_cache_analysis(bad)
        self.assertIsNotNone(r["recommendation"])
        self.assertFalse(r["settings_modified"])
        self.assertEqual(adv.subagent_cache_analysis(bad[:3])["status"], "insufficient_samples")
        sub = adv.subagent_cache_analysis(bad, billing="subscription")
        self.assertIsNone(sub["recommendation"])

    def test_longitudinal_requires_samples_and_expires(self):
        def sess(i):
            st = analytics.SessionStats(path="p", host="claude", started=1000 + i, ended=1000 + i, turns=10)
            st.request_usage = []
            st.turn_tool_counts = [1] * 10
            return st
        r = adv.longitudinal_advice([sess(i) for i in range(3)], now=2000, min_sessions=8)
        self.assertEqual(r["status"], "insufficient_samples")
        r = adv.longitudinal_advice([sess(i) for i in range(10)], now=2000, min_sessions=8)
        self.assertTrue(r["items"] and r["causal"] is False and r["auto_apply"] is False)
        self.assertEqual(adv.drop_expired(r, now=10 ** 9)["items"], [])

    def test_nudge_followthrough_censoring(self):
        turns = {"s": [{"tool_calls": 1}] * 3 + [{"tool_calls": 3}] * 5}
        nudges = [{"session_id": "s", "nudge": "batch_calls", "turn": 2}, {"session_id": "s", "nudge": "batch_calls", "turn": 7},
                  {"session_id": "s", "nudge": "mystery", "turn": 0}]
        r = adv.nudge_followthrough(nudges, turns, n_turns=3)
        row = {x["nudge"]: x for x in r["nudges"]}
        self.assertEqual((row["batch_calls"]["followed"], row["batch_calls"]["censored_or_unmeasured"]), (1, 1))
        self.assertIsNone(row["mystery"]["rate"])
        self.assertFalse(r["causal"])
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(adv.load_nudge_log(Path(t) / "nope.jsonl"), [])


class HostAuditTests(unittest.TestCase):
    def test_audit_duplicates_and_env_names_only(self):
        rules = [{"path": "a/CLAUDE.md", "text": "rule " * 100}, {"path": "b/AGENTS.md", "text": "rule " * 100}]
        r = audit.injected_token_audit("claude", {"rules": rules, "brief": "x" * 400}, env={"TERSER_SECRET": "hunter2", "HOME": "h"},
                                       saved_tokens_per_session=1000)
        self.assertEqual(len(r["duplicate_content"]), 1)
        self.assertIn("TERSER_SECRET", r["env_names_seen"])
        self.assertNotIn("hunter2", json.dumps(r))
        self.assertTrue(r["break_even"]["pays_for_itself"])
        self.assertEqual(audit.injected_token_audit("claude", {"brief": "x"})["break_even"]["label"], "unavailable")

    def test_setting_rows_advisory(self):
        rows = audit.host_setting_rows({"s.json": {"respondToBashCommands": True, "env": {"ENABLE_TOOL_SEARCH": "1"}}}, assumed_host_version="2.x")
        self.assertEqual({r["setting"] for r in rows}, {"respondToBashCommands", "ENABLE_TOOL_SEARCH"})
        self.assertTrue(all(r["read_only"] and "May" in r["message"] for r in rows))


class HostAuditDoctorTests(unittest.TestCase):
    def test_doctor_summary_reads_only_and_hides_values(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / '.claude').mkdir()
            (root / '.claude' / 'settings.json').write_text(json.dumps({'respondToBashCommands': True, 'env': {'ENABLE_TOOL_SEARCH': 'secretvalue'}}), encoding='utf-8')
            (root / 'CLAUDE.md').write_text('rule ' * 200, encoding='utf-8')
            (root / 'AGENTS.md').write_text('rule ' * 200, encoding='utf-8')
            before = sorted(p.name for p in root.rglob('*'))
            rows = audit.doctor_summary({'HOME': str(root / 'nohome'), 'USERPROFILE': str(root / 'nohome'), 'TERSER_WORKSPACE': str(root)})
            self.assertEqual(before, sorted(p.name for p in root.rglob('*')))
            blob = ' | '.join(rows)
            self.assertIn('respondToBashCommands', blob)
            self.assertIn('ENABLE_TOOL_SEARCH', blob)
            self.assertIn('may apply', blob)
            self.assertIn('double-loaded', blob)
            self.assertIn('estimate', blob.lower())
            self.assertIn('skill_descriptions', repr(audit.injected_token_audit('claude', {'skill_descriptions': [{'path': 'a', 'text': 'b'}]})))
            self.assertIn('deferred MCP proxy declarations', blob)
            self.assertNotIn('secretvalue', blob)


class LearnCliTests(unittest.TestCase):
    def _transcript(self, path):
        rows = []
        n = 0
        for i in range(2):
            for cmd, err in (('grep -rn foo --bad-flag src', True), ('grep -rn foo src API_KEY=hunter2supersecret', False)):
                n += 1
                rows.append({'cwd': 'x', 'message': {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': f't{n}', 'name': 'Bash', 'input': {'command': cmd}}]}})
                rows.append({'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': f't{n}', 'is_error': err,
                                                                     'content': 'grep: unrecognized option --bad-flag' if err else 'ok match'}]}})
        path.write_text(chr(10).join(json.dumps(r) for r in rows), encoding='utf-8')

    def test_learn_cli_is_read_only_redacted_and_requires_approval(self):
        import contextlib
        import io
        from runtime import cli
        with tempfile.TemporaryDirectory() as d:
            t = Path(d) / 's.jsonl'
            self._transcript(t)
            before = sorted(p.name for p in Path(d).iterdir())
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli.main(['learn', str(t)]), 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out['rules_written'], 0)
            self.assertTrue(out['read_only'])
            self.assertEqual(len(out['proposals']), 1)
            self.assertNotIn('hunter2supersecret', buf.getvalue())
            self.assertNotIn('proposed_correction', buf.getvalue())
            pid = out['proposals'][0]['id']
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                cli.main(['learn', str(t), '--approve', pid])
            self.assertIn('proposed_correction', buf2.getvalue())
            self.assertEqual(before, sorted(p.name for p in Path(d).iterdir()))


class LearnTests(unittest.TestCase):
    def test_proposals_redacted_and_never_written(self):
        ev_ = [("grep -rn foo --bad-flag src", True), ("grep -rn foo src", False)] * 2
        props = learn_rules.propose_from_commands(ev_)
        self.assertEqual(len(props), 1)
        self.assertEqual(props[0]["occurrences"], 2)
        text = learn_rules.render_toml(props, [props[0]["id"]])
        self.assertIn("proposed_correction", text)
        self.assertNotIn("proposed_correction", learn_rules.render_toml(props, []))
        self.assertEqual(learn_rules.propose_from_commands(ev_, min_count=3), [])

    def test_transcript_mining(self):
        def pair(i, cmd, err):
            return [{"cwd": "/w", "message": {"content": [{"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": cmd}}]}},
                    {"message": {"content": [{"type": "tool_result", "tool_use_id": f"t{i}", "is_error": err, "content": "x"}]}}]
        recs = []
        for k in range(2):
            recs += pair(k * 2, "ls --nope /a", True) + pair(k * 2 + 1, "ls /a", False)
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "s.jsonl"
            p.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
            res = learn_rules.propose_from_transcripts([(p, "claude")])
            self.assertEqual(res["rules_written"], 0)
            self.assertEqual(len(res["proposals"]), 1)
            self.assertEqual([x.name for x in Path(t).iterdir()], ["s.jsonl"])


if __name__ == "__main__":
    unittest.main()
