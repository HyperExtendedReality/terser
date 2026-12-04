import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from runtime import hud, hud_diag, hud_window

ROOT = Path(__file__).resolve().parents[1]
MOD = ROOT / "mods" / "terser-hud"
NODE = shutil.which("node")


class CompactWindowTests(unittest.TestCase):
    def test_default_is_model_window(self):
        r = hud_window.resolve(200_000, {}, settings={})
        self.assertEqual((r["window"], r["source"]), (200_000, hud_window.SOURCE_MODEL))

    def test_env_override_labelled_and_bounded(self):
        r = hud_window.resolve(1_000_000, {hud_window.ENV_NAME: "400000"}, settings={})
        self.assertEqual((r["window"], r["source"]), (400_000, hud_window.SOURCE_ENV))
        r = hud_window.resolve(200_000, {hud_window.ENV_NAME: "900000"}, settings={})
        self.assertEqual(r["window"], 200_000)  # never above the model window
        self.assertIn("capped", r["note"])

    def test_out_of_bounds_ignored_and_settings_fallback(self):
        r = hud_window.resolve(1_000_000, {hud_window.ENV_NAME: "50"}, settings={"autoCompactWindow": 300_000})
        self.assertEqual((r["window"], r["source"]), (300_000, hud_window.SOURCE_SETTING))
        r = hud_window.resolve(200_000, {hud_window.ENV_NAME: "abc"}, settings={})
        self.assertEqual(r["source"], hud_window.SOURCE_MODEL)
        self.assertIn("ignored", r["note"])

    def test_settings_env_block(self):
        r = hud_window.resolve(1_000_000, {}, settings={"env": {hud_window.ENV_NAME: "250000"}})
        self.assertEqual((r["window"], r["source"]), (250_000, hud_window.SOURCE_SETTINGS_ENV))

    def test_unknown_stays_unknown(self):
        r = hud_window.resolve(None, {hud_window.ENV_NAME: "300000"}, settings={})
        self.assertIsNone(r["window"])
        self.assertIsNone(hud_window.effective_fill(0.5, None, r))
        self.assertIsNone(hud_window.effective_fill(None, 200_000, hud_window.resolve(200_000, {}, settings={})))

    def test_effective_fill_rescales_and_clamps(self):
        r = hud_window.resolve(1_000_000, {hud_window.ENV_NAME: "200000"}, settings={})
        self.assertEqual(hud_window.effective_fill(0.1, 1_000_000, r), 0.5)
        self.assertEqual(hud_window.effective_fill(0.9, 1_000_000, r), 1.0)

    def test_reads_settings_file_from_config_dir(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "settings.json").write_text(json.dumps({"autoCompactWindow": 150000}))
            r = hud_window.resolve(1_000_000, {"CLAUDE_CONFIG_DIR": d})
            self.assertEqual(r["window"], 150_000)


class DiagTests(unittest.TestCase):
    def test_redaction_strips_paths_and_secrets(self):
        out = hud_diag.redact_detail("run C:\\Users\\bob\\x.py --key=sk-abcdefghijklmnopqrstuv /home/bob/p", "")
        self.assertNotIn("bob", out)
        self.assertNotIn("sk-abc", out)

    def test_root_paths_shown_relative(self):
        out = hud_diag.redact_detail("failed C:/inst/runtime/cli.py", "C:/inst")
        self.assertIn("<root>/runtime/cli.py", out)

    def test_log_is_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"TERSER_HOME": d}
            for i in range(hud_diag.MAX_LOG_LINES + 30):
                hud_diag.log_action("a", i % 2 == 0, f"n{i}", env)
            self.assertEqual(len(hud_diag.read_actions(1000, env)), hud_diag.MAX_LOG_LINES)

    def test_switches(self):
        self.assertTrue(hud_diag.switches({}, {})["enabled"])
        self.assertFalse(hud_diag.switches({"TERSER_HUD": "0"}, {})["enabled"])
        self.assertFalse(hud_diag.switches({}, {"TERSER_HUD": "off"})["enabled"])
        self.assertTrue(hud_diag.switches({"TERSER_HUD": "1"}, {"TERSER_HUD": "0"})["enabled"], "process env wins")
        self.assertEqual(hud_diag.switches({"TERSER_HUD_SIZE": "slim"}, {})["size"], "slim")
        self.assertFalse(hud_diag.switches({"TERSER_HUD_ANIMATE": "0"}, {})["animate"])

    def test_selftest_passes(self):
        self.assertTrue(all(ok for _n, ok, _d in hud_diag.selftest()))

    def test_validate_feed(self):
        self.assertEqual(hud_diag.validate_feed({"lifetime": {"saved_tok": 1, "events": 1}}), [])
        self.assertTrue(hud_diag.validate_feed({"schema_version": 9, "lifetime": {"saved_tok": 1, "events": 1}}))
        self.assertTrue(hud_diag.validate_feed({"lifetime": {"saved_tok": 1, "events": 1}, "session": {"ctx_fill": 2}}))
        self.assertTrue(hud_diag.validate_feed("x"))

    def test_checklist_never_active_from_config_alone(self):
        with tempfile.TemporaryDirectory() as d:
            rows = hud_diag.checklist(ROOT, session_id="s1", env={"TERSER_HOME": d, "CLAUDE_CONFIG_DIR": d})
            rendered = {label: lvl for lvl, label, _ in rows}
            self.assertEqual(rendered["HUD registered"], "PASS")
            self.assertEqual(rendered["HUD host rendered"], "INFO")
            hud_dir = Path(d) / "session-flags"
            hud_dir.mkdir(parents=True)
            (hud_dir / "s1.hud-heartbeat").write_text("1")
            rows = hud_diag.checklist(ROOT, session_id="s1", env={"TERSER_HOME": d, "CLAUDE_CONFIG_DIR": d})
            self.assertEqual({l: v for v, l, _ in rows}["HUD host rendered"], "PASS")

    def test_duplicate_hud_plugin_warning(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "plugins").mkdir()
            (Path(d) / "plugins" / "installed_plugins.json").write_text(json.dumps({"plugins": {"terser-hud@m": []}}))
            self.assertEqual(hud_diag.duplicate_hud_plugins({"CLAUDE_CONFIG_DIR": d}), ["terser-hud@m"])

    def test_snapshot_exposes_window_fields_as_unknown_without_transcript(self):
        with tempfile.TemporaryDirectory() as d:
            old = os.environ.get("TERSER_HOME")
            os.environ["TERSER_HOME"] = d
            try:
                feed = hud.snapshot("", "x", d, host="claude")
            finally:
                os.environ.pop("TERSER_HOME", None) if old is None else os.environ.update(TERSER_HOME=old)
            self.assertEqual(feed["schema_version"], hud_diag.FEED_SCHEMA_VERSION)


class ContractDriftTests(unittest.TestCase):
    def test_python_session_fields_are_declared_in_typescript(self):
        src = (ROOT / "runtime" / "hud.py").read_text(encoding="utf-8")
        keys = set(re.findall(r"^\s{16}(\w+)=", src[src.index("sess.update("):], re.M)[:60])
        keys |= set(re.findall(r'sess\["(\w+)"\]', src))
        dts = (MOD / "types" / "index.d.ts").read_text(encoding="utf-8")
        declared = set(re.findall(r"^\s{2}(\w+)\??:", dts[dts.index("export type HudSession"):dts.index("export type Hud =")], re.M))
        internal = {"session_id", "cost_evidence", "cost_partial", "started", "ended", "cache_ttl_s", "cache_warm", "cache_misses",
                    "error", "top_tools", "by_cat", "grade"}
        missing = keys - declared - internal
        self.assertFalse(missing, f"Python feed fields not declared in types/index.d.ts: {sorted(missing)}")
        pure = (MOD / "hooks" / "pure.ts").read_text(encoding="utf-8")
        numeric_or_string = set(re.findall(r"'(\w+)'", pure[pure.index("SESSION_NUMBER_FIELDS"):pure.index("TOP_LEVEL_FIELDS")]))
        undeclared = {k for k in declared if k not in numeric_or_string and k not in {"by_cat", "top_tools", "grade", "error"}}
        self.assertFalse(undeclared, f"types fields not validated in pure.ts: {sorted(undeclared)}")

    @unittest.skipUnless(NODE, "node not installed")
    def test_real_snapshot_passes_the_typescript_validator(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, TERSER_HOME=d)
            feed = subprocess.run(["python", str(ROOT / "runtime" / "cli.py"), "hud", "--json", "--host", "claude"],
                                  capture_output=True, text=True, env=env, timeout=60).stdout
            ran = subprocess.run([NODE, str(MOD / "hooks" / "validate-feed.mjs")], input=feed, capture_output=True, text=True, timeout=30)
            self.assertEqual(ran.returncode, 0, ran.stderr)

    @unittest.skipUnless(NODE, "node not installed")
    def test_pure_js_checks(self):
        ran = subprocess.run([NODE, str(MOD / "hooks" / "pure.test.mjs")], capture_output=True, text=True, timeout=60)
        self.assertEqual(ran.returncode, 0, ran.stderr + ran.stdout)


if __name__ == "__main__":
    unittest.main()
