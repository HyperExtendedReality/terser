"""Resumable ingestion, fact lifecycle, conflict handling and explainable recall."""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.memory import MemoryStore
from runtime.memory_facts import (detect_conflicts, explain_record, fact_status, observe,
                                  resolve_conflict, retract_observation, unresolve)
from runtime.memory_ingest import checkpoint, ingest_batch, ingest_stream

DAY = 86_400_000_000_000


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


class IngestTests(Base):
    def test_sourced_ingest_extracts_advisory_dependencies_transactionally(self):
        events = [{"event_id": "a", "text": "Deploy requires approval", "evidence": "rules.md"},
                  {"event_id": "b", "text": "Publish requires testing"}]
        ingest_batch(self.store, "s", events)
        result = self.store.governing_claims(["deploy"], depth=1)
        self.assertEqual(result["dependencies"][0]["dependency"], "approval")
        self.assertEqual(result["authorization"], "unknown")
        self.assertEqual(self.store.governing_claims(["publish"], depth=1)["dependencies"], [])
        self.assertEqual(self.other.governing_claims(["deploy"], depth=1)["dependencies"], [])
        mid = result["dependencies"][0]["memory_id"]
        self.store.delete(mid)
        ingest_batch(self.store, "s", events)
        self.assertEqual(self.store.governing_claims(["deploy"], depth=1)["dependencies"], [])

    def events(self, n, start=0):
        return [{"event_id": f"e{i}", "text": "same text"} for i in range(start, start + n)]

    def test_replay_dedupes_but_identical_distinct_events_are_kept(self):
        first = ingest_batch(self.store, "s", self.events(3), position="2")
        self.assertEqual(first["stored"], 3)  # identical text, distinct events: all kept
        again = ingest_batch(self.store, "s", self.events(3), position="2")
        self.assertEqual((again["stored"], again["replayed"]), (0, 3))
        self.assertEqual(len(self.store.export()), 3)
        self.assertEqual(ingest_batch(self.other, "s", self.events(1))["stored"], 1)  # workspace-scoped
        self.assertEqual(ingest_batch(self.store, "t", self.events(1))["stored"], 1)  # stream-scoped

    def test_concurrent_workers_replaying_same_events_store_each_exactly_once(self):
        import threading
        errors, results = [], []

        def worker():
            try:
                store = MemoryStore(str(self.root / "ws"), self.env)
                for _ in range(3):
                    results.append(ingest_batch(store, "s", self.events(6), position="5"))
            except Exception as exc:  # pragma: no cover - failure path asserted below
                errors.append(repr(exc))
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.store.export()), 6)
        self.assertEqual(sum(r["stored"] for r in results), 6)
        self.assertEqual(self.other.export(), [])

    def test_redaction_survives_replay(self):
        secret = "sk-" + "a" * 30
        ingest_batch(self.store, "s", [{"event_id": "x1", "text": f"token {secret} used"}])
        ingest_batch(self.store, "s", [{"event_id": "x1", "text": f"token {secret} used"}])
        for row in self.store.export():
            self.assertNotIn(secret, str(row))

    def test_deleted_events_are_not_resurrected_by_replay(self):
        ingest_batch(self.store, "s", self.events(2))
        victim = self.store.export()[0]
        self.store.delete(victim["id"])
        result = ingest_batch(self.store, "s", self.events(2))
        self.assertEqual((result["forgotten"], result["replayed"], result["stored"]), (1, 1, 0))

    def test_crash_mid_batch_commits_neither_events_nor_checkpoint(self):
        original = self.store._insert
        calls = {"n": 0}
        def flaky(db, p):
            calls["n"] += 1
            if calls["n"] == 3:
                raise sqlite3.OperationalError("simulated crash")
            return original(db, p)
        self.store._insert = flaky
        with self.assertRaises(sqlite3.OperationalError):
            ingest_batch(self.store, "s", self.events(5), position="4")
        self.store._insert = original
        self.assertEqual(self.store.export(), [])
        self.assertEqual(checkpoint(self.store, "s")["status"], "missing")
        self.assertEqual(ingest_batch(self.store, "s", self.events(5), position="4")["stored"], 5)

    def test_stream_resumes_from_checkpoint_and_survives_corruption(self):
        items = [(i, {"event_id": f"e{i}", "text": f"t{i}"}) for i in range(10)]
        def crashing():
            for i, e in items:
                if i == 7:
                    raise RuntimeError("crash between batches")
                yield i, e
        with self.assertRaises(RuntimeError):
            ingest_stream(self.store, "s", crashing(), batch_size=3)
        self.assertEqual(checkpoint(self.store, "s")["position"], "5")
        done = ingest_stream(self.store, "s", iter(items), batch_size=3)
        self.assertEqual((done["resumed_from"], done["stored"]), (5, 4))
        self.assertEqual(len(self.store.export()), 10)  # no dups, no skips
        with self.store._connect(write=True) as db:
            db.execute("UPDATE memory_checkpoints SET position='2'")  # digest now mismatches
        self.assertEqual(checkpoint(self.store, "s")["status"], "corrupt")
        replay = ingest_stream(self.store, "s", iter(items))
        self.assertEqual((replay["stored"], replay["replayed"], replay["checkpoint"]), (0, 10, "corrupt"))

    def test_invalid_events_are_reported_not_silently_skipped(self):
        res = ingest_batch(self.store, "s", [{"event_id": "a", "text": "<private>x</private>"},
                                             {"text": "no id"}, {"event_id": "b", "text": "ok"}], position="2")
        self.assertEqual((res["stored"], len(res["rejected"])), (1, 2))


class FactTests(Base):
    def test_independent_evidence_decay_and_no_double_counting(self):
        rec = self.store.capture("tests run with pytest -q", source_revision="rev1")
        now = time.time_ns()
        for _ in range(5):  # same source repeated: counts once
            observe(self.store, rec["id"], independence_key="session-1", observed_at_ns=now)
        s = fact_status(self.store, rec["id"], now_ns=now)
        self.assertEqual((s["independent_confirmations"], s["status"]), (1, "unverified"))
        observe(self.store, rec["id"], independence_key="Session-2", observed_at_ns=now)
        self.assertEqual(fact_status(self.store, rec["id"], now_ns=now)["status"], "established")
        later = fact_status(self.store, rec["id"], now_ns=now + 300 * DAY)
        self.assertLess(later["confidence"], 0.1)
        self.assertEqual(fact_status(self.store, rec["id"], now_ns=now, current_revision="rev2")["status"], "stale")
        observe(self.store, rec["id"], independence_key="poison", polarity="contradict", observed_at_ns=now)
        self.assertEqual(fact_status(self.store, rec["id"], now_ns=now)["status"], "disputed")  # one poison != flip
        for k in ("c2", "c3"):
            observe(self.store, rec["id"], independence_key=k, polarity="contradict", observed_at_ns=now)
        self.assertEqual(fact_status(self.store, rec["id"], now_ns=now)["status"], "contradicted")
        self.assertTrue(retract_observation(self.store, rec["id"], "poison"))
        self.assertFalse(observe(self.other, rec["id"], independence_key="x"))  # workspace isolation
        self.store.delete(rec["id"])
        self.assertIsNone(fact_status(self.store, rec["id"]))

    def test_conflict_detection_resolution_is_reversible_and_explainable(self):
        a = self.store.capture("API port is 8080")
        b = self.store.capture("API port is 9090")
        self.store.set_claim(a["id"], "port", "8080")
        self.store.set_claim(b["id"], "port", "9090")
        self.store.add_provenance(a["id"], "file", "config.yml", source_revision="r1")
        found = detect_conflicts(self.store)
        self.assertEqual({tuple(c["ids"]) for c in found}, {tuple(sorted([a["id"], b["id"]]))})
        self.assertEqual(found[0]["confidence"], "heuristic")
        rids = resolve_conflict(self.store, "port", b["id"], reason="newer")
        self.assertEqual(self.store.conflicts("port"), [])
        self.assertEqual([r["id"] for r in self.store.recall("port")], [b["id"]])
        self.assertEqual(len(self.store.recall("port", include_superseded=True)), 2)
        info = explain_record(self.store, a["id"])
        self.assertEqual(info["superseded_by"], b["id"])
        self.assertEqual(info["provenance"][-1]["source_revision"], "r1")
        self.assertTrue(unresolve(self.store, rids[0]))
        self.assertEqual(len(self.store.conflicts("port")), 2)
        self.assertFalse(unresolve(self.store, rids[0]))
        # deleting the superseder never hides evidence forever
        resolve_conflict(self.store, "port", b["id"])
        self.store.delete(b["id"])
        self.assertEqual([r["id"] for r in self.store.recall("port")], [a["id"]])
        with self.assertRaises(ValueError):
            resolve_conflict(self.store, "port", "missing")


if __name__ == "__main__":
    unittest.main()
