"""Tests for next-gen token-saving upgrades and bug fixes (cost accuracy, read_funnel truncation, BM25 retrieval, wildcard select, slice_file)."""
from __future__ import annotations

import json
from pathlib import Path

from runtime import analytics, code_mode, hud, mcp_deferred, model_catalog, read_funnel


def test_model_catalog_includes_active_models_and_hud_cost_falls_back() -> None:
    for m in ("gemini-3-7-flash", "gpt-oss-120b", "gemini-2-5-pro", "gpt-5-3-codex", "o3"):
        assert model_catalog.api_rates(m) is not None, f"missing rates for {m}"

    st = analytics.SessionStats(
        path="fake.jsonl",
        host="antigravity",
        model="unknown-future-model-99",
        turns=2,
        input_tokens=10_000,
        output_tokens=1_000,
        request_usage=[("unknown-future-model-99", 1_700_000_000.0, 10_000, 0, 0, 0, 1_000)],
    )
    cost = analytics.hud_session_cost(st, {}, None)
    assert cost is not None and cost > 0


def test_read_funnel_caps_antigravity_large_file_and_measures_slice(tmp_path: Path) -> None:
    big_file = tmp_path / "errors.jsonl"
    line = '{"exc_type":"OSError","msg":"' + ("x" * 950) + '"}\n'
    big_file.write_bytes((line * 100).encode("utf-8"))
    raw = big_file.read_bytes()
    capped = read_funnel._host_capped_end_line(raw, None, None, "antigravity")
    assert capped is not None and capped < 50
    assert read_funnel._host_capped_end_line(raw, None, None, "claude") is None
    slice_len = read_funnel._slice_bytes(raw, 80, 90)
    assert slice_len == len(line.encode("utf-8")) * 11
    assert slice_len < len(raw) // 5


def test_mcp_deferred_bm25_synonyms_batch_hydration_and_wildcard_select() -> None:
    catalog = {
        "delete_issue": {
            "name": "delete_issue",
            "description": "Permanently remove a tracker issue",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "issue_id": {"type": "string", "title": "issue_id", "description": "x" * 220},
                },
                "required": ["issue_id"],
            },
        },
        "list_issues": {
            "name": "list_issues",
            "description": "List tracker issues",
            "inputSchema": {"type": "object", "properties": {"repo": {"type": "string"}}},
        },
    }
    # Synonym search: "rm issue" finds delete_issue
    ranked = mcp_deferred.ranked_names(
        {k: v["description"] for k, v in catalog.items()}, "rm issue", catalog=catalog
    )
    assert ranked and ranked[0] == "delete_issue"

    # Batch schema hydration + lossless compaction
    batch_res = mcp_deferred.search(catalog, {"tools": ["delete_issue", "list_issues"]})
    parsed = json.loads(batch_res["content"][0]["text"])
    assert len(parsed) == 2
    assert "$schema" not in parsed[0]["inputSchema"]
    assert "title" not in parsed[0]["inputSchema"]["properties"]["issue_id"]
    assert len(parsed[0]["inputSchema"]["properties"]["issue_id"]["description"]) <= 160

    # Wildcard & multi-pointer projection
    raw_resp = {
        "content": [{"type": "text", "text": json.dumps({"items": [{"id": 1, "name": "a", "blob": "x" * 200}, {"id": 2, "name": "b", "blob": "y" * 200}]})}]
    }
    proj = mcp_deferred.select_result(raw_resp, "/items/*/id")
    assert json.loads(proj["content"][0]["text"]) == [1, 2]
    multi = mcp_deferred.select_result(raw_resp, ["/items/*/id", "/items/*/name"])
    assert json.loads(multi["content"][0]["text"]) == {"/items/*/id": [1, 2], "/items/*/name": ["a", "b"]}


def test_code_mode_slice_file_jsonl_group_by_and_csv_filter(tmp_path: Path) -> None:
    env = {"TERSER_HOME": str(tmp_path / "state")}
    log = tmp_path / "errors.jsonl"
    rows = [{"exc_type": "OSError", "msg": "Invalid arg", "line": i} for i in range(50)]
    rows.append({"exc_type": "ValueError", "msg": "Bad json", "line": 50})
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    grouped = code_mode.slice_file({"path": str(log), "group_by": "exc_type", "cols": ["exc_type", "msg"]}, env=env)
    data = json.loads(grouped["slice_file"])
    assert data["total_matched"] == 51
    assert data["groups"][0]["value"] == "OSError"
    assert data["groups"][0]["count"] == 50

    csv_path = tmp_path / "metrics.csv"
    csv_path.write_text("id,status,val\n1,ok,10\n2,err,20\n3,err,30\n", encoding="utf-8")
    filtered = code_mode.slice_file({"path": str(csv_path), "where": "status=err", "cols": ["id", "val"]}, env=env)
    cdata = json.loads(filtered["slice_file"])
    assert cdata["total_matched"] == 2
    assert cdata["rows"] == [{"id": "2", "val": "20"}, {"id": "3", "val": "30"}]
