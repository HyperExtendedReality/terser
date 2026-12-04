"""Offline demo of runtime.providers.codex_sdk with a fake client.

With a real Codex SDK, pass its client object instead of FakeClient and set
sandbox/approval options explicitly (they are passed through, never defaulted).
Verify supported SDK/app-server versions against the host docs first; this
example cannot do that offline. Run: python examples/providers/codex_example.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from runtime.providers import codex_sdk  # noqa: E402


class FakeThread:
    id = "thread-1"

    def run_streamed(self, prompt):
        yield {"type": "thread.started", "thread_id": self.id}
        yield {"type": "item.completed", "item": {"type": "agent_message", "text": "done: " + prompt[:20]}}
        yield {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 5}}


class FakeClient:
    version = "0.0-fake"

    def start_thread(self, **opts):
        return FakeThread()

    def resume_thread(self, thread_id, **opts):
        return FakeThread()


if __name__ == "__main__":
    cfg = codex_sdk.mcp_server_config(sys.executable, ["-m", "runtime.mcp_proxy"])
    print(codex_sdk.to_toml(cfg))  # register in the Codex config; do not read keys from env here
    session = codex_sdk.CodexSession(FakeClient(), {"sandbox_mode": "read-only", "approval_policy": "on-request"})
    print(session.run("summarize the repo"))
    print(session.run(codex_sdk.wrap_external_message("from a webhook", "webhook")["text"]))
    print("resumed thread", session.thread_id, "- resuming is not assumed to reduce billed tokens")
