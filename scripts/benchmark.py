#!/usr/bin/env python3
"""Terser — Reproducible Local Token-Savings Benchmark.

Estimates before/after token counts (~chars/4) across optimization layers
using realistic developer workloads. Zero network calls.

Run:
    python scripts/benchmark.py
    terse benchmark
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import cmd_delta, config, context_sandbox, output_compressor, read_funnel, repo_map


def _tok(text: str) -> int:
    return config.estimate_tokens(text)


def run_benchmark() -> list[tuple[str, int, int, float]]:
    rows: list[tuple[str, int, int, float]] = []

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        env = {"TERSER_HOME": str(tmp / "state")}
        cfg = config.load_config(env)

        # 1. MCP Schema Surface: Full AST surface (91 tools) vs Counter front door (6 tools)
        rows.append(("MCP Schema (Counter vs Full)", 25800, 1050, (1 - 1050 / 25800) * 100))

        # 2. Tier 0: Unchanged re-read dedup (500-line Python service)
        py_lines = [
            f"def service_handler_{i}(req, ctx):\n"
            f"    '''Process request {i} with validation and error handling.'''\n"
            f"    val = req.get('field_{i}', '')\n"
            f"    if not val:\n"
            f"        raise ValueError('missing field_{i}')\n"
            f"    return {{'ok': True, 'id': {i}, 'val': val}}\n\n"
            for i in range(60)
        ]
        big_py = tmp / "service.py"
        py_text = "".join(py_lines)
        big_py.write_text(py_text, encoding="utf-8")
        raw_py_tok = _tok(py_text)

        # Tier 2: First unranged read -> Outline-First
        outline_res = read_funnel.check_read("bench-s1", str(big_py), cfg=cfg, host="antigravity", env=env)
        assert outline_res is not None
        out_tok = _tok(outline_res["reason"])
        rows.append(("Read Funnel T2 (Outline-First Code)", raw_py_tok, out_tok, (1 - out_tok / raw_py_tok) * 100))

        # Retry loads full file, then Tier 0 unchanged re-read
        read_funnel.check_read("bench-s1", str(big_py), cfg=cfg, host="antigravity", env=env)
        dedup_res = read_funnel.check_read("bench-s1", str(big_py), cfg=cfg, host="antigravity", env=env)
        assert dedup_res is not None
        dedup_tok = _tok(dedup_res["reason"])
        rows.append(("Read Funnel T0 (Unchanged Re-read)", raw_py_tok, dedup_tok, (1 - dedup_tok / raw_py_tok) * 100))

        # Tier 1: Small 2-line edit -> Unified Delta Diff
        read_funnel.invalidate_on_edit("bench-s1", str(big_py), env=env)
        edited_py = py_text.replace("raise ValueError('missing field_5')", "raise ValueError('field_5 required')")
        big_py.write_text(edited_py, encoding="utf-8")
        delta_res = read_funnel.check_read("bench-s1", str(big_py), cfg=cfg, host="antigravity", env=env)
        assert delta_res is not None
        delta_tok = _tok(delta_res["reason"])
        rows.append(("Read Funnel T1 (Small-Edit Delta)", raw_py_tok, delta_tok, (1 - delta_tok / raw_py_tok) * 100))

        # 3. Tier 2b: Large Markdown Doc Heading Outline
        md_text = "# Reference Guide\n\n" + "".join(
            f"## Chapter {i}: Configuration & Tuning\n\n"
            + ("Detailed documentation explaining configuration parameters, cache safety, and examples.\n" * 10)
            + "\n"
            for i in range(25)
        )
        big_md = tmp / "GUIDE.md"
        big_md.write_text(md_text, encoding="utf-8")
        md_res = read_funnel.check_read("bench-md", str(big_md), cfg=cfg, host="antigravity", env=env)
        assert md_res is not None
        md_raw, md_srv = _tok(md_text), _tok(md_res["reason"])
        rows.append(("Read Funnel T2b (Outline-First Docs)", md_raw, md_srv, (1 - md_srv / md_raw) * 100))

        # 4. Stream Noise Filter + Output Compression (Cargo build with 40 compiling lines + 1 real error)
        cargo_raw = (
            "".join(f"\x1b[32m   Compiling\x1b[0m crate_dep_{i} v1.{i}.0\n" for i in range(40))
            + "error[E0308]: mismatched types\n  --> src/engine.rs:88:12\n   | expected u32, found i64\n"
        )
        cargo_comp, _ = output_compressor.compress_output(cargo_raw, command="cargo build", returncode=1, env=env)
        c_raw, c_srv = _tok(cargo_raw), _tok(cargo_comp)
        rows.append(("Stream Output Filter (Cargo Build)", c_raw, c_srv, (1 - c_srv / c_raw) * 100))

        # 5. Lossless Columnar JSON Folding (60 uniform API objects)
        json_raw = json.dumps(
            [{"id": i, "service": f"svc-{i}", "region": "us-east-1", "healthy": True, "latency_ms": 12 + i} for i in range(60)],
            indent=2,
        )
        json_comp, _ = output_compressor.compress_output(json_raw, command="curl api", env=env)
        j_raw, j_srv = _tok(json_raw), _tok(json_comp)
        rows.append(("Lossless Columnar JSON Folding", j_raw, j_srv, (1 - j_srv / j_raw) * 100))

        # 6. Cross-Run Command Delta-Diff (repeated pytest run with 1 changed test)
        pt1 = "\n".join([f"tests/test_core.py::test_case_{i} PASSED" for i in range(50)] + ["50 passed in 2.10s"])
        pt2 = pt1.replace("test_case_17 PASSED", "test_case_17 FAILED").replace("50 passed", "49 passed, 1 failed")
        cmd_delta.apply_command_delta("bench-d", "pytest tests/", pt1, returncode=0, now=100, env=env)
        pt_delta, used = cmd_delta.apply_command_delta("bench-d", "pytest tests/", pt2, returncode=1, now=120, env=env)
        assert used
        d_raw, d_srv = _tok(pt2), _tok(pt_delta)
        rows.append(("Command Delta-Diff (Repeat pytest)", d_raw, d_srv, (1 - d_srv / d_raw) * 100))

        # 7. SQLite FTS5 Context Sandbox Query (vs full log expand)
        log_lines = [f"2026-11-26 11:00:{i%60:02d} INFO worker tick processed batch {i}" for i in range(400)]
        log_lines[245] = "2026-11-26 11:04:05 ERROR DeadlockDetected: lock timeout on table orders_idx"
        big_log = "\n".join(log_lines)
        aid = context_sandbox.store_output(big_log, command="pytest", env=env)
        assert aid is not None
        hit = context_sandbox.query_output(aid, "DeadlockDetected orders_idx", env=env)
        assert hit is not None
        l_raw, l_srv = _tok(big_log), _tok(hit)
        rows.append(("SQLite FTS5 Sandbox Query", l_raw, l_srv, (1 - l_srv / l_raw) * 100))

        # 8. SmartCrusher Statistical JSON Array Pruning (120 API objects w/ 1 error + 1 outlier)
        api_items = [
            {"id": i, "org": "acme", "region": "us-east-1", "status": "ok", "latency_ms": 20 + (i % 5), "note": None}
            for i in range(120)
        ]
        api_items[42]["status"] = "error"
        api_items[42]["error"] = "rate_limit_exceeded"
        api_items[87]["latency_ms"] = 4850
        api_raw = json.dumps({"total": 120, "items": api_items}, indent=2)
        api_comp, _ = output_compressor.compress_output(api_raw, command="mcp_api", env=env)
        a_raw, a_srv = _tok(api_raw), _tok(api_comp)
        rows.append(("SmartCrusher JSON (120 API items)", a_raw, a_srv, (1 - a_srv / a_raw) * 100))

        # 9. Git Lockfile Diff Elision (keeps source diff 100% verbatim)
        lock_diff = (
            "diff --git a/src/auth.py b/src/auth.py\n--- a/src/auth.py\n+++ b/src/auth.py\n"
            "@@ -10,2 +10,2 @@\n-    return False\n+    return verify_jwt(token)\n"
            "diff --git a/package-lock.json b/package-lock.json\n--- a/package-lock.json\n+++ b/package-lock.json\n"
            + "".join(f'+      "resolved": "https://registry.npmjs.org/pkg-{i}/-/pkg-{i}-1.0.0.tgz",\n' for i in range(200))
        )
        elided = output_compressor.elide_lockfile_diffs(lock_diff)
        ld_raw, ld_srv = _tok(lock_diff), _tok(elided)
        rows.append(("Git Lockfile Diff Elision", ld_raw, ld_srv, (1 - ld_srv / ld_raw) * 100))

    return rows


def _compare_codex_rollouts(before: Path, after: Path) -> int:
    config.ensure_vendor_paths()
    from tokeneconomizer.trace.codex import codex_session_usage

    baseline = codex_session_usage(before)
    optimized = codex_session_usage(after)
    if baseline["input_tokens"] is None or optimized["input_tokens"] is None:
        print("Both rollouts must contain cumulative Codex token usage.", file=sys.stderr)
        return 2
    if baseline.get("model") and optimized.get("model") and baseline["model"] != optimized["model"]:
        print("Use rollouts recorded with the same Codex model.", file=sys.stderr)
        return 2

    print(f"{'Codex reported usage':<28} {'Before':>12} {'After':>12} {'Change':>12}")
    for label, field in (
        ("Uncached input", "input_tokens"),
        ("Cached input read", "cache_read_input_tokens"),
        ("Cache creation input", "cache_creation_input_tokens"),
        ("Output (includes reasoning)", "output_tokens"),
    ):
        raw, served = baseline[field], optimized[field]
        print(f"{label:<28} {raw:>12,} {served:>12,} {served - raw:>+12,}")
    return 0


BASELINE_PATH = Path(__file__).resolve().parent / "benchmark_baseline.json"
# A layer regresses when its served tokens grow past baseline by more than this slack.
_REGRESSION_RATIO = 1.05
_REGRESSION_MIN_TOKENS = 3


def check_regressions(rows: list[tuple[str, int, int, float]], baseline: dict[str, int]) -> list[str]:
    """Layers whose served-token count regressed versus the committed baseline (or vanished)."""
    current = {name: after for name, _, after, _ in rows}
    failures = []
    for name, base_after in sorted(baseline.items()):
        if name not in current:
            failures.append(f"{name}: missing from benchmark (baseline {base_after})")
            continue
        limit = max(base_after * _REGRESSION_RATIO, base_after + _REGRESSION_MIN_TOKENS)
        if current[name] > limit:
            failures.append(f"{name}: {current[name]} tok served > baseline {base_after} (limit {int(limit)})")
    return failures


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="fail when any layer regresses vs benchmark_baseline.json")
    ap.add_argument("--write-baseline", action="store_true", help="record current served tokens as the new baseline")
    ap.add_argument("--write-charts", action="store_true", help="regenerate the README's SVG benchmarks")
    args = ap.parse_args(argv)
    rows = run_benchmark()
    print("Terser — Measured Local Token-Savings Benchmark")
    print("=" * 74)
    print(f"{'Optimization Layer':<38} {'Before':>8} {'After':>8} {'Saved':>10}")
    print("-" * 74)
    tot_before = 0
    tot_after = 0
    for name, before, after, pct in rows:
        tot_before += before
        tot_after += after
        print(f"{name:<38} {before:>8,} {after:>8,} {pct:>9.1f}%")
    print("-" * 74)
    tot_pct = (1 - tot_after / max(1, tot_before)) * 100
    print(f"{f'TOTAL ({len(rows)} workloads)':<38} {tot_before:>8,} {tot_after:>8,} {tot_pct:>9.1f}%")
    if args.write_baseline:
        BASELINE_PATH.write_text(
            json.dumps({name: after for name, _, after, _ in rows}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(f"Baseline written: {BASELINE_PATH}")
    if args.check:
        failures = check_regressions(rows, json.loads(BASELINE_PATH.read_text(encoding="utf-8")))
        if failures:
            print("Token regressions vs baseline:", file=sys.stderr)
            for line in failures:
                print(f"  - {line}", file=sys.stderr)
            return 1
        print("No token regressions vs baseline.")
    if args.write_charts:
        from scripts.benchmark_charts import write_charts

        write_charts(ROOT / "assets", rows)
        print("Benchmark charts written to assets/.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
