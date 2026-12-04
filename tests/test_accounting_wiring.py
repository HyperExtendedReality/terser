"""Observed-later-call valuation, Terser-caused cache-miss recording, and doctor savings-explain wiring."""
import os
import tempfile
import unittest
from unittest import mock

from runtime import analytics, config, savings_explain

PRICE = {"price_input_per_mtok": 3.0, "price_output_per_mtok": 15.0, "cache_read_mult": 0.1, "cache_write_mult": 1.25}


def session(sid, stamps, cache_reads=None):
    cache_reads = cache_reads or [1000] * len(stamps)
    st = analytics.SessionStats(path="", host="claude", session_id=sid)
    st.request_usage = [("claude-sonnet", ts, 10, cr, 0, 0, 5) for ts, cr in zip(stamps, cache_reads)]
    return st


class ObservedLaterCalls(unittest.TestCase):
    def test_counts_only_requests_after_the_event(self):
        st = session("s", [10, 20, 30, 40])
        self.assertEqual(analytics.observed_later_calls(st, 25), 2)
        self.assertEqual(analytics.observed_later_calls(st, 40), 0)

    def test_stops_at_compaction_reset(self):
        st = session("s", [10, 20, 30, 40], [1000, 1000, 100, 100])
        self.assertEqual(analytics.observed_later_calls(st, 10), 1)

    def test_no_timing_means_unknown_not_zero(self):
        self.assertIsNone(analytics.observed_later_calls(session("s", []), 5))
        self.assertIsNone(analytics.observed_later_calls(None, 5))

    def test_value_uses_observed_and_labels_fallback(self):
        st = session("a", [10, 20, 30, 40, 50])
        rows = [{"saved_tok": 1000, "ts": 10, "session_id": "a"}, {"saved_tok": 1000, "ts": 5, "session_id": "unknown"}]
        v = analytics.saved_value(rows, [st], PRICE)
        self.assertEqual((v["observed_events"], v["fallback_events"], v["basis"]), (1, 1, "mixed"))
        want = analytics.saved_cost(1000, PRICE, 4) + analytics.saved_cost(1000, PRICE, analytics.DEFAULT_REREAD_TURNS)
        self.assertAlmostEqual(v["usd"], want)
        self.assertIn("fallback", analytics.describe_value_basis(v))

    def test_explicit_override_forces_constant(self):
        st = session("a", [10, 20, 30])
        v = analytics.saved_value([{"saved_tok": 1000, "ts": 5, "session_id": "a"}], [st], PRICE, fallback_turns=7, force_constant=True)
        self.assertEqual((v["observed_events"], v["basis"]), (0, "constant_fallback"))
        self.assertAlmostEqual(v["usd"], analytics.saved_cost(1000, PRICE, 7))

    def test_report_is_not_pinned_to_three_turns(self):
        long = session("a", [float(i) for i in range(10, 30)])
        v = analytics.saved_value([{"saved_tok": 1000, "ts": 9, "session_id": "a"}], [long], PRICE)
        self.assertGreater(v["usd"], analytics.saved_cost(1000, PRICE, analytics.DEFAULT_REREAD_TURNS))


class MutationRecording(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.env = {**os.environ, "TERSER_HOME": self.dir.name}

    def tearDown(self):
        self.dir.cleanup()

    def kinds(self):
        return [r["kind"] for r in config.load_cache_mutations(0.0, self.env)]

    def test_save_config_records_prefix_mutating_changes_only(self):
        cfg = dict(config.DEFAULT_CONFIG)
        config.save_config(cfg, self.env)  # first write: nothing differs from defaults
        self.assertEqual(self.kinds(), [])
        cfg.update(toolprune="auto" if cfg["toolprune"] != "auto" else "off", session_brief=not cfg["session_brief"], loop_guard=not cfg["loop_guard"])
        config.save_config(cfg, self.env)
        self.assertEqual(sorted(self.kinds()), ["brief_change", "tool_pruning"])  # loop_guard does not change the prefix

    def test_unchanged_save_records_nothing(self):
        cfg = dict(config.DEFAULT_CONFIG)
        config.save_config(cfg, self.env)
        config.save_config(cfg, self.env)
        self.assertEqual(self.kinds(), [])

    def test_recorded_events_charge_a_terser_caused_miss(self):
        config.record_cache_mutation("tool_pruning", "x", self.env, ts=25.0)
        st = session("a", [10.0, 20.0, 30.0], [100000, 100000, 1000])
        st.request_usage[-1] = ("claude-sonnet-4-5", 30.0, 10, 1000, 99000, 0, 5)
        st.request_usage[0] = ("claude-sonnet-4-5", 10.0, 10, 100000, 0, 0, 5)
        st.request_usage[1] = ("claude-sonnet-4-5", 20.0, 10, 100000, 0, 0, 5)
        res = analytics.terser_miss_summary([st], 0.0, self.env)
        self.assertEqual(res["terserCausedMiss"], 1)
        self.assertEqual(res["by_kind"], {"tool_pruning": 1})
        self.assertGreater(res["premium_usd"], 0)

    def test_recording_failure_is_silent(self):
        with mock.patch("runtime.config.state_home", side_effect=OSError("denied")):
            config.record_cache_mutation("tool_pruning")  # must not raise


class DoctorWiring(unittest.TestCase):
    def test_doctor_lines_report_measured_estimated_recovery(self):
        fake = savings_explain.explain(
            [{"input_tokens": 5, "cache_read_input_tokens": 90, "cache_creation_input_tokens": 3, "output_tokens": 7}],
            [{"id": "a", "raw_tokens": 100, "served_tokens": 10}], archive_available=lambda _a: True)
        with mock.patch.object(savings_explain, "from_local_logs", return_value=fake):
            text = "\n".join(savings_explain.doctor_lines())
        self.assertIn("measured: 1 provider record", text)
        self.assertIn("~90 net tokens", text)
        self.assertIn("not archived 1", text)

    def test_doctor_lines_never_raise(self):
        with mock.patch.object(savings_explain, "from_local_logs", side_effect=RuntimeError("boom")):
            self.assertIn("unavailable", savings_explain.doctor_lines()[0])

    def test_cli_doctor_prints_savings_explain(self):
        import contextlib
        import io

        from runtime import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(savings_explain, "doctor_lines", return_value=["  [INFO] Savings explain : stub"]):
            cli._cmd_doctor("claude", os.getcwd())
        self.assertIn("Savings explain : stub", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
