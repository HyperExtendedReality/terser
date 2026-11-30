"""Tests for nonhuman-inspired improvements: guard enforcement, N-centric billing, bootstrap CI, and security parity."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import analytics, compression_verifier, output_compressor
from scripts import build_rules


def test_failure_modes_guards_enforced_in_rendered_rules() -> None:
    fm_text = (ROOT / "FAILURE_MODES.md").read_text(encoding="utf-8")
    assert "Verify-once & ephemeral output cap" in fm_text
    rendered = build_rules.render_rules("standard", host="agents").lower()
    # Every core invariant in FAILURE_MODES.md must be present in the rendered policy.
    for required_phrase in (
        "validation",
        "auth",
        "escaping",
        "bounds",
        "error handling",
        "exact spec",
        "never cut off failing lines",
        "never add 'think tersely' prompts",
        "narrowest relevant test first",
        "<=3 lines",
    ):
        assert required_phrase in rendered, f"Missing guard in rendered rules: {required_phrase}"


def test_gemini_extension_manifest_and_all_host_targets(tmp_path: Path) -> None:
    manifest = json.loads((ROOT / "gemini-extension.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "terser"
    assert manifest["contextFileName"] == "rules/GEMINI.md"
    assert (ROOT / manifest["contextFileName"]).is_file()

    written = build_rules.write_rules(tmp_path, profile="standard")
    assert len(written) == len(build_rules.HOST_TARGETS)
    for p in written:
        assert p.is_file()
        assert "Terser Policy" in p.read_text(encoding="utf-8")


def test_turn_efficiency_and_billed_cost_breakdown(tmp_path: Path) -> None:
    transcript = tmp_path / "session.jsonl"
    records = [
        # Duplicate message.id to confirm deduplication + thinking/text/tool_use attribution
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:01Z",
            "sessionId": "s-1",
            "message": {
                "id": "m1",
                "model": "claude-sonnet-4-5",
                "usage": {"input_tokens": 100, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 200, "output_tokens": 50},
                "content": [
                    {"type": "thinking", "thinking": "x" * 400},
                    {"type": "text", "text": "y" * 200},
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.py"}},
                ],
            },
        },
        {
            "type": "user",
            "timestamp": "2026-01-01T00:00:02Z",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "z" * 800}]},
        },
        # 3 more consecutive single-tool turns to trigger serial-turn coaching
        *[
            {
                "type": "assistant",
                "timestamp": f"2026-01-01T00:00:0{i + 3}Z",
                "message": {
                    "id": f"m{i + 2}",
                    "model": "claude-sonnet-4-5",
                    "usage": {"input_tokens": 50, "cache_read_input_tokens": 1200, "cache_creation_input_tokens": 0, "output_tokens": 40},
                    "content": [{"type": "tool_use", "id": f"t{i + 2}", "name": "Read", "input": {"file_path": f"f{i}.py"}}],
                },
            }
            for i in range(3)
        ],
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    st = analytics.parse_claude_transcript(transcript)
    assert st.turns == 4
    assert st.serial_single_tool_turns == 3
    assert st.thinking_tokens == 100
    assert st.text_tokens == 50
    assert st.tool_result_tokens == 200
    assert st.tool_use_tokens > 0

    eff = analytics.turn_efficiency_report(st)
    assert eff["turns"] == 4
    assert eff["serial_single_tool_turns"] == 3
    assert eff["coaching"], "Expected serial-turn coaching hint"

    bd = analytics.billed_cost_breakdown(st, {"input": 3.0, "cache_read": 0.3, "cache_write": 3.75, "output": 15.0})
    assert bd["total_usd"] > 0
    assert bd["marginal_turn_cost_usd"] == round(bd["total_usd"] / 4, 6)
    assert bd["token_mix"]["thinking"] == 100


def test_streaming_msg_id_merges_turn_tool_counts(tmp_path: Path) -> None:
    transcript = tmp_path / "stream.jsonl"
    # Two streaming chunks for the same message.id with 1 tool_use each => 1 batched turn of 2 calls, 0 serial turns.
    records = [
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {
                "id": "m-stream",
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.py"}}],
            },
        },
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {
                "id": "m-stream",
                "usage": {"input_tokens": 10, "output_tokens": 10},
                "content": [{"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "b.py"}}],
            },
        },
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    st = analytics.parse_claude_transcript(transcript)
    assert st.turns == 1
    assert st.turn_tool_counts == [2]
    assert st.serial_single_tool_turns == 0


def test_bootstrap_holdout_verify_gates() -> None:
    good = analytics.bootstrap_holdout_verify(
        [0.75, 0.80, 0.78, 0.82, 0.79],
        [1.00, 1.05, 0.98, 1.02, 1.01],
        treatment_resolved=16,
        control_resolved=16,
        resamples=1000,
        seed=0,
    )
    assert good["passed"] is True
    assert good["ratio"] < 0.85
    assert good["ci_low"] <= good["ratio"] <= good["ci_high"]

    bad_cost = analytics.bootstrap_holdout_verify(
        [1.10, 1.15, 1.12],
        [1.00, 1.00, 1.00],
        resamples=500,
        seed=0,
    )
    assert bad_cost["passed"] is False
    assert bad_cost["cost_pass"] is False

    bad_resolved = analytics.bootstrap_holdout_verify(
        [0.70, 0.72, 0.71],
        [1.00, 1.00, 1.00],
        treatment_resolved=12,
        control_resolved=16,
        resamples=500,
        seed=0,
    )
    assert bad_resolved["passed"] is False
    assert bad_resolved["resolved_pass"] is False


def test_security_parity_compression_preserves_multilang_diagnostics() -> None:
    """Hidden security-parity regression: compression must never drop SQLi, traversal, authz, XSS, or ASan errors."""
    noise = "\n".join(f"info: processing item {i}" for i in range(120)) + "\n"
    cases = [
        ("pytest", "FAILED tests/test_sql.py::test_sqli - AssertionError: SQL injection payload returned 5 rows"),
        ("npm test", "Error: PathTraversalError: '../etc/passwd' escaped root directory"),
        ("cargo test", "thread 'authz::tests::forbid_cross_tenant' panicked at src/authz.rs:42:5: unauthorized access allowed"),
        ("ctest", "ERROR: AddressSanitizer: heap-buffer-overflow on address 0x602000000014 in parse_header"),
        ("vitest", "FAIL src/render.test.ts > escapes XSS script tag in user bio"),
    ]
    for cmd, sec_line in cases:
        raw = noise + sec_line + "\n" + noise
        compressed, _meta = output_compressor.compress_output(raw, command=cmd)
        assert sec_line[:40] in compressed, f"Security diagnostic dropped for {cmd}"
        ver = compression_verifier.verify_compression(raw, compressed)
        assert ver["ok"], f"Verifier rejected compressed security output for {cmd}: {ver}"
