"""Parity tests: Rust `terser-fast kernel` vs the pure-Python reference in runtime.native_kernels."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from runtime import native_kernels as nk  # noqa: E402

LOG = "\n".join(
    ["2024-01-02T10:00:00Z INFO req 12345 id=550e8400-e29b-41d4-a716-446655440000 /srv/app/x.py ok",
     "2024-01-02T10:00:01Z INFO req 99999 id=550e8400-e29b-41d4-a716-446655441111 /srv/app/y.py ok",
     "ERROR boom 0xdeadbeef", "plain line", "ERROR boom 0xdeadbeef",
     "2024-01-02T10:00:02Z INFO req 11111 id=550e8400-e29b-41d4-a716-446655442222 /srv/app/z.py ok", "", "tail"]
)
MULTI = "héllo wörld\n日本語のテキスト\n" + "😀" * 40 + "\nend"
NESTED = json.dumps({"a": [{"b": 1, "c": [1, 2, {"d": None}]}], "k" * 3: {"x": {"y": {"z": [True]}}},
                     "é\n": "s", **{"key%d" % i: i for i in range(12)}}, ensure_ascii=False)
CRIT = "exit code 3 status=500 sha deadbeef1 v1.2.3 10.0.0.1 took 12ms 99% rate=1.5. a=b,c n -42\nx=été"


def rust_ok() -> bool:
    return nk._binary() is not None


class PythonFallback(unittest.TestCase):
    def test_split_identifier(self):
        self.assertEqual(nk.split_identifier("parseHTTPResponse2Fast_x"),
                         ["parse", "http", "response", "2", "fast", "x"])
        self.assertEqual(nk.split_identifier("caféÜber"), ["café", "über"])

    def test_bm25(self):
        s = nk.rank_bm25(["a"], [["a", "b"], ["c"]])
        self.assertGreater(s[0], s[1])
        self.assertEqual(nk.rank_bm25(["a"], []), [])

    def test_dedupe_never_merges_signals(self):
        out, st = nk._py_dedupe_log_lines(LOG, 2, None)
        self.assertEqual(out.count("ERROR boom"), 2)
        self.assertIn("[x3, last seen line 6]", out)
        self.assertTrue(st["lossy"])

    def test_chunks_lossless(self):
        for ml, mb in ((2, 8), (1, 1), (100, 10000)):
            ch = nk._py_chunk_by_bytes(MULTI, ml, mb)
            self.assertEqual("".join(c["text"] for c in ch), MULTI)
            raw = MULTI.encode()
            for c in ch:
                self.assertEqual(raw[c["byte_start"]:c["byte_end"]].decode(), c["text"])

    def test_filter_guards(self):
        spec = {"short_circuit": [{"match": "^ok", "message": "fine"}]}
        self.assertEqual(nk._py_apply_filter_pipeline("ok", spec, 0)[0], "fine")
        self.assertEqual(nk._py_apply_filter_pipeline("ok", spec, 1)[0], "ok")
        self.assertEqual(nk._py_apply_filter_pipeline("ok", spec, None)[0], "ok")
        self.assertEqual(nk._py_apply_filter_pipeline("ok\nError x", spec, 0)[0], "ok\nError x")
        spec["short_circuit"][0]["unless"] = ["warn"]
        self.assertEqual(nk._py_apply_filter_pipeline("ok\nsome warn", spec, 0)[0] != "fine", True)

    def test_bad_regex_and_redos(self):
        out, info = nk._py_apply_filter_pipeline("x", {"replace": [{"pattern": "(?=x)", "replacement": "y"}]}, 0)
        self.assertEqual(out, "x")
        self.assertEqual(info["bad_regex"], ["(?=x)"])
        rx = nk.SafeRegex("^(a+)+$")
        self.assertFalse(rx.search("a" * 500 + "b") is not None)

    def test_json_view_and_none(self):
        self.assertIsNone(nk.json_structure_view("not json"))
        self.assertIsNone(nk.json_structure_view("3"))
        self.assertIsNone(nk.json_structure_view("[NaN]"))
        self.assertIn("more keys", nk._py_json_structure_view(NESTED, 6, 8))

    def test_verify(self):
        r = nk._py_verify("status=500 abc1234 n 42", "status=500", None)
        self.assertFalse(r["ok"])
        r = nk._py_verify("status=500 abc1234", "status=500 [archive:x]", "archive:x")
        self.assertTrue(r["ok"])

    def test_sha(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "f.txt")
            p.write_bytes(b"abc")
            res = nk.sha256_files([str(p), str(Path(d, "missing"))])
            self.assertEqual(res[0], "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
            self.assertIsNone(res[1])


@unittest.skipUnless(rust_ok(), "terser-fast kernel binary unavailable")
class RustParity(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("TERSER_NATIVE_KERNELS")
        os.environ["TERSER_NATIVE_KERNELS"] = "force"

    def tearDown(self):
        if self._old is None:
            os.environ.pop("TERSER_NATIVE_KERNELS", None)
        else:
            os.environ["TERSER_NATIVE_KERNELS"] = self._old

    def rust(self, kernel, **args):
        return nk._rust(kernel, args, 10 ** 9)

    def test_split_identifier(self):
        for s in ("parseHTTPResponse2Fast_x", "caféÜber", "日本語Name", "a1B2", "__x__", "XMLHttpRequest", ""):
            self.assertEqual(self.rust("split_identifier", name=s), nk._py_split_identifier(s), s)

    def test_bm25(self):
        docs = [["a", "b", "a"], ["c"], [], ["a", "é"]]
        r = self.rust("rank_bm25", query_tokens=["a", "é", "a"], docs=docs, k1=1.2, b=0.75)
        p = nk._py_rank_bm25(["a", "é", "a"], docs, 1.2, 0.75)
        for x, y in zip(r, p):
            self.assertAlmostEqual(x, y, places=9)

    def test_dedupe(self):
        for text, pp in ((LOG, None), (LOG, "plain"), (LOG, "(bad"), ("a\n" * 5, None), (MULTI, None)):
            r = self.rust("dedupe_log_lines", text=text, min_repeats=2, protect_pattern=pp)
            self.assertEqual((r[0], r[1]), nk._py_dedupe_log_lines(text, 2, pp))

    def test_chunks(self):
        for text in (MULTI, "", "\n", "x" * 1000, "a\nb\nc\n", "j" * 50 + "\n" + "k"):
            for ml, mb in ((2, 8), (1, 1), (3, 5), (100, 10000)):
                self.assertEqual(self.rust("chunk_by_bytes", text=text, max_lines=ml, max_bytes=mb),
                                 nk._py_chunk_by_bytes(text, ml, mb), (text[:10], ml, mb))

    def test_filter(self):
        text = "a   b\n" + "x" * 5000 + "\n" + "\n".join("line %d" % i for i in range(40)) + "\nERROR keep me\n" + "z\n" * 30
        specs = [
            {"replace": [{"pattern": r"\s+", "replacement": " "}, {"pattern": "(?i)LINE (\\d+)?", "replacement": "L"},
                         {"pattern": "[", "replacement": ""}], "head_lines": 3, "tail_lines": 2, "max_line_chars": 20},
            {"max_lines": 5, "on_empty": "empty"},
            {"short_circuit": [{"match": "^a", "message": "m", "unless": ["nomatch"]}]},
            {"replace": [{"pattern": "(a+)+$", "replacement": "!"}, {"pattern": "(?:x|xy)*?y", "replacement": "Q"}]},
            {"replace": [{"pattern": "", "replacement": "-"}]},
            {"replace": [{"pattern": r"\bline\b", "replacement": "Ln"}], "on_empty": "e"},
        ]
        for spec in specs:
            for code in (0, 1, None):
                r = self.rust("apply_filter_pipeline", text=text, spec=spec, exit_code=code)
                self.assertEqual((r[0], r[1]), nk._py_apply_filter_pipeline(text, spec, code), (spec, code))
        r = self.rust("apply_filter_pipeline", text="ok", spec={"short_circuit": [{"match": "^ok", "message": "m"}]}, exit_code=1)
        self.assertEqual(r[0], "ok")

    def test_json_view(self):
        deep = "[" * 150 + "1" + "]" * 150
        too_deep = "[" * 250 + "1" + "]" * 250
        for text in (NESTED, deep, too_deep, "[]", "{}", "[1,2", '{"a":1,}', "3", '{"a":"\\u00e9\\ud83d\\ude00"}',
                     '[1.5e3, -0, 01]', "[NaN]", "  [ {\"a\" : null} ]  ", '{"a":1,"a":2}'):
            for md, mi in ((6, 8), (1, 2), (0, 1)):
                self.assertEqual(self.rust("json_structure_view", text=text, max_depth=md, max_items=mi),
                                 nk._py_json_structure_view(text, md, mi), (text[:30], md, mi))

    def test_critical_and_verify(self):
        self.assertEqual(self.rust("critical_tokens", text=CRIT), nk._scan_critical(CRIT))
        for comp, ref in (("status=500 12ms", None), (CRIT, None), ("zzz [arch:1]", "arch:1"), ("", None)):
            self.assertEqual(self.rust("verify_tokens_survive", original=CRIT, compressed=comp, archive_ref=ref),
                             nk._py_verify(CRIT, comp, ref))

    def test_sha256(self):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for i in range(9):
                p = Path(d, "f%d.bin" % i)
                p.write_bytes(os.urandom(1000 * i) if i else b"")
                paths.append(str(p))
            paths += [str(Path(d, "nope")), d]
            self.assertEqual(self.rust("sha256_files", paths=paths), [nk._py_sha256_one(p) for p in paths])

    def test_public_api_uses_rust_when_forced(self):
        nk.dedupe_log_lines(LOG)
        self.assertEqual(nk.last_backend("dedupe_log_lines"), "rust")
        os.environ["TERSER_NATIVE_KERNELS"] = "0"
        nk.dedupe_log_lines(LOG)
        self.assertEqual(nk.last_backend("dedupe_log_lines"), "python")


if __name__ == "__main__":
    unittest.main()
