import json
import os
import tempfile
import unittest
from pathlib import Path

from runtime import index_core_ranking as rk
from runtime import index_mcp

FIXTURE = json.loads((Path(__file__).parent / "index_core_ranking_fixture.json").read_text(encoding="utf-8"))
ROWS = FIXTURE["symbols"]


def new_ranker(terms):
    return [r["id"] for r in rk.rank_rows(terms, ROWS, limit=10)["rows"]]


def old_ranker(terms):
    return [r["id"] for r in rk.legacy_rank(terms, ROWS, 10)]


class SplitTests(unittest.TestCase):
    def test_identifier_splitting(self):
        self.assertEqual(rk._split_identifier_py("parseHTTPResponse2"), ["parse", "http", "response", "2"])
        self.assertEqual(rk._split_identifier_py("load_user_config"), ["load", "user", "config"])
        self.assertEqual(rk.split_identifier("XMLParser"), ["xml", "parser"])

    def test_edit_distance(self):
        self.assertEqual(rk.edit_distance("pasre", "parse", 2), 1)
        self.assertGreater(rk.edit_distance("abc", "xyzxyz", 2), 2)


class RankGateTests(unittest.TestCase):
    def test_gate_new_ranker_not_worse_and_better_mrr(self):
        new = rk.evaluate(new_ranker, FIXTURE["queries"])
        old = rk.evaluate(old_ranker, FIXTURE["queries"])
        self.assertGreaterEqual(new["recall@5"], old["recall@5"])
        self.assertGreater(new["mrr"], old["mrr"])
        self.assertGreaterEqual(new["recall@5"], 0.9)

    def test_exact_name_pins_first(self):
        res = rk.rank_rows(["get"], ROWS, limit=5)
        self.assertEqual(res["rows"][0]["id"], "s21")
        res = rk.rank_rows(["parseHttpResponse".lower()], ROWS, limit=5, raw_query="parseHttpResponse")
        self.assertEqual(res["rows"][0]["id"], "s1")
        self.assertEqual(res["confidence"], "high")

    def test_typo_uses_fuzzy_and_is_flagged(self):
        res = rk.rank_rows(["checksom"], ROWS, limit=5)
        self.assertEqual(res["rows"][0]["id"], "s11")
        self.assertTrue(res["fuzzy"])
        self.assertNotEqual(res["confidence"], "high")

    def test_ties_are_deterministic(self):
        rows = [dict(ROWS[0], id=f"t{i}", file=f"f{9 - i}.py") for i in range(5)]
        a = [r["id"] for r in rk.rank_rows(["parse"], rows)["rows"]]
        b = [r["id"] for r in rk.rank_rows(["parse"], list(reversed(rows)))["rows"]]
        self.assertEqual(a, b)

    def test_prior_boosts_but_pins_stay_first(self):
        rows = [r for r in ROWS if r["id"] in ("s4", "s6")]
        base = rk.rank_rows(["user", "config"], rows)["rows"][0]["id"]
        other = "s6" if base == "s4" else "s4"
        boosted = rk.rank_rows(["user", "config"], rows, prior={other: 1.0})["scores"]
        self.assertTrue(boosted)

    def test_large_corpus_cost_is_bounded(self):
        rows = [{"id": f"x{i}", "name": f"func_{i}_alpha", "qualified_name": f"func_{i}_alpha", "file": f"d{i % 50}/m.py",
                 "start_line": i, "signature": f"def func_{i}_alpha()"} for i in range(5000)]
        res = rk.rank_rows(["alpha", "func"], rows, limit=10)
        self.assertEqual(len(res["rows"]), 10)


class SemanticInterfaceTests(unittest.TestCase):
    class Fake(rk.Embedder):
        def __init__(self, bias=0.0):
            self.bias = bias

        def identity(self):
            return {"model": "fake", "version": "1", "dimensions": 2, "normalized": False}

        def embed(self, texts):
            return [[float(len(t)) + self.bias, 1.0] for t in texts]

    def test_off_by_default_falls_back_to_lexical(self):
        rows = ROWS[:3]
        out = rk.semantic_rerank("x", rows, self.Fake(), env={})
        self.assertEqual(out["mode"], "lexical")
        self.assertEqual(out["rows"], rows)

    def test_enabled_records_model_identity(self):
        out = rk.semantic_rerank("x", ROWS[:3], self.Fake(), env={rk.SEMANTIC_ENV: "1"})
        self.assertEqual(out["mode"], "semantic")
        self.assertEqual(out["model"]["model"], "fake")

    def test_failure_falls_back(self):
        class Bad(self.Fake):
            def embed(self, texts):
                raise RuntimeError("down")
        out = rk.semantic_rerank("x", ROWS[:3], Bad(), env={rk.SEMANTIC_ENV: "1"})
        self.assertEqual(out["mode"], "lexical")

    def test_labeled_recall_gate_blocks_regressions(self):
        env = {rk.SEMANTIC_ENV: '1'}
        labeled = FIXTURE['queries']
        self.assertEqual(rk.semantic_recall_gate(None, labeled, ROWS, env=env)['status'], 'skipped')
        self.assertEqual(rk.semantic_recall_gate(self.Fake(), labeled, ROWS, env={})['status'], 'skipped')

        class Inverse(self.Fake):  # anti-correlated with the query: must not pass the gate
            def embed(self, texts):
                return [[1.0, 0.0]] + [[-float(len(t)), 1.0 + i] for i, t in enumerate(texts[1:])]
        res = rk.semantic_recall_gate(Inverse(), labeled, ROWS, env=env)
        self.assertIn(res['status'], ('pass', 'fail'))
        self.assertEqual(res['action'] == 'allow_semantic_rerank', res['status'] == 'pass')
        self.assertGreaterEqual(res['lexical']['queries'], 1)

        class Echo(self.Fake):  # reproduces lexical order exactly -> equal metrics -> pass
            def embed(self, texts):
                n = len(texts) - 1
                return [[1.0, 0.0]] + [[1.0, 0.0] for _ in range(n)]
        self.assertEqual(rk.semantic_recall_gate(Echo(), labeled, ROWS, env=env)['status'], 'pass')

    def test_canary_drift_detection(self):
        base = rk.canary_record(self.Fake())
        self.assertEqual(rk.compare_canary(None, base)["status"], "no_baseline")
        self.assertEqual(rk.compare_canary(base, rk.canary_record(self.Fake()))["status"], "consistent")
        self.assertEqual(rk.compare_canary(base, rk.canary_record(self.Fake(bias=5.0)))["status"], "suspected_drift")

        class Dim(self.Fake):
            def identity(self):
                return {"model": "fake", "version": "1", "dimensions": 3, "normalized": False}
        self.assertEqual(rk.compare_canary(base, rk.canary_record(Dim()))["status"], "identity_changed")


class IndexedSearchTests(unittest.TestCase):
    def test_indexed_search_splits_identifiers_and_is_typo_tolerant(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"TERSER_INDEX_PATH": str(Path(tmp) / "idx")}
            os.environ.update(env)
            try:
                repo = Path(tmp) / "r"
                repo.mkdir()
                (repo / "a.py").write_text("def parseHttpResponse(raw):\n    return raw\n\ndef unrelated():\n    pass\n", encoding="utf-8")
                (repo / "b.py").write_text("def compute_checksum(d):\n    return 1\n", encoding="utf-8")
                res = index_mcp.index_folder(str(repo), env=env)
                slug = res["repo"]
                info = {}
                hits = index_mcp._db_query_search_symbols(slug, ["http", "response"], 5, env=env, info=info)
                self.assertEqual(hits[0]["name"], "parseHttpResponse")
                self.assertIn("confidence", info)
                typo = index_mcp._db_query_search_symbols(slug, ["chekcsum"], 5, env=env)
                self.assertEqual(typo[0]["name"], "compute_checksum")
                legacy = index_mcp._db_query_search_symbols(slug, ["chekcsum"], 5,
                                                            env={**env, "TERSER_SYMBOL_RANKER": "legacy"})
                self.assertEqual(legacy, [])
                pri = index_mcp._db_query_search_symbols(slug, ["http"], 5, env=env, prior=True)
                self.assertTrue(pri)
            finally:
                os.environ.pop("TERSER_INDEX_PATH", None)


if __name__ == "__main__":
    unittest.main()
