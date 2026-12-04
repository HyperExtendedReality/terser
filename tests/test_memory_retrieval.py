"""Ranked recall, reinforcement, pagination, hybrid/vector, drift and evaluation harnesses."""
import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch

from runtime import memory_eval
from runtime.memory import MemoryStore
from runtime.memory_vector import HashedNgramScorer, build_index, check_drift, hybrid_recall


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for n in ("ws", "ws2"):
            (self.root / n).mkdir()
        self.env = {"TERSER_HOME": str(self.root / "state")}
        self.store = MemoryStore(str(self.root / "ws"), self.env)
        self.other = MemoryStore(str(self.root / "ws2"), self.env)


class RankTests(Base):
    def test_ranked_recall_is_prompt_aware_and_reinforcement_is_opt_in(self):
        a = self.store.capture("pytest fixtures live in conftest")
        b = self.store.capture("pytest fixtures also documented in readme")
        for i in range(5):
            self.store.capture(f"noise {i}")
        self.assertEqual(self.store.record_use([a["id"]]), 0)  # opt-in: disabled
        self.assertEqual(self.store.ranked_recall("pytest fixtures conftest")[0]["id"], a["id"])
        self.assertEqual(self.store.record_use([b["id"]] * 1, enabled=True), 1)
        for _ in range(8):
            self.store.record_use([b["id"]], enabled=True)
        ranked = self.store.ranked_recall("pytest fixtures", reinforcement=True, limit=2)
        self.assertEqual(ranked[0]["id"], b["id"])
        self.assertGreater(ranked[0]["ranking"]["reinforcement"], 0)
        self.assertEqual(self.store.ranked_recall("zzzunmatched", reinforcement=True), [])

    def test_reinforcement_is_fifo_bounded_and_dies_with_record(self):
        a = self.store.capture("alpha")
        for day in range(10):
            self.store.record_use([a["id"]], enabled=True, now_ns=day * 86_400_000_000_000, max_days=3)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memory_reinforcement").fetchone()[0], 3)
        self.store.delete(a["id"])
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memory_reinforcement").fetchone()[0], 0)

    def test_dedupe_candidates_is_read_only(self):
        self.store.capture("the build uses cmake and ninja on linux ci")
        self.store.capture("the build uses cmake and ninja on linux ci runners")
        before = self.store.export()
        report = self.store.dedupe_candidates()
        self.assertEqual(before, self.store.export())
        self.assertIn("note", report)


class PagingTests(Base):
    def test_search_reports_when_scan_cap_hides_eligible_results(self):
        self.store.capture("deploy oldest match")
        for i in range(4):
            self.store.capture(f"other note {i}")
        with patch("runtime.memory_paging._MAX_SCAN", 3):
            page = self.store.recall_page("deploy", limit=10)
        self.assertEqual(page["results"], [])
        self.assertTrue(page["scan_truncated"])

    def test_legacy_database_without_generation_tracking_invalidates_cursor(self):
        for i in range(5):
            self.store.capture(f"deploy legacy {i}")
        with self.store._connect(write=True) as db:  # simulate a pre-generation database
            for event in ("INSERT", "UPDATE", "DELETE"):
                db.execute(f"DROP TRIGGER IF EXISTS memory_generation_{event.lower()}")
            db.execute("DELETE FROM memory_meta WHERE key='generation'")
        legacy = MemoryStore(str(self.root / "ws"), self.env)  # reopen: migration restores tracking
        first = legacy.recall_page("deploy", limit=2)
        self.assertIsNotNone(first["next_cursor"])
        legacy.capture("deploy added after first page")
        stale = legacy.recall_page("deploy", limit=2, cursor=first["next_cursor"])
        self.assertEqual((stale["status"], stale["reason"]), ("restart_required", "snapshot_changed"))

    def test_cursor_shape_is_validated_and_byte_budget_includes_json_escaping(self):
        from runtime.memory_paging import _decode, _encode
        for i in range(3):
            self.store.capture(f"deploy {i} " + "\u754c" * 100)
        first = self.store.recall_page("deploy", limit=1)
        cursor = _decode(first["next_cursor"])
        cursor["k"] = [None]
        invalid = self.store.recall_page("deploy", cursor=_encode(cursor))
        self.assertEqual(invalid["status"], "restart_required")
        small = self.store.recall_page("deploy", max_bytes=100)
        self.assertEqual(small["status"], "budget_too_small")
        self.assertIsNone(small["next_cursor"])
        page = self.store.recall_page("deploy", max_bytes=700)
        self.assertEqual(page["status"], "ok")
        self.assertLessEqual(len(json.dumps(page, ensure_ascii=True, indent=2).encode()), 700)
        self.assertTrue(page["truncated_hit"])
        self.assertIsNotNone(page["next_cursor"])

    def test_cursor_walks_without_skips_or_duplicates_and_invalidates(self):
        ids = {self.store.capture(f"deploy note {i}")["id"] for i in range(7)}
        seen, cursor = [], None
        while True:
            page = self.store.recall_page("deploy", limit=3, cursor=cursor)
            self.assertEqual(page["status"], "ok")
            seen += [r["id"] for r in page["results"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(sorted(seen), sorted(ids))
        self.assertEqual(len(seen), len(set(seen)))
        first = self.store.recall_page("deploy", limit=3)
        self.store.capture("deploy newcomer")
        stale = self.store.recall_page("deploy", limit=3, cursor=first["next_cursor"])
        self.assertEqual((stale["status"], stale["reason"]), ("restart_required", "snapshot_changed"))
        self.assertEqual(self.store.recall_page("other", cursor=first["next_cursor"])["status"], "restart_required")
        self.assertEqual(self.store.recall_page("deploy", cursor="garbage")["status"], "restart_required")

    def test_byte_budget_and_oversized_hit(self):
        for i in range(6):
            self.store.capture(f"deploy {i} " + "é" * 200)
        page = self.store.recall_page("deploy", limit=50, max_bytes=1_100)
        self.assertLess(len(page["results"]), 6)
        self.assertIsNotNone(page["next_cursor"])
        tiny = self.store.recall_page("deploy", limit=5, max_bytes=500)
        self.assertTrue(tiny["truncated_hit"])
        self.assertEqual(len(tiny["results"]), 1)
        self.assertIsNotNone(tiny["next_cursor"])  # still advances


class VectorTests(Base):
    def test_hybrid_isolation_bounds_deletion_and_fallback(self):
        scorer = HashedNgramScorer()
        a = self.store.capture("database backups run nightly")
        self.other.capture("database backups of the other workspace")
        self.assertEqual(hybrid_recall(self.store, "database backups", scorer)[0]["retrieval"]["fallback_reason"],
                         "vector index no_index")
        self.assertTrue(build_index(self.store, scorer)["ok"])
        res = hybrid_recall(self.store, "database backup", scorer, limit=100)
        self.assertEqual([r["id"] for r in res], [a["id"]])
        self.assertEqual(res[0]["retrieval"]["mode"], "hybrid")
        self.assertEqual(hybrid_recall(self.store, "database", None)[0]["retrieval"]["fallback_reason"],
                         "no scorer configured")
        self.store.delete(a["id"])
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0], 0)

    def test_edit_makes_vector_stale_not_trusted(self):
        scorer = HashedNgramScorer()
        a = self.store.capture("alpha beta gamma")
        build_index(self.store, scorer)
        self.store.edit(a["id"], "completely different delta text")
        res = hybrid_recall(self.store, "alpha beta", scorer)
        self.assertTrue(all(r["retrieval"]["vector"] == 0 for r in res))

    def test_drift_canary_and_safe_rebuild(self):
        self.store.capture("memory about cats")
        scorer = HashedNgramScorer(dimensions=64)
        self.assertEqual(check_drift(self.store, scorer)["status"], "no_index")
        build_index(self.store, scorer)
        self.assertEqual(check_drift(self.store, scorer)["status"], "ok")
        changed_dims = check_drift(self.store, HashedNgramScorer(dimensions=32))
        self.assertEqual((changed_dims["status"], changed_dims["changed_fields"]), ("incompatible", ["dimensions"]))
        self.assertEqual(check_drift(self.store, HashedNgramScorer(version="2"))["status"], "incompatible")

        class Silent(HashedNgramScorer):  # same identity, different embeddings
            def embed(self, texts):
                return [list(reversed(v)) for v in super().embed(texts)]
        drifted = check_drift(self.store, Silent())
        self.assertEqual(drifted["status"], "drifted")
        res = hybrid_recall(self.store, "cats", Silent())
        self.assertEqual(res[0]["retrieval"]["mode"], "lexical")

        class Boom(HashedNgramScorer):
            calls = 0
            def embed(self, texts):
                Boom.calls += 1
                if Boom.calls > 1:
                    raise RuntimeError("interrupted")
                return super().embed(texts)
        before = check_drift(self.store, scorer)
        self.assertFalse(build_index(self.store, Boom())["ok"])
        self.assertEqual(check_drift(self.store, scorer), before)  # old index intact
        self.assertTrue(build_index(self.store, Silent())["ok"])
        self.assertEqual(check_drift(self.store, Silent())["status"], "ok")


class EvaluationHarnessTests(unittest.TestCase):
    def test_harnesses_run_and_report_honestly(self):
        dec = memory_eval.evaluate_expansion_decisions()["cases"][0]
        self.assertLess(dec["estimate_guided"]["tokens"], dec["open_all"]["tokens"])
        self.assertEqual(memory_eval.evaluate_multilingual()["recall"], 1.0)
        tl = memory_eval.evaluate_timeline_scoping()
        self.assertGreater(tl["same_session"]["precision"], tl["workspace_wide"]["precision"])
        self.assertEqual(memory_eval.evaluate_conflict_detection()["recall"], 1.0)
        rk = memory_eval.evaluate_ranked_vs_recency()
        self.assertGreater(rk["prompt_ranked_hit_rate"], rk["recency_hit_rate"])
        hy = memory_eval.evaluate_hybrid()
        self.assertIn("caveat", hy)

    def test_fts_parity_measurement_reports_false_negatives(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "w").mkdir()
            store = MemoryStore(str(root / "w"), {"TERSER_HOME": str(root / "s")})
            store.capture("Straße number")
            store.capture("snake_case_name here")
            report = memory_eval.measure_fts_parity(store, ["strasse", "snake_case_name", "number"])
            by = {q["query"]: q for q in report["queries"]}
            self.assertEqual(by["strasse"]["accepted"], 1)
            self.assertIn("fts_available", by["number"])
            if by["strasse"]["fts_available"]:
                self.assertEqual(len(by["strasse"]["fts_missed"]), 1)  # sharp-s: FTS cannot be the filter
                self.assertGreaterEqual(report["fts_false_negatives"], 1)

    def test_fts_parity_measurement_does_not_limit_reference_matches(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "w").mkdir()
            store = MemoryStore(str(root / "w"), {"TERSER_HOME": str(root / "s")})
            for index in range(55):
                store.capture(f"Straße reference {index}")
            query = memory_eval.measure_fts_parity(store, ["strasse"])["queries"][0]
            self.assertEqual(query["accepted"], 55)
            self.assertEqual(query["rows_scanned"], 55)
            if query["fts_available"]:
                self.assertEqual(len(query["fts_missed"]), 55)


if __name__ == "__main__":
    unittest.main()
