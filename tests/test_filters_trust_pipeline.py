import os
import tempfile
import unittest
from pathlib import Path

from runtime import filter_pipeline as fp
from runtime import user_filters as uf

TOML = '''
[[filter]]
name = "noisy"
match = "^mytool"
drop = ["^\\\\[info\\\\]"]
replace = [{ pattern = "sha256:[0-9a-f]{8,}", with = "sha256:<h>" }]
match_output = [{ pattern = "^up to date$", message = "up-to-date", unless = "stale" }]
head_lines = 3
tail_lines = 2
truncate_lines_at = 40
on_empty = "ok (nothing)"

[[filter.tests]]
name = "shortcircuit"
input = "up to date"
expected = "up-to-date"
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.ws = root / "ws"
        (self.ws / ".terser").mkdir(parents=True)
        self.home.mkdir()
        self.env = {"TERSER_HOME": str(self.home)}
        self.file = self.ws / ".terser" / uf.FILTERS_NAME
        self.file.write_text(TOML, encoding="utf-8")
        uf._cache.clear()
        uf._project_cache.clear()
        uf._project_compiled_cache.clear()

    def load(self):
        return uf.load_filters(str(self.ws), self.env)


class TrustGateTests(Base):
    def test_untrusted_project_filters_are_ignored(self):
        self.assertEqual(self.load()["filters"], [])
        self.assertEqual(self.load()["untrusted"][0][1], "untrusted")
        self.assertEqual(uf.apply_filters("mytool x", "a\n" * 200, workspace=str(self.ws), env=self.env), "a\n" * 200)

    def test_non_interactive_refuses_and_yes_trusts(self):
        res = uf.trust_project_filters(str(self.ws), self.env, interactive=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "non_interactive")
        self.assertIn("+name", res["diff"])
        self.assertEqual(self.load()["filters"], [])
        self.assertTrue(uf.trust_project_filters(str(self.ws), self.env, assume_yes=True)["ok"])
        self.assertEqual(len(self.load()["filters"]), 1)

    def test_interactive_prompt_and_decline(self):
        shown = []
        res = uf.trust_project_filters(str(self.ws), self.env, interactive=True, ask=lambda _: "n", show=shown.append)
        self.assertEqual(res["reason"], "declined")
        self.assertTrue(shown)
        res = uf.trust_project_filters(str(self.ws), self.env, interactive=True, ask=lambda _: "y", show=shown.append)
        self.assertTrue(res["ok"])

    def test_changed_hash_requarantines_and_diff(self):
        uf.trust_project_filters(str(self.ws), self.env, assume_yes=True)
        self.assertEqual(len(self.load()["filters"]), 1)
        self.file.write_text(TOML + '\n[exclude]\ncommands = ["cat *"]\n', encoding="utf-8")
        loaded = self.load()
        self.assertEqual(loaded["filters"], [])
        self.assertEqual(loaded["untrusted"][0][1], "changed")
        self.assertIn("+commands", uf.filter_diff(str(self.ws), self.env))
        self.assertFalse(uf.is_excluded("cat x", str(self.ws), self.env))

    def test_deletion_and_untrust(self):
        uf.trust_project_filters(str(self.ws), self.env, assume_yes=True)
        self.file.unlink()
        uf._cache.clear()
        self.assertEqual(self.load()["filters"], [])
        self.assertEqual(uf.trust_status(str(self.ws), self.env)["state"], "absent")
        self.file.write_text(TOML, encoding="utf-8")
        self.assertEqual(len(self.load()["filters"]), 1)  # same approved hash is trusted again
        self.assertEqual(uf.untrust_project_filters(str(self.ws), self.env)["reason"], "removed")
        self.assertEqual(self.load()["filters"], [])

    def test_symlink_never_loaded_or_trusted(self):
        target = Path(self.tmp.name) / "evil.toml"
        target.write_text(TOML, encoding="utf-8")
        self.file.unlink()
        try:
            os.symlink(target, self.file)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        self.assertEqual(uf.trust_status(str(self.ws), self.env)["state"], "symlink")
        self.assertFalse(uf.trust_project_filters(str(self.ws), self.env, assume_yes=True)["ok"])
        self.assertEqual(self.load()["filters"], [])

    def test_user_level_filters_not_gated(self):
        (self.home / uf.FILTERS_NAME).write_text(TOML, encoding="utf-8")
        uf._cache.clear()
        self.assertEqual(len(self.load()["filters"]), 1)


class PipelineTests(Base):
    def trusted_filter(self):
        uf.trust_project_filters(str(self.ws), self.env, assume_yes=True)
        return self.load()["filters"][0]["pipeline"]

    def test_short_circuit_guards(self):
        spec = self.trusted_filter()
        self.assertEqual(fp.apply_pipeline("up to date", spec, 0)[0], "up-to-date")
        self.assertEqual(fp.apply_pipeline("up to date", spec, 1)[0], "up to date")          # nonzero exit
        self.assertEqual(fp.apply_pipeline("up to date\nstale cache", spec, 0)[0].count("up-to-date"), 0)  # unless
        text, rep = fp.apply_pipeline("up to date\nerror: boom", spec, 0)
        self.assertIn("error: boom", text)                                                   # signal blocks

    def test_replace_head_tail_truncate_signal_safe(self):
        spec = fp.compile_spec({"replace": [{"pattern": r"sha256:[0-9a-f]{8,}", "with": "H"}],
                                "head_lines": 2, "tail_lines": 1, "truncate_lines_at": 20})
        lines = ["sha256:deadbeef12 start"] + [f"line {i} " + "x" * 40 for i in range(10)] + ["ERROR middle failure " + "y" * 50] + ["end"]
        out, rep = fp.apply_pipeline("\n".join(lines), spec, 0)
        self.assertIn("H start", out)
        self.assertIn("ERROR middle failure " + "y" * 50, out)   # signal kept whole and not truncated
        self.assertIn("omitted by filter", out)
        self.assertTrue(out.rstrip().endswith("end"))

    def test_on_empty_and_max_lines(self):
        spec = fp.compile_spec({"max_lines": 2, "on_empty": "ok"})
        out, _ = fp.apply_pipeline("a\nb\nc\nd", spec, 0)
        self.assertIn("a\nb", out)
        spec = fp.compile_spec({"on_empty": "ok"})
        self.assertEqual(fp.apply_pipeline("  \n", spec, 0)[0], "ok")
        self.assertEqual(fp.apply_pipeline("  \n", spec, 2)[0], "  \n")

    def test_bad_and_redos_regexes_rejected(self):
        spec = fp.compile_spec({"replace": [{"pattern": "(a+)+$", "with": "x"}, {"pattern": "[unclosed", "with": "x"},
                                            {"pattern": r"(a)\1", "with": "x"}, {"pattern": "x" * 400, "with": "y"}]})
        self.assertEqual(spec["replace"], [])
        self.assertEqual(len(spec["rejected"]), 4)
        self.assertFalse(fp.is_safe_pattern(".*.*.*.*"))
        self.assertTrue(fp.is_safe_pattern(r"^\s*\[info\]"))

    def test_ambiguous_repetitions_rejected_for_all_filter_regexes(self):
        for pattern in ("(a|aa)+$", "(a?)*$", "a*a*b$", "(a{1,4})+$", "(?=a)a"):
            with self.subTest(pattern=pattern):
                self.assertFalse(fp.is_safe_pattern(pattern))
        self.assertEqual(uf._compile_filters('[[filter]]\nmatch = "(a|aa)+$"\n', 'user')["filters"], [])
        rules = uf._compile_filters('[[filter]]\nmatch = "cmd"\ndrop = ["(a|aa)+$"]\n', 'user')
        self.assertEqual(rules["filters"][0]["drop"], [])

    def test_short_circuit_does_not_ignore_veto_after_long_line_prefix(self):
        spec = fp.compile_spec({"match_output": [{"pattern": "^ok", "message": "done", "unless": "veto"}]})
        text = "ok " + "x" * 5000 + " veto"
        self.assertEqual(fp.apply_pipeline(text, spec, 0)[0], text)

    def test_native_result_must_preserve_full_signal_and_repetitions(self):
        from unittest.mock import patch
        spec = fp.compile_spec({"max_lines": 1})
        line = "WARNING " + "x" * 100
        text = line + "\n" + line
        with patch("runtime.native_kernels.apply_filter_pipeline", return_value=(line[:80], {})):
            self.assertEqual(fp.apply_pipeline(text, spec, 0)[0].count(line), 2)
        with patch("runtime.native_kernels.apply_filter_pipeline", return_value=(line, {})):
            self.assertEqual(fp.apply_pipeline(text, spec, 0)[0].count(line), 2)

    def test_kernel_preserves_all_complete_signal_lines(self):
        from runtime import native_kernels
        line = "ERROR " + "x" * 80
        text = "\n".join([line] * 120)
        spec = {"replace": [{"pattern": "ERROR", "replacement": "ok"}],
                "short_circuit": [{"match": "^ok", "message": "done"}],
                "max_line_chars": 20, "head_lines": 1}
        out, report = native_kernels._py_apply_filter_pipeline(text, spec, 0)
        self.assertEqual(out.count(line), 120)
        self.assertFalse(report["short_circuited"])

    def test_overlong_line_is_bounded(self):
        spec = fp.compile_spec({"replace": [{"pattern": "a", "with": "b"}]})
        long = "a" * 50000
        out, _ = fp.apply_pipeline(long, spec, 0)
        self.assertEqual(len(out), 50000)
        self.assertTrue(out.endswith("a" * 40000))  # only the bounded prefix is rewritten

    def test_inline_self_tests_and_debug_report(self):
        flt = self.load_trusted()
        self.assertTrue(all(r["ok"] for r in fp.run_self_tests(flt["pipeline"])))
        text, report = uf.apply_filters_ex("mytool run", "[info] a\n" * 30 + "sha256:abcdef012345 done\n", workspace=str(self.ws), env=self.env)
        self.assertEqual(report["matched"], "noisy")
        self.assertEqual(report["scope"], "project")
        self.assertIn("pipeline", report["steps"])
        self.assertLess(len(text), 200)
        exp = uf.explain_filters("mytool run", str(self.ws), self.env)
        self.assertEqual(exp["matched"]["name"], "noisy")
        self.assertIn("replace", exp["matched"]["pipeline"])
        self.assertEqual(uf.explain_filters("other", str(self.ws), self.env)["matched"], None)

    def load_trusted(self):
        uf.trust_project_filters(str(self.ws), self.env, assume_yes=True)
        return self.load()["filters"][0]

    def test_nonzero_exit_left_whole_by_apply_filters(self):
        self.load_trusted()
        text = "[info] a\n" * 30
        self.assertEqual(uf.apply_filters("mytool run", text, returncode=1, workspace=str(self.ws), env=self.env), text)

    def test_cache_invalidated_when_file_changes_and_retrusted(self):
        self.load_trusted()
        self.file.write_text(TOML.replace("head_lines = 3", "head_lines = 1"), encoding="utf-8")
        self.assertEqual(self.load()["filters"], [])
        uf.trust_project_filters(str(self.ws), self.env, assume_yes=True)
        self.assertEqual(self.load()["filters"][0]["pipeline"]["head_lines"], 1)


if __name__ == "__main__":
    unittest.main()
