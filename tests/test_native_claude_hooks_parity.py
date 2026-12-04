"""Native (terser-fast) vs Python parity for Claude PreToolUse Bash form repair, Agent/Task
routing and the fan-out checkpoint gate.

Native may either delegate (probe marker written; Python stays authoritative) or emit exactly
what Python's dispatch emits. Cases where native MUST decide on its own assert that explicitly.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import config, unified_hook  # noqa: E402

_EXE = "terser-fast.exe" if os.name == "nt" else "terser-fast"


def _find_bin() -> Path | None:
    forced = os.environ.get("TERSER_FAST_TEST_BIN")
    if forced:
        return Path(forced)
    cands = [
        ROOT / "native" / "terser-fast" / "target" / "release" / _EXE,
        ROOT / "native" / "terser-fast" / "target" / "debug" / _EXE,
    ]
    built = [c for c in cands if c.is_file()]
    return max(built, key=lambda p: p.stat().st_mtime) if built else None


_BIN = _find_bin()


class _Harness(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.marker = self.tmp / "delegated.txt"
        self.probe = self.tmp / "probe.py"
        self.probe.write_text("open(%r, 'a').write('x')\n" % str(self.marker), encoding="utf-8")
        self._n = 0

    def tearDown(self) -> None:
        self._td.cleanup()

    def _homes(self, cfg: dict | None = None) -> tuple[dict, dict]:
        self._n += 1
        out = []
        for side in ("py", "native"):
            home = self.tmp / f"{side}-{self._n}"
            home.mkdir()
            if cfg is not None:
                (home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("TERSER_") and k != "CLAUDE_PROJECT_DIR"}
            env.update(TERSER_HOME=str(home), TOKENECONOMIZER_HOME=str(self.tmp / "te"), TERSER_PYTHON_WORKER="0")
            out.append(env)
        return out[0], out[1]

    def _python(self, payload: dict, env: dict) -> dict:
        return unified_hook.dispatch("PreToolUse", payload, host_hint="claude", env=env) or {}

    def _native(self, payload: dict, env: dict) -> tuple[dict, bool]:
        if self.marker.exists():
            self.marker.unlink()
        proc = subprocess.run(
            [str(_BIN), "--python", sys.executable, "--script", str(self.probe), "--host", "claude", "--event", "PreToolUse"],
            input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60,
        )
        return (json.loads(proc.stdout) if proc.stdout.strip() else {}), self.marker.exists()

    def _payload(self, tool: str, tool_input: dict, sid: str = "cc-1") -> dict:
        return {"session_id": sid, "cwd": str(self.ws), "hook_event_name": "PreToolUse",
                "tool_name": tool, "tool_input": tool_input}

    def _expect_equal(self, payload: dict, penv: dict, nenv: dict, *, must_be_native: bool) -> dict:
        native, delegated = self._native(payload, nenv)
        if must_be_native:
            self.assertFalse(delegated, "native must decide this case itself")
        if delegated:
            return {}
        py = self._python(payload, penv)
        self.assertEqual(native, py)
        return native


@unittest.skipUnless(_BIN, "terser-fast binary not built (cargo build in native/terser-fast)")
class BashFormRepairParityTests(_Harness):
    def setUp(self) -> None:
        super().setUp()
        subprocess.run(["git", "init", "-q", str(self.ws)], check=True, capture_output=True)
        os.environ.setdefault("PYTHONUTF8", "1")
        config.ensure_vendor_paths()
        from tokeneconomizer.microskills.envfacts import EnvFact, EnvFactsDistiller
        from tokeneconomizer.plugin import paths

        env = {**os.environ, "TOKENECONOMIZER_HOME": str(self.tmp / "te")}
        repo = paths.repo_identity(str(self.ws), env)
        state = Path(paths.repo_state_dir(repo, "claude", env))
        distiller = EnvFactsDistiller(repo.label)
        for name, bad, good in (("f1", "pytest", "python -m pytest"), ("f2", "python3", "py")):
            fact = EnvFact(name, "form_repair", True, {"a": bad, "b_counts": {good: 4}})
            fact.life.state, fact.life.fire_den, fact.life.fire_num = "ACTIVE", 4, 4
            distiller.facts[fact.id] = fact
        distiller.save(str(state / "mechanisms"))

    def _prime(self, env: dict) -> None:
        """Python records the gate entry (and the candidate list) exactly as in a real session."""
        cfg = config.load_config(env)
        out, repaired = unified_hook.loop_guard.apply_form_repair(str(self.ws), "pytest", cfg=cfg, host="claude", env=env)
        self.assertTrue(repaired, out)

    def test_without_a_gate_entry_native_delegates(self) -> None:
        _, nenv = self._homes()
        _, delegated = self._native(self._payload("Bash", {"command": "pytest -q"}), nenv)
        self.assertTrue(delegated)

    def test_repairs_match_python(self) -> None:
        penv, nenv = self._homes()
        self._prime(nenv)
        self._prime(penv)
        cases = [
            ("Bash", {"command": "pytest -q"}),
            ("Bash", {"command": "  pytest"}),
            ("Bash", {"command": "pytest", "timeout": 5000, "description": "run"}),
            ("Bash", {"command": "pytestx -q"}),
            ("Bash", {"command": "echo pytest"}),
            ("Bash", {"command": "pytest\tfoo"}),
            ("Bash", {"cmd": "pytest -q"}),
            ("Bash", {"command": "pytest\nls"}),
            ("Bash", {"command": "python3 x.py"}),
            ("Bash", {"command": "ls -la"}),
            ("PowerShell", {"command": "python3 x.py"}),
            ("PowerShell", {"command": "pytest -q"}),
            ("powershell", {"command": "pytest -q"}),
        ]
        for tool, tool_input in cases:
            with self.subTest(tool=tool, tool_input=tool_input):
                native = self._expect_equal(self._payload(tool, tool_input), penv, nenv, must_be_native=True)
                if tool_input.get("command", tool_input.get("cmd", "")) == "pytest -q" and tool == "Bash":
                    self.assertEqual(native["hookSpecificOutput"]["updatedInput"]["command" if "command" in tool_input else "cmd"],
                                     "python -m pytest -q")

    def test_uncertain_commands_delegate(self) -> None:
        penv, nenv = self._homes()
        self._prime(nenv)
        for cmd in ("pytest café", "terse expand abc", "pytest --fresh", "pytest query"):
            with self.subTest(cmd=cmd):
                _, delegated = self._native(self._payload("Bash", {"command": cmd}), nenv)
                self.assertTrue(delegated)
        _, delegated = self._native(self._payload("Bash", {"command": "pytest", "no_dedup": True}), nenv)
        self.assertTrue(delegated)

    def test_stale_or_changed_inputs_delegate(self) -> None:
        _, nenv = self._homes()
        self._prime(nenv)
        _, delegated = self._native(self._payload("Bash", {"command": "pytest -q"}), nenv)
        self.assertFalse(delegated)
        _, delegated = self._native(self._payload("Bash", {"command": "pytest -q"}), dict(nenv, TOKENECONOMIZER_REPO="x/y"))
        self.assertTrue(delegated)
        gate = Path(nenv["TERSER_HOME"]) / "form-repair-gate.json"
        data = json.loads(gate.read_text(encoding="utf-8"))
        for entry in data.values():
            entry["at"] = time.time() - 10_000
        gate.write_text(json.dumps(data), encoding="utf-8")
        _, delegated = self._native(self._payload("Bash", {"command": "pytest -q"}), nenv)
        self.assertTrue(delegated)

    def test_disabled_or_shadow_is_a_native_noop(self) -> None:
        for cfg in ({"form_repair": False}, {"shadow": True}):
            with self.subTest(cfg=cfg):
                penv, nenv = self._homes(cfg)
                self._expect_equal(self._payload("Bash", {"command": "pytest -q"}), penv, nenv, must_be_native=True)


@unittest.skipUnless(_BIN, "terser-fast binary not built (cargo build in native/terser-fast)")
class AgentRoutingParityTests(_Harness):
    CFG = {"subagent_model_routing": True, "fanout_checkpoint": False}

    def _agent(self, prompt, **extra) -> dict:
        return self._payload("Agent", {"prompt": prompt, "subagent_type": "Explore", **extra})

    def test_routing_matrix_matches_python(self) -> None:
        cases = [
            ("simple", self._agent("find where foo is defined")),
            ("trailing-ws", self._agent("find where foo is defined  \n\n")),
            ("general", self._payload("Agent", {"prompt": "find where foo is defined", "subagent_type": "general-purpose"})),
            ("no-type", self._payload("Task", {"prompt": "find where foo is defined"})),
            ("risky", self._agent("find where auth tokens are verified")),
            ("write-intent", self._payload("Agent", {"prompt": "implement a parser", "subagent_type": "general-purpose"})),
            ("model-chosen", self._agent("find where foo is defined", model="sonnet")),
            ("model-inherit", self._agent("find where foo is defined", model="inherit")),
            ("other-type", self._payload("Agent", {"prompt": "find where foo is defined", "subagent_type": "code-reviewer"})),
            ("already-routed", self._agent("find foo\n\n[Terser Verify] x")),
            ("empty", self._agent("")),
            ("effort-set", self._agent("find where foo is defined", effort="high")),
            ("effort-falsy", self._agent("find where foo is defined", effort="")),
            ("non-ascii", self._agent("find where café is defined")),
            ("long", self._agent("find where foo is defined " + "x " * 700)),
            ("numeric-prompt", self._payload("Agent", {"prompt": 5, "subagent_type": "Explore"})),
        ]
        for name, payload in cases:
            with self.subTest(case=name):
                penv, nenv = self._homes(self.CFG)
                self._expect_equal(payload, penv, nenv, must_be_native=name not in ("non-ascii", "numeric-prompt"))

    def test_simple_lookup_is_routed_natively_with_contract_and_log(self) -> None:
        penv, nenv = self._homes(self.CFG)
        native = self._expect_equal(self._agent("find where foo is defined"), penv, nenv, must_be_native=True)
        updated = native["hookSpecificOutput"]["updatedInput"]
        self.assertEqual((updated["model"], updated["effort"]), ("haiku", "low"))
        self.assertIn("[Terser Verify]", updated["prompt"])
        logs = [json.loads(l) for env in (penv, nenv)
                for l in (Path(env["TERSER_HOME"]) / "routing.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual({(r["event"], r["type"], r["model"]) for r in logs}, {("routed", "explore", "haiku")})

    def test_config_variants_match_python(self) -> None:
        variants = [
            {**self.CFG, "subagent_cheap_model": "sonnet", "subagent_cheap_effort": "high"},
            {**self.CFG, "subagent_verify": False},
            {**self.CFG, "subagent_cheap_model": "bogus"},
            {**self.CFG, "subagent_cheap_effort": ""},
            {**self.CFG, "subagent_cheap_effort": "ultra"},
            {**self.CFG, "subagent_cheap_model": " haiku"},
            {**self.CFG, "subagent_cheap_model": 5},
            {"subagent_model_routing": False, "fanout_checkpoint": False},
            {**self.CFG, "shadow": True},
        ]
        for cfg in variants:
            with self.subTest(cfg=cfg):
                penv, nenv = self._homes(cfg)
                self._expect_equal(self._agent("find where foo is defined"), penv, nenv, must_be_native=True)


@unittest.skipUnless(_BIN, "terser-fast binary not built (cargo build in native/terser-fast)")
class FanoutCheckpointParityTests(_Harness):
    def _lease(self, env: dict, name: str) -> None:
        (Path(env["TERSER_HOME"]) / f"{name}.lease").touch()

    def _episode(self, sid: str) -> str:
        key = hashlib.sha256(json.dumps(["claude", config.normalize_workspace(str(self.ws)), sid]).encode("utf-8")).hexdigest()[:24]
        return f"episode-{key}"

    def _payload_agent(self, sid: str = "fo-1") -> dict:
        return self._payload("Agent", {"prompt": "x", "subagent_type": "Explore"}, sid=sid)

    def test_due_checkpoint_delegates_so_python_can_spawn(self) -> None:
        _, nenv = self._homes()
        _, delegated = self._native(self._payload_agent(), nenv)
        self.assertTrue(delegated)
        self._lease(nenv, "rollup-claude")
        _, delegated = self._native(self._payload_agent(), nenv)
        self.assertTrue(delegated, "rollup lease alone leaves the per-episode checkpoint due")

    def test_held_leases_are_a_native_noop_equal_to_python(self) -> None:
        for sid in ("fo-1", "fo-é"):
            penv, nenv = self._homes()
            for env in (penv, nenv):
                self._lease(env, "rollup-claude")
                self._lease(env, self._episode(sid))
            payload = self._payload_agent(sid)
            if sid.isascii():
                self._expect_equal(payload, penv, nenv, must_be_native=True)
            else:
                _, delegated = self._native(payload, nenv)
                self.assertTrue(delegated, "non-ASCII session id is outside the proven key range")

    def test_disabled_memory_or_shadow_needs_only_the_rollup_lease(self) -> None:
        for cfg in ({"memory": False}, {"shadow": True}, {"fanout_checkpoint": False}):
            with self.subTest(cfg=cfg):
                penv, nenv = self._homes(cfg)
                for env in (penv, nenv):
                    self._lease(env, "rollup-claude")
                self._expect_equal(self._payload_agent(), penv, nenv, must_be_native=True)

    def test_expired_lease_delegates(self) -> None:
        _, nenv = self._homes()
        for name in ("rollup-claude", self._episode("fo-1")):
            self._lease(nenv, name)
            old = time.time() - 120
            os.utime(Path(nenv["TERSER_HOME"]) / f"{name}.lease", (old, old))
        _, delegated = self._native(self._payload_agent(), nenv)
        self.assertTrue(delegated)

    def test_routing_still_runs_natively_once_checkpoint_is_held(self) -> None:
        penv, nenv = self._homes({"subagent_model_routing": True})
        for env in (penv, nenv):
            self._lease(env, "rollup-claude")
            self._lease(env, self._episode("fo-2"))
        payload = self._payload("Agent", {"prompt": "find where foo is defined", "subagent_type": "Explore"}, sid="fo-2")
        native = self._expect_equal(payload, penv, nenv, must_be_native=True)
        self.assertEqual(native["hookSpecificOutput"]["updatedInput"]["model"], "haiku")


@unittest.skipUnless(_BIN, "terser-fast binary not built (cargo build in native/terser-fast)")
class GrepShapeParityTests(_Harness):
    def test_scoped_or_odd_grep_is_a_native_noop_even_with_an_index_present(self) -> None:
        penv, nenv = self._homes()
        for env in (penv, nenv):
            idx = Path(env["TERSER_HOME"]) / "code-index"
            idx.mkdir()
            (idx / "demo.meta.json").write_text("{}", encoding="utf-8")
        for name, ti in (
            ("glob", {"pattern": "def main", "glob": "*.py"}),
            ("case", {"pattern": "def main", "-i": True}),
            ("count", {"pattern": "def main", "output_mode": "count"}),
            ("unknown-key", {"pattern": "def main", "bogus": 1}),
        ):
            with self.subTest(case=name):
                self._expect_equal(self._payload("Grep", ti), penv, nenv, must_be_native=True)
        # An index that covers no workspace answers nothing: native decides that itself too.
        self._expect_equal(self._payload("Grep", {"pattern": "def main"}), penv, nenv, must_be_native=True)

    def _indexed_pair(self) -> tuple[dict, dict]:
        penv, nenv = self._homes()
        subprocess.run(["git", "init", "-q", str(self.ws)], check=True, timeout=60)
        body = "".join("def f%d():\n    return 'zebrafish_marker %d'\n" % (i, i) for i in range(30))
        (self.ws / "a.py").write_text(body, encoding="utf-8")
        script = Path(__file__).resolve().parent.parent / "runtime" / "index_mcp.py"
        for env in (penv, nenv):
            subprocess.run([sys.executable, str(script), "index-folder", str(self.ws)], env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=120, check=True)
        return penv, nenv

    def test_large_literal_grep_is_answered_natively_once_per_session(self) -> None:
        penv, nenv = self._indexed_pair()
        payload = self._payload("Grep", {"pattern": "zebrafish_marker"}, sid="g-1")
        native = self._expect_equal(payload, penv, nenv, must_be_native=True)
        reason = native["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertEqual(native["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("First 25 of 30 hits", reason)
        # The identical retry runs the real Grep, natively, via the shared ledger.
        self.assertEqual(self._native(payload, nenv), ({}, False))
        # The ledger file is the one Python writes, so Python honours native's answer too.
        self.assertEqual(self._python(payload, nenv), {})
        # A pattern with too few hits is never answered.
        few = self._payload("Grep", {"pattern": "def f1("}, sid="g-2")
        self.assertEqual(self._native(few, nenv), ({}, False))


if __name__ == "__main__":
    unittest.main()
