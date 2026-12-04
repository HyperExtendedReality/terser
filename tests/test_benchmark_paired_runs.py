import json
import tempfile
import unittest
from pathlib import Path

from scripts import eval_compaction_resume as comp
from scripts import eval_paired_runs as pr
from scripts import eval_symbol_retrieval as sym
from scripts import eval_workflow_normalize as wf
from scripts import opportunity_report as opp


def manifest(**kw):
    m = {"name": "t", "arms": ["base", "treat"], "seed": 7, "exclusion_rules": ["infra_failure_either_arm", "gold_control_failed"],
         "retry_policy": {"max_attempts": 2}, "analysis": {"primary": "cost_usd"},
         "tasks": [{"id": f"t{i}", "phase": "final", "base_revision": "abc", "input_sha256": "0" * 64} for i in range(12)]
                  + [{"id": "pilot1", "phase": "pilot", "base_revision": "abc", "input_sha256": "1" * 64}]}
    m.update(kw)
    return m


def fake(arm, task):
    cheap = arm == "treat"
    return {"usage": {"uncached_input": 100 if cheap else 200, "output": 10}, "cost_usd": 0.5 if cheap else 1.0,
            "latency_s": 2.0, "tool_calls": 3, "success": not (cheap and task["id"] == "t0"), "host_version": "1.0"}


class PairedTests(unittest.TestCase):
    def test_lock_and_tamper(self):
        locked = pr.lock_manifest(manifest())
        pr.verify_locked(locked)
        locked["tasks"].pop()
        with self.assertRaises(ValueError):
            pr.verify_locked(locked)
        with self.assertRaises(ValueError):
            pr.run_paired(manifest(), fake)  # unlocked final
        with self.assertRaises(ValueError):
            pr.lock_manifest(manifest(arms=["a"]))

    def test_full_run_analysis(self):
        locked = pr.lock_manifest(manifest())
        run = pr.run_paired(locked, fake, repeats=2)
        self.assertEqual(len(run["records"]), 12 * 2 * 2)  # pilot excluded from final
        rep = pr.analyze(locked, run, price={"price_input_per_mtok": 3, "price_output_per_mtok": 15, "cache_read_mult": .1, "cache_write_mult": 1.25})
        self.assertEqual(rep["pairs_analyzed"], 24)
        self.assertLess(rep["metric_differences"]["cost_usd"]["estimate"], 0)
        self.assertIsNone(rep["metric_differences"]["cache_read"]["estimate"])  # missing != zero
        self.assertEqual(rep["paired_success"]["only_base_succeeded"], 2)
        self.assertFalse(rep["host_version_drift"])
        self.assertIsNotNone(rep["cost_per_verified_success"]["base"]["cost_per_verified_success_usd"])
        # analysis refuses records from a different manifest
        other = pr.lock_manifest(manifest(seed=8))
        with self.assertRaises(ValueError):
            pr.analyze(other, run)

    def test_symmetric_exclusion_and_retry(self):
        calls = {"n": 0}

        def flaky(arm, task):
            if arm == "treat" and task["id"] == "t1":
                return {"infra_failure": True, "failure": "boom"}
            if arm == "base" and task["id"] == "t2":
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"infra_failure": True}
            return fake(arm, task)
        locked = pr.lock_manifest(manifest())
        run = pr.run_paired(locked, flaky)
        rep = pr.analyze(locked, run)
        self.assertEqual(rep["pairs_analyzed"], 11)
        self.assertEqual(rep["excluded"][0]["task"], "t1")
        self.assertEqual(rep["excluded"][0]["reason"], "infra_failure_either_arm")
        self.assertEqual(rep["cost_per_verified_success"]["base"]["retries"], 1)

    def test_exceptions_recorded_and_gold_control(self):
        def boom(arm, task):
            raise RuntimeError("x")
        locked = pr.lock_manifest(manifest())
        run = pr.run_paired(locked, boom)
        self.assertTrue(all(r["infra_failure"] and "RuntimeError" in r["failure"] for r in run["records"]))
        run = pr.run_paired(locked, fake, gold_control=lambda t: t["id"] != "t3")
        rep = pr.analyze(locked, run)
        self.assertEqual(rep["pairs_analyzed"], 11)
        self.assertIn("gold_control_failed", [e["reason"] for e in rep["excluded"]])

    def test_pilot_phase_and_drift(self):
        m = manifest()
        run = pr.run_paired(m, fake, phase="pilot")
        self.assertEqual({r["task"] for r in run["records"]}, {"pilot1"})
        locked = pr.lock_manifest(m)
        drift = pr.run_paired(locked, lambda a, t: {**fake(a, t), "host_version": "2.0" if a == "treat" else "1.0"})
        self.assertTrue(pr.analyze(locked, drift)["host_version_drift"])


class OtherEvalTests(unittest.TestCase):
    def test_compaction_eval(self):
        s = lambda i, split, **kw: {"session_id": i, "split": split, "synthetic": kw.pop("synthetic", False),
                                    "advisories": [{"turn": 5, "kind": "compact"}, {"turn": 50, "kind": "compact"}],
                                    "needed_windows": [{"start": 4, "end": 8}, {"start": 20, "end": 30}],
                                    "checkpoints": [{"turn": 3, "stale": True}],
                                    "resume": {"facts_required": 4, "facts_recovered": 3, "context_tokens_after": 1000},
                                    "actions": {"total": 10, "incorrect": 1}, **kw}
        r = comp.evaluate({"sessions": [s("a", "heldout"), s("b", "tune"), s("c", "heldout", synthetic=True)]})
        real = r["real_measured"]
        self.assertEqual(real["advisory_precision"]["value"], 0.5)
        self.assertEqual(real["advisory_recall"]["value"], 0.5)
        self.assertEqual(real["missed_windows"], 1)
        self.assertEqual(real["stale_checkpoint_rate"]["value"], 1.0)
        self.assertEqual(r["tune_sessions_ignored"], 1)
        self.assertIsNotNone(r["synthetic"])
        with self.assertRaises(ValueError):
            comp.evaluate({"sessions": [s("a", "heldout"), s("a", "tune")]})

    def test_workflow_normalize(self):
        run = lambda arm, w, main, sub: {"arm": arm, "cohort": {"workload": w, "context_bucket": "long"}, "logical_tasks": 2, "main": {"t": main}, "subagents": sub,
                                         "latency_s": [1, 2, 3]}
        d = {"runs": [run("a", "x", 100, {"t": 50}), run("a", "y", 10, None), run("b", "x", 80, None)]}
        r = wf.normalize(d)
        self.assertEqual(r["matched_cohorts"], 1)
        self.assertEqual(r["dropped_unmatched_cohorts"]["a"], ['{"context_bucket": "long", "workload": "y"}'])
        self.assertEqual(r["arms"]["a"]["main_tokens_per_logical_task"], 50)
        self.assertIsNone(r["arms"]["b"]["subagent_tokens_per_logical_task"])
        self.assertEqual(r["comparison_label"], "observational, noncausal")

    def test_workflow_requires_comparable_cohorts_and_valid_denominators(self):
        run = {"arm": "a", "cohort": {"workload": "x", "context_bucket": "long"}, "logical_tasks": 1,
               "main": {"tokens": -1}}
        single = wf.normalize({"runs": [run], "randomized": "false"})
        self.assertEqual(single["matched_cohorts"], 0)
        self.assertEqual(single["comparison_label"], "observational, noncausal")
        paired = wf.normalize({"runs": [run, {**run, "arm": "b"}]})
        self.assertIsNone(paired["arms"]["a"]["main_tokens_per_logical_task"])
        for change in ({"logical_tasks": -1}, {"logical_tasks": True}, {"cohort": {}}, {"latency_s": "1"}):
            with self.assertRaises(ValueError):
                wf.normalize({"runs": [{**run, **change}]})

    def test_symbol_retrieval(self):
        m = json.loads((Path(__file__).resolve().parents[1] / "scripts/fixtures/symbol_retrieval_manifest.json").read_text())

        def retrieve(arm, q):
            if arm == "grep_read":
                return {"response": "x" * 400 + " ".join(q["expected_evidence"]), "calls": 2}
            return {"response": " ".join(q["expected_evidence"]), "calls": 1}
        r = sym.run(m, retrieve, lambda t: (len(t) + 3) // 4)
        self.assertEqual(r["equivalent_evidence_queries"], 2)
        self.assertLess(r["per_lookup_token_difference"]["estimate"], 0)
        self.assertTrue(r["synthetic"])
        bad = json.loads(json.dumps(m))
        bad["repos"][0] = {"id": "synthetic-demo", "url": "u", "revision": "main"}
        with self.assertRaises(ValueError):
            sym.validate(bad)


class NativeOpportunityTests(unittest.TestCase):
    def test_native_replay_isolated_and_no_execution(self):
        with tempfile.TemporaryDirectory() as t:
            marker = Path(t) / "pwned"
            big = "line of log output number\n" * 3000
            recs = []
            for i, cmd in enumerate((f"touch {marker}", "git log")):
                recs.append({"cwd": t, "message": {"content": [{"type": "tool_use", "id": f"u{i}", "name": "Bash", "input": {"command": cmd}}]}})
                recs.append({"message": {"content": [{"type": "tool_result", "tool_use_id": f"u{i}", "content": big}]}})
            recs.append({"message": {"content": [{"type": "tool_use", "id": "p", "name": "Bash", "input": {"command": "x"}}]}})
            recs.append({"message": {"content": [{"type": "tool_result", "tool_use_id": "p", "content": "<private>s</private>"}]}})
            p = Path(t) / "s.jsonl"
            p.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
            import os
            before = os.environ.get("TERSER_HOME")
            res = opp.native_opportunity_report([(p, "claude")])
            self.assertEqual(os.environ.get("TERSER_HOME"), before)
            self.assertFalse(marker.exists())
            self.assertEqual(res["skipped"]["private"], 1)
            self.assertEqual(sum(g["records"] for g in res["groups"]), 2)
            self.assertGreater(sum(g["hypothetical_avoided_tokens"] for g in res["groups"]), 0)
            self.assertNotIn("line of log", json.dumps(res))
            self.assertEqual(sorted(x.name for x in Path(t).iterdir()), ["s.jsonl"])


if __name__ == "__main__":
    unittest.main()
