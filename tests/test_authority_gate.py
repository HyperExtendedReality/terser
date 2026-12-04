import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from runtime import archive_batch, authority_gate, mcp_workflow
from runtime.mcp_broker import Broker, BrokerError
from runtime.memory import MemoryStore

EXE = os.path.basename(sys.executable).casefold()
PY = [sys.executable, "-c", "print('hi')"]


class GateBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = str(Path(self.tmp.name) / "ws")
        os.mkdir(self.ws)
        self.env = {"TERSER_HOME": str(Path(self.tmp.name) / "state")}
        self.store = MemoryStore(self.ws, self.env)

    def record(self, rtype, resource, action, promote=True):
        item = self.store.capture(f"{rtype} {resource} {action}")
        self.store.authority("declare", item["id"], record_type=rtype, source_type="repo_rule_file",
                             source_ref="CLAUDE.md", actor="*", resource=resource, action=action)
        if promote:
            self.store.authority("promote", item["id"], promoted_by="user")
        return item["id"]

    def on(self, value="1"):
        return {**self.env, authority_gate.ENV_FLAG: value}


class BatchGateTests(GateBase):
    def run_it(self, env):
        return archive_batch.run_batch([PY], workspace=self.ws, allow_all=True, env=env, child_env=None)["commands"][0]

    def test_disabled_by_default_even_with_deny_record(self):
        self.record("prohibition", EXE, "run_command")
        self.assertEqual(self.run_it(self.env)["status"], "ok")

    def test_enabled_without_records_is_unchanged(self):
        self.assertEqual(self.run_it(self.on())["status"], "ok")

    def test_trusted_prohibition_refuses_with_explanation(self):
        self.record("prohibition", EXE, "run_command")
        entry = self.run_it(self.on())
        self.assertEqual(entry["status"], "denied")
        self.assertIn("memory authority deny", entry["reason"])

    def test_candidate_prohibition_and_permission_never_change_outcome(self):
        self.record("prohibition", EXE, "run_command", promote=False)
        self.assertEqual(self.run_it(self.on())["status"], "ok")

    def test_permission_record_never_grants_past_failed_policy(self):
        self.record("permission", EXE, "run_command")
        res = archive_batch.run_batch([PY], workspace=self.ws, env=self.on())  # no allow_all / policy
        self.assertEqual(res["commands"][0]["status"], "denied")
        res = archive_batch.run_batch([PY], workspace=self.ws, env=self.on(),
                                      permission_check=lambda argv: (False, "policy no"))
        self.assertEqual(res["commands"][0]["reason"], "policy no")

    def test_allow_vs_deny_conflict_refuses(self):
        self.record("permission", EXE, "run_command")
        self.record("prohibition", EXE, "run_command")
        self.assertEqual(self.run_it(self.on())["status"], "denied")


class GateUnitTests(GateBase):
    def test_strict_fails_closed_when_store_unavailable(self):
        class Broken:
            def authority(self, *a, **k):
                raise RuntimeError("boom")
        self.assertTrue(authority_gate.evaluate(self.ws, [("x", "y")], env=self.on(), store=Broken())["allowed"])
        verdict = authority_gate.evaluate(self.ws, [("x", "y")], env=self.on("strict"), store=Broken())
        self.assertFalse(verdict["allowed"])

    def test_mode_parsing(self):
        self.assertEqual(authority_gate.mode({}), "off")
        self.assertEqual(authority_gate.mode({authority_gate.ENV_FLAG: "0"}), "off")
        self.assertEqual(authority_gate.mode({authority_gate.ENV_FLAG: "On"}), "on")


class BrokerAndWorkflowGateTests(GateBase):
    def make(self, env):
        calls = []

        def transport(server, tool, args):
            calls.append((server, tool))
            return {"content": [{"type": "text", "text": "[1]"}]}
        broker = Broker(transport, authorize=lambda *a: True, annotations={"readOnlyHint": True},
                        authority_workspace=self.ws, authority_env=env)
        return broker, calls

    def test_broker_refuses_denied_tool_before_transport(self):
        self.record("prohibition", "srv/tool", "call_tool")
        broker, calls = self.make(self.on())
        res = broker.run(lambda ctx: ctx.call("srv", "tool", {}))
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "denied")
        self.assertEqual(calls, [])
        self.assertEqual(res["audit"][0]["decision"], "deny")

    def test_broker_unchanged_without_records_or_when_disabled(self):
        for env in (self.on(), self.env):
            broker, calls = self.make(env)
            self.assertTrue(broker.run(lambda ctx: ctx.call("srv", "tool", {}))["ok"])
            self.assertEqual(calls, [("srv", "tool")])
        self.record("prohibition", "tool", "call_tool")
        broker, calls = self.make(self.env)  # still disabled
        self.assertTrue(broker.run(lambda ctx: ctx.call("srv", "tool", {}))["ok"])

    def test_workflow_step_refusal_helper(self):
        self.assertIsNone(mcp_workflow.authority_refusal("t", self.ws, self.on()))
        self.record("prohibition", "t", "call_tool")
        self.assertIsNone(mcp_workflow.authority_refusal("t", self.ws, self.env))
        self.assertIn("deny", mcp_workflow.authority_refusal("T", self.ws, self.on()))
        self.assertIsNone(mcp_workflow.authority_refusal("other", self.ws, self.on()))


class AuthorityConcurrencyTests(GateBase):
    def test_concurrent_declare_promote_revoke_keep_revisions_consistent(self):
        ids = [self.store.capture(f"rule number {i}")["id"] for i in range(8)]
        errors = []

        def worker(mid):
            try:
                self.store.authority("declare", mid, record_type="prohibition", source_type="config",
                                     resource="r", action="a")
                self.store.authority("promote", mid, promoted_by="u")
                self.store.authority("correct", mid, resource="r2")
                self.store.authority("promote", mid, promoted_by="u")
                self.store.authority("check", resource="r2", action="a")
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker, args=(m,)) for m in ids]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        self.assertEqual(errors, [])
        for mid in ids:
            info = self.store.authority("inspect", mid, history=True)
            revs = [r["revision"] for r in info["revisions"]]
            self.assertEqual(revs, list(range(1, len(revs) + 1)))
            self.assertEqual(info["authority"], "trusted")
            self.assertEqual(info["resource"], "r2")
        self.assertEqual(self.store.authority("check", resource="r2", action="a")["decision"], "deny")

    def test_double_declare_race_has_single_winner(self):
        mid = self.store.capture("racy rule")["id"]
        outcomes = []

        def go():
            try:
                self.store.authority("declare", mid, record_type="rule", source_type="config")
                outcomes.append("ok")
            except ValueError:
                outcomes.append("dup")
            except Exception as exc:
                outcomes.append(repr(exc))

        threads = [threading.Thread(target=go) for _ in range(6)]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        self.assertEqual(outcomes.count("ok"), 1)
        self.assertEqual(outcomes.count("dup"), 5)
        self.assertEqual(self.store.authority("inspect", mid)["revision_count"], 1)

    def test_revoke_during_checks_never_yields_permit_from_revoked(self):
        mid = self.record_permission()
        stop = threading.Event()
        bad = []

        def checker():
            while not stop.is_set():
                res = self.store.authority("check", resource="p", action="a")
                if res["decision"] not in ("permit_advisory", "unknown"):
                    bad.append(res["decision"])
        t = threading.Thread(target=checker)
        t.start()
        self.store.authority("revoke", mid, reason="race")
        stop.set()
        t.join(30)
        self.assertEqual(bad, [])
        self.assertEqual(self.store.authority("check", resource="p", action="a")["decision"], "unknown")

    def record_permission(self):
        mid = self.store.capture("allow p")["id"]
        self.store.authority("declare", mid, record_type="permission", source_type="config", resource="p", action="a")
        self.store.authority("promote", mid, promoted_by="u")
        return mid


if __name__ == "__main__":
    unittest.main()
